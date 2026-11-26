# app_cz/services/reserve_monitor.py

"""
Мониторинг резерва УИП в «Честном Знаке».

- Подсчёт зарезервированных УИП относительно лимита (по умолчанию 10000, задан ЧЗ).
- Email-уведомления при превышении порогов заполнения:
  > 60% — предупреждение, > 75% — тревога, > 95% — тревога + снятие с резерва устаревших УИП.
- Снятие с резерва устаревших УИП (до сгорания которых осталось немного времени)
  через отчёт о нанесении:
  * сначала запрашивается один код из задания у внешнего сервиса «Молвест.Маркировка»
    (codes/api/get_any_code_for_task/<uuid>/), если у УИП есть производственная партия;
  * иначе используются коды DataMatrix из заданий УИП, не находящиеся в статусе «нанесён»
    (по умолчанию это все коды);
  * если кодов нет вовсе — у внешнего сервиса запрашивается код по GTIN;
  * после успешного отчёта коды помечаются как нанесённые;
  * отчёт о нанесении требует срок годности — он берётся из производственной партии УИП;
  * если у УИП нет производственной партии со сроком годности — УИП не регистрируется
    и пропускается.
"""

import logging
from datetime import timedelta

import requests

from app_helper import external_http
from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from app_cz.models import CISCode, CISCodesStatusChoices, ProductionCodeStatusChoices
from app_cz.services.code_client import send_application_report
from app_factory.models import ProductProductionLocation
from app_uip.models import UIP, ProductionParty, PartyStatusChoices

logger = logging.getLogger(__name__)

# === Пороги заполнения резерва (проценты от лимита). ===
WARN_PERCENT = 60
CRITICAL_PERCENT = 75
RELEASE_PERCENT = 95

# === Параметры «сгорания» УИП. ===
# УИП сгорает через 30 дней после резервирования (установлено ЧЗ).
BURN_DAYS = 30
# Снимаем УИП, до сгорания которых осталось не более этого количества дней.
RELEASE_BEFORE_BURN_DAYS = 5
# Регистрируем УИП (отправляем отчёт о нанесении), до сгорания которых
# осталось менее этого количества дней.
REGISTER_BEFORE_BURN_DAYS = 3
# Предупреждаем по почте, если до сгорания осталось менее этого количества дней.
BURN_WARN_DAYS = 7
# Максимальное количество УИП за один запуск плановой регистрации.
REGISTER_BATCH_SIZE = 100
# Максимальное количество УИП за один запуск снятия с резерва.
# Аварийная ситуация (>95%): освобождаем резерв крупными партиями.
RELEASE_BATCH_SIZE = 1000

# Статусы, которые считаются «в резерве».
RESERVED_STATUSES = [
    PartyStatusChoices.RESERVED_CZ,
    PartyStatusChoices.RESERVED_LOCAL,
]


def get_reserve_stats() -> dict:
    """
    Статистика заполнения резерва УИП.

    :return: {'count': int, 'limit': int, 'percent': float}
    """
    limit = int(getattr(settings, 'UIP_RESERVE_LIMIT', 10000) or 10000)
    count = UIP.objects.filter(status__in=RESERVED_STATUSES).count()
    percent = round(count / limit * 100, 1) if limit else 0.0
    return {'count': count, 'limit': limit, 'percent': percent}


def _release_threshold_date():
    """Дата, раньше которой УИП считается «устаревшим» (скоро сгорит)."""
    return timezone.now().date() - timedelta(days=BURN_DAYS - RELEASE_BEFORE_BURN_DAYS)


def _register_threshold_date():
    """Дата резервирования, раньше которой УИП близок к сгоранию (<3 дней)."""
    return timezone.now().date() - timedelta(days=BURN_DAYS - REGISTER_BEFORE_BURN_DAYS)


def _burn_warn_threshold_date():
    """Дата резервирования, раньше которой УИП попадает в предупреждение о сгорании."""
    return timezone.now().date() - timedelta(days=BURN_DAYS - BURN_WARN_DAYS)


def _burn_window_start_date():
    """Дата резервирования, раньше которой УИП уже сгорел."""
    return timezone.now().date() - timedelta(days=BURN_DAYS)


