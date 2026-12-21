# app_cz/services/code_sync.py

"""
Синхронизация данных между сервисами.

Содержит:
- приёмник производственной партии (задания) из внешнего сервиса (Молвест.Маркировка);
- синхронизацию кодов маркировки (CISCode) по заданию из внешнего сервиса;
- периодический синхронизатор (sync_all_external_tasks), вызываемый планировщиком.

Схема обмена:
1. Внешний сервис генерирует задание и запрашивает у нас УИП (api/v1/generate-uip/),
   получая в ответе number (номер УИП) и uuid_uip (id УИП).
   Для связи с УИПом внешний сервис сохраняет uuid_uip в задании.
2. Внешний сервис периодически «пушит» задание в наш приёмник (api/tasks/receive/).
3. Мы периодически забираем коды из внешнего сервиса по заданию (sync_codes_task).
4. Активные статусы задания («Создано», «В работе», «Закрыто») — синхронизируем коды.
   Финальный статус «Завершено» — последняя синхронизация данных из задания.
"""

import logging
from datetime import datetime, time, timedelta
from time import monotonic, sleep

import requests

from app_helper import external_http
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime, parse_date

from app_cz.models import (
    CISCode,
    CISCodesStatusChoices,
    ProductionCodeStatusChoices,
)
from app_uip.models import (
    UIP,
    ProductionParty,
    ProductionPartyStatusChoices,
    ProductionPartySyncStatusChoices,
)
from app_factory.models import (
    Factory,
    Line,
    ProductPackaging,
    ProductProductionLocation,
    PackagingLevelChoices,
    Workshop,
)
from app_factory.selectors import find_sku_for_factory
from app_cz.services.party_service import article_prefix_from_local_number

logger = logging.getLogger(__name__)

# Номер партии по умолчанию во внешнем сервисе (означает «УИП не присвоен»).
NUMBER_PARTY_REGISTRATION = '00000000000000000000000000000000'


# ==========================================
# Маппинг статусов внешнего сервиса.
# ==========================================

EXTERNAL_STATUS_MAP = {
    'Проверка': ProductionPartyStatusChoices.CHECK,
    'Создано': ProductionPartyStatusChoices.CREATED,
    'В работе': ProductionPartyStatusChoices.WORK,
    'Закрыто': ProductionPartyStatusChoices.CLOSED,
    'Завершено': ProductionPartyStatusChoices.COMPLETED,
    'Удалено': ProductionPartyStatusChoices.DELETED,
    'Архив': ProductionPartyStatusChoices.ARCHIVED,
    'Ошибка': ProductionPartyStatusChoices.ERROR,
}

# Активные статусы задания — синхронизируем коды постоянно.
ACTIVE_SYNC_STATUSES = [
    ProductionPartyStatusChoices.CREATED,
    ProductionPartyStatusChoices.WORK,
    ProductionPartyStatusChoices.CLOSED,
]

# Статусы, для которых действует ограничение CODE_SYNC_WINDOW_DAYS.
# «Завершено» обрабатывается отдельно: старые завершённые задания
# добираются, если они ждут синхронизации или остались без кодов.
WINDOWED_CODE_SYNC_STATUSES = [
    ProductionPartyStatusChoices.WORK,
    ProductionPartyStatusChoices.CLOSED,
]

# Разовая досинхронизация завершённых заданий, которые были помечены
# «Синхронизировано» без кодов (до исправления фильтра статусов).
COMPLETED_BACKFILL_DAYS = 30
# Максимум завершённых заданий за один прогон, чтобы не перегружать заводы.
COMPLETED_SYNC_LIMIT = 300

# Глубина окна синхронизации кодов по дате создания задания: сегодня и
# предыдущие 3 дня. Более старые активные задания коды не тянут (иначе
# объём огромный). На завершённые задания ограничение не распространяется.
CODE_SYNC_WINDOW_DAYS = 3

# Мягкий лимит времени на этап синхронизации кодов за один запуск.
# Задача не должна занимать весь час: остаток обработается в следующем
# прогоне (партии сортируются по last_sync_at). 0 — без лимита.
DEFAULT_EXTERNAL_SYNC_TIME_BUDGET_SECONDS = 45 * 60

# Тайм-аут ожидания ответа сервера завода при загрузке кодов задания (сек).
# Большие задания (десятки тысяч кодов) на сервере завода могут собираться
# дольше 30 секунд — старый жёсткий лимит ронял синхронизацию по тайм-ауту.
DEFAULT_CODES_FETCH_TIMEOUT_SECONDS = 180

# Временные ответы прокси/шлюза перед сервером завода: разовый 502/503/504
# не должен ронять синхронизацию — повторяем запрос несколько раз.
PROXY_RETRY_STATUSES = (502, 503, 504)
PROXY_RETRY_ATTEMPTS = 3
PROXY_RETRY_DELAY_SECONDS = 2

# Финальный статус задания — последняя синхронизация данных из него.
FINAL_SYNC_STATUS = ProductionPartyStatusChoices.COMPLETED

# Статусы, при которых синхронизация кодов не выполняется.
NO_SYNC_STATUSES = [
    ProductionPartyStatusChoices.CHECK,
    ProductionPartyStatusChoices.DELETED,
    ProductionPartyStatusChoices.ARCHIVED,
    ProductionPartyStatusChoices.ERROR,
]

# Безопасный зазор водяной метки синхронизации заданий: сохраняем метку на это
# время НАЗАД. Защищает от потери заданий, отредактированных во время запроса
# или при небольшом расхождении часов нашего сервиса и внешнего. Повторная
# выгрузка тех же заданий безопасна — receive_external_task идемпотентен.
WATERMARK_SAFETY_MARGIN = timedelta(minutes=5)


def _map_external_status(raw: str):
    """
    Преобразует статус задания из внешнего сервиса (русское название)
    во внутренний код ProductionPartyStatusChoices.
    """
    if not raw:
        return ProductionPartyStatusChoices.CREATED
    # Пробуем как код, потом как русское название.
    if raw in ProductionPartyStatusChoices.values:
        return ProductionPartyStatusChoices(raw).value
    return EXTERNAL_STATUS_MAP.get(
        raw.strip(), ProductionPartyStatusChoices.ERROR
    )


def _parse_int(value) -> int:
    """Безопасный парсинг целого (значения приходят строками/Decimal)."""
    try:
        return int(str(value).strip())
    except (ValueError, TypeError, AttributeError):
        return 0


def _parse_dt(value):
    """ISO datetime → timezone-aware datetime (или None)."""
    if not value:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        dt = parse_datetime(str(value).replace('Z', '+00:00'))
    if dt and timezone.is_naive(dt):
        dt = timezone.make_aware(dt)
    return dt


def _parse_date_as_dt(value):
    """ISO date → datetime (начало дня, timezone-aware) или None."""
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    d = parse_date(str(value))
    if not d:
        return None
    return timezone.make_aware(datetime.combine(d, time.min))


# ==========================================
# Вспомогательные функции.
# ==========================================

def _mark_party_sync(party: ProductionParty, ok: bool, message: str):
    """Фиксирует результат синхронизации на производственной партии."""
    party.sync_status = (
        ProductionPartySyncStatusChoices.SYNCED
        if ok
        else ProductionPartySyncStatusChoices.ERROR
    )
    party.last_sync_at = timezone.now()
    party.last_sync_message = (message or '')[:2000]
    party.save(update_fields=[
        'sync_status', 'last_sync_at', 'last_sync_message', 'updated_at'
    ])


def _recalculate_uip_quantities(uip: UIP):
    """Пересчитывает плановое/фактическое количество УИП по партиям."""
    if not uip:
        return
    from django.db.models import Sum
    agg = uip.production_parties.aggregate(
        planned=Sum('planned_quantity'),
        produced=Sum('produced_quantity'),
    )
    planned = agg['planned'] or 0
    produced = agg['produced'] or 0
    if planned != uip.planned_quantity or produced != uip.produced_quantity:
        uip.planned_quantity = planned
        uip.produced_quantity = produced
        uip.save(update_fields=['planned_quantity', 'produced_quantity', 'updated_at'])


