# app_cz/services/desync_resolution.py

"""
Разбор УИП в рассинхроне (`UIP.is_desync=True`).

Основной источник истины — True API `/api/v3/true-api/party-numbers/check`
(метод проверки партий по id, API 770.0): он ищет партию только среди
«выпущенных» — по которым поданы сведения о кодах с указанием номера партии.
Найденная партия считается зарегистрированной; резерв для проверки больше
не нужен.

Задачи и ручная проверка:

* `verify_desync_uips` — проверяет номера в ЧЗ пачками и снимает
  `is_desync` у найденных; если номера нет среди выпущенных, смотрит список
  резерва ЧЗ: номер в резерве → `reserved_*`, иначе УИП остаётся в
  рассинхроне.
* `reconcile_desync_uips` — быстрая сверка со списком резерва ЧЗ; регистрацию
  не угадывает, оставляет её `verify_desync_uips`.
* `resolve_desync_uips` — резервный разбор по кодам (`/cises/info`) для
  случаев, когда проверка по номеру недоступна; по кодам подтверждает
  регистрацию, но ничего не перерезервирует.
* Ручная кнопка «Проверить в ЧЗ» (`check_uip_in_cz`) использует тот же
  `/party-numbers/check` и не пытается зарезервировать номер.

Код для проверки берётся из локальных `CISCode` УИП; если локальных кодов нет —
запрашивается один код у сервера завода (`get_any_code_for_task` по
`external_number_task`), как в `register_uip`. Статусы кодов проверяются
пакетно в ЧЗ (`POST /cises/info`, до 1000 кодов за запрос, по товарной группе),
поэтому одиночных обращений не делаем. `WITHDRAWN` («выведен из оборота»)
тоже означает, что код использован.
"""

import logging

from app_cz.models import CISCode, CISCodesStatusChoices, ProductionCodeStatusChoices
from app_uip.models import UIP, PartyStatusChoices, ProductionParty

logger = logging.getLogger(__name__)

# Максимум УИП, разбираемых за один прогон (защита от большой очереди).
MAX_UIPS_PER_RUN = 200
# Максимум УИП за один прогон проверки регистрации.
VERIFY_BATCH_SIZE = 200
# Максимум кодов одного УИП, отправляемых в /cises/info за прогон.
MAX_CODES_PER_UIP = 100
# Максимум внешних запросов кода у серверов заводов за один прогон
# (get_any_code_for_task делает до одного сетевого запроса на УИП без
# локальных кодов; ограничение не даёт недоступному заводу затормозить воркер).
MAX_EXTERNAL_FETCHES = 30

# Статусы, для которых достаточно снять флаг рассинхрона.
REGISTERED_STATUSES = [
    PartyStatusChoices.REGISTERED,
    PartyStatusChoices.CLOSED,
    PartyStatusChoices.ARCHIVED,
]

# Статусы, которые считаются «в резерве».
RESERVED_STATUSES = [
    PartyStatusChoices.RESERVED_CZ,
    PartyStatusChoices.RESERVED_LOCAL,
]

# Статусы, из которых УИП переводится в registered (код нанесён) или в
# reserved_* (код не нанесён) при разборе рассинхрона.
REGISTRABLE_STATUSES = [
    PartyStatusChoices.DRAFT,
    PartyStatusChoices.RESERVED_CZ,
    PartyStatusChoices.RESERVED_LOCAL,
]

# Статусы кода в ЧЗ, означающие, что код использован (отчёт сформирован).
APPLIED_STATUSES = {
    CISCodesStatusChoices.APPLIED,
    CISCodesStatusChoices.INTRODUCED_INTO_CIRCULATION,
    # Код уже выведен из оборота — значит, его использовали.
    CISCodesStatusChoices.WITHDRAWN_FROM_CIRCULATION,
}

# Статусы, которые задача не трогает.
SKIPPED_STATUSES = [PartyStatusChoices.DRAFT, PartyStatusChoices.DELETED]

REGISTERED_NOTE = (
    'Разбор рассинхрона: код нанесён в ЧЗ (отчёт о нанесении сформирован)'
)