# Порог срока годности (дней, включительно), для которого при снятии с резерва
# при переполнении (>95%) код берётся из общего резерва завода (по GTIN),
# а не из задания.
SHORT_SHELF_CODE_DAYS = 40


def _is_short_shelf_life(uip: UIP) -> bool:
    """Срок годности продукта УИП не больше SHORT_SHELF_CODE_DAYS."""
    sku = getattr(uip, 'product_sku', None)
    product = getattr(sku, 'product', None)
    if product is None or product.shelf_life_in_days is None:
        return False
    return product.shelf_life_in_days <= SHORT_SHELF_CODE_DAYS


def _uip_effective_reservation_date(uip: UIP):
    """Дата резервирования УИП (с запасом на отсутствие даты)."""
    return uip.reservation_date or uip.created_at.date()


def _external_service_url_for_uip(uip: UIP) -> str:
    """
    Адрес сервера маркировки завода для УИП.

    У каждого завода свой локальный сервер (Factory.ip_address/port_address).
    Для УИП без производственных партий завод определяется через место
    производства SKU (ProductProductionLocation).
    """
    if not uip.product_sku:
        return None
    location = (
        ProductProductionLocation.objects.filter(
            product_sku=uip.product_sku,
            is_active=True,
            line__is_active=True,
            line__workshop__factory__ip_address__isnull=False,
            line__workshop__factory__port_address__isnull=False,
        )
        .select_related('line__workshop__factory')
        .first()
    )
    if not location or not location.line or not location.line.workshop:
        return None
    factory = location.line.workshop.factory
    if not factory or not factory.ip_address or not factory.port_address:
        return None
    return f'http://{factory.ip_address}:{factory.port_address}'


def _fetch_code_by_gtin(uip: UIP) -> str:
    """
    Запрашивает код DataMatrix у внешнего сервиса «Молвест.Маркировка» по GTIN УИП.

    Ожидаемый эндпоинт внешнего сервиса:
        GET {url}/codes/api/get_code_by_gtin/?gtin={gtin}
    Ответ: {'code': '...'} / {'codes': [...]} / список кодов.
    """
    gtin = uip.gtin
    if not gtin:
        return None

    url = _external_service_url_for_uip(uip)
    if not url:
        logger.warning(
            f'УИП {uip.number}: не найден адрес сервера маркировки завода '
            f'для запроса кода по GTIN {gtin}.'
        )
        return None

    api_url = f"{url.rstrip('/')}/codes/api/get_code_by_gtin/"
    try:
        logger.info(f'Запрос кода по GTIN {gtin} у внешнего сервиса ({url})')
        response = external_http.get(
            'factory',
            api_url,
            params={'gtin': gtin},
            headers={'Accept': 'application/json'},
            timeout=30,
            soft_statuses=(404,),
        )
        response.raise_for_status()
        data = response.json()
    except (requests.exceptions.RequestException, ValueError) as e:
        logger.error(f'УИП {uip.number}: ошибка запроса кода по GTIN {gtin}: {e}')
        return None

    if isinstance(data, dict):
        code = data.get('code')
        if not code:
            codes = data.get('codes') or []
            code = codes[0] if codes else None
    elif isinstance(data, list):
        code = data[0] if data else None
    else:
        code = None

    if isinstance(code, dict):
        code = code.get('code')

    code = str(code).strip() if code else ''
    return code or None


def _fetch_code_for_task(uip: UIP, task_uuid: str) -> str:
    """
    Запрашивает один код DataMatrix у внешнего сервиса «Молвест.Маркировка»
    из задания по его uuid:
        GET {url}/codes/api/get_any_code_for_task/{task_uuid}/
    Ответ: {'detail': 'Код найден', 'code': '...', 'isError': False}
           / {'detail': '...', 'isError': True}
    """
    if not task_uuid:
        return None

    url = _external_service_url_for_uip(uip)
    if not url:
        logger.warning(
            f'УИП {uip.number}: не найден адрес сервера маркировки завода '
            f'для запроса кода из задания {task_uuid}.'
        )
        return None

    api_url = f"{url.rstrip('/')}/codes/api/get_any_code_for_task/{task_uuid}/"
    try:
        logger.info(f'Запрос кода из задания {task_uuid} у внешнего сервиса ({url})')
        response = external_http.get(
            'factory',
            api_url,
            headers={'Accept': 'application/json'},
            timeout=30,
            soft_statuses=(404,),
        )
        response.raise_for_status()
        data = response.json()
    except (requests.exceptions.RequestException, ValueError) as e:
        logger.error(f'УИП {uip.number}: ошибка запроса кода из задания {task_uuid}: {e}')
        return None

    if not isinstance(data, dict):
        return None

    # Внешний сервис помечает возвращённый код как «нанесён» (status_application=True).
    if data.get('isError') or data.get('is_error'):
        return None

    code = data.get('code')
    if isinstance(code, dict):
        code = code.get('code')
    code = str(code).strip() if code else ''
    return code or None


