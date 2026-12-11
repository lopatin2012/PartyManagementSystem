# app_uip/services/reserve_accumulation.py

"""
Накопление резерва УИП на несколько дней вперёд.

Для активных SKU обычного формата (`TypeFormationUIP.general`), у продукта
которых короткий срок годности (не более `UIP_SHORT_SHELF_LIFE_DAYS`,
по умолчанию 45 дней, включительно), поддерживается резерв зарезервированных
УИП на окно дат `[сегодня; сегодня + ProductSKU.reserve_days]`.

Правила:
* доливается всё окно — пробелов по датам не остаётся;
* на одну дату создаётся ровно один УИП; если УИП уже есть — пропускаем;
* «сгоревший» (`deleted`) УИП повторно резервируется тем же номером;
* номер формируется локально (`build_local_party_number`);
* срок годности `41..UIP_SHORT_SHELF_LIFE_DAYS` — УИП резервируются в ЧЗ
  собственным (локальным) номером (`reserved_local`) **всегда**, на всё окно;
* срок годности не более `UIP_DRAFT_SHELF_LIFE_DAYS` (по умолчанию 40) —
  черновики; в ЧЗ резервируются только с даты производства
  `SHORT_SHELF_LIFE_RESERVE_FROM` (01.03.2027);
* при явном `skip_cz=False` (принудительный резерв, в т.ч. по заданию
  «Молвест.Маркировка») УИП резервируется в ЧЗ независимо от даты;
* при резервировании в ЧЗ, если заполнение резерва превышает `RELEASE_PERCENT`
  (95%) — резервирование пропускается, чтобы не ухудшать ситуацию.
"""

import logging
import time
from datetime import date, timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from app_cz.enums import SHORT_SHELF_LIFE_RESERVE_FROM
from app_cz.services.party_service import (
    build_local_party_number,
    reserve_parties_honest_sign,
    restore_burned_uips,
    should_reserve_in_cz,
    uip_draft_shelf_life_days,
)
from app_cz.services.reserve_monitor import RELEASE_PERCENT, get_reserve_stats
from app_factory.models import ProductSKU, TypeFormationUIP
from app_uip.models import PartyStatusChoices, UIP, UIPStatusLog

logger = logging.getLogger(__name__)

# Размер пачки резервирования в ЧЗ и пауза между запросами (секунды).
CZ_BATCH_SIZE = 50
CZ_BATCH_PAUSE_SECONDS = 10

# Формат УИП, для которого поддерживается накопление.
RESERVE_TYPE_FORMATION = TypeFormationUIP.general


def _short_shelf_life_days() -> int:
    """Порог срока годности (дней, включительно), до которого накапливаем резерв."""
    return int(getattr(settings, 'UIP_SHORT_SHELF_LIFE_DAYS', 45) or 45)


def _should_reserve_entry(entry, skip_cz) -> bool:
    """
    Резервировать ли конкретный УИП (SKU + дата производства) в ЧЗ.

    * срок годности 41–45 (больше `UIP_DRAFT_SHELF_LIFE_DAYS`) — всегда
      резерв в ЧЗ (на всё окно накопления);
    * срок годности 40 и менее — резерв только с даты производства
      `SHORT_SHELF_LIFE_RESERVE_FROM` (01.03.2027), иначе черновик;
    * явный `skip_cz=False` резервирует всегда — принудительный резерв,
      в т.ч. по заданию «Молвест.Маркировка».
    """
    if should_reserve_in_cz(entry['sku'], entry.get('date')):
        return True
    return skip_cz is False


def _short_shelf_life_skus():
    """
    Активные SKU обычного формата в пределах срока годности накопления
    (черновики и резерв в ЧЗ).
    """
    return (
        ProductSKU.objects.filter(
            is_active=True,
            product__is_active=True,
            product__shelf_life_in_days__lte=_short_shelf_life_days(),
            type_formation_uip=RESERVE_TYPE_FORMATION,
        )
        .select_related('product', 'product__national_product')
        .order_by('article')
    )