RESERVED_NOTE = (
    'Разбор рассинхрона: код не нанесён — УИП числится зарезервированным'
)


def _local_codes(uip: UIP) -> list:
    """
    До MAX_CODES_PER_UIP кодов УИП для проверки в ЧЗ.

    Первым идёт `registration_code` — код, которым уже отправляли отчёт
    (он может быть из общего резерва и отсутствовать среди CISCode УИП).
    Затем — коды, которые завод пометил как нанесённые (APPLIED): у больших
    партий первые по id коды часто ещё «напечатаны», и проверка ЧЗ только
    по ним не подтверждает регистрацию.
    """
    priority = [uip.registration_code] if uip.registration_code else []

    applied = list(
        CISCode.objects
        .filter(
            production_party__uip=uip,
            production_status=ProductionCodeStatusChoices.APPLIED,
        )
        .order_by('id')
        .values_list('code', flat=True)[:MAX_CODES_PER_UIP]
    )
    if applied:
        return list(dict.fromkeys(priority + applied))[:MAX_CODES_PER_UIP]

    local = list(
        CISCode.objects
        .filter(production_party__uip=uip)
        .order_by('id')
        .values_list('code', flat=True)[:MAX_CODES_PER_UIP]
    )
    return list(dict.fromkeys(priority + local))[:MAX_CODES_PER_UIP]


def _fetch_external_code(uip: UIP) -> str:
    """
    Запрашивает один код у сервера завода (get_any_code_for_task).

    Используется, когда у УИП нет локальных кодов: код тянется из последнего
    внешнего задания. При недоступности сервера/ошибке возвращает None.
    """
    party = (
        ProductionParty.objects
        .filter(uip=uip)
        .exclude(external_number_task='')
        .order_by('-production_datetime_start', '-created_at')
        .first()
    )
    if not party or not party.external_number_task:
        return None

    from app_cz.services.reserve_monitor import _fetch_code_for_task

    return _fetch_code_for_task(uip, party.external_number_task)


def _collect_codes(uips: list, fetch_external: bool) -> dict:
    """
    Собирает коды по УИП: локальные, при отсутствии — из внешнего задания.

    Число внешних запросов ограничено MAX_EXTERNAL_FETCHES за прогон: остальные
    УИП без кодов будут проверены в следующих прогонах.
    """
    codes_by_uip = {}
    external_fetches = 0
    for uip in uips:
        codes = _local_codes(uip)
        if (
            not codes
            and fetch_external
            and external_fetches < MAX_EXTERNAL_FETCHES
        ):
            external_fetches += 1
            external = _fetch_external_code(uip)
            if external:
                codes = [external]
        if codes:
            codes_by_uip[uip.id] = codes
    return codes_by_uip


def _applied_codes(codes_by_uip: dict, uip_by_id: dict, token: str = None) -> set:
    """
    Возвращает множество кодов УИП, нанесённых (APPLIED) в ЧЗ.

    Коды группируются по товарной группе (`pg`) и проверяются пакетно.
    """
    from app_cz.services.code_status import get_cises_statuses, map_cz_status

    codes_by_group = {}
    for uip_id, codes in codes_by_uip.items():
        uip = uip_by_id.get(uip_id)
        if not uip or not uip.product_sku_id:
            continue
        group = uip.product_sku.product.group
        if not group:
            continue
        codes_by_group.setdefault(group, []).extend(codes)

    # Один токен на весь прогон: get_cises_statuses иначе запросит новый
    # на каждую товарную группу (лимит ЧЗ — 1000 действующих токенов).
    if token is None and codes_by_group:
        from app_cz.services.suz_client import get_true_api_session_token

        token = (get_true_api_session_token() or {}).get('token')

    applied = set()
    for group, codes in codes_by_group.items():
        for code, raw_status in get_cises_statuses(codes, group, token=token).items():
            if map_cz_status(raw_status) in APPLIED_STATUSES:
                applied.add(code)
    return applied