def _get_expiration_date(uip: UIP):
    """
    Дата срока годности из производственной партии УИП (для отчёта о нанесении).

    Берётся из самой свежей производственной партии УИП, у которой указан срок
    годности. Если такой партии нет — возвращается None (УИП не регистрируем).
    """
    party = (
        ProductionParty.objects
        .filter(uip=uip, expiration_datetime__isnull=False)
        .order_by('-production_datetime_start', '-created_at')
        .first()
    )
    if not party or not party.expiration_datetime:
        return None
    return party.expiration_datetime.date().isoformat()


_UNSET = object()


def _confirm_reserve_release(
        uip: UIP,
        reserved=_UNSET,
) -> tuple[bool, str]:
    """
    Подтверждает, что номер УИП ушёл из списка резерва ЧЗ.

    Правило сгорания: регистрировать можно только если номер ушёл из резерва
    в пределах BURN_DAYS (30) дней с даты резервирования. Если номер ещё в
    резерве — регистрация не подтверждена; если ушёл позже 30 дней — УИП сгорел.

    :param reserved: заранее полученный список номеров (для массовых операций —
        один запрос на пакет). Если не передан, список запрашивается из ЧЗ.
    :return: (confirmed, reason).
    """
    if reserved is _UNSET:
        from app_cz.services.party_service import get_reserved_party_numbers

        reserved = get_reserved_party_numbers()
    if reserved is None:
        return False, (
            'Список резерва ЧЗ недоступен — регистрация не подтверждена'
        )
    if uip.number in reserved:
        return False, (
            'Номер УИП остаётся в списке резерва ЧЗ — регистрация не '
            'подтверждена (отчёт не снял партию с резерва)'
        )
    burn_date = _uip_effective_reservation_date(uip) + timedelta(days=BURN_DAYS)
    if timezone.now().date() > burn_date:
        return False, (
            f'Номер ушёл из резерва позже {BURN_DAYS} дней — УИП сгорел, '
            'регистрация не выполняется'
        )
    return True, 'Номер ушёл из резерва ЧЗ'


