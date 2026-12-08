# app_cz/services/desync_resolution.py

"""
Автоматический разбор УИП в рассинхроне (`UIP.is_desync=True`) по кодам.

Рассинхрон копится в двух видах, и задача разбирает оба:

* `reserved_cz` / `reserved_local`, которых больше нет в резерве ЧЗ:
  - если по коду из задания отчёт о нанесении сформирован (код APPLIED /
    INTRODUCED / WITHDRAWN в ЧЗ) — УИП переводится в `registered`; дальше
    работает обычная статусная лестница (`closed` → `archived`);
  - если кода нет или он не использован, регистрация **не подтверждается**:
    УИП остаётся в рассинхроне до ручного разбора. Сгоревший резерв
    автоматически не перерезервируется — только по запросу задания или
    вручную.
* `registered` / `closed` / `archived`, которые всё ещё числятся в резерве ЧЗ:
  статус не меняется, снимается только флаг `is_desync`.

Код для проверки берётся из локальных `CISCode` УИП; если локальных кодов нет —
запрашивается один код у сервера завода (`get_any_code_for_task` по
`external_number_task`), как в `register_uip`. Статусы кодов проверяются
пакетно в ЧЗ (`POST /cises/info`, до 1000 кодов за запрос, по товарной группе),
поэтому одиночных обращений не делаем. `WITHDRAWN` («выведен из оборота»)
тоже означает, что код использован.
"""

import logging

from django.db.models import Q
from django.utils import timezone

from app_cz.models import CISCode, CISCodesStatusChoices, ProductionCodeStatusChoices
from app_uip.models import UIP, PartyStatusChoices, ProductionParty

logger = logging.getLogger(__name__)

# Максимум УИП, разбираемых за один прогон (защита от большой очереди).
MAX_UIPS_PER_RUN = 200
# Максимум УИП за один прогон перерезервирования.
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


def _register_by_code(uip: UIP, source: str, note: str) -> tuple:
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


def _set_reserved(uip: UIP, source: str, note: str) -> tuple:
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
            uip.change_status(target, source=source, note=note)
            status_changed = True

    return status_changed, _clear_desync(uip)


def _is_production_outdated(uip: UIP) -> bool:
    """Дата производства уже прошла — перерезервировать УИП нет смысла."""
    return bool(
        uip.production_date
        and uip.production_date < timezone.now().date()
    )


def _can_reserve_by_shelf_life(uip: UIP) -> bool:
    """
    Подлежит ли УИП резервированию по сроку годности и дате производства.

    Короткий срок (<=40 дней) до 01.03.2027 не резервируется — такие УИП
    не трогаем автоматически, чтобы не создавать лишний резерв.
    """
    if not uip.product_sku_id:
        return False
    from app_cz.services.party_service import should_reserve_in_cz

    try:
        return should_reserve_in_cz(uip.product_sku, uip.production_date)
    except (AttributeError, TypeError):
        return False


def _reserve_age_allows_registration(uip: UIP, burn_days: int) -> bool:
    """
    Мог ли номер быть использован, а не сгореть.

    Если с резервирования прошло меньше burn_days, номер ещё не мог сгореть:
    его исчезновение из резерва означает регистрацию. Ровно burn_days и
    больше — уже не «точно не сгорел». Без даты резервирования не гадаем:
    такой УИП, скорее всего, черновик, и регистрировать его нельзя.
    """
    if not uip.reservation_date:
        return False
    age_days = (timezone.now().date() - uip.reservation_date).days
    return 0 <= age_days < burn_days