def _update_party_produced_quantity(party: ProductionParty):
    """Обновляет «факт» партии = количество нанесённых (APPLIED) кодов.

    Факт не должен браться только из поля amount задания при приёме —
    внешний сервис динамически переводит коды printer → camera по мере
    нанесения, поэтому после каждой синхронизации кодов пересчитываем
    фактическое количество из реально нанесённых кодов и синхронизируем УИП.
    """
    from app_cz.models import CISCode, ProductionCodeStatusChoices
    applied = CISCode.objects.filter(
        production_party=party,
        production_status=ProductionCodeStatusChoices.APPLIED,
    ).count()
    if applied != party.produced_quantity:
        party.produced_quantity = applied
        party.save(update_fields=['produced_quantity', 'updated_at'])
    _recalculate_uip_quantities(party.uip)


def find_uip_for_external_task(data: dict):
    """
    Находит УИП по данным задания внешнего сервиса.

    Приоритет:
    1. По номеру УИП (поле `uip`), если он присвоен (не заглушка).
    2. По id УИП (поле `uuid_uip`) — внешний сервис сохраняет uuid_uip
       в задании для связи с УИПом.
    """
    number = str(data.get('uip') or '').strip()
    if number and number != NUMBER_PARTY_REGISTRATION:
        uip = (
            UIP.objects
            .filter(number=number)
            .select_related('product_sku__product')
            .first()
        )
        if uip:
            return uip

    uuid_uip = str(data.get('uuid_uip') or '').strip()
    if uuid_uip:
        try:
            uip = (
                UIP.objects
                .filter(id=uuid_uip)
                .select_related('product_sku__product')
                .first()
            )
        except (ValueError, TypeError):
            uip = None
        if uip:
            return uip

    return None


def _task_article_prefix(data: dict, uip=None) -> str:
    """
    Первые 5 символов артикула для выбора SKU завода.

    Основной источник — номер УИП: в локальном формате он содержит артикул
    (GTIN + дата + артикул), поэтому работает, даже если в задании артикула
    нет. Если номера нет (новое задание) или он в формате Natura, берём
    артикул из задания, когда он там есть. Нет ни того, ни другого — пустая
    строка, выбор SKU остаётся прежним (по привязке/активности/алфавиту).
    """
    if uip and uip.number:
        prefix = article_prefix_from_local_number(uip.number)
        if prefix:
            return prefix

    candidates = []

    product = data.get('product')
    if isinstance(product, dict):
        for key in ('article', 'code', 'article_code', 'sku'):
            value = product.get(key)
            if value:
                candidates.append(str(value).strip())
    elif isinstance(product, str):
        candidates.append(product.strip())

    for key in ('article', 'code', 'article_code'):
        value = data.get(key)
        if value:
            candidates.append(str(value).strip())

    for candidate in candidates:
        if candidate:
            return candidate[:5]

    return ''


def _get_codes_fetch_timeout() -> int:
    """Тайм-аут загрузки кодов с сервера завода из настроек (сек)."""
    try:
        value = int(getattr(
            settings,
            'EXTERNAL_CODES_FETCH_TIMEOUT',
            DEFAULT_CODES_FETCH_TIMEOUT_SECONDS,
        ))
    except (TypeError, ValueError):
        value = DEFAULT_CODES_FETCH_TIMEOUT_SECONDS
    return value if value > 0 else DEFAULT_CODES_FETCH_TIMEOUT_SECONDS


def _normalize_name(value) -> str:
    """Нормализует название для сопоставления (регистр, пробелы, ё)."""
    if value is None:
        return ''
    text = str(value).replace('\xa0', ' ')
    text = ' '.join(text.split())
    return text.casefold().replace('ё', 'е')


def _external_get_with_proxy_retry(
        url: str, *, params=None, headers=None, timeout=30, label: str = '',
):
    """GET к серверу завода с повтором при временных 502/503/504 от прокси."""
    response = None
    for attempt in range(1, PROXY_RETRY_ATTEMPTS + 1):
        response = external_http.get(
            'factory', url, params=params, headers=headers, timeout=timeout,
        )
        if (
            getattr(response, 'status_code', None) in PROXY_RETRY_STATUSES
            and attempt < PROXY_RETRY_ATTEMPTS
        ):
            logger.warning(
                'Временный ответ прокси %s при запросе %s%s — повтор %s/%s '
                'через %s с.',
                response.status_code,
                url,
                f' ({label})' if label else '',
                attempt,
                PROXY_RETRY_ATTEMPTS,
                PROXY_RETRY_DELAY_SECONDS,
            )
            sleep(PROXY_RETRY_DELAY_SECONDS)
            continue
        return response
    return response


def _extract_ref(ref) -> tuple[str, str]:
    """Возвращает (название, uuid) из ссылки line/workshop."""
    if isinstance(ref, dict):
        name = ref.get('name') or ref.get('title') or ''
        uuid_value = (
            ref.get('uuid_str')
            or ref.get('uuid')
            or ref.get('sup_uuid')
            or ''
        )
        if not uuid_value:
            raw_id = ref.get('id')
            if raw_id not in (None, '') and not isinstance(raw_id, int):
                uuid_value = raw_id
        return str(name or '').strip(), str(uuid_value or '').strip()
    if ref in (None, ''):
        return '', ''
    return str(ref).strip(), ''


def _lines_from_uip_locations(uip, factory=None, workshop=None) -> list:
    """Активные линии производства SKU УИПа (с фильтрами по заводу/цеху)."""
    if not uip or not uip.product_sku_id:
        return []
    qs = (
        ProductProductionLocation.objects
        .filter(product_sku_id=uip.product_sku_id, is_active=True)
        .select_related('line__workshop__factory')
    )
    if factory is not None:
        qs = qs.filter(line__workshop__factory=factory)
    if workshop is not None:
        qs = qs.filter(line__workshop=workshop)
    lines = []
    seen = set()
    for loc in qs:
        if loc.line_id not in seen:
            seen.add(loc.line_id)
            lines.append(loc.line)
    return lines


def _infer_line_from_uip(uip, factory=None, workshop=None):
    """Линия из мест производства SKU УИПа, если она однозначна."""
    lines = _lines_from_uip_locations(uip, factory=factory, workshop=workshop)
    if len(lines) == 1:
        return lines[0]
    return None


def _infer_line_for_party(party: ProductionParty):
    """Восстанавливает линию партии по SKU УИПа или другим его партиям."""
    uip = getattr(party, 'uip', None)
    line = _infer_line_from_uip(uip)
    if line:
        return line
    if not uip or not uip.pk:
        return None
    lines = {}
    parties = (
        ProductionParty.objects
        .filter(uip_id=uip.pk, line__isnull=False)
        .select_related('line__workshop__factory')
    )
    for other in parties:
        lines[str(other.line_id)] = other.line
    if len(lines) == 1:
        return next(iter(lines.values()))
    return None