def _send_registration_report(
        uip: UIP,
        prefer_general_reserve: bool = False,
) -> dict:
    """
    Подбирает код и даты и отправляет отчёт о нанесении по УИП.

    Код для отчёта:
    1. при `prefer_general_reserve` — сразу код из общего резерва завода
       (по GTIN); используется при аварийном снятии с резерва продукции
       со сроком годности не более 40 дней;
    2. иначе один код из задания внешнего сервиса (get_any_code_for_task);
    3. если задания/кода нет — DataMatrix из заданий УИП, не в статусе «нанесён»;
    4. если кодов нет вовсе — код по GTIN у внешнего сервиса.

    Возвращает {'ok': bool, 'reason': str, 'codes': list, 'external_code': bool}.
    Статус УИП не меняет: подтверждение снятия с резерва и финализацию
    выполняет вызывающий код.
    """
    # 1. Задание УИП (для кода и срока годности).
    party = (
        ProductionParty.objects
        .filter(uip=uip)
        .order_by('-production_datetime_start', '-created_at')
        .first()
    )

    # 2. Коды для отчёта.
    codes = []

    external_code = None

    # 2a. Аварийное снятие с резерва (>95%) для короткоживущей продукции:
    #     код берём из общего резерва завода (по GTIN), а не из задания.
    if prefer_general_reserve:
        external_code = _fetch_code_by_gtin(uip)
        if external_code:
            codes = [external_code]

    # 2b. Пробуем получить один код из задания внешнего сервиса.
    if not codes and party and party.external_number_task:
        external_code = _fetch_code_for_task(uip, party.external_number_task)
        if external_code:
            codes = [external_code]

    if not codes:
        # 2c. Коды DataMatrix из локальных заданий УИП (не нанесённые).
        codes = list(
            CISCode.objects.filter(
                production_party__uip=uip,
            )
            .exclude(production_status=ProductionCodeStatusChoices.APPLIED)
            .values_list('code', flat=True)[:1000]
        )

    # 2d. Если кодов нет вовсе — код по GTIN.
    if not codes:
        external_code = _fetch_code_by_gtin(uip)
        if external_code:
            codes = [external_code]

    if not codes:
        return {
            'ok': False,
            'reason': (
                'Нет кодов для отчёта о нанесении '
                '(нет задания и не получен код по GTIN)'
            ),
        }

    # 3. Дата производства УИП и срок годности задания.
    # Отчёт о нанесении нельзя подать будущей датой, поэтому дату маркировки
    # ограничиваем сегодняшним днём: marking_date = min(production_date, today).
    today = timezone.now().date()
    if uip.production_date:
        marking_date = min(uip.production_date, today).isoformat()
    else:
        marking_date = None
    exp_date = (
        party.expiration_datetime.date().isoformat()
        if party and party.expiration_datetime
        else None
    )
    # Отчёт требует срок годности: если его нет — используем дату маркировки.
    if not exp_date:
        exp_date = marking_date
    if not exp_date:
        return {
            'ok': False,
            'reason': 'Не указана дата производства — отчёт о нанесении невозможен',
        }

    # 4. Отправка отчёта о нанесении.
    try:
        result = send_application_report(
            sntins=codes,
            batch_number=uip.number,
            is_marking_date=bool(marking_date),
            marking_date=marking_date,
            exp_date=exp_date,
        )
    except Exception as e:
        logger.exception(f'УИП {uip.number}: ошибка отправки отчёта о нанесении')
        return {
            'ok': False,
            'reason': f'Ошибка отправки отчёта: {str(e)}',
        }

    if result.get('has_error'):
        return {
            'ok': False,
            'reason': result.get('message', 'Ошибка отчёта о нанесении'),
        }

    return {
        'ok': True,
        'codes': codes,
        'external_code': bool(external_code),
    }


def _finalize_registration(
        uip: UIP,
        codes: list,
        source: str,
        note: str = None,
):
    """Помечает коды нанесёнными и переводит УИП в статус REGISTERED."""
    with transaction.atomic():
        CISCode.objects.filter(
            production_party__uip=uip,
            code__in=codes,
        ).exclude(
            production_status=ProductionCodeStatusChoices.APPLIED,
        ).update(
            production_status=ProductionCodeStatusChoices.APPLIED,
            cz_status=CISCodesStatusChoices.APPLIED,
        )
        uip.change_status(
            PartyStatusChoices.REGISTERED,
            source=source,
            note=note or 'УИП зарегистрирован (отчёт о нанесении отправлен)',
        )


def register_uip(
        uip: UIP,
        source: str = 'auto',
        note: str = None,
        prefer_general_reserve: bool = False,
) -> dict:
    """
    Регистрирует УИП через отчёт о нанесении (УИП → REGISTERED).

    В отчёт передаётся дата производства УИП (как дата маркировки), а вместо
    срока годности — срок годности задания, если он есть, иначе дата
    производства УИП. Если нет ни даты производства, ни срока годности —
    УИП не регистрируется.

    После успешного отчёта локальные коды помечаются как нанесённые,
    УИП переводится в статус REGISTERED.
    """
    prepared = _send_registration_report(uip, prefer_general_reserve)
    if not prepared['ok']:
        return {
            'registered': False,
            'number': uip.number,
            'reason': prepared['reason'],
        }

    # Подтверждаем снятие с резерва: отчёт мог пройти с кодом, не
    # относящимся к этой партии, и тогда номер остаётся зарезервированным.
    # Регистрируем только если номер ушёл из резерва ЧЗ.
    confirmed, reason = _confirm_reserve_release(uip)
    if not confirmed:
        logger.warning(
            f'УИП {uip.number}: отчёт отправлен, но регистрация не '
            f'подтверждена — {reason}'
        )
        return {
            'registered': False,
            'number': uip.number,
            'reason': reason,
        }

    _finalize_registration(uip, prepared['codes'], source, note)

    return {
        'registered': True,
        'number': uip.number,
        'codes_count': len(prepared['codes']),
        'external_code': prepared['external_code'],
    }