def _plan_reserve(skus) -> list[dict]:
    """
    Строит план накопления по окну дат.

    :return: список словарей {'sku', 'date', 'number', 'action'}, где action —
             'create' (УИП нет), 'restore' (сгорел) или 'skip' (уже есть).
    """
    today = timezone.now().date()

    candidates = []
    for sku in skus:
        # Наборы не производим ежедневно: УИП для них формируется по
        # конкретному заданию (как в «Молвест.Маркировка»), а не накоплением.
        if sku.product.is_set:
            continue
        gtin = sku.product.consumer_gtin
        if not gtin:
            continue
        days = sku.reserve_days or 0
        for offset in range(0, days + 1):
            production_date = today + timedelta(days=offset)
            number = build_local_party_number(
                gtin,
                production_date,
                article=sku.article,
                party='000',
                type_formation_uip=sku.type_formation_uip,
            )
            if not number:
                continue
            candidates.append({
                'sku': sku,
                'date': production_date,
                'number': number,
            })

    if not candidates:
        return []

    existing = {
        uip.number: uip.status
        for uip in UIP.objects.filter(
            number__in=[c['number'] for c in candidates]
        )
    }

    for candidate in candidates:
        status = existing.get(candidate['number'])
        if status is None:
            candidate['action'] = 'create'
        elif status == PartyStatusChoices.DELETED:
            candidate['action'] = 'restore'
        else:
            candidate['action'] = 'skip'

    return candidates


def _reserve_numbers(
        entries: list[dict], pause_seconds: float,
) -> tuple[list, list, list]:
    """
    Резервирует номера в ЧЗ пачками (в разрезе товарных групп).

    Если ЧЗ отклоняет всю пачку (например, из-за одного некорректного номера),
    номера проверяются по одному — валидные резервируются, проблемные
    попадают в `failed` с причиной.

    :return: (успешно зарезервированные entries, список ошибок,
              список неудачных [{'entry', 'reason', 'error_kind'}]).
    """
    by_group: dict = {}
    for entry in entries:
        by_group.setdefault(entry['sku'].product.group, []).append(entry)

    reserved = []
    errors = []
    failed = []
    first_request = True

    def _attempt(group, chunk, pause=True):
        nonlocal first_request
        if pause and not first_request and pause_seconds:
            time.sleep(pause_seconds)
        first_request = False
        return reserve_parties_honest_sign(
            product_group=group,
            party_numbers=[item['number'] for item in chunk],
        )

    for group, group_entries in by_group.items():
        for start in range(0, len(group_entries), CZ_BATCH_SIZE):
            chunk = group_entries[start:start + CZ_BATCH_SIZE]
            result = _attempt(group, chunk)

            if not result.get('is_error'):
                reserved.extend(chunk)
                logger.info(
                    f'Накопление резерва: зарезервировано '
                    f'{len(chunk)} номер(ов) в ЧЗ (группа {group}).'
                )
                continue

            reason = result.get(
                'message_error', 'Ошибка резервирования в ЧЗ',
            )
            error_kind = result.get('error_kind') or 'cz'

            if error_kind in ('token', 'network') or len(chunk) == 1:
                if len(chunk) == 1:
                    reason = f'{chunk[0]["number"]}: {reason}'
                errors.append(reason)
                failed.extend({
                    'entry': item,
                    'reason': reason,
                    'error_kind': error_kind,
                } for item in chunk)
                logger.warning(
                    f'Накопление резерва: не удалось зарезервировать '
                    f'{len(chunk)} номер(ов): {reason}'
                )
                continue

            # Один проблемный номер отклоняет весь батч ЧЗ. Проверяем по
            # одному, чтобы не считать неудачными все номера пачки.
            logger.warning(
                f'Накопление резерва: батч из {len(chunk)} не '
                f'зарезервирован ({reason}); проверяю номера по одному.'
            )
            for item in chunk:
                single = _attempt(group, [item], pause=False)
                if not single.get('is_error'):
                    reserved.append(item)
                    continue
                single_reason = single.get('message_error', reason)
                single_kind = single.get('error_kind') or 'cz'
                errors.append(f'{item["number"]}: {single_reason}')
                failed.append({
                    'entry': item,
                    'reason': single_reason,
                    'error_kind': single_kind,
                })
                logger.warning(
                    f'Накопление резерва: номер {item["number"]} не '
                    f'зарезервирован: {single_reason}'
                )

    return reserved, errors, failed