def check_uip_in_cz(
        uip: UIP,
        source: str = 'api',
        changed_by=None,
        reserved_numbers=None,
        ignore_production_date: bool = False,
) -> dict:
    """
    Проверяет один УИП в ЧЗ (как кнопка «Проверить в ЧЗ»).

    1. Пробует зарезервировать номер: успех → номер был свободен,
       УИП возвращается в `reserved_local`.
    2. ЧЗ отказал → проверяет коды УИП; использованный код → `registered`.
    3. Код не подтвердил → смотрит список резерва ЧЗ: номер есть → reserved;
       номера нет и резерв не старше `BURN_DAYS` → registered (номер не мог
       сгореть, значит использован).
    4. Иначе УИП остаётся в рассинхроне.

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

    if not uip.product_sku_id or not uip.product_sku.product.group:
        return {
            'is_error': True,
            'result': 'desync',
            'message': 'У продукта не указана товарная группа.',
            'number': uip.number,
            'new_status': uip.status,
        }

    from app_cz.services.party_service import (
        get_reserved_party_numbers,
        reserve_party_numbers_cz,
    )
    from app_cz.services.reserve_monitor import BURN_DAYS

    product_group = uip.product_sku.product.group
    outdated = (
        _is_production_outdated(uip) and not ignore_production_date
    )

    if outdated:
        # Устаревший УИП не перерезервируем: проверяем только код и список
        # резерва. Если номер свободен — оставляем в рассинхроне.
        result = {
            'is_error': True,
            'error_kind': 'outdated',
            'message_error': 'Дата производства уже прошла',
        }
    else:
        # Прямое резервирование в ЧЗ (без проверки локальных дубликатов).
        result = reserve_party_numbers_cz(
            product_group=product_group,
            party_numbers=[uip.number],
        )

    if not result.get('is_error'):
        uip.reservation_date = timezone.now().date()
        uip.is_desync = False
        uip.description = (
            'Проверка в ЧЗ: номер зарезервирован повторно (резерв снят)'
        )
        uip.save(update_fields=[
            'reservation_date', 'is_desync', 'description', 'updated_at',
        ])
        # Ручная проверка в ЧЗ может исправлять ошибочный терминальный
        # статус (номер оказался свободен) — это осознанный force-переход,
        # который фиксируется в истории статусов.
        uip.change_status(
            PartyStatusChoices.RESERVED_LOCAL,
            source=source,
            note='Проверка в ЧЗ: номер зарезервирован повторно',
            changed_by=changed_by,
            force=not UIP.is_transition_allowed(
                uip.status, PartyStatusChoices.RESERVED_LOCAL,
            ),
        )
        return {
            'is_error': False,
            'result': 'reserved',
            'message': (
                f'УИП {uip.number} зарезервирован повторно — резерв был снят.'
            ),
            'number': uip.number,
            'new_status': PartyStatusChoices.RESERVED_LOCAL,
        }

    # ЧЗ не дал зарезервировать: подтверждаем регистрацию по коду.
    if resolve_desync_uip(
        uip,
        source=source,
        note='Проверка в ЧЗ: регистрация подтверждена по коду (код нанесён в ЧЗ)',
    ):
        return {
            'is_error': False,
            'result': 'registered',
            'message': f'УИП {uip.number} зарегистрирован (код нанесён в ЧЗ).',
            'number': uip.number,
            'new_status': uip.status,
        }

    if reserved_numbers is None:
        reserved_numbers = get_reserved_party_numbers()
    if reserved_numbers is None:
        if outdated:
            message = (
                f'УИП {uip.number} устарел (дата производства '
                f'{uip.production_date:%d.%m.%Y}), перерезервирование не '
                f'выполняется; список резерва ЧЗ недоступен.'
            )
        else:
            message = (
                'ЧЗ не дал зарезервировать номер, код регистрацию не '
                'подтверждает, и список резерва ЧЗ недоступен — УИП '
                'остаётся в рассинхроне.'
            )
        return {
            'is_error': False,
            'result': 'desync',
            'message': message,
            'number': uip.number,
            'new_status': uip.status,
        }

    if uip.number in reserved_numbers:
        set_desync_uip_reserved(
            uip,
            source=source,
            note='Проверка в ЧЗ: номер числится зарезервированным в ЧЗ',
        )
        return {
            'is_error': False,
            'result': 'reserved',
            'message': f'УИП {uip.number} числится зарезервированным в ЧЗ.',
            'number': uip.number,
            'new_status': uip.status,
        }

    if result.get('error_kind', 'cz') == 'cz':
        # ЧЗ отказал в резервировании, а номера нет в списке резерва:
        # значит, номер занят — УИП уже зарегистрирован/использован.
        register_desync_uip(
            uip,
            source=source,
            note=(
                'Проверка в ЧЗ: резерв невозможен, номера нет в списке '
                'резерва — УИП зарегистрирован'
            ),
        )
        return {
            'is_error': False,
            'result': 'registered',
            'message': (
                f'УИП {uip.number} зарегистрирован: ЧЗ не дал зарезервировать '
                f'номер, и в списке резерва его нет.'
            ),
            'number': uip.number,
            'new_status': uip.status,
        }

    if outdated:
        return {
            'is_error': False,
            'result': 'desync',
            'message': (
                f'УИП {uip.number} устарел (дата производства '
                f'{uip.production_date:%d.%m.%Y}), перерезервирование не '
                f'выполняется — УИП остаётся в рассинхроне.'
            ),
            'number': uip.number,
            'new_status': uip.status,
        }

    return {
        'is_error': False,
        'result': 'desync',
        'message': (
            f'Номера {uip.number} нет в резерве ЧЗ, зарезервировать его '
            f'не удалось, код регистрацию не подтверждает — УИП остаётся '
            f'в рассинхроне.'
        ),
        'number': uip.number,
        'new_status': uip.status,
    }


def verify_desync_uips(max_uips: int = VERIFY_BATCH_SIZE) -> dict:
    """
    Периодическое перерезервирование УИП в рассинхроне.

    Берёт `reserved_*` с известной датой резервирования (включая старше
    30 дней), датой производства не раньше сегодняшней и продукт, который
    вообще подлежит резервированию по сроку годности (<=40 дней — только
    с 01.03.2027), самые старые — первыми, и для каждого запускает
    `check_uip_in_cz`: попытка резерва → код → список резерва. УИП без даты
    резерва, с прошедшей датой производства или коротким сроком годности
    до 01.03.2027 не трогаем.

    :param max_uips: максимум УИП за прогон.
    :return: сводка.
    """
    summary = {
        'is_error': False,
        'checked': 0,
        'reserved': 0,
        'registered': 0,
        'desync': 0,
        'errors': 0,
        'message': '',
    }

    from app_cz.enums import SHORT_SHELF_LIFE_RESERVE_FROM
    from app_cz.services.party_service import uip_draft_shelf_life_days

    today = timezone.now().date()
    draft_days = uip_draft_shelf_life_days()
    uips = list(
        UIP.objects
        .filter(
            is_desync=True,
            status__in=RESERVED_STATUSES,
            reservation_date__isnull=False,
            production_date__gte=today,
        )
        .filter(
            Q(product_sku__product__shelf_life_in_days__gt=draft_days)
            | Q(production_date__gte=SHORT_SHELF_LIFE_RESERVE_FROM)
        )
        .select_related('product_sku__product')
        .order_by('reservation_date', 'created_at')[:max_uips]
    )
    if not uips:
        summary['message'] = 'Нет УИП в рассинхроне для перерезервирования'
        logger.info(summary['message'])
        return summary

    from app_cz.services.party_service import get_reserved_party_numbers

    reserved_numbers = get_reserved_party_numbers()
    if reserved_numbers is None:
        summary['is_error'] = True
        summary['message'] = (
            'Список резерва ЧЗ недоступен — перерезервирование не выполнено'
        )
        logger.warning(summary['message'])
        return summary

    for uip in uips:
        summary['checked'] += 1
        try:
            result = check_uip_in_cz(
                uip,
                source='service',
                reserved_numbers=reserved_numbers,
            )
        except Exception:
            logger.exception(
                f'Перерезервирование: ошибка проверки УИП {uip.number}'
            )
            summary['errors'] += 1
            summary['is_error'] = True
            continue

        if result.get('is_error'):
            summary['errors'] += 1
            summary['is_error'] = True
        elif result['result'] == 'reserved':
            summary['reserved'] += 1
        elif result['result'] == 'registered':
            summary['registered'] += 1
        else:
            summary['desync'] += 1

    summary['message'] = (
        f'Перерезервирование УИП: проверено {summary["checked"]}, '
        f'восстановлено в резерв {summary["reserved"]}, '
        f'зарегистрировано {summary["registered"]}, '
        f'осталось в рассинхроне {summary["desync"]}, '
        f'ошибок {summary["errors"]}'
    )
    logger.info(summary['message'])
    return summary


def reconcile_desync_uips() -> dict:
    """
    Быстрая сверка УИП в рассинхроне со списком резерва ЧЗ (без /cises/info).

    Один запрос списка. Если номер есть в резерве, а локально `reserved_*` —
    статус приводится к резервному и флаг снимается. Остальные остаются
    в рассинхроне: номера нет в резерве (нужны кодовые доказательства) или
    локально `registered`/`closed`/`archived`, а ЧЗ всё ещё держит номер
    в резерве (это реальный рассинхрон).
    """
    summary = {
        'is_error': False,
        'checked': 0,
        'confirmed': 0,
        'registered': 0,
        'with_codes': 0,
        'not_reservable': 0,
        'stale': 0,
        'no_reservation_date': 0,
        'old_reserve': 0,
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
    from app_cz.services.reserve_monitor import BURN_DAYS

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
        if uip.number not in reserved:
            if uip.status in REGISTERED_STATUSES:
                # Локально уже registered/closed/archived, в резерве нет —
                # снимаем только флаг.
                desync_cleared = _clear_desync(uip)
                summary['desync_cleared'] += int(desync_cleared)
                if not desync_cleared:
                    summary['remaining'] += 1
                continue

            has_codes = bool(uip.registration_code) or (
                CISCode.objects
                .filter(production_party__uip=uip)
                .exists()
            )
            if (
                not has_codes
                and _reserve_age_allows_registration(uip, BURN_DAYS)
                and _can_reserve_by_shelf_life(uip)
            ):
                # Кода нет, номера нет в резерве, резерв моложе BURN_DAYS:
                # номер не мог сгореть — значит, его использовали.
                status_changed, desync_cleared = _register_by_code(
                    uip,
                    source='sync',
                    note=(
                        'Сверка рассинхрона: кода нет, номера нет в резерве '
                        f'ЧЗ, резерв моложе {BURN_DAYS} дней — УИП '
                        'зарегистрирован'
                    ),
                )
                summary['registered'] += int(status_changed)
                summary['desync_cleared'] += int(desync_cleared)
                if not status_changed and not desync_cleared:
                    summary['remaining'] += 1
            elif has_codes:
                # Есть коды — нужен разбор по коду (/cises/info) или
                # массовая проверка, автоматически не регистрируем.
                summary['with_codes'] += 1
                summary['remaining'] += 1
            elif not _can_reserve_by_shelf_life(uip):
                # Короткий срок годности до 01.03.2027 — оставляем для
                # ручного разбора, автоматически не регистрируем.
                summary['not_reservable'] += 1
                summary['remaining'] += 1
            else:
                summary['stale'] += 1
                if not uip.reservation_date:
                    summary['no_reservation_date'] += 1
                else:
                    summary['old_reserve'] += 1
                summary['remaining'] += 1
            continue

        if uip.status not in RESERVED_STATUSES:
            # registered/closed/archived, но номер всё ещё в резерве ЧЗ:
            # это реальный рассинхрон, автоматически статус не меняем.
            summary['mismatch'] += 1
            summary['remaining'] += 1
            continue

        status_changed, desync_cleared = set_desync_uip_reserved(
            uip,
            source='sync',
            note='Сверка рассинхрона: номер числится в резерве ЧЗ',
        )
        summary['confirmed'] += 1
        summary['desync_cleared'] += int(desync_cleared)
        if not status_changed and not desync_cleared:
            summary['remaining'] += 1

    summary['message'] = (
        f'Сверка рассинхрона: проверено {summary["checked"]}, '
        f'подтверждено в резерве {summary["confirmed"]}, '
        f'зарегистрировано без кодов {summary["registered"]}, '
        f'с кодами (нужен разбор) {summary["with_codes"]}, '
        f'не подлежат резерву по сроку {summary["not_reservable"]}, '
        f'просрочено/без даты {summary["stale"]} '
        f'(без даты {summary["no_reservation_date"]}, '
        f'старше 30 дней {summary["old_reserve"]}), '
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
    # но кода тоже нет и резерв моложе BURN_DAYS — номер не мог сгореть,
    # значит использован → registered.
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
        from app_cz.services.reserve_monitor import BURN_DAYS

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
            elif (
                not codes
                and _reserve_age_allows_registration(uip, BURN_DAYS)
                and _can_reserve_by_shelf_life(uip)
            ):
                # Кода нет, номера нет в резерве, но резерв моложе BURN_DAYS:
                # номер не мог сгореть — значит, его использовали.
                status_changed, desync_cleared = _register_by_code(
                    uip,
                    source='sync',
                    note=(
                        'Разбор рассинхрона: кода нет, номера нет в резерве '
                        f'ЧЗ, резерв моложе {BURN_DAYS} дней — УИП '
                        'зарегистрирован'
                    ),
                )
                summary['registered'] += int(status_changed)
            else:
                # Код есть, но не подтверждает регистрацию, или резерв уже
                # мог сгореть: недостаточно данных. Автоматическую регистрацию
                # и перерезерв здесь не делаем.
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


def register_desync_uip(uip: UIP, source: str = 'sync', note: str = None) -> tuple:
    """
    Подтверждает регистрацию УИП без проверки кодов: `draft`/`reserved_*` →
    `registered`, у `registered`/`closed`/`archived` снимается `is_desync`.

    Используется, когда регистрация следует из других признаков (например,
    номера нет в резерве ЧЗ и зарезервировать его не удалось).

    :return: (status_changed, desync_cleared)
    """
    return _register_by_code(uip, source=source, note=note or REGISTERED_NOTE)


def set_desync_uip_reserved(uip: UIP, source: str = 'sync', note: str = None) -> tuple:
    """
    Код УИП не нанесён → УИП числится зарезервированным: `draft`/`reserved_*`
    приводятся к `reserved_local`/`reserved_cz` (по формату номера), `is_desync`
    снимается. `registered`/`closed`/`archived`/`deleted` статус не меняют.

    :return: (status_changed, desync_cleared)
    """
    return _set_reserved(uip, source=source, note=note or RESERVED_NOTE)