def _release_uip(uip: UIP) -> dict:
    """
    Снимает один УИП с резерва через отчёт о нанесении (регистрация УИП).

    Требует срок годности из производственной партии УИП. Если у УИП нет
    производственной партии со сроком годности — УИП не регистрируется
    (пропускается).

    Коды для отчёта:
    - для продукции со сроком годности не более 40 дней (аварийное снятие
      при переполнении резерва >95%) — из общего резерва завода по GTIN;
    - иначе один код из задания внешнего сервиса (get_any_code_for_task);
    - иначе DataMatrix из заданий УИП, не в статусе «нанесён»;
    - иначе код по GTIN у внешнего сервиса.

    После успешного отчёта локальные коды помечаются как нанесённые,
    УИП переводится в статус REGISTERED.
    """
    res = register_uip(
        uip,
        source='auto',
        note='Снят с резерва автоматически (переполнение резерва УИП)',
        prefer_general_reserve=_is_short_shelf_life(uip),
    )

    return {
        'released': res['registered'],
        'number': res['number'],
        'reason': res.get('reason', ''),
        'codes_count': res.get('codes_count', 0),
        'external_code': res.get('external_code', False)
    }


def register_eligible_reserved_uips(max_uips: int = REGISTER_BATCH_SIZE) -> dict:
    """
    Регистрирует зарезервированные УИП, близкие к сгоранию (до сгорания осталось
    менее REGISTER_BEFORE_BURN_DAYS дней), у которых есть производственная партия
    со сроком годности (т.е. есть всё необходимое для отчёта о нанесении).

    Отчёт о нанесении отправляется только когда УИП близок к сгоранию.
    УИП без производственной партии со сроком годности пропускаются.

    :param max_uips: Максимальное количество УИП за один запуск.
    :return: Сводка по регистрации.
    """
    threshold = _register_threshold_date()

    uips = (
        UIP.objects.filter(status__in=RESERVED_STATUSES)
        .filter(
            Q(reservation_date__lte=threshold)
            | Q(reservation_date__isnull=True, created_at__date__lte=threshold)
        )
        .filter(production_parties__expiration_datetime__isnull=False)
        .distinct()
        .order_by('reservation_date', 'created_at')[:max_uips]
    )

    summary = {
        'registered': 0,
        'failed': 0,
        'skipped': 0,
        'total': 0,
        'registered_uips': [],
        'errors': [],
    }

    for uip in uips:
        summary['total'] += 1
        res = register_uip(uip, source='service', note='УИП зарегистрирован (отчёт о нанесении)')
        if res['registered']:
            summary['registered'] += 1
            summary['registered_uips'].append(res['number'])
        else:
            summary['failed'] += 1
            summary['errors'].append(f"{res['number']}: {res.get('reason', 'ошибка')}")

    summary['message'] = (
        f'Зарегистрировано УИП: {summary["registered"]}, '
        f'не удалось: {summary["failed"]} (из {summary["total"]})'
    )
    logger.info(summary['message'])
    return summary