def _clear_desync(uip: UIP) -> bool:
    """Снимает флаг is_desync. :return: True, если флаг был снят."""
    if not uip.is_desync:
        return False
    uip.is_desync = False
    uip.save(update_fields=['is_desync', 'updated_at'])
    return True


def _delete_burned_uip(
        uip: UIP, source: str, note: str, changed_by=None,
) -> bool:
    """
    Помечает УИП удалённым, если 30-дневный резерв истёк.

    Вызывается только после проверки, что партии нет ни среди выпущенных,
    ни в списке резерва ЧЗ: значит, номер не использован и сгорел.
    Удаляем только `reserved_*`; `registered`/`closed`/`archived`/`draft`
    не трогаем.
    """
    if uip.status not in RESERVED_STATUSES:
        return False

    from app_cz.services.reserve_monitor import is_uip_burned

    if not is_uip_burned(uip):
        return False

    uip.change_status(
        PartyStatusChoices.DELETED,
        source=source,
        note=note,
        changed_by=changed_by,
    )
    if uip.is_desync:
        uip.is_desync = False
        uip.save(update_fields=['is_desync', 'updated_at'])
    return True


def _register_by_code(
        uip: UIP, source: str, note: str, changed_by=None,
) -> tuple:
    """
    Код(ы) УИП нанесены в ЧЗ → подтверждаем регистрацию.

    `draft`/`reserved_*` переводятся в `registered`; `registered`/`closed`/
    `archived` статус не меняют (только снимается `is_desync`); `deleted` не
    трогается.

    :return: (status_changed, desync_cleared)
    """
    status_changed = False
    if uip.status in REGISTRABLE_STATUSES:
        uip.change_status(
            PartyStatusChoices.REGISTERED, source=source, note=note,
            changed_by=changed_by,
        )
        status_changed = True
    elif uip.status not in REGISTERED_STATUSES:
        return False, False

    return status_changed, _clear_desync(uip)


def _reserved_target_status(uip: UIP) -> str:
    """
    Резервный статус для УИП: `reserved_local`, если номер совпадает с нашим
    локальным форматом, иначе `reserved_cz` (как в sync_parties_from_cz).
    """
    if not uip.product_sku_id:
        return PartyStatusChoices.RESERVED_LOCAL
    from app_cz.services.party_service import _is_local_format_number

    if _is_local_format_number(uip.product_sku, uip.production_date, uip.number):
        return PartyStatusChoices.RESERVED_LOCAL
    return PartyStatusChoices.RESERVED_CZ


def _set_reserved(
        uip: UIP, source: str, note: str, changed_by=None,
) -> tuple:
    """
    Код(ы) УИП НЕ нанесены → УИП числится зарезервированным.

    `draft`/`reserved_*` приводятся к резервному статусу (по формату номера);
    `registered`/`closed`/`archived`/`deleted` статус не меняют.

    :return: (status_changed, desync_cleared)
    """
    status_changed = False
    if uip.status in REGISTRABLE_STATUSES:
        target = _reserved_target_status(uip)
        if uip.status != target:
            uip.change_status(
                target, source=source, note=note, changed_by=changed_by,
            )
            status_changed = True

    return status_changed, _clear_desync(uip)