def _find_line(data: dict, factory=None, uip=None):
    """
    Сопоставляет линию внешнего задания с локальной линией.

    Учитывает uuid линии (если передан), нормализованное имя (регистр,
    лишние пробелы), цех и завод-источник задания. Если линия не найдена
    по имени, пробует однозначно восстановить её по данным УИПа/цеха.
    """
    line_ref = data.get('line')
    workshop_ref = data.get('workshop')
    line_name, line_uuid = _extract_ref(line_ref)
    workshop_name, workshop_uuid = _extract_ref(workshop_ref)
    norm_line = _normalize_name(line_name)
    norm_workshop = _normalize_name(workshop_name)

    lines_qs = Line.objects.select_related('workshop__factory')

    # 1. Точное совпадение по uuid линии (не зависит от переименований).
    if line_uuid:
        try:
            line = lines_qs.filter(id=line_uuid).first()
        except (ValidationError, ValueError, TypeError):
            line = None
        if line:
            return line

    # Цех из задания (для сужения поиска линии с одинаковым названием).
    workshop = None
    if workshop_uuid:
        try:
            workshop = Workshop.objects.filter(id=workshop_uuid).first()
        except (ValidationError, ValueError, TypeError):
            workshop = None
    if workshop is None and norm_workshop:
        ws_candidates = [
            ws for ws in Workshop.objects.select_related('factory').all()
            if _normalize_name(ws.name) == norm_workshop
            and (factory is None or str(ws.factory_id) == str(factory.id))
        ]
        if len(ws_candidates) == 1:
            workshop = ws_candidates[0]

    candidates = []
    if norm_line:
        all_lines = list(lines_qs)
        matched = [
            line for line in all_lines
            if _normalize_name(line.name) == norm_line
        ]
        if workshop is not None:
            scoped = [
                line for line in matched
                if str(line.workshop_id) == str(workshop.id)
            ]
            if scoped:
                matched = scoped
        if factory is not None:
            matched = [
                line for line in matched
                if str(line.workshop.factory_id) == str(factory.id)
            ]
        candidates = matched

    # При нескольких подходящих линиях сужаем по местам производства УИПа.
    if len(candidates) > 1 and uip:
        location_line_ids = {
            str(line.id)
            for line in _lines_from_uip_locations(
                uip, factory=factory, workshop=workshop,
            )
        }
        location_matches = [
            line for line in candidates if str(line.id) in location_line_ids
        ]
        if len(location_matches) == 1:
            candidates = location_matches

    if candidates:
        return candidates[0]

    # 2. Линия не сопоставилась по имени (или не передана) — пробуем
    #    однозначные fallback: места производства SKU УИПа, цех или
    #    единственная линия завода.
    if uip:
        inferred = _infer_line_from_uip(
            uip, factory=factory, workshop=workshop,
        )
        if inferred and (
                not norm_line or factory is not None or workshop is not None
        ):
            return inferred

    if norm_line:
        # 3. Линии ещё нет в локальном справочнике (новая линия завода или
        #    справочник ещё не синхронизирован) — создаём её в цехе завода.
        if workshop is None and norm_workshop and factory is not None:
            workshop, _ = Workshop.objects.get_or_create(
                factory=factory, name=workshop_name,
            )
        if workshop is not None:
            line, created = Line.objects.get_or_create(
                workshop=workshop, name=line_name,
            )
            if created:
                logger.info(
                    'Создана линия «%s» в цехе «%s» по данным внешнего задания.',
                    line_name, workshop.name,
                )
            return line
        return None

    if workshop is not None:
        workshop_lines = list(Line.objects.filter(workshop=workshop))
        if len(workshop_lines) == 1:
            return workshop_lines[0]

    if factory is not None:
        factory_lines = list(Line.objects.filter(workshop__factory=factory))
        if len(factory_lines) == 1:
            return factory_lines[0]

    return None


def get_factory_for_party(party: ProductionParty):
    """
    Завод, на котором выполняется задание (через линию → цех → завод).

    Если линия у партии не заполнена, завод определяется однозначно по
    местам производства SKU её УИПа. Адрес локального сервера маркировки
    хранится именно в модели Factory (ip_address + port_address).
    """
    if party.line and party.line.workshop:
        return party.line.workshop.factory

    uip = getattr(party, 'uip', None)
    if not uip:
        return None
    factories = {}
    if uip.product_sku_id:
        locations = (
            ProductProductionLocation.objects
            .filter(product_sku_id=uip.product_sku_id, is_active=True)
            .select_related('line__workshop__factory')
        )
        for loc in locations:
            factory = loc.line.workshop.factory
            factories[str(factory.id)] = factory
    if len(factories) == 1:
        return next(iter(factories.values()))
    if not factories:
        # Нет однозначного места производства SKU — пробуем другие партии
        # того же УИПа с уже известной линией.
        parties = (
            ProductionParty.objects
            .filter(uip_id=uip.pk, line__isnull=False)
            .select_related('line__workshop__factory')
        )
        for other in parties:
            factory = other.line.workshop.factory
            factories[str(factory.id)] = factory
        if len(factories) == 1:
            return next(iter(factories.values()))
    return None


def build_external_service_url(party: ProductionParty) -> str:
    """
    Формирует базовый URL локального сервера маркировки завода
    из модели Factory (ip_address + port_address).
    """
    factory = get_factory_for_party(party)
    if not factory:
        return None
    if not factory.ip_address or not factory.port_address:
        return None
    return f'http://{factory.ip_address}:{factory.port_address}'


# ==========================================
# Приёмник производственной партии (задания).
# ==========================================

def _extract_external_uuid(data: dict) -> str:
    """Возвращает uuid задания внешнего сервиса (uuid_str / uuid_task).

    Внешний сервис для корректных заданий заполняет
    uuid_str/uuid_task; задания без uuid (только числовой task_id/id,
    uip=000...0) считаются некорректными/старыми и пропускаются.
    """
    uuid_str = str(data.get('uuid_str') or '').strip()
    if uuid_str:
        return uuid_str
    uuid_task = str(data.get('uuid_task') or '').strip()
    if uuid_task:
        return uuid_task
    return ''