def _create_uip(entry: dict, skip_cz: bool) -> None:
    """Создаёт локальный УИП (черновик или зарезервированный)."""
    sku = entry['sku']
    if skip_cz:
        status = PartyStatusChoices.DRAFT
        reservation_date = None
        note = 'Автоматическое накопление резерва УИП (черновик, без ЧЗ)'
    else:
        status = PartyStatusChoices.RESERVED_LOCAL
        reservation_date = timezone.now().date()
        note = 'Автоматическое накопление резерва УИП'

    with transaction.atomic():
        uip, created = UIP.objects.get_or_create(
            number=entry['number'],
            defaults={
                'product_sku': sku,
                'status': status,
                'production_date': entry['date'],
                'reservation_date': reservation_date,
                'description': note,
            },
        )
        if created:
            UIPStatusLog.objects.create(
                uip=uip,
                from_status=None,
                to_status=status,
                source='service',
                note=note,
            )


def _persist_entries(entries: list[dict], skip_cz: bool) -> tuple[int, int]:
    """Сохраняет номера локально: создаёт или восстанавливает сгоревшие."""
    created = 0
    restored = 0
    for entry in entries:
        try:
            if entry['action'] == 'create':
                _create_uip(entry, skip_cz=skip_cz)
                created += 1
            elif entry['action'] == 'restore' and not skip_cz:
                if restore_burned_uips(
                    [entry['number']],
                    target_status=PartyStatusChoices.RESERVED_LOCAL,
                    source='service',
                ):
                    restored += 1
        except Exception as exc:  # noqa: BLE001 — один сбой не должен ронять прогон
            logger.error(
                f'Накопление резерва: ошибка сохранения УИП '
                f'{entry["number"]}: {exc}',
                exc_info=True,
            )
    return created, restored