def check_uip_in_cz(
        uip: UIP,
        source: str = 'api',
        changed_by=None,
        reserved_numbers=None,
) -> dict:
    """
    Проверяет регистрацию УИП в ЧЗ по номеру, без резервирования.

    Использует True API `/api/v3/true-api/party-numbers/check` (метод
    проверки партий по id, версия API 770.0). Метод ищет партию только
    среди выпущенных — по которым поданы сведения о кодах с номером партии.

    - партия найдена → `registered`, флаг `is_desync` снимается;
    - не найдена → смотрим список резерва ЧЗ: номер в резерве → `reserved`;
    - иначе → `desync` (нужен ручной разбор).

    :param reserved_numbers: заранее полученный список резерва (для массовой
        проверки), чтобы не запрашивать его на каждый УИП.
    :return: {'is_error', 'result' ('reserved'/'registered'/'desync'),
              'message', 'number', 'new_status'}.
    """
    if not uip.number:
        return {
            'is_error': True,
            'result': 'desync',
            'message': 'У УИП отсутствует номер.',
            'number': '',
            'new_status': uip.status,
        }

    if uip.status == PartyStatusChoices.DELETED:
        return {
            'is_error': False,
            'result': 'desync',
            'message': (
                f'УИП {uip.number} удалён — статус удалённого УИП не меняется.'
            ),
            'number': uip.number,
            'new_status': uip.status,
        }

    from app_cz.services.party_service import (
        check_registered_party_numbers,
        get_reserved_party_numbers,
    )

    check = check_registered_party_numbers([uip.number])
    registered = (check.get('registered') or {}).get(uip.number)

    if registered is True:
        _status_changed, desync_cleared = register_desync_uip(
            uip,
            source=source,
            note=(
                'Проверка в ЧЗ: партия найдена среди выпущенных '
                '(зарегистрирована)'
            ),
            changed_by=changed_by,
        )
        return {
            'is_error': False,
            'result': 'registered',
            'message': (
                f'УИП {uip.number} зарегистрирован: партия найдена в ГИС МТ.'
            ),
            'number': uip.number,
            'new_status': uip.status,
            'desync_cleared': desync_cleared,
        }

    if check.get('is_error'):
        return {
            'is_error': True,
            'result': 'desync',
            'message': (
                check.get('message_error')
                or 'Не удалось проверить УИП в ЧЗ.'
            ),
            'number': uip.number,
            'new_status': uip.status,
        }

    if reserved_numbers is None:
        reserved_numbers = get_reserved_party_numbers()
    if reserved_numbers is None:
        return {
            'is_error': False,
            'result': 'desync',
            'message': (
                f'УИП {uip.number} не найден среди выпущенных; список '
                f'резерва ЧЗ недоступен — УИП остаётся в рассинхроне.'
            ),
            'number': uip.number,
            'new_status': uip.status,
        }

    if uip.number in reserved_numbers:
        if uip.status in REGISTERED_STATUSES:
            return {
                'is_error': False,
                'result': 'desync',
                'message': (
                    f'УИП {uip.number} локально зарегистрирован, но числится '
                    f'в резерве ЧЗ — реальный рассинхрон.'
                ),
                'number': uip.number,
                'new_status': uip.status,
            }
        _status_changed, desync_cleared = set_desync_uip_reserved(
            uip,
            source=source,
            note='Проверка в ЧЗ: номер числится зарезервированным в ЧЗ',
            changed_by=changed_by,
        )
        return {
            'is_error': False,
            'result': 'reserved',
            'message': f'УИП {uip.number} числится зарезервированным в ЧЗ.',
            'number': uip.number,
            'new_status': uip.status,
            'desync_cleared': desync_cleared,
        }

    if _delete_burned_uip(
        uip,
        source=source,
        note=(
            'Проверка в ЧЗ: партия не найдена среди выпущенных и в резерве, '
            '30 дней резерва истекли — УИП удалён'
        ),
        changed_by=changed_by,
    ):
        return {
            'is_error': False,
            'result': 'deleted',
            'message': (
                f'УИП {uip.number} не найден в ГИС МТ, резерв истёк — '
                f'УИП помечен удалённым.'
            ),
            'number': uip.number,
            'new_status': uip.status,
        }

    return {
        'is_error': False,
        'result': 'desync',
        'message': (
            f'УИП {uip.number} не найден среди выпущенных и в резерве ЧЗ — '
            f'остаётся в рассинхроне.'
        ),
        'number': uip.number,
        'new_status': uip.status,
    }