def receive_external_task(data: dict, source_factory=None) -> dict:
    """
    Приёмник производственной партии (задания) из внешнего сервиса.

    Создаёт или обновляет ProductionParty по uuid задания внешнего сервиса
    (uuid_str / uuid_task). Задания БЕЗ uuid пропускаются — это некорректные
    (старые/тестовые) записи внешнего сервиса, «Задание (Внешнее)» всегда
    должен быть uuid. Статусы заданий преобразуются во внутренние.

    :param data: Словарь с данными задания (поля модели Task внешнего сервиса).
    :param source_factory: Завод, с сервера которого выгружено задание
                           (помогает однозначно сопоставить линию/цех).
    :return: Словарь с результатом.
    """
    external_id = _extract_external_uuid(data)

    if not external_id:
        return {
            'has_error': True,
            'skipped_no_uuid': True,
            'message': (
                'Задание пропущено: отсутствует uuid (uuid_str/uuid_task). '
                'Некорректная запись внешнего сервиса.'
            )
        }

    # === Статус ===
    status = _map_external_status(data.get('status'))

    # === УИП ===
    uip = find_uip_for_external_task(data)

    # === Поиск существующей партии по внешнему id ===
    party = ProductionParty.objects.filter(external_number_task=external_id).first()
    is_new = party is None

    if party is None:
        party = ProductionParty(
            external_number_task=external_id,
            uip=uip,
            is_external=True,
        )

    try:
        with transaction.atomic():
            # Привязка УИП (если задание его получило).
            if uip:
                party.uip = uip

            party.production_party = str(data.get('party') or '')[:32] or party.production_party
            party.status = status
            party.is_external = True

            # Линия.
            line = _find_line(data, factory=source_factory, uip=uip)
            if line:
                party.line = line
            elif data.get('line') or data.get('workshop'):
                factory_name = (
                    f', завод «{source_factory.name}»'
                    if source_factory else ''
                )
                logger.warning(
                    'Задание %s: не удалось определить линию '
                    '(line=%r, workshop=%r%s).',
                    external_id, data.get('line'), data.get('workshop'),
                    factory_name,
                )

            # Артикул. У продукта может быть несколько SKU на один GTIN
            # (например, после смены пластинки): задание завода использует
            # артикул, привязанный к его заводу в `sku_links`. Перепривязываем
            # УИП к нему, иначе на /cz/sync показывается устаревший артикул.
            factory = (
                line.workshop.factory if line and line.workshop
                else source_factory
            )
            if uip and uip.product_sku_id and factory:
                sku = find_sku_for_factory(
                    uip.product_sku.product,
                    factory,
                    article_prefix=_task_article_prefix(data, uip),
                )
                if sku and sku.id != uip.product_sku_id:
                    logger.info(
                        f'УИП {uip.number}: артикул {uip.product_sku.article} -> '
                        f'{sku.article} (завод «{factory.name}»).'
                    )
                    uip.product_sku = sku
                    uip.save(update_fields=['product_sku', 'updated_at'])

            # Даты.
            start_work = _parse_dt(data.get('start_work'))
            end_work = _parse_dt(data.get('end_work'))
            date_marking = _parse_date_as_dt(data.get('date_marking'))
            date_expiration = _parse_date_as_dt(data.get('date_expiration'))
            external_created = _parse_dt(data.get('datetime_create'))
            if start_work:
                party.production_datetime_start = start_work
            if end_work:
                party.production_datetime_end = end_work
            if date_marking:
                party.marking_datetime = date_marking
            if date_expiration:
                party.expiration_datetime = date_expiration
            if external_created:
                party.external_created_at = external_created

            # Количества.
            # Поле может приходить с нулевым значением (0) — это валидное
            # значение, поэтому проверяем наличие ключа, а не значение.
            if 'plan_amount' in data:
                party.planned_quantity = _parse_int(data.get('plan_amount'))
            if 'amount' in data:
                party.produced_quantity = _parse_int(data.get('amount'))

            # Дата производства задания → дата производства УИП (если пустая).
            date_work = parse_date(str(data.get('date_work'))) if data.get('date_work') else None
            if (
                    date_work
                    and uip
                    and not uip.production_date
            ):
                uip.production_date = date_work
                uip.save(update_fields=['production_date', 'updated_at'])

            # Статус синхронизации: активное/финальное задание снова ожидает
            # синхронизации, а удалённое синхронизировать не нужно — считаем
            # его синхронизированным, чтобы не висело в «Ожидают».
            if status == ProductionPartyStatusChoices.DELETED:
                party.sync_status = ProductionPartySyncStatusChoices.SYNCED
            elif status in ACTIVE_SYNC_STATUSES or status == FINAL_SYNC_STATUS:
                party.sync_status = ProductionPartySyncStatusChoices.PENDING

            party.save()

            if uip:
                _recalculate_uip_quantities(uip)
    except Exception as e:
        logger.exception(f'Ошибка при приёме задания {external_id}: {e}')
        return {
            'has_error': True,
            'message': f'Ошибка сохранения задания: {str(e)}'
        }

    message = (
        f'Задание {external_id} создано (статус: {party.get_status_display()})'
        if is_new
        else f'Задание {external_id} обновлено (статус: {party.get_status_display()})'
    )
    logger.info(message)

    return {
        'has_error': False,
        'created': is_new,
        'party_id': str(party.id),
        'uip_id': str(uip.id) if uip else None,
        'status': party.status,
        'message': message,
    }


# ==========================================
# Маппинг статусов кодов.
# ==========================================

def _map_production_status(working_code: dict) -> int:
    """
    Преобразует статусы в production_status нового проекта.

    Логика:
    - Если status_application = True → APPLIED (нанесён)
    - Иначе → FREE (свободный)
    """
    if working_code.get('status_application'):
        return ProductionCodeStatusChoices.APPLIED
    return ProductionCodeStatusChoices.FREE


def _map_cz_status(code: dict) -> int:
    """
    Преобразует булевы флаги статуса из рабочего проекта в IntegerChoices нового.

    Логика приоритета (от высшего к низшему):
    1. status_introduction_into_circulation → INTRODUCED_INTO_CIRCULATION
    2. status_application → APPLIED
    3. status_emission_lived → EMITTED
    4. status_delete / laboratory → WITHDRAWN_FROM_CIRCULATION
    5. По умолчанию → EMITTED
    """
    if code.get('status_introduction_into_circulation'):
        return CISCodesStatusChoices.INTRODUCED_INTO_CIRCULATION
    if code.get('status_application'):
        return CISCodesStatusChoices.APPLIED
    if code.get('status_delete') or code.get('laboratory'):
        return CISCodesStatusChoices.WITHDRAWN_FROM_CIRCULATION
    return CISCodesStatusChoices.EMITTED


# ==========================================
# Синхронизация кодов маркировки.
# ==========================================

def _packaging_for_level(product, default_packaging, level: int):
    """Упаковка продукта для уровня; default — если уровень совпадает."""
    if level == default_packaging.level:
        return default_packaging
    if not product:
        return None
    return product.packagings.filter(level=level, is_active=True).first()


def _upsert_codes(party: ProductionParty, default_packaging: ProductPackaging, codes: list) -> dict:
    """
    Создаёт недостающие коды и обновляет статусы существующих.

    :return: {'created': int, 'updated': int, 'skipped': int}
    """
    product = None
    if party.uip and party.uip.product_sku:
        product = party.uip.product_sku.product

    created_count = 0
    updated_count = 0
    skipped_count = 0

    if not codes:
        return {'created': 0, 'updated': 0, 'skipped': 0}

    incoming = [
        c for c in codes
        if isinstance(c, dict) and c.get('code')
    ]
    if not incoming:
        return {'created': 0, 'updated': 0, 'skipped': len(codes)}

    code_strings = [c['code'] for c in incoming]
    existing_map = {
        obj.code: obj
        for obj in CISCode.objects.filter(code__in=code_strings)
    }

    new_codes = []
    updates = []
    parent_refs = {}  # code -> parent_code

    for code_dict in incoming:
        code_str = code_dict['code']

        # Уровень: из данных кода (если валиден) или из упаковки по умолчанию.
        raw_level = code_dict.get('level')
        try:
            level = int(raw_level) if raw_level is not None else default_packaging.level
            if level not in PackagingLevelChoices.values:
                level = default_packaging.level
        except (ValueError, TypeError):
            level = default_packaging.level

        packaging = _packaging_for_level(product, default_packaging, level)
        if packaging is None:
            skipped_count += 1
            continue

        cz_status = _map_cz_status(code_dict)
        production_status = (
            code_dict.get('production_status')
            or _map_production_status(code_dict)
        )

        parent_code = code_dict.get('parent_code') or code_dict.get('parent')
        if parent_code:
            parent_refs[code_str] = str(parent_code)

        existing = existing_map.get(code_str)
        if existing:
            # Обновляем статусы, если изменились.
            if (
                    existing.cz_status != cz_status
                    or existing.production_status != production_status
            ):
                existing.cz_status = cz_status
                existing.production_status = production_status
                updates.append(existing)
                updated_count += 1
            else:
                skipped_count += 1
            continue

        new_codes.append(CISCode(
            production_party=party,
            product_packaging=packaging,
            code=code_str,
            level=packaging.level,
            cz_status=cz_status,
            production_status=production_status,
            parent=None,
        ))

    # 1. Создание новых кодов.
    if new_codes:
        with transaction.atomic():
            created = CISCode.objects.bulk_create(
                new_codes,
                batch_size=5000,
                ignore_conflicts=True,
            )
        created_count = len(created)

    # 2. Обновление статусов существующих.
    if updates:
        with transaction.atomic():
            CISCode.objects.bulk_update(
                updates,
                fields=['cz_status', 'production_status', 'updated_at'],
                batch_size=5000,
            )

    # 3. Связи parent/children (агрегация) — после создания всех кодов.
    if parent_refs:
        # Подгружаем детей и родителей одним набором запросов (а не по
        # запросу на каждый код): в больших заданиях кодов десятки тысяч.
        ref_codes = list(set(parent_refs.keys()) | set(parent_refs.values()))
        codes_by_code = {}
        for start in range(0, len(ref_codes), 5000):
            chunk = ref_codes[start:start + 5000]
            for obj in CISCode.objects.filter(code__in=chunk).only(
                'id', 'code', 'parent_id', 'updated_at',
            ):
                codes_by_code[obj.code] = obj

        parent_updates = []
        for code_str, parent_code in parent_refs.items():
            child = codes_by_code.get(code_str)
            if not child or child.parent_id:
                continue
            parent = codes_by_code.get(parent_code)
            if parent and parent.id != child.id:
                child.parent_id = parent.id
                parent_updates.append(child)
        if parent_updates:
            with transaction.atomic():
                CISCode.objects.bulk_update(
                    parent_updates,
                    fields=['parent', 'updated_at'],
                    batch_size=5000,
                )

    return {'created': created_count, 'updated': updated_count, 'skipped': skipped_count}