def accumulate_short_shelf_life_reserve(
        pause_seconds: float = None,
        skip_cz: bool = None,
) -> dict:
    """
    Доливает резерв УИП на окно дат для короткоживущей/средней продукции.

    Продукция со сроком годности `41..UIP_SHORT_SHELF_LIFE_DAYS` резервируется
    в ЧЗ собственным (локальным) номером. Для срока годности не более
    `UIP_DRAFT_SHELF_LIFE_DAYS` создаются черновики; с даты производства
    `SHORT_SHELF_LIFE_RESERVE_FROM` (01.03.2027) такие УИП тоже резервируются
    в ЧЗ. Если передан явный `skip_cz=False` (принудительный резерв, в т.ч. по
    заданию «Молвест.Маркировка»), резервируются и более ранние даты.

    :param pause_seconds: пауза между запросами в ЧЗ (по умолчанию
                          CZ_BATCH_PAUSE_SECONDS).
    :param skip_cz: явное решение для продукции со сроком годности не более
                    `UIP_DRAFT_SHELF_LIFE_DAYS`: False — резервировать в ЧЗ,
                    None/True — черновик. На более длинный срок не влияет.
    :return: сводка выполнения.
    """
    if pause_seconds is None:
        pause_seconds = CZ_BATCH_PAUSE_SECONDS

    skus = list(_short_shelf_life_skus())
    plan = _plan_reserve(skus)
    to_process = [e for e in plan if e['action'] in ('create', 'restore')]
    skipped_existing = sum(1 for e in plan if e['action'] == 'skip')

    if not to_process:
        message = (
            'Накопление резерва УИП: все УИП уже существуют, доливать нечего.'
        )
        logger.info(message)
        return {
            'is_error': False,
            'skipped': False,
            'reserved': 0,
            'drafted': 0,
            'created': 0,
            'restored': 0,
            'skipped_existing': skipped_existing,
            'failed': 0,
            'errors': [],
            'message': message,
        }

    reserve_entries = [
        e for e in to_process if _should_reserve_entry(e, skip_cz)
    ]
    draft_entries = [
        e for e in to_process if not _should_reserve_entry(e, skip_cz)
    ]

    # Резервирование в ЧЗ не запускаем, если резерв уже переполнен.
    errors = []
    skipped_full = False
    reserve_total = len(reserve_entries)
    if reserve_entries:
        stats = get_reserve_stats()
        if stats['percent'] > RELEASE_PERCENT:
            skipped_full = True
            reserve_entries = []
            logger.warning(
                f'Накопление резерва: резервирование в ЧЗ пропущено, '
                f'заполнение {stats["percent"]}% превышает порог '
                f'{RELEASE_PERCENT}% ({stats["count"]}/{stats["limit"]}).'
            )

    if reserve_entries:
        reserved, reserve_errors, _failed = _reserve_numbers(
            reserve_entries, pause_seconds,
        )
        errors.extend(reserve_errors)
    else:
        reserved = []

    created, restored = _persist_entries(draft_entries, skip_cz=True)
    reserved_created, reserved_restored = _persist_entries(reserved, skip_cz=False)
    created += reserved_created
    restored += reserved_restored

    failed = reserve_total - len(reserved)

    message = (
        f'Накопление резерва УИП (черновиков {len(draft_entries)}, '
        f'резерв ЧЗ {len(reserved)}): создано {created}, '
        f'восстановлено {restored}, пропущено (уже есть) {skipped_existing}, '
        f'не зарезервировано {failed} (из {len(to_process)} к обработке).'
    )
    if skipped_full:
        message += ' Резерв ЧЗ переполнен — резервирование пропущено.'
    logger.info(message)
    return {
        'is_error': bool(errors),
        'skipped': skipped_full,
        'reason': 'reserve_full' if skipped_full else None,
        'created': created,
        'restored': restored,
        'reserved': len(reserved),
        'drafted': len(draft_entries),
        'skipped_existing': skipped_existing,
        'failed': failed,
        'errors': errors,
        'message': message,
    }


DRAFT_RESERVE_NOTE = 'Черновик УИП зарезервирован в ЧЗ'