def verify_desync_uips(max_uips: int = VERIFY_BATCH_SIZE) -> dict:
    """
    Проверяет регистрацию УИП в рассинхроне методом ЧЗ по номеру.

    Использует True API `/api/v3/true-api/party-numbers/check` (проверка
    только среди выпущенных партий). Резерв больше не требуется:
    найденная партия → `registered`, флаг `is_desync` снимается.
    Если партия не найдена, проверяем список резерва ЧЗ: номер в резерве →
    `reserved`, иначе УИП остаётся в рассинхроне.

    :param max_uips: максимум УИП за прогон.
    :return: сводка.
    """
    summary = {
        'is_error': False,
        'checked': 0,
        'reserved': 0,
        'registered': 0,
        'deleted': 0,
        'desync': 0,
        'errors': 0,
        'message': '',
    }

    uips = list(
        UIP.objects
        .filter(is_desync=True)
        .exclude(status__in=SKIPPED_STATUSES)
        .exclude(number='')
        .select_related('product_sku__product')
        .order_by('updated_at')[:max_uips]
    )
    if not uips:
        summary['message'] = 'Нет УИП в рассинхроне для проверки'
        logger.info(summary['message'])
        return summary

    from app_cz.services.party_service import (
        check_registered_party_numbers,
        get_reserved_party_numbers,
    )

    check = check_registered_party_numbers([uip.number for uip in uips])
    registered_numbers = check.get('registered') or {}
    check_ok = not check.get('is_error')
    if not check_ok:
        summary['is_error'] = True
        summary['errors'] += 1
        logger.warning(
            'Проверка регистрации УИП: %s',
            check.get('message_error') or 'ошибка ЧЗ',
        )

    reserved_numbers = get_reserved_party_numbers()
    if reserved_numbers is None:
        summary['is_error'] = True
        summary['errors'] += 1

    for uip in uips:
        summary['checked'] += 1
        if registered_numbers.get(uip.number) is True:
            _status_changed, desync_cleared = register_desync_uip(
                uip,
                source='service',
                note=(
                    'Проверка в ЧЗ: партия найдена среди выпущенных '
                    '(зарегистрирована)'
                ),
            )
            summary['registered'] += 1
            if not desync_cleared:
                summary['desync'] += 1
            continue

        if reserved_numbers is not None and uip.number in reserved_numbers:
            if uip.status in REGISTERED_STATUSES:
                # Локально уже registered/closed/archived, но ЧЗ держит номер
                # в резерве — это реальный рассинхрон, статус не меняем.
                summary['desync'] += 1
                continue
            _status_changed, desync_cleared = set_desync_uip_reserved(
                uip,
                source='service',
                note='Проверка в ЧЗ: номер числится зарезервированным в ЧЗ',
            )
            summary['reserved'] += 1
            if not desync_cleared:
                summary['desync'] += 1
            continue

        if check_ok and reserved_numbers is not None and _delete_burned_uip(
            uip,
            source='service',
            note=(
                'Проверка в ЧЗ: партия не найдена среди выпущенных и в '
                'резерве, 30 дней резерва истекли — УИП удалён'
            ),
        ):
            summary['deleted'] += 1
            continue

        summary['desync'] += 1

    summary['message'] = (
        f'Проверка УИП в рассинхроне: проверено {summary["checked"]}, '
        f'зарегистрировано {summary["registered"]}, '
        f'в резерве {summary["reserved"]}, '
        f'удалено сгоревших {summary["deleted"]}, '
        f'осталось в рассинхроне {summary["desync"]}, '
        f'ошибок {summary["errors"]}'
    )
    logger.info(summary['message'])
    return summary