def release_obsolete_reserved_uips(max_uips: int = RELEASE_BATCH_SIZE) -> dict:
    """
    Снимает с резерва устаревшие УИП — зарезервированные, до сгорания которых
    осталось не более RELEASE_BEFORE_BURN_DAYS дней. Самые старые — первыми.

    Отчёты отправляются последовательно с общим ограничением 10 запросов/с
    (wait_suz_request), а список резерва запрашивается один раз на весь пакет.

    :param max_uips: Максимальное количество УИП за один запуск.
    :return: Сводка по снятию.
    """
    threshold = _release_threshold_date()

    uips = (
        UIP.objects.filter(status__in=RESERVED_STATUSES)
        .filter(
            Q(reservation_date__lte=threshold)
            | Q(reservation_date__isnull=True, created_at__date__lte=threshold)
        )
        .order_by('reservation_date', 'created_at')[:max_uips]
    )

    summary = {
        'released': 0,
        'failed': 0,
        'total': 0,
        'released_uips': [],
        'errors': [],
    }

    pending = []

    # Сначала отправляем отчёты (по одному запросу в ЧЗ на УИП).
    for uip in uips:
        summary['total'] += 1
        prepared = _send_registration_report(
            uip,
            prefer_general_reserve=_is_short_shelf_life(uip),
        )
        if not prepared['ok']:
            summary['failed'] += 1
            summary['errors'].append(f"{uip.number}: {prepared['reason']}")
            continue
        pending.append((uip, prepared))

    # Список резерва запрашиваем один раз на весь пакет, а не после каждого
    # УИП: это вдвое сокращает число обращений в ЧЗ при массовом снятии.
    if pending:
        from app_cz.services.party_service import get_reserved_party_numbers

        reserved = get_reserved_party_numbers()
        for uip, prepared in pending:
            confirmed, reason = _confirm_reserve_release(uip, reserved=reserved)
            if not confirmed:
                logger.warning(
                    f'УИП {uip.number}: отчёт отправлен, но регистрация не '
                    f'подтверждена — {reason}'
                )
                summary['failed'] += 1
                summary['errors'].append(f'{uip.number}: {reason}')
                continue

            _finalize_registration(
                uip,
                prepared['codes'],
                source='auto',
                note='Снят с резерва автоматически (переполнение резерва УИП)',
            )
            summary['released'] += 1
            summary['released_uips'].append(uip.number)

    summary['message'] = (
        f'Снято с резерва: {summary["released"]}, '
        f'не удалось: {summary["failed"]} (из {summary["total"]})'
    )
    logger.info(summary['message'])
    return summary


def _build_email_body(stats: dict, release: dict = None) -> str:
    """Текст письма о состоянии резерва УИП."""
    lines = [
        f'Количество зарезервированных УИП: {stats["count"]}',
        f'Лимит резерва (Честный Знак): {stats["limit"]}',
        f'Заполнение резерва: {stats["percent"]}%',
        '',
        f'Пороги: >{WARN_PERCENT}% — предупреждение, '
        f'>{CRITICAL_PERCENT}% — тревога, '
        f'>{RELEASE_PERCENT}% — снятие с резерва устаревших УИП.',
    ]

    if release:
        lines += [
            '',
            'Снятие с резерва устаревших УИП:',
            f'  Снято: {release["released"]}',
            f'  Не удалось: {release["failed"]}',
        ]
        if release.get('released_uips'):
            shown = release['released_uips'][:50]
            suffix = '…' if len(release['released_uips']) > 50 else ''
            lines.append('  Снятые УИП: ' + ', '.join(shown) + suffix)
        if release.get('errors'):
            lines.append('  Ошибки:')
            lines += [f'    {err}' for err in release['errors'][:20]]

    return '\n'.join(lines)


def _notify(
        subject: str, body: str, recipients: list,
        html_message: str = None,
) -> dict:
    """
    Отправляет письмо через фоновую задачу (очередь 'emails').
    """
    if not recipients:
        logger.warning(
            f'Не настроены получатели уведомлений '
            f'(UIP_RESERVE_NOTIFICATION_EMAILS). Письмо не отправлено: {subject}'
        )
        return {'sent': False, 'reason': 'Нет получателей'}

    from app_scheduler.tasks import send_email_task

    try:
        result = send_email_task.enqueue(
            subject=subject,
            message=body,
            recipient_list=list(recipients),
            html_message=html_message,
        )
        return {'sent': True, 'task_id': str(result.id) if result else None}
    except Exception as e:
        logger.error(f'Ошибка постановки email-задачи «{subject}»: {e}')
        return {'sent': False, 'reason': str(e)}