def _handle_codes_not_found(party: ProductionParty, api_url: str) -> dict:
    """
    404 от сервера завода при запросе кодов задания.

    Для завершённого задания это нормально: завод уже не хранит его коды.
    Помечаем задание «Синхронизировано», чтобы оно не висело в очереди и не
    роняло всю задачу синхронизации. Для активного задания 404 — ошибка.
    """
    if party.status == ProductionPartyStatusChoices.COMPLETED:
        message = (
            'Завершённое задание: сервер завода не хранит коды (404). '
            'Синхронизация пропущена.'
        )
        _mark_party_sync(party, True, message)
        logger.warning(
            f'{message} ({api_url}, task_id={party.external_number_task})'
        )
        return {
            'has_error': False,
            'not_found': True,
            'skipped_count': 0,
            'message': message,
        }

    message = f'Задание не найдено на сервере завода (404): {api_url}'
    _mark_party_sync(party, False, message)
    logger.error(f'{message} (task_id={party.external_number_task})')
    return {
        'has_error': True,
        'url': api_url,
        'message': message,
    }


def sync_codes_task(
        url: str,
        task_id: str,
        production_party_id: str,
        token: str = None,
        packaging_id: str = None,
        level: int = None,
) -> dict:
    """
    Получает коды задания из внешнего сервиса и синхронизирует их локально.

    :param url: Базовый URL API внешнего сервиса (например, http://192.168.1.100:8000).
    :param task_id: ID задания (Task) во внешнем сервисе.
    :param production_party_id: ID ProductionParty в этом проекте.
    :param token: Токен авторизации для API внешнего сервиса (если требуется).
    :param packaging_id: ID ProductPackaging (необязательно; по умолчанию
                         берётся потребительская упаковка продукта партии).
    :param level: Уровень упаковки (необязательно; используется уровень упаковки).
    :return: Словарь с результатом синхронизации.
    """
    # 1. Проверка существования записей.
    try:
        party = ProductionParty.objects.select_related(
            'uip__product_sku__product'
        ).get(id=production_party_id)
    except (ProductionParty.DoesNotExist, ValueError, TypeError):
        return {
            'has_error': True,
            'message': f'Производственная партия не найдена: {production_party_id}'
        }

    if not task_id:
        _mark_party_sync(party, False, 'У задания отсутствует идентификатор во внешнем сервисе.')
        return {
            'has_error': True,
            'message': 'У задания отсутствует идентификатор во внешнем сервисе.'
        }

    # 2. Определяем упаковку (GTIN), к которой относятся коды.
    packaging = None
    if packaging_id:
        packaging = ProductPackaging.objects.filter(id=packaging_id).first()

    if packaging is None:
        product = (
            party.uip.product_sku.product
            if party.uip and party.uip.product_sku
            else None
        )
        if product is None:
            _mark_party_sync(
                party, False,
                'Не удалось определить продукт партии (нет привязанного УИП).'
            )
            return {
                'has_error': True,
                'message': 'Не удалось определить продукт партии (нет привязанного УИП).'
            }
        packaging = product.packagings.filter(
            level=PackagingLevelChoices.UNIT,
            is_active=True,
        ).first()
        # Fallback: если активной UNIT-упаковки нет — берём любую активную
        # (защита от кривых данных по упаковкам).
        if packaging is None:
            packaging = product.packagings.filter(is_active=True).first()
        if packaging is None:
            _mark_party_sync(
                party, False,
                f'Для продукта «{product.name}» не найдена потребительская упаковка (GTIN).'
            )
            return {
                'has_error': True,
                'message': (
                    f'Для продукта «{product.name}» не найдена '
                    f'потребительская упаковка (GTIN).'
                )
            }

    # 3. Запрашиваем коды из внешнего сервиса.
    # Молвест.Маркировка ищет задание по uuid_str через параметр uuid_task;
    # task_id передаём для совместимости с другими сервисами.
    api_url = f"{url.rstrip('/')}/codes/api/get_codes_by_task/"
    params = {'uuid_task': str(task_id), 'task_id': str(task_id)}
    headers = {'Accept': 'application/json'}
    if token:
        headers['Authorization'] = f'Token {token}'

    fetch_timeout = _get_codes_fetch_timeout()
    try:
        logger.info(
            f'Запрос кодов из внешнего сервиса: task_id={task_id} '
            f'(тайм-аут {fetch_timeout} с)'
        )
        response = _external_get_with_proxy_retry(
            api_url, params=params, headers=headers,
            timeout=fetch_timeout, label=f'task_id={task_id}',
        )
        if response.status_code == 404:
            return _handle_codes_not_found(party, api_url)
        response.raise_for_status()
        payload = response.json()
    except requests.exceptions.Timeout:
        message = (
            f'Не удалось получить коды: сервер завода не ответил за '
            f'{fetch_timeout} с.'
        )
        logger.error(f'{message} ({api_url}, task_id={task_id})')
        _mark_party_sync(party, False, message)
        return {
            'has_error': True,
            'url': api_url,
            'message': f'{message} ({api_url})',
        }
    except requests.exceptions.RequestException as e:
        logger.error(f'Ошибка запроса к внешнему сервису ({api_url}): {e}')
        _mark_party_sync(party, False, f'Не удалось получить коды: {str(e)}')
        return {
            'has_error': True,
            'url': api_url,
            'message': (
                f'Не удалось получить коды из внешнего сервиса ({api_url}): {str(e)}'
            ),
        }

    if isinstance(payload, dict):
        if payload.get('is_error'):
            message = payload.get('message') or 'Внешний сервис вернул ошибку.'
            _mark_party_sync(party, False, message)
            logger.error(f'{message} ({api_url}, task_id={task_id})')
            return {
                'has_error': True,
                'url': api_url,
                'message': f'{message} ({api_url})',
            }

        camera_codes = payload.get('sntins_camera') or []
        printer_codes = payload.get('sntins_printer') or []
        structured = payload.get('codes')

        if isinstance(structured, list) and structured:
            # Новый формат: код отдаётся структурой с уровнем
            # и вложенностью {'code', 'level', 'parent_code'} (переходный период —
            # агрегация присутствует не на всех линиях). Плоские списки
            # sntins_camera/sntins_printer остаются для определения статуса
            # нанесения (APPLIED / PENDING).
            status_by_code = {}
            for c in camera_codes:
                if isinstance(c, str) and c.strip():
                    status_by_code.setdefault(
                        c.strip(), ProductionCodeStatusChoices.APPLIED,
                    )
            for c in printer_codes:
                if isinstance(c, str) and c.strip():
                    status_by_code.setdefault(
                        c.strip(), ProductionCodeStatusChoices.PENDING,
                    )

            codes = []
            seen = set()
            for item in structured:
                if not isinstance(item, dict):
                    continue
                code = str(item.get('code') or '').strip()
                if not code or code in seen:
                    continue
                seen.add(code)

                rec = {'code': code}
                if code in status_by_code:
                    rec['production_status'] = status_by_code[code]

                raw_level = item.get('level')
                if raw_level is not None:
                    try:
                        rec['level'] = int(raw_level)
                    except (TypeError, ValueError):
                        pass

                parent_code = item.get('parent_code') or item.get('parent')
                if parent_code:
                    rec['parent_code'] = str(parent_code)

                codes.append(rec)
        elif camera_codes or printer_codes:
            # Молвест.Маркировка: sntins_camera — код нанесён (камера),
            # sntins_printer — код напечатан (ожидает нанесения).
            camera_set = set(camera_codes)
            codes = []
            for c in camera_codes:
                if isinstance(c, str) and c.strip():
                    codes.append({
                        'code': c.strip(),
                        'production_status': ProductionCodeStatusChoices.APPLIED,
                    })
            for c in printer_codes:
                if isinstance(c, str) and c.strip() and c.strip() not in camera_set:
                    codes.append({
                        'code': c.strip(),
                        'production_status': ProductionCodeStatusChoices.PENDING,
                    })
        else:
            codes = (
                payload.get('results')
                or payload.get('data')
                or payload.get('codes')
                or payload.get('sntins')
                or []
            )
    else:
        codes = payload or []

    # Приводим к единому виду [{ 'code': ... }] (для форматов без статусов).
    normalized = []
    for c in codes:
        if isinstance(c, dict):
            normalized.append(c)
        elif isinstance(c, str) and c.strip():
            normalized.append({'code': c.strip()})
    codes = normalized

    if not codes:
        message = 'Внешний сервис вернул пустой список кодов.'
        _mark_party_sync(party, True, message)
        logger.info(f'{message} task_id={task_id}')
        return {
            'has_error': False,
            'message': message,
            'synced_count': 0,
            'updated_count': 0,
            'skipped_count': 0,
        }

    # 4. Создаём/обновляем коды.
    logger.info(f'Получено {len(codes)} кодов из внешнего сервиса (task_id={task_id})')
    stats = _upsert_codes(party, packaging, codes)

    # 5. Пересчитываем «факт» партии = количество нанесённых (APPLIED) кодов.
    # Внешний сервис динамически переводит коды printer → camera по мере
    # нанесения, поэтому факт должен пересчитываться после каждой синхронизации,
    # а не только из поля amount при приёме задания.
    _update_party_produced_quantity(party)

    message = (
        f'Синхронизировано кодов: создано {stats["created"]}, '
        f'обновлено {stats["updated"]}, пропущено {stats["skipped"]}'
    )
    _mark_party_sync(party, True, message)

    return {
        'has_error': False,
        'message': message,
        'synced_count': stats['created'],
        'updated_count': stats['updated'],
        'skipped_count': stats['skipped'],
        'produced_quantity': party.produced_quantity,
    }