def reconcile_desync_uips() -> dict:
    """
    Быстрая сверка УИП в рассинхроне со списком резерва ЧЗ.

    Один запрос списка. Если номер есть в резерве, а локально `reserved_*` —
    статус приводится к резервному и флаг снимается. Если номер есть в
    резерве, а локально уже `registered`/`closed`/`archived` — это реальный
    рассинхрон, оставляем администратору. Остальные УИП проверяет
    `verify_desync_uips` методом `/party-numbers/check`; здесь регистрацию
    по возрасту резерва больше не угадываем.
    """
    summary = {
        'is_error': False,
        'checked': 0,
        'confirmed': 0,
        'mismatch': 0,
        'desync_cleared': 0,
        'remaining': 0,
        'message': '',
    }

    uips = list(
        UIP.objects
        .filter(is_desync=True)
        .exclude(status__in=SKIPPED_STATUSES)
        .select_related('product_sku__product')
    )
    if not uips:
        summary['message'] = 'Нет УИП в рассинхроне'
        logger.info(summary['message'])
        return summary

    from app_cz.services.party_service import get_reserved_party_numbers

    reserved = get_reserved_party_numbers()
    if reserved is None:
        summary['is_error'] = True
        summary['message'] = (
            'Список резерва ЧЗ недоступен — сверка рассинхрона не выполнена'
        )
        logger.warning(summary['message'])
        return summary

    for uip in uips:
        summary['checked'] += 1
        if uip.number in reserved:
            if uip.status in REGISTERED_STATUSES:
                summary['mismatch'] += 1
                summary['remaining'] += 1
                continue
            _status_changed, desync_cleared = set_desync_uip_reserved(
                uip,
                source='sync',
                note='Сверка рассинхрона: номер числится в резерве ЧЗ',
            )
            summary['confirmed'] += 1
            summary['desync_cleared'] += int(desync_cleared)
            if not desync_cleared:
                summary['remaining'] += 1
        elif uip.status in REGISTERED_STATUSES:
            # Локально уже registered/closed/archived, в резерве нет —
            # снимаем только флаг.
            desync_cleared = _clear_desync(uip)
            summary['desync_cleared'] += int(desync_cleared)
            if not desync_cleared:
                summary['remaining'] += 1
        else:
            # Регистрацию подтвердит verify_desync_uips по /party-numbers/check.
            summary['remaining'] += 1

    summary['message'] = (
        f'Сверка рассинхрона: проверено {summary["checked"]}, '
        f'подтверждено в резерве {summary["confirmed"]}, '
        f'обратный рассинхрон {summary["mismatch"]}, '
        f'снят флаг у {summary["desync_cleared"]}, '
        f'осталось {summary["remaining"]}'
    )
    logger.info(summary['message'])
    return summary


def resolve_desync_uips(fetch_external: bool = True, max_uips: int = MAX_UIPS_PER_RUN) -> dict:
    """
    Разбирает УИП в рассинхроне (`is_desync=True`) по кодам из внешних заданий.

    :param fetch_external: если локальных кодов нет — запрашивать код у сервера
                           завода (get_any_code_for_task).
    :param max_uips: максимум УИП за один прогон.
    :return: сводка по разбору.
    """
    summary = {
        'is_error': False,
        'checked': 0,
        'registered': 0,
        'reserved': 0,
        'desync_cleared': 0,
        'remaining': 0,
        'message': '',
    }

    uips = list(
        UIP.objects
        .filter(is_desync=True)
        .exclude(status__in=SKIPPED_STATUSES)
        .select_related('product_sku__product')
        .order_by('updated_at')[:max_uips]
    )

    if not uips:
        summary['message'] = 'Нет УИП в рассинхроне'
        logger.info(summary['message'])
        return summary

    uip_by_id = {uip.id: uip for uip in uips}
    codes_by_uip = _collect_codes(uips, fetch_external)
    applied = _applied_codes(codes_by_uip, uip_by_id)

    # Для УИП, регистрация которых не подтверждена нанесённым кодом, проверяем
    # список резерва ЧЗ: номер в резерве → зарезервирован. Если номера нет,
    # регистрацию проверяет verify_desync_uips методом /party-numbers/check.
    needs_reserve_fallback = any(
        uip.status not in REGISTERED_STATUSES
        and not (
            codes_by_uip.get(uip.id)
            and any(code in applied for code in codes_by_uip[uip.id])
        )
        for uip in uips
    )
    reserved_numbers = None
    if needs_reserve_fallback:
        from app_cz.services.party_service import get_reserved_party_numbers

        reserved_numbers = get_reserved_party_numbers()

    for uip in uips:
        summary['checked'] += 1

        codes = codes_by_uip.get(uip.id)
        try:
            if codes and any(code in applied for code in codes):
                # Код использован в ЧЗ → отчёт о нанесении сформирован.
                status_changed, desync_cleared = _register_by_code(
                    uip, source='sync', note=REGISTERED_NOTE,
                )
                summary['registered'] += int(status_changed)
            elif uip.status in REGISTERED_STATUSES:
                # УИП уже зарегистрирован/закрыт/в архиве: код не нужен,
                # снимаем только флаг рассинхрона.
                desync_cleared = _clear_desync(uip)
                summary['desync_cleared'] += int(desync_cleared)
                if not desync_cleared:
                    summary['remaining'] += 1
                continue
            elif reserved_numbers is None:
                # Список резерва ЧЗ недоступен — оставляем.
                summary['remaining'] += 1
                continue
            elif uip.number in reserved_numbers:
                # Номер числится в резерве ЧЗ.
                status_changed, desync_cleared = set_desync_uip_reserved(
                    uip, source='sync', note=RESERVED_NOTE,
                )
                summary['reserved'] += int(status_changed)
            else:
                # Код не подтверждает регистрацию, номера нет в резерве.
                # Регистрацию проверяет verify_desync_uips методом
                # /party-numbers/check; здесь не угадываем.
                summary['remaining'] += 1
                continue

            if not status_changed and not desync_cleared:
                # Неожиданный статус — не трогаем, оставляем администратору.
                summary['remaining'] += 1
                continue
            summary['desync_cleared'] += int(desync_cleared)
        except Exception:
            logger.exception(
                f'Разбор рассинхрона: ошибка обновления УИП {uip.number}'
            )
            summary['is_error'] = True
            summary['remaining'] += 1

    summary['message'] = (
        f'Разбор рассинхрона: проверено {summary["checked"]}, '
        f'зарегистрировано {summary["registered"]}, '
        f'переведено в резерв {summary["reserved"]}, '
        f'снят флаг у {summary["desync_cleared"]}, '
        f'осталось {summary["remaining"]}'
    )
    logger.info(summary['message'])
    return summary