def check_uip_reserve_and_notify() -> dict:
    """
    Проверяет заполнение резерва УИП и при необходимости:
    - отправляет email-уведомление (>60% — предупреждение, >75% — тревога);
    - снимает с резерва устаревшие УИП (>95%) и сообщает о результате.

    :return: Сводка проверки.
    """
    stats = get_reserve_stats()
    percent = stats['percent']

    result = {
        'is_error': False,
        'count': stats['count'],
        'limit': stats['limit'],
        'percent': percent,
        'level': 'ok',
        'message': '',
        'release': None,
    }

    recipients = getattr(settings, 'UIP_RESERVE_NOTIFICATION_EMAILS', []) or []

    if percent > RELEASE_PERCENT:
        result['level'] = 'release'
        release = release_obsolete_reserved_uips()
        result['release'] = release
        if release.get('errors'):
            result['is_error'] = True

        subject = (
            f'КРИТИЧНО: резерв УИП заполнен на {percent}%. '
            f'Выполнено снятие с резерва: {release["released"]}.'
        )
        _notify(subject, _build_email_body(stats, release), recipients)
        result['message'] = (
            f'Резерв УИП: {stats["count"]}/{stats["limit"]} ({percent}%). '
            f'Снято с резерва: {release["released"]}, ошибок: {release["failed"]}.'
        )

    elif percent > CRITICAL_PERCENT:
        result['level'] = 'critical'
        subject = f'ТРЕВОГА: резерв УИП заполнен на {percent}%'
        _notify(subject, _build_email_body(stats), recipients)
        result['message'] = (
            f'Резерв УИП: {stats["count"]}/{stats["limit"]} ({percent}%). Тревога: '
            f'порог {CRITICAL_PERCENT}% превышен.'
        )

    elif percent > WARN_PERCENT:
        result['level'] = 'warning'
        subject = f'Предупреждение: резерв УИП заполнен на {percent}%'
        _notify(subject, _build_email_body(stats), recipients)
        result['message'] = (
            f'Резерв УИП: {stats["count"]}/{stats["limit"]} ({percent}%). '
            f'Порог {WARN_PERCENT}% превышен.'
        )

    else:
        result['message'] = (
            f'Резерв УИП в норме: {stats["count"]}/{stats["limit"]} ({percent}%).'
        )

    logger.info(result['message'])
    return result


def _build_burn_email(records: list, warn_days: int) -> tuple[str, str]:
    """Собирает (text, html) письма о сгорании УИП."""
    from html import escape

    total = len(records)
    title = f'До сгорания {total} УИП осталось не более {warn_days} дней.'

    # Текстовая версия — fallback для клиентов без HTML.
    text_lines = [title, '']
    for r in records:
        text_lines.append(f'УИП {r["number"]}')
        text_lines.append(f'  Продукт: {r["product"]}')
        text_lines.append(
            f'  Резерв: {r["reservation_date"]:%d.%m.%Y} · '
            f'сгорание: {r["burn_date"]:%d.%m.%Y} · '
            f'осталось: {r["days_left"]} дн.'
        )
        text_lines.append('')
    text_lines.append('Система управления партиями PartyManagementSystem')
    text = '\n'.join(text_lines)

    text_color = '#202124'
    muted = '#5f6368'
    border = '#e0e0e0'
    danger = '#d93025'
    warning = '#e37400'

    def days_color(days: int) -> str:
        if days <= 2:
            return danger
        if days <= 5:
            return warning
        return text_color

    head_cells = ''.join(
        f'<th style="padding:10px 12px;text-align:left;font-size:12px;'
        f'text-transform:uppercase;letter-spacing:0.03em;color:{muted};'
        f'border-bottom:2px solid {border}">{label}</th>'
        for label in (
            'УИП', 'Продукт', 'Дата резервирования',
            'Дата сгорания', 'Осталось дней',
        )
    )
    rows_html = ''.join(
        '<tr>'
        f'<td style="padding:10px 12px;border-bottom:1px solid {border};'
        f'font-family:Consolas,Menlo,monospace;font-size:12px;'
        f'color:{text_color};white-space:nowrap;vertical-align:top">'
        f'{escape(r["number"])}</td>'
        f'<td style="padding:10px 12px;border-bottom:1px solid {border};'
        f'font-size:13px;color:{text_color}">{escape(r["product"])}</td>'
        f'<td style="padding:10px 12px;border-bottom:1px solid {border};'
        f'font-size:13px;color:{muted};white-space:nowrap;'
        f'text-align:center">{r["reservation_date"]:%d.%m.%Y}</td>'
        f'<td style="padding:10px 12px;border-bottom:1px solid {border};'
        f'font-size:13px;color:{muted};white-space:nowrap;'
        f'text-align:center">{r["burn_date"]:%d.%m.%Y}</td>'
        f'<td style="padding:10px 12px;border-bottom:1px solid {border};'
        f'font-size:15px;font-weight:700;text-align:center;'
        f'color:{days_color(r["days_left"])}">{r["days_left"]}</td>'
        '</tr>'
        for r in records
    )

    html = (
        f'<div style="font-family:Arial,Helvetica,sans-serif;'
        f'color:{text_color};max-width:960px">'
        f'<div style="background:{danger};color:#ffffff;padding:16px 20px;'
        f'border-radius:8px 8px 0 0;font-size:18px;font-weight:700">'
        f'&#9888; {escape(title)}</div>'
        f'<div style="border:1px solid {border};border-top:none;'
        f'border-radius:0 0 8px 8px;padding:16px 18px">'
        f'<p style="margin:0 0 14px;font-size:14px;color:{muted}">'
        f'Эти УИП нужно использовать или снять с резерва, иначе они сгорят.</p>'
        f'<table style="border-collapse:collapse;width:100%">'
        f'<thead><tr>{head_cells}</tr></thead>'
        f'<tbody>{rows_html}</tbody></table>'
        f'<p style="color:{muted};font-size:12px;margin:18px 0 0">'
        f'Система управления партиями PartyManagementSystem</p>'
        f'</div></div>'
    )
    return text, html