def sync_codes_for_party(party: ProductionParty, url: str = None, token: str = None) -> dict:
    """
    Синхронизирует коды для одной производственной партии.

    Адрес внешнего сервиса берётся из завода партии (Factory.ip_address/port_address),
    если не передан явно через url. Каждый завод имеет собственный сервер маркировки.
    """
    # Если линия у партии не заполнена (например, задание пришло без
    # распознанной линии), пробуем восстановить её по месту производства SKU.
    if not party.line:
        inferred = _infer_line_for_party(party)
        if inferred:
            party.line = inferred
            party.save(update_fields=['line', 'updated_at'])
            logger.info(
                f'Партия {party.external_number_task}: линия восстановлена '
                f'по месту производства SKU — «{inferred.name}».'
            )

    factory = get_factory_for_party(party)

    if not url:
        url = build_external_service_url(party)
        if not url:
            if not factory:
                message = (
                    'Не определён завод для партии (нет привязки линии → цех → завод). '
                    'Синхронизация кодов невозможна.'
                )
            else:
                message = (
                    f'У завода «{factory.name}» не задан ip-адрес/порт '
                    f'(Factory.ip_address / Factory.port_address).'
                )
            _mark_party_sync(party, False, message)
            return {'has_error': True, 'message': message}

    if factory:
        logger.info(
            f'Синхронизация кодов партии {party.external_number_task} '
            f'через сервер завода «{factory.name}» ({url})'
        )

    return sync_codes_task(
        url=url,
        task_id=party.external_number_task,
        production_party_id=str(party.id),
        token=token or None,
    )


# ==========================================
# Периодический синхронизатор.
# ==========================================

def _get_parties_for_code_sync(since):
    """
    Задания, по которым нужно забрать коды в текущем прогоне.

    - «В работе»/«Закрыто» — в пределах окна CODE_SYNC_WINDOW_DAYS;
    - «Завершено» — если задание ждёт синхронизации (PENDING), завершилось
      с ошибкой синхронизации (ERROR — например, разовый 502) или если
      коды так и не были получены, а задание ещё в окне бэкфилла.
    """
    active = ProductionParty.objects.filter(
        is_external=True,
        status__in=WINDOWED_CODE_SYNC_STATUSES,
        external_created_at__date__gte=since,
    )

    backfill_since = (
        timezone.now().date() - timedelta(days=COMPLETED_BACKFILL_DAYS)
    )
    completed = ProductionParty.objects.filter(
        is_external=True,
        status=ProductionPartyStatusChoices.COMPLETED,
    )

    # Сначала задания, которые ждут синхронизации (свежие изменения), и
    # завершённые задания с ошибкой прошлой синхронизации (их нужно повторить).
    # Не OR-им с проверкой кодов: LEFT JOIN по cis_codes размножает строки
    # задания на все его коды и съедает лимит.
    completed_ids = list(
        completed
        .filter(sync_status__in=[
            ProductionPartySyncStatusChoices.PENDING,
            ProductionPartySyncStatusChoices.ERROR,
        ])
        .order_by('-created_at')
        .values_list('id', flat=True)[:COMPLETED_SYNC_LIMIT]
    )

    remaining = COMPLETED_SYNC_LIMIT - len(completed_ids)
    if remaining:
        backfill_ids = (
            completed
            .filter(
                cis_codes__isnull=True,
                last_sync_at__isnull=True,
                external_created_at__date__gte=backfill_since,
            )
            .exclude(id__in=completed_ids)
            .order_by('-created_at')
            .values_list('id', flat=True)[:remaining]
        )
        completed_ids.extend(backfill_ids)

    party_ids = set(active.values_list('id', flat=True))
    party_ids.update(completed_ids)

    return (
        ProductionParty.objects
        .filter(id__in=party_ids)
        .select_related(
            'uip__product_sku__product',
            'line__workshop__factory',
        )
        .order_by(F('last_sync_at').asc(nulls_first=True), 'id')
    )