def resolve_desync_uip(
        uip: UIP,
        source: str = 'sync',
        note: str = None,
        fetch_external: bool = True,
) -> bool:
    """
    Разбирает один УИП по кодам из его заданий (ручная проверка в ЧЗ).

    Если код нанесён в ЧЗ (APPLIED/INTRODUCED) — `reserved_*` переводится в
    `registered`, а у `registered`/`closed`/`archived` снимается `is_desync`.

    :return: True, если регистрация подтверждена кодом.
    """
    codes_by_uip = _collect_codes([uip], fetch_external)
    applied = _applied_codes(codes_by_uip, {uip.id: uip})
    codes = codes_by_uip.get(uip.id) or []
    if not codes or not any(code in applied for code in codes):
        return False

    _register_by_code(uip, source=source, note=note or REGISTERED_NOTE)
    return True


def register_desync_uip(
        uip: UIP, source: str = 'sync', note: str = None, changed_by=None,
) -> tuple:
    """
    Подтверждает регистрацию УИП без проверки кодов: `draft`/`reserved_*` →
    `registered`, у `registered`/`closed`/`archived` снимается `is_desync`.

    Используется, когда регистрация подтверждена методом ЧЗ
    `/party-numbers/check` (партия найдена среди выпущенных).

    :return: (status_changed, desync_cleared)
    """
    return _register_by_code(
        uip, source=source, note=note or REGISTERED_NOTE,
        changed_by=changed_by,
    )


def set_desync_uip_reserved(
        uip: UIP, source: str = 'sync', note: str = None, changed_by=None,
) -> tuple:
    """
    Код УИП не нанесён → УИП числится зарезервированным: `draft`/`reserved_*`
    приводятся к `reserved_local`/`reserved_cz` (по формату номера), `is_desync`
    снимается. `registered`/`closed`/`archived`/`deleted` статус не меняют.

    :return: (status_changed, desync_cleared)
    """
    return _set_reserved(
        uip, source=source, note=note or RESERVED_NOTE,
        changed_by=changed_by,
    )