def reserve_drafts_from_date(
        cutoff_date: date = None,
        pause_seconds: float = None,
        dry_run: bool = False,
        limit: int = 0,
) -> dict:
    """
    Резервирует в ЧЗ черновики УИП, которым пришла пора резервирования.

    * срок годности 41–45 (больше `UIP_DRAFT_SHELF_LIFE_DAYS`) — берём все
      черновики, они резервируются всегда;
    * срок годности 40 и менее — только с датой производства от `cutoff`
      (`SHORT_SHELF_LIFE_RESERVE_FROM`, 01.03.2027).

    Используется ежедневной задачей и командой `reserve_required_drafts`.
    """
    cutoff = cutoff_date or SHORT_SHELF_LIFE_RESERVE_FROM
    draft_threshold = uip_draft_shelf_life_days()
    if pause_seconds is None:
        pause_seconds = CZ_BATCH_PAUSE_SECONDS

    queryset = (
        UIP.objects
        .filter(
            status=PartyStatusChoices.DRAFT,
            production_date__isnull=False,
        )
        .filter(
            Q(product_sku__product__shelf_life_in_days__gt=draft_threshold)
            | Q(
                product_sku__product__shelf_life_in_days__lte=draft_threshold,
                production_date__gte=cutoff,
            )
        )
        .select_related('product_sku__product')
        .order_by('production_date', 'number')
    )
    if limit:
        queryset = queryset[:limit]
    uips = list(queryset)

    summary = {
        'is_error': False,
        'cutoff': cutoff.isoformat(),
        'checked': len(uips),
        'reserved': 0,
        'failed': 0,
        'assumed_registered': 0,
        'failed_uips': [],
        'skipped_full': False,
        'dry_run': dry_run,
        'errors': [],
        'message': '',
    }

    rule_text = (
        f'41+ дней — всегда, ≤{draft_threshold} — с {cutoff:%d.%m.%Y}'
    )

    if not uips:
        summary['message'] = f'Нет черновиков к резервированию ({rule_text}).'
        logger.info(summary['message'])
        return summary

    if dry_run:
        summary['message'] = (
            f'Черновиков к резервированию: {len(uips)} ({rule_text}).'
        )
        logger.info(summary['message'])
        return summary

    stats = get_reserve_stats()
    if stats['percent'] > RELEASE_PERCENT:
        summary['skipped_full'] = True
        summary['message'] = (
            f'Резерв ЧЗ заполнен на {stats["percent"]}% '
            f'(порог {RELEASE_PERCENT}%) — резервирование черновиков '
            f'пропущено ({len(uips)} шт.).'
        )
        logger.warning(summary['message'])
        return summary

    entries = [
        {
            'uip': uip,
            'number': uip.number,
            'sku': uip.product_sku,
            'date': uip.production_date,
        }
        for uip in uips
        if uip.number and uip.product_sku_id
    ]
    missing = len(uips) - len(entries)

    if not entries:
        summary['failed'] = len(uips)
        summary['message'] = (
            'У черновиков нет номера или продукта — резервировать нечего.'
        )
        logger.warning(summary['message'])
        return summary

    reserved, errors, failed = _reserve_numbers(entries, pause_seconds)
    summary['errors'] = errors
    summary['failed'] = len(failed) + missing
    summary['failed_uips'] = [
        {
            'number': item['entry'].get('number'),
            'reason': item.get('reason', ''),
        }
        for item in failed
    ]

    today = timezone.now().date()
    for entry in reserved:
        uip = entry['uip']
        try:
            uip.reservation_date = today
            uip.change_status(
                PartyStatusChoices.RESERVED_LOCAL,
                source='service',
                note=DRAFT_RESERVE_NOTE,
            )
            summary['reserved'] += 1
        except Exception as exc:  # noqa: BLE001 — один сбой не роняет прогон
            logger.exception(
                f'Резервирование черновика {uip.number}: ошибка смены статуса: '
                f'{exc}'
            )
            summary['is_error'] = True
            summary['failed'] += 1

    # ЧЗ отклонил резерв конкретного номера (не токен/сеть): считаем, что
    # УИП уже зарегистрирован, чтобы не оставлять его черновиком и не
    # повторять резервирование. Причину сохраняем в истории и в отчёте.
    systemic_failed = [
        item for item in failed
        if item.get('error_kind') in ('token', 'network')
    ]
    for item in failed:
        if item.get('error_kind') in ('token', 'network', 'validation'):
            # Токен/сеть — резерв не выполнялся; некорректный номер —
            # оставляем черновиком, чтобы разобраться и исправить.
            continue
        uip = item['entry']['uip']
        reason = str(item.get('reason') or '')[:500]
        try:
            uip.change_status(
                PartyStatusChoices.REGISTERED,
                source='service',
                note=(
                    f'Резерв не удался ({reason}); считаем УИП '
                    f'зарегистрированным'
                ),
            )
            summary['assumed_registered'] += 1
        except Exception as exc:  # noqa: BLE001 — один сбой не роняет прогон
            logger.exception(
                f'Резервирование черновика {uip.number}: не удалось '
                f'пометить зарегистрированным: {exc}'
            )
            summary['is_error'] = True

    summary['is_error'] = summary['is_error'] or bool(systemic_failed)

    summary['message'] = (
        f'Резервирование черновиков ({rule_text}): '
        f'проверено {len(uips)}, зарезервировано {summary["reserved"]}, '
        f'не удалось {summary["failed"]}, '
        f'считаем зарегистрированными {summary["assumed_registered"]}'
    )
    if systemic_failed:
        first_reason = str(
            systemic_failed[0].get('reason') or ''
        )[:160]
        summary['message'] += (
            f'; системных ошибок {len(systemic_failed)}: {first_reason}'
        )
    summary['message'] += '.'

    if summary['failed'] or summary['assumed_registered']:
        try:
            from app_event.utils import log_event

            log_event(
                module='system',
                level='warning',
                message=(
                    f'Резервирование черновиков: не удалось '
                    f'{summary["failed"]} из {len(uips)} '
                    f'(зарезервировано {summary["reserved"]}, '
                    f'считаем зарегистрированными '
                    f'{summary["assumed_registered"]})'
                ),
                metadata={
                    'cutoff': cutoff.isoformat(),
                    'failed_uips': summary['failed_uips'][:200],
                    'systemic_errors': [
                        item.get('reason') for item in systemic_failed[:20]
                    ],
                },
            )
        except Exception:  # noqa: BLE001 — журнал не должен ронять задачу
            logger.exception(
                'Резервирование черновиков: не удалось записать событие'
            )

    logger.info(summary['message'])
    return summary