def sync_all_external_tasks(progress_name: str = None) -> dict:
    """
    Периодическая синхронизация данных с внешними сервисами заводов.

    Задания приходят во внешний сервис через приёмник (api/tasks/receive/).
    Здесь выполняется синхронизация кодов маркировки по заданиям:
    - «В работе»/«Закрыто» — созданным не раньше, чем CODE_SYNC_WINDOW_DAYS
      дней назад (по external_created_at), включая сегодняшние;
    - «Завершено» — если задание ждёт синхронизации или коды не были
      получены (разовый бэкфилл COMPLETED_BACKFILL_DAYS).

    Адрес сервера маркировки определяется по заводу партии (Factory.ip_address/port_address).

    :param progress_name: имя задачи, для которой писать прогресс (необязательно).
    :return: Сводка по синхронизации.
    """
    if progress_name:
        from app_scheduler.progress import set_task_progress
    summary = {
        'is_error': False,
        'parties_synced': 0,
        'codes_created': 0,
        'codes_updated': 0,
        'skipped_not_found': 0,
        'errors': 0,
        'error_details': [],
        'time_budget_exceeded': False,
        'message': '',
    }

    # Удалённые задания синхронизировать не нужно — помечаем их
    # «Синхронизировано», чтобы не висели в «Ожидают синхронизации»
    # (в т.ч. задания, удалённые до этого изменения).
    ProductionParty.objects.filter(
        is_external=True,
        status=ProductionPartyStatusChoices.DELETED,
    ).exclude(
        sync_status=ProductionPartySyncStatusChoices.SYNCED,
    ).update(sync_status=ProductionPartySyncStatusChoices.SYNCED)

    # Синхронизация кодов по активным заданиям в окне и по завершённым.
    today = timezone.now().date()
    since = today - timedelta(days=CODE_SYNC_WINDOW_DAYS)
    parties = _get_parties_for_code_sync(since)
    total_parties = parties.count()
    try:
        time_budget = int(getattr(
            settings,
            'EXTERNAL_SYNC_TIME_BUDGET_SECONDS',
            DEFAULT_EXTERNAL_SYNC_TIME_BUDGET_SECONDS,
        ) or 0)
    except (TypeError, ValueError):
        time_budget = DEFAULT_EXTERNAL_SYNC_TIME_BUDGET_SECONDS
    started_at = monotonic()

    for index, party in enumerate(parties, start=1):
        if time_budget > 0 and monotonic() - started_at >= time_budget:
            summary['time_budget_exceeded'] = True
            logger.warning(
                'Синхронизация кодов остановлена по лимиту времени: '
                'обработано %s из %s партий за %s мин.',
                summary['parties_synced'], total_parties, time_budget // 60,
            )
            break

        if progress_name:
            set_task_progress(
                progress_name,
                phase='Синхронизация кодов',
                current=index,
                total=total_parties,
                message=f'Задание {party.external_number_task or party.id}',
            )
        result = sync_codes_for_party(party)

        summary['parties_synced'] += 1
        if result.get('has_error'):
            summary['errors'] += 1
            factory = get_factory_for_party(party)
            summary['error_details'].append({
                'party': party.external_number_task or str(party.id),
                'factory': factory.name if factory else None,
                'url': result.get('url') or build_external_service_url(party),
                'message': result.get('message', 'ошибка синхронизации кодов'),
            })
        elif result.get('not_found'):
            summary['skipped_not_found'] += 1
        else:
            summary['codes_created'] += result.get('synced_count', 0)
            summary['codes_updated'] += result.get('updated_count', 0)

    # Задания, по которым коды не тянутся, не должны висеть в «Ожидают
    # синхронизации»: по ним синхронизировать нечего. Помечаем их
    # «Синхронизировано» — если внешний сервис снова изменит задание,
    # приёмник вернёт его в PENDING. Завершённые задания не помечаем:
    # для них ещё возможен бэкфилл кодов.
    ProductionParty.objects.filter(
        is_external=True,
        sync_status=ProductionPartySyncStatusChoices.PENDING,
    ).exclude(
        Q(
            status__in=WINDOWED_CODE_SYNC_STATUSES,
            external_created_at__date__gte=since,
        )
        | Q(status=ProductionPartyStatusChoices.COMPLETED)
    ).update(sync_status=ProductionPartySyncStatusChoices.SYNCED)

    parts = [
        f'партий синхронизировано: {summary["parties_synced"]}',
        f'кодов создано: {summary["codes_created"]}',
        f'кодов обновлено: {summary["codes_updated"]}',
    ]
    if summary['skipped_not_found']:
        parts.append(
            f'завершённых заданий без кодов на заводе: '
            f'{summary["skipped_not_found"]}'
        )
    if summary['errors']:
        parts.append(f'⚠ ошибок: {summary["errors"]}')
    if summary['time_budget_exceeded']:
        parts.insert(
            0,
            f'остановлено по лимиту времени: обработано '
            f'{summary["parties_synced"]} из {total_parties}, '
            f'остальные — в следующем запуске',
        )
    summary['message'] = 'Синхронизация завершена. ' + ', '.join(parts)
    summary['is_error'] = summary['errors'] > 0

    logger.info(summary['message'])
    return summary


def backfill_completed_party_codes(
        days: int = COMPLETED_BACKFILL_DAYS,
        limit: int = 0,
        dry_run: bool = False,
) -> dict:
    """
    Досинхронизирует коды завершённых заданий, у которых их нет.

    Нужно для заданий, которые до исправления фильтра были помечены
    «Синхронизировано» без кодов. Берёт все завершённые задания без кодов
    за указанный период (включая уже синхронизированные с пустым ответом).
    По умолчанию смотрит последние COMPLETED_BACKFILL_DAYS дней; для более
    старой истории период задаётся явно.

    :param days: глубина истории по дате создания задания.
    :param limit: максимум заданий за запуск (0 — без ограничения).
    :param dry_run: только подсчёт кандидатов.
    :return: сводка.
    """
    since = timezone.now().date() - timedelta(days=days)
    parties = (
        ProductionParty.objects
        .filter(
            is_external=True,
            status=ProductionPartyStatusChoices.COMPLETED,
            cis_codes__isnull=True,
            external_created_at__date__gte=since,
        )
        .select_related(
            'uip__product_sku__product',
            'line__workshop__factory',
        )
        .order_by('-created_at')
    )
    total = parties.count()
    if limit:
        parties = parties[:limit]

    summary = {
        'is_error': False,
        'dry_run': dry_run,
        'total': total,
        'processed': 0,
        'codes_created': 0,
        'codes_updated': 0,
        'skipped_not_found': 0,
        'errors': 0,
        'error_details': [],
        'message': '',
    }

    if dry_run:
        summary['message'] = (
            f'Кандидатов на досинхронизацию: {total} (за {days} дн.).'
        )
        logger.info(summary['message'])
        return summary

    for party in parties:
        result = sync_codes_for_party(party)
        summary['processed'] += 1
        if result.get('has_error'):
            summary['errors'] += 1
            factory = get_factory_for_party(party)
            summary['error_details'].append({
                'party': party.external_number_task or str(party.id),
                'factory': factory.name if factory else None,
                'message': result.get('message', 'ошибка синхронизации кодов'),
            })
        elif result.get('not_found'):
            summary['skipped_not_found'] += 1
        else:
            summary['codes_created'] += result.get('synced_count', 0)
            summary['codes_updated'] += result.get('updated_count', 0)

    summary['message'] = (
        f'Досинхронизация завершённых заданий: обработано '
        f'{summary["processed"]} из {total}, кодов создано '
        f'{summary["codes_created"]}, обновлено {summary["codes_updated"]}, '
        f'без кодов на заводе {summary["skipped_not_found"]}, '
        f'ошибок {summary["errors"]}.'
    )
    summary['is_error'] = summary['errors'] > 0
    logger.info(summary['message'])
    return summary


# ==========================================
# Синхронизация производственных партий и кодов.
# ==========================================

def _fetch_external_tasks_changed_since(url: str, changed_since):
    """
    Выгружает из внешнего сервиса задания, изменённые после changed_since.

    Молвест.Маркировка отдаёт их через GET /task/api_task_external/?changed_since=...
    Формат результата: {'is_error': False, 'count': N, 'result': [...]}.

    Возвращает:
    - список заданий (возможно пустой) при успешной выгрузке;
    - None при ошибке сети/ответа. None отличает сбой от «изменений нет» и
      запрещает сдвигать водяную метку (иначе окно сбоя будет потеряно).
    """
    api_url = f"{url.rstrip('/')}/task/api_task_external/"
    params = {'changed_since': changed_since.isoformat()}
    headers = {'Accept': 'application/json'}

    try:
        logger.info(f'Запрос заданий из внешнего сервиса: changed_since={params["changed_since"]}')
        response = _external_get_with_proxy_retry(
            api_url, params=params, headers=headers, timeout=30,
            label='задания',
        )
        response.raise_for_status()
        payload = response.json()
    except requests.exceptions.RequestException as e:
        logger.error(f'Ошибка запроса заданий из внешнего сервиса: {e}')
        return None

    if not isinstance(payload, dict) or payload.get('is_error'):
        message = payload.get('message') if isinstance(payload, dict) else ''
        logger.error(f'Внешний сервис вернул ошибку при выгрузке заданий: {message}')
        return None

    return payload.get('result') or []