def check_uip_burn_and_notify() -> dict:
    """
    Проверка «сгорания» УИП (раз в сутки).

    УИП в резерве сгорает через BURN_DAYS (30) дней после резервирования.
    Если до сгорания осталось не более BURN_WARN_DAYS (7) дней — отправляется
    email-предупреждение со списком таких УИП и оставшимися днями. Уже
    сгоревшие УИП (дата сгорания в прошлом) в письмо не попадают.

    :return: Сводка проверки.
    """
    threshold = _burn_warn_threshold_date()
    window_start = _burn_window_start_date()

    at_risk = list(
        UIP.objects.filter(status__in=RESERVED_STATUSES)
        .filter(
            Q(
                reservation_date__gte=window_start,
                reservation_date__lte=threshold,
            )
            | Q(
                reservation_date__isnull=True,
                created_at__date__gte=window_start,
                created_at__date__lte=threshold,
            )
        )
        .select_related('product_sku__product')
        .order_by('reservation_date', 'created_at')
    )

    today = timezone.now().date()
    records = []
    for uip in at_risk:
        reserve_date = _uip_effective_reservation_date(uip)
        burn_date = reserve_date + timedelta(days=BURN_DAYS)
        days_left = (burn_date - today).days
        if days_left < 0:
            # Страховка: уже сгоревший УИП не должен попадать в письмо.
            continue
        records.append({
            'number': uip.number,
            'status': uip.get_status_display(),
            # Полное наименование (Product.__str__ обрезает до 20 символов).
            'product': (
                uip.product_sku.product.name if uip.product_sku_id else '-'
            ),
            'reservation_date': reserve_date,
            'burn_date': burn_date,
            'days_left': days_left,
        })

    result = {
        'is_error': False,
        'at_risk_count': len(records),
        'burn_warn_days': BURN_WARN_DAYS,
        'message': '',
    }

    if not records:
        result['message'] = (
            f'Сгорание УИП: нет УИП, до сгорания которых осталось '
            f'не более {BURN_WARN_DAYS} дней.'
        )
        logger.info(result['message'])
        return result

    subject = (
        f'ВНИМАНИЕ: до сгорания {len(records)} УИП осталось '
        f'не более {BURN_WARN_DAYS} дней'
    )
    body, html_message = _build_burn_email(records, BURN_WARN_DAYS)

    recipients = getattr(settings, 'UIP_RESERVE_NOTIFICATION_EMAILS', []) or []
    sent = _notify(
        subject, body, recipients, html_message=html_message,
    )

    result['is_error'] = not sent.get('sent')
    result['message'] = (
        f'Сгорание УИП: обнаружено УИП под угрозой: {len(records)}. '
        f'Письмо отправлено: {sent.get("sent", False)}.'
    )
    logger.info(result['message'])
    return result