def restore_pg_failed_drafts(dry_run: bool = True, limit: int = 0) -> dict:
    """
    Возвращает в черновики УИП, ошибочно помеченные зарегистрированными
    из-за отсутствия товарной группы (`pg`).

    Такие УИП были отмечены старой логикой `reserve_drafts_from_date`:
    ЧЗ отвечал 400 «Некорректный JSON … ReservationRequest["pg"]», а УИП
    считался зарегистрированным. После заполнения товарной группы их можно
    снова поставить в резерв.

    :param dry_run: True — только показать список, ничего не менять.
    :param limit: максимум УИП за запуск (0 — без ограничения).
    """
    from django.db.models import Q

    queryset = (
        UIP.objects
        .filter(
            status=PartyStatusChoices.REGISTERED,
            status_logs__note__contains='Резерв не удался',
        )
        .filter(
            Q(status_logs__note__icontains='ReservationRequest')
            | Q(status_logs__note__icontains='Некорректный JSON')
            | Q(status_logs__note__icontains='товарн')
        )
        .distinct()
        .order_by('number')
    )
    if limit:
        queryset = queryset[:limit]
    uips = list(queryset)

    summary = {
        'is_error': False,
        'checked': len(uips),
        'restored': 0,
        'dry_run': dry_run,
        'numbers': [uip.number for uip in uips],
        'message': '',
    }

    if dry_run:
        summary['message'] = (
            f'К возврату в черновики: {len(uips)} УИП '
            f'(запустите с --apply, чтобы изменить).'
        )
        logger.info(summary['message'])
        return summary

    for uip in uips:
        try:
            uip.reservation_date = None
            uip.is_desync = False
            uip.change_status(
                PartyStatusChoices.DRAFT,
                source='service',
                note=(
                    'Возвращён в черновик: резерв не удался из-за '
                    'отсутствия товарной группы (pg)'
                ),
                force=True,
            )
            summary['restored'] += 1
        except Exception as exc:  # noqa: BLE001 — один сбой не роняет прогон
            logger.exception(
                f'Возврат в черновик {uip.number}: ошибка: {exc}'
            )
            summary['is_error'] = True

    summary['message'] = (
        f'Возвращено в черновики: {summary["restored"]} из {len(uips)}.'
    )
    logger.info(summary['message'])
    return summary