def get_factory_changed_since(factory, task_path: str = None):
    """
    Метка changed_since для конкретного завода.

    Приоритет — сохранённая на заводе метка последней УСПЕШНОЙ выгрузки.
    Если её нет (первый запуск / поле ещё не заполнено), берётся время
    последней успешной задачи в django-tasks (или now-24ч).
    """
    if getattr(factory, 'external_sync_changed_since', None):
        return factory.external_sync_changed_since
    return _last_external_sync_changed_since(task_path)


def mark_factory_sync_success(factory, watermark) -> None:
    """Фиксирует успешную выгрузку завода, сдвигая метку changed_since вперёд."""
    factory.external_sync_changed_since = watermark
    factory.external_sync_success_at = timezone.now()
    factory.external_sync_error = ''
    factory.save(update_fields=[
        'external_sync_changed_since',
        'external_sync_success_at',
        'external_sync_error',
    ])


def mark_factory_sync_error(factory, message: str) -> None:
    """Фиксирует ошибку выгрузки завода, НЕ сдвигая метку changed_since."""
    factory.external_sync_error = (message or '')[:2000]
    factory.save(update_fields=['external_sync_error'])



def _last_external_sync_changed_since(task_path: str = None):
    """
    Время последней успешной синхронизации (для changed_since).

    Берётся из времени завершения последнего успешного запуска задачи
    в django-tasks-db. Если запусков не было — за последние 24 часа.
    """
    if task_path:
        try:
            from django_tasks.base import TaskResultStatus
            from django_tasks_db.models import DBTaskResult

            last = (
                DBTaskResult.objects
                .filter(task_path=task_path, status=TaskResultStatus.SUCCESSFUL)
                .order_by('-finished_at')
                .first()
            )
            if last and last.finished_at:
                return last.finished_at
        except Exception:
            logger.warning(
                'Не удалось определить время последней синхронизации',
                exc_info=True,
            )
    return timezone.now() - timedelta(hours=24)


def sync_external_parties_and_codes(
        task_path: str = None, progress_name: str = None,
) -> dict:
    """
    Периодическая синхронизация производственных партий и их кодов.

    Двухэтапная:
    1. Выгружает из Molvest задания, изменённые после метки синхронизации
       завода (Factory.external_sync_changed_since), и обновляет
       ProductionParty через receive_external_task. Метка ПЕРСОНАЛЬНАЯ для
       каждого завода и сдвигается только при его успешной выгрузке — сбой
       одного завода не пропускает окно изменений. При первом запуске (метки
       нет) используется время последней успешной задачи или now-24ч.
    2. Синхронизирует коды маркировки по всем внешним заданиям
       (sync_all_external_tasks).

    Адрес сервера маркировки определяется по активным заводам
    (Factory.ip_address / Factory.port_address).

    :param task_path: Путь задачи в django-tasks (резервный источник метки
                      при первом запуске).
    :param progress_name: имя задачи, для которой писать прогресс (необязательно).
    :return: Сводка по синхронизации.
    """
    if progress_name:
        from app_scheduler.progress import set_task_progress

    summary = {
        'is_error': False,
        'parties_fetched': 0,
        'parties_created': 0,
        'parties_updated': 0,
        'errors': 0,
        'failed_factories': [],
        'message': '',
    }

    factories = Factory.objects.filter(
        is_active=True,
        ip_address__isnull=False,
        port_address__isnull=False,
    )
    if not factories.exists():
        message = (
            'Нет действующих заводов с заданным ip-адресом/портом. '
            'Синхронизация партий пропущена.'
        )
        summary['message'] = message
        logger.warning(message)
        return summary

    # Этап 1: выгрузка изменённых заданий и обновление партий.
    # Метка changed_since — персональная для каждого завода и двигается только
    # при успешной выгрузке. Сбой одного завода не влияет на остальные.
    skipped_no_uuid = 0
    factory_list = list(factories)
    total_factories = len(factory_list)
    for factory_index, factory in enumerate(factory_list, start=1):
        if progress_name:
            set_task_progress(
                progress_name,
                phase='Выгрузка заданий',
                current=factory_index,
                total=total_factories,
                message=f'Завод «{factory.name}»',
            )
        url = f'http://{factory.ip_address}:{factory.port_address}'
        changed_since = get_factory_changed_since(factory, task_path)
        # Время захвата ДО запроса: задания, отредактированные во время запроса,
        # попадут в следующее окно (метка сохранится на этот момент).
        capture_at = timezone.now()

        tasks = _fetch_external_tasks_changed_since(url, changed_since)
        if tasks is None:
            message = (
                f'Не удалось выгрузить задания завода <{factory.name}> ({url}). '
                f'Метка синхронизации не изменена — окно будет повторено.'
            )
            mark_factory_sync_error(factory, message)
            summary['errors'] += 1
            summary['failed_factories'].append(factory.name)
            logger.warning(message)
            continue

        summary['parties_fetched'] += len(tasks)

        factory_errors = 0
        for task_data in tasks:
            result = receive_external_task(
                task_data, source_factory=factory,
            )
            if result.get('skipped_no_uuid'):
                # Задание без uuid — некорректная запись внешнего сервиса,
                # ошибкой синхронизации не считается.
                skipped_no_uuid += 1
            elif result.get('has_error'):
                summary['errors'] += 1
                factory_errors += 1
            elif result.get('created'):
                summary['parties_created'] += 1
            else:
                summary['parties_updated'] += 1

        if factory_errors:
            # Часть заданий не сохранилась — не двигаем метку, повторим окно.
            mark_factory_sync_error(
                factory,
                f'Не обработано заданий: {factory_errors}. Метка не изменена.'
            )
            summary['failed_factories'].append(factory.name)
        else:
            # Метку двигаем «назад» на безопасный зазор (защита от гонок/часов).
            mark_factory_sync_success(
                factory, capture_at - WATERMARK_SAFETY_MARGIN
            )

    summary['skipped_no_uuid'] = skipped_no_uuid

    # Этап 2: синхронизация кодов маркировки по всем внешним заданиям.
    codes_summary = sync_all_external_tasks(progress_name=progress_name)
    summary['codes'] = codes_summary
    summary['is_error'] = summary['errors'] > 0 or codes_summary.get('is_error')

    parts = [
        f'заданий выгружено: {summary["parties_fetched"]}',
        f'партий создано: {summary["parties_created"]}',
        f'партий обновлено: {summary["parties_updated"]}',
    ]
    if skipped_no_uuid:
        parts.append(f'пропущено без uuid: {skipped_no_uuid}')
    if summary['failed_factories']:
        parts.append(
            f'⚠ заводы с ошибкой: {", ".join(summary["failed_factories"])}'
        )
    if summary['errors']:
        parts.append(f'⚠ ошибок: {summary["errors"]}')

    # Детали ошибок этапа кодов (для диагностики в traceback задачи).
    codes_errors = codes_summary.get('error_details') or []
    if codes_summary.get('errors'):
        parts.append(f'⚠ ошибок кодов: {codes_summary["errors"]}')
    if codes_summary.get('time_budget_exceeded'):
        parts.append('синхронизация кодов остановлена по лимиту времени')

    summary['message'] = 'Синхронизация партий завершена. ' + ', '.join(parts)

    # Расширенное сообщение с причинами — попадает в RuntimeError задачи.
    details = []
    for name in summary['failed_factories']:
        details.append(f'завод «{name}»: не удалось выгрузить задания')
    for err in codes_errors:
        factory = f' (завод «{err["factory"]}»)' if err.get('factory') else ''
        url = f' [{err["url"]}]' if err.get('url') else ''
        details.append(f'задание {err["party"]}{factory}{url}: {err["message"]}')
    if details:
        summary['message'] += '. Причины: ' + '; '.join(details[:10])

    summary['is_error'] = summary['is_error'] or summary['errors'] > 0

    logger.info(summary['message'])
    return summary
