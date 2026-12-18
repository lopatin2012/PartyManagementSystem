# app_scheduler/tasks.py

"""
Центральное хранилище всех фоновых задач.
Вызываются через .enqueue()
"""

import logging
from datetime import timedelta

from django.db.models import Exists, OuterRef, Q
from django.tasks import task
from django.utils import timezone

logger = logging.getLogger(__name__)

# Размер батча для bulk-операций
BATCH_SIZE = 5000


# ==========================================
# Честный Знак.
# ==========================================

@task(queue_name='default')
def refresh_suz_token_task() -> dict:
    """
    Обновление динамического токена СУЗ.
    :return:
    """

    from app_cz.models import SUZAccount
    from app_cz.services.suz_client import ensure_suz_token_valid

    # Проверка в необходимости обновления динамического токена.
    account = SUZAccount.objects.filter(is_active=True).first()
    if not account:
        message = 'СУЗ: нет активной учётной записи. Обновление токена пропущено.'
        logger.warning(message)
        return {
            'status': 'skipped',
            'is_error': True,
            'message': message
        }

    # Обновляем заранее — как только до истечения осталось меньше 1 часа.
    # При неудаче ensure_suz_token_valid делает до 3 попыток и дальше не пробует.
    result = ensure_suz_token_valid()

    if result['skipped']:
        message = f"СУЗ: {result['message']}"
        logger.info(message)
        return {
            'status': 'skipped',
            'is_error': False,
            'message': message
        }

    if result['refreshed']:
        message = 'СУЗ: динамический токен успешно обновлён'
        logger.info(message)
        return {
            'status': 'ok',
            'is_error': False,
            'message': message
        }
    else:
        message = 'СУЗ: не удалось обновить динамический токен'
        logger.error(message)
        raise RuntimeError(message)


# ==========================================
# Управление жизненным циклом УИП.
# ==========================================

@task(queue_name='default')
def cleanup_expired_reserved_uips_task() -> dict:
    """
    УИП в статусе reserved_cz/reserved_local, которые не были зарегистрированы
    в течение 30 дней с момента резервирования → DELETED.

    Bulk-операции: 1 SELECT + 1 UPDATE + 1 INSERT.
    """
    from app_uip.models import UIP, UIPStatusLog, PartyStatusChoices

    now = timezone.now()
    threshold = now - timedelta(days=30)

    # 0. Снимаем устаревший рассинхрон у уже удалённых/черновиков — независимо
    #    от того, есть ли сейчас что удалять.
    stale_desync = list(
        UIP.objects.filter(
            status__in=[PartyStatusChoices.DRAFT, PartyStatusChoices.DELETED],
            is_desync=True,
        ).values_list('id', 'status')
    )
    if stale_desync:
        UIP.objects.filter(
            id__in=[uip_id for uip_id, _ in stale_desync],
        ).update(is_desync=False, updated_at=now)
        UIPStatusLog.objects.bulk_create([
            UIPStatusLog(
                uip_id=uip_id,
                from_status=status,
                to_status=status,
                source='auto',
                note='Сброс рассинхрона: статус не меняется, флаг снят',
            )
            for uip_id, status in stale_desync
        ], batch_size=BATCH_SIZE)
        logger.info(
            f'Сброшен рассинхрон у черновиков/удалённых УИП: '
            f'{len(stale_desync)}'
        )
        from app_event.utils import log_event

        log_event(
            'uip',
            'info',
            f'Сброс рассинхрона у черновиков/удалённых УИП: '
            f'{len(stale_desync)}',
            metadata={
                'count': len(stale_desync),
                'statuses': sorted({status for _, status in stale_desync}),
            },
        )

    # 1. Находим все подходящие УИП одним запросом.
    expired_uips = list(
        UIP.objects.filter(
            status__in=[
                PartyStatusChoices.RESERVED_CZ,
                PartyStatusChoices.RESERVED_LOCAL,
            ],
        ).filter(
            Q(reservation_date__lte=threshold.date())
            | Q(
                reservation_date__isnull=True,
                created_at__date__lte=threshold.date(),
            )
        ).values_list('id', 'status', 'is_desync')
    )

    if not expired_uips:
        message = 'Нет УИП для удаления (30 дней без регистрации)'
        logger.info(message)
        return {
            'deleted': 0,
            'desync_cleared': len(stale_desync),
            'message': message,
        }

    # 2. Собираем ID, старые статусы и флаг рассинхрона для логов.
    uip_ids = [uip_id for uip_id, _, _ in expired_uips]
    old_statuses = {uip_id: status for uip_id, status, _ in expired_uips}
    was_desync = {
        uip_id: is_desync for uip_id, _, is_desync in expired_uips
    }
    for status in set(old_statuses.values()):
        UIP.validate_transition(status, PartyStatusChoices.DELETED)

    # 3. Обновление статусов: удалённый УИП не должен оставаться в рассинхроне.
    updated_count = UIP.objects.filter(id__in=uip_ids).update(
        status=PartyStatusChoices.DELETED,
        is_desync=False,
        updated_at=now,
    )

    # 4. Создание логов.
    log_entries = [
        UIPStatusLog(
            uip_id=uip_id,
            from_status=old_statuses[uip_id],
            to_status=PartyStatusChoices.DELETED,
            source='auto',
            note=(
                'Автоматическое удаление: 30 дней без регистрации '
                '(отсутствует отчёт о нанесении)'
                + ('; снят флаг рассинхрона' if was_desync[uip_id] else '')
            ),
        )
        for uip_id in uip_ids
    ]
    UIPStatusLog.objects.bulk_create(log_entries, batch_size=BATCH_SIZE)

    expired_desync = sum(
        1 for is_desync in was_desync.values() if is_desync
    )
    desync_cleared = len(stale_desync) + expired_desync
    message = (
        f'Удалено УИП без регистрации: {updated_count}; '
        f'сброшен рассинхрон: {desync_cleared}'
    )
    logger.info(message)
    if expired_desync:
        from app_event.utils import log_event

        log_event(
            'uip',
            'info',
            f'Удаление УИП без регистрации со снятием рассинхрона: '
            f'{expired_desync}',
            metadata={
                'deleted': updated_count,
                'desync_cleared': expired_desync,
            },
        )
    return {
        'deleted': updated_count,
        'desync_cleared': desync_cleared,
        'message': message,
    }


@task(queue_name='default')
def close_unused_registered_uips_task() -> dict:
    """
    УИП в статусе registered без производственных партий,
    которые не были использованы в течение 15 дней → CLOSED.
    """
    from app_uip.models import UIP, UIPStatusLog, PartyStatusChoices, ProductionParty

    threshold = timezone.now() - timedelta(days=15)

    # Подзапрос: нет связанных ProductionParty.
    no_parties = ~Exists(
        ProductionParty.objects.filter(uip_id=OuterRef('id'))
    )

    # Подзапрос: последний переход в REGISTERED был раньше порога.
    last_registered_before_threshold = Exists(
        UIPStatusLog.objects.filter(
            uip_id=OuterRef('id'),
            to_status=PartyStatusChoices.REGISTERED,
            created_at__lt=threshold,
        )
    )

    # 1. Находим все подходящие УИП одним запросом.
    unused_uips = list(
        UIP.objects.filter(
            status=PartyStatusChoices.REGISTERED,
        )
        .filter(no_parties)
        .filter(last_registered_before_threshold)
        .values_list('id', 'status')
    )

    if not unused_uips:
        message = 'Нет УИП для закрытия (15 дней без использования)'
        logger.info(message)
        return {'closed': 0, 'message': message}

    # 2. Собираем данные для логов.
    uip_ids = [uip_id for uip_id, _ in unused_uips]
    old_statuses = {uip_id: status for uip_id, status in unused_uips}
    for status in set(old_statuses.values()):
        UIP.validate_transition(status, PartyStatusChoices.CLOSED)

    # 3. Обновление статусов.
    updated_count = UIP.objects.filter(id__in=uip_ids).update(
        status=PartyStatusChoices.CLOSED,
        closed_at=timezone.now(),
        updated_at=timezone.now(),
    )

    # 4. Создание логов.
    log_entries = [
        UIPStatusLog(
            uip_id=uip_id,
            from_status=old_statuses[uip_id],
            to_status=PartyStatusChoices.CLOSED,
            source='auto',
            note='Автоматическое закрытие: 15 дней без прикрепления к производственной партии',
        )
        for uip_id in uip_ids
    ]
    UIPStatusLog.objects.bulk_create(log_entries, batch_size=BATCH_SIZE)

    message = f'Закрыто УИП без использования: {updated_count}'
    logger.info(message)
    return {'closed': updated_count, 'message': message}


@task(queue_name='default')
def archive_stale_closed_uips_task() -> dict:
    """
    УИП в статусе closed, которые не использовались в течение 30 дней → ARCHIVED.
    """
    from app_uip.models import UIP, UIPStatusLog, PartyStatusChoices

    threshold = timezone.now() - timedelta(days=30)

    # Подзапрос: последний переход в CLOSED был раньше порога.
    last_closed_before_threshold = Exists(
        UIPStatusLog.objects.filter(
            uip_id=OuterRef('id'),
            to_status=PartyStatusChoices.CLOSED,
            created_at__lt=threshold,
        )
    )

    # 1. Находим все подходящие УИП одним запросом.
    stale_uips = list(
        UIP.objects.filter(
            status=PartyStatusChoices.CLOSED,
        )
        .filter(last_closed_before_threshold)
        .values_list('id', 'status')
    )

    if not stale_uips:
        message = 'Нет УИП для архивации (30 дней после закрытия)'
        logger.info(message)
        return {'archived': 0, 'message': message}

    # 2. Собираем данные для логов.
    uip_ids = [uip_id for uip_id, _ in stale_uips]
    old_statuses = {uip_id: status for uip_id, status in stale_uips}
    for status in set(old_statuses.values()):
        UIP.validate_transition(status, PartyStatusChoices.ARCHIVED)

    # 3. Bulk-update статусов.
    updated_count = UIP.objects.filter(id__in=uip_ids).update(
        status=PartyStatusChoices.ARCHIVED,
        archived_at=timezone.now(),
        updated_at=timezone.now(),
    )

    # 4. Bulk-create логов.
    log_entries = [
        UIPStatusLog(
            uip_id=uip_id,
            from_status=old_statuses[uip_id],
            to_status=PartyStatusChoices.ARCHIVED,
            source='auto',
            note='Автоматическая архивация: 30 дней без активности после закрытия',
        )
        for uip_id in uip_ids
    ]
    UIPStatusLog.objects.bulk_create(log_entries, batch_size=BATCH_SIZE)

    message = f'Архивировано закрытых УИП: {updated_count}'
    logger.info(message)
    return {'archived': updated_count, 'message': message}


@task(queue_name='default')
def cleanup_stale_drafts_task() -> dict:
    """
    Устаревшие черновики УИП → DELETED.

    Черновик не резервировался в ЧЗ; если дата производства прошла более
    `UIP_DRAFT_RETENTION_DAYS` (по умолчанию 30) дней назад, он уже не нужен.
    Строка и история статусов сохраняются. Черновики без даты производства
    не трогаем. `UIP_DRAFT_RETENTION_DAYS=0` отключает очистку.
    """
    from django.conf import settings
    from app_uip.models import UIP, UIPStatusLog, PartyStatusChoices

    days = int(getattr(settings, 'UIP_DRAFT_RETENTION_DAYS', 30) or 0)
    if days <= 0:
        message = 'Удаление устаревших черновиков отключено (0 дней)'
        logger.info(message)
        return {'deleted': 0, 'message': message}

    threshold = timezone.now().date() - timedelta(days=days)
    stale_drafts = list(
        UIP.objects.filter(
            status=PartyStatusChoices.DRAFT,
            production_date__isnull=False,
            production_date__lt=threshold,
        ).values_list('id', 'status', 'is_desync')
    )

    if not stale_drafts:
        message = (
            f'Нет устаревших черновиков (дата производства старше {days} дней)'
        )
        logger.info(message)
        return {'deleted': 0, 'message': message}

    uip_ids = [uip_id for uip_id, _, _ in stale_drafts]
    old_statuses = {uip_id: status for uip_id, status, _ in stale_drafts}
    was_desync = {
        uip_id: is_desync for uip_id, _, is_desync in stale_drafts
    }
    for status in set(old_statuses.values()):
        UIP.validate_transition(status, PartyStatusChoices.DELETED)

    updated_count = UIP.objects.filter(id__in=uip_ids).update(
        status=PartyStatusChoices.DELETED,
        is_desync=False,
        updated_at=timezone.now(),
    )

    log_entries = [
        UIPStatusLog(
            uip_id=uip_id,
            from_status=old_statuses[uip_id],
            to_status=PartyStatusChoices.DELETED,
            source='auto',
            note=(
                f'Автоматическое удаление устаревшего черновика: '
                f'дата производства прошла более {days} дней назад'
                + ('; снят флаг рассинхрона' if was_desync[uip_id] else '')
            ),
        )
        for uip_id in uip_ids
    ]
    UIPStatusLog.objects.bulk_create(log_entries, batch_size=BATCH_SIZE)

    message = f'Удалено устаревших черновиков УИП: {updated_count}'
    logger.info(message)
    return {'deleted': updated_count, 'message': message}

# ==========================================
# Очистка старых данных.
# ==========================================

@task(queue_name='default')
def cleanup_old_logs_task() -> dict:
    """Очистка логов статусов УИП (UIP_STATUS_LOG_RETENTION_DAYS)."""
    from app_event.services.retention import cleanup_old_uip_status_logs

    result = cleanup_old_uip_status_logs()
    logger.info(result['message'])
    return result


@task(queue_name='default')
def cleanup_event_logs_task() -> dict:
    """Очистка событий EventLog (EVENT_LOG_RETENTION_DAYS)."""
    from app_event.services.retention import cleanup_old_events

    result = cleanup_old_events()
    logger.info(result['message'])
    return result


@task(queue_name='default')
def cleanup_old_task_results_task() -> dict:
    """Очистка завершённых DBTaskResult (TASK_RESULT_RETENTION_DAYS)."""
    from app_event.services.retention import cleanup_old_task_results

    result = cleanup_old_task_results()
    logger.info(result['message'])
    return result


@task(queue_name='default')
def reserve_required_drafts_task() -> dict:
    """
    Резервирует в ЧЗ черновики УИП по сроку годности и дате производства.

    41–45 дней — всегда; 40 и менее — с 01.03.2027.
    """
    from app_uip.services.reserve_accumulation import reserve_drafts_from_date

    result = reserve_drafts_from_date()
    if result.get('is_error'):
        # Пусть DBTaskResult станет FAILED — ошибку видно в «Фоновых задачах».
        raise RuntimeError(
            result.get('message') or 'Ошибка резервирования черновиков УИП'
        )
    return result


@task(queue_name='default')
def prune_request_metrics_task() -> dict:
    """Очистка метрик HTTP-запросов старше REQUEST_METRICS_RETENTION_DAYS."""
    from app_helper.metrics import prune_old_metrics

    return prune_old_metrics()


@task(queue_name='default')
def cleanup_old_token_records_task() -> dict:
    """Очистка записей о полученных токенах СУЗ и True API (1 день)."""
    from app_cz.services.token_log import cleanup_old_token_records

    result = cleanup_old_token_records()
    logger.info(result['message'])
    return result


# ==========================================
# Синхронизация с внешним сервисом (Молвест.Маркировка).
# ==========================================

# Долгая задача синхронизации не должна запускаться раньше накопившихся
# быстрых задач: при выборе из очереди воркер берёт больший priority первым.
@task(queue_name='default', priority=-10)
def sync_external_parties_codes_task() -> dict:
    """
    Периодическая синхронизация производственных партий и их кодов (раз в 4 часа).

    - Выгружает из внешнего сервиса задания, изменённые после последней
      успешной синхронизации, и обновляет ProductionParty
      (статусы, количества, УИП, линия).
    - Синхронизирует коды маркировки по всем внешним заданиям.

    Адрес сервера маркировки берётся из модели Factory (ip_address/port_address).

    При ошибках (недоступный завод / не обработанные задания) задача
    завершается ИСКЛЮЧЕНИЕМ — это фиксируется как FAILED; следующий запуск
    произойдёт в обычное время по расписанию.
    """
    from app_cz.services.code_sync import sync_external_parties_and_codes
    from app_scheduler.locks import (
        SYNC_EXTERNAL_PARTIES_LOCK_KEY,
        release_advisory_lock,
        try_acquire_advisory_lock,
    )
    from app_scheduler.progress import clear_task_progress

    if not try_acquire_advisory_lock(SYNC_EXTERNAL_PARTIES_LOCK_KEY):
        logger.info(
            'Синхронизация партий и кодов уже выполняется другим процессом — '
            'запуск пропущен.'
        )
        return {
            'is_error': False,
            'skipped': True,
            'skipped_lock': True,
            'message': 'Синхронизация уже выполняется другим процессом.',
        }

    progress_name = 'sync_external_parties_codes'
    try:
        result = sync_external_parties_and_codes(
            task_path=f'{__name__}.sync_external_parties_codes_task',
            progress_name=progress_name,
        )
    finally:
        clear_task_progress(progress_name)
        release_advisory_lock(SYNC_EXTERNAL_PARTIES_LOCK_KEY)

    if result.get('is_error'):
        raise RuntimeError(
            result.get('message') or 'Синхронизация с внешним сервисом завершилась с ошибками'
        )

    return result


# ==========================================
# Синхронизация справочников (Молвест.Маркировка → СУП).
# ==========================================

@task(queue_name='default')
def sync_molvest_reference_task() -> dict:
    """
    Периодическая синхронизация цехов, линий и продуктов (раз в сутки).

    Добавляет недостающие справочные данные в СУП и возвращает uuid созданных
    объектов обратно в Molvest.Маркировка (заполняется uuid_str).
    """
    from app_factory.services.molvest_reference_sync import sync_molvest_reference

    return sync_molvest_reference()


# ==========================================
# Архивация устаревших кодов маркировки.
# ==========================================

@task(queue_name='default')
def archive_old_codes_task() -> dict:
    """
    Периодическая архивация кодов маркировки старше 45 дней (раз в сутки).

    Переносит устаревшие коды из рабочей таблицы в архивную базу ('archive').
    Историчность данных сохраняется, безвозвратное удаление не выполняется.
    """
    from app_cz.services.code_archive import archive_old_codes

    return archive_old_codes()


# ==========================================
# Мониторинг резерва УИП.
# ==========================================

@task(queue_name='default')
def check_uip_reserve_task() -> dict:
    """
    Периодическая проверка заполнения резерва УИП и уведомления по почте.

    - >60% — предупреждение, >75% — тревога.
    - >95% — снятие с резерва устаревших УИП через отчёт о нанесении
      (кодами DataMatrix из заданий, либо кодом по GTIN из внешнего сервиса).
    """
    from app_cz.services.reserve_monitor import check_uip_reserve_and_notify

    return check_uip_reserve_and_notify()


@task(queue_name='default')
def check_uip_burn_task() -> dict:
    """
    Периодическая проверка «сгорания» УИП (раз в сутки).

    Если до сгорания УИП (30 дней после резервирования) осталось менее 7 дней —
    отправляется email-предупреждение со списком таких УИП.
    """
    from app_cz.services.reserve_monitor import check_uip_burn_and_notify

    return check_uip_burn_and_notify()


@task(queue_name='default')
def check_suz_orders_task() -> dict:
    """
    Проверка числа активных заказов кодов в СУЗ (раз в час).

    Если активных заказов больше SUZ_ACTIVE_ORDERS_LIMIT (по умолчанию 90),
    отправляется email-предупреждение (текст + HTML, как о сгорании УИП).
    """
    from app_cz.services.order_service import check_suz_active_orders_and_notify

    return check_suz_active_orders_and_notify()


@task(queue_name='default')
def register_reserved_uips_task() -> dict:
    """
    Регистрация зарезервированных УИП через отчёт о нанесении (раз в сутки).

    Отчёт о нанесении отправляется только для УИП, близких к сгоранию
    (до сгорания осталось менее 3 дней), у которых есть производственная
    партия со сроком годности. Код для отчёта запрашивается у внешнего
    сервиса «Молвест.Маркировка» (get_any_code_for_task). УИП без
    производственной партии со сроком годности пропускаются.
    """
    from app_cz.services.reserve_monitor import register_eligible_reserved_uips

    return register_eligible_reserved_uips()


@task(queue_name='default')
def sync_parties_task() -> dict:
    """
    Синхронизация резерва УИП с Честным Знаком (каждые 30 минут).

    Сверяет список зарезервированных партий в ЧЗ с локальными `reserved_*`:
    создаёт отсутствующие, обновляет данные, а локальные зарезервированные,
    которых в ЧЗ уже нет (партия ушла из резерва после отчёта о нанесении),
    помечает `is_desync=True`.
    """
    from app_cz.services.party_service import sync_parties_from_cz

    return sync_parties_from_cz()


@task(queue_name='default')
def resolve_desync_uips_task() -> dict:
    """
    Разбор УИП в рассинхроне (`is_desync=True`) по кодам из внешних заданий.

    Код УИП (локальный `CISCode`, а если его нет — из внешнего задания через
    сервер завода) проверяется в ЧЗ пакетно (`/cises/info`). Если код нанесён
    (APPLIED/INTRODUCED) — отчёт о нанесении сформирован: `reserved_*`
    переводится в `registered` (дальше обычная лестница `closed` → `archived`),
    а у `registered`/`closed`/`archived` снимается флаг рассинхрона.
    """
    from app_cz.services.desync_resolution import resolve_desync_uips

    return resolve_desync_uips()


@task(queue_name='default')
def reconcile_desync_uips_task() -> dict:
    """
    Быстрая сверка УИП в рассинхроне со списком резерва ЧЗ (каждые 10 минут).

    Один запрос списка резерва. Если номер есть в резерве, а локально
    `reserved_*` — статус приводится к резервному и флаг снимается.
    Регистрацию по возрасту резерва не угадываем: остальные УИП проверяет
    `verify_desync_uips` методом `/party-numbers/check`.
    """
    from app_cz.services.desync_resolution import reconcile_desync_uips

    return reconcile_desync_uips()


@task(queue_name='default')
def verify_desync_uips_task() -> dict:
    """
    Проверка регистрации УИП в рассинхроне (каждые 10 минут, до 200 за прогон).

    Номера проверяются методом ЧЗ `/party-numbers/check` (только выпущенные
    партии). Найденные → `registered`; если номер не найден, проверяется
    список резерва ЧЗ: в резерве → `reserved`, иначе УИП остаётся в
    рассинхроне. Перерезервирования нет.
    """
    from app_cz.services.desync_resolution import verify_desync_uips

    return verify_desync_uips()


@task(queue_name='default')
def sync_product_activity_task() -> dict:
    """
    Проверка активности продуктов через серверы «Молвест.Маркировка» (раз в сутки).

    Для каждого действующего завода запрашивается
    `GET {Factory.ip_address:port}/workshop/api/v1/product-list/`; SKU,
    отсутствующие в списке или помеченные `active=false`, деактивируются.
    Выполняется перед накоплением резерва УИП, чтобы в резерв не попадала
    снятая с производства продукция.
    """
    from app_factory.services.product_activity_sync import sync_product_activity

    return sync_product_activity()


@task(queue_name='default')
def accumulate_short_shelf_life_reserve_task() -> dict:
    """
    Накопление резерва УИП на окно дат для короткоживущей продукции
    (раз в сутки).

    Для активных SKU обычного формата с сроком годности продукта не более
    `UIP_SHORT_SHELF_LIFE_DAYS` (включительно, по умолчанию 45 дней) доливает
    резерв УИП на даты [сегодня; сегодня + ProductSKU.reserve_days].

    Продукция со сроком годности 41..UIP_SHORT_SHELF_LIFE_DAYS резервируется
    в ЧЗ собственным (локальным) номером; для срока годности не более
    `UIP_DRAFT_SHELF_LIFE_DAYS` (по умолчанию 40) создаются черновики без
    обращения к ЧЗ — кроме дат производства с 01.03.2027, которые
    резервируются в ЧЗ. `UIP_DRAFT_MODE` на накопление не влияет.
    """
    from app_uip.services.reserve_accumulation import (
        accumulate_short_shelf_life_reserve,
    )

    return accumulate_short_shelf_life_reserve()


# ==========================================
# Наблюдаемость (health-проверки).
# ==========================================

@task(queue_name='default')
def check_system_health_task() -> dict:
    """
    Периодическая проверка состояния системы (раз в 5 минут).

    Проверяет БД, СУЗ, сервис подписей и серверы заводов, пишет историю
    в HealthCheck и шлёт алерты группам-получателям при смене состояния.
    Заодно чистит записи старше HEALTH_RETENTION_DAYS.
    """
    from app_event.services.health import (
        cleanup_old_health_checks,
        run_health_checks,
    )

    result = run_health_checks()
    cleanup_old_health_checks()
    return result


# ==========================================
# Национальный каталог.
# ==========================================

@task(queue_name='default')
def sync_national_catalog_task() -> dict:
    """
    Периодическая синхронизация товаров Национального каталога (раз в час).

    Выгружает товары по ИНН активной учётной записи СУЗ (owner_inn по умолчанию)
    и обновляет локальные Product/ProductPackaging из данных НК.
    """
    from django.contrib.auth import get_user_model

    User = get_user_model()
    actor = User.objects.filter(is_superuser=True).first()
    if not actor:
        message = (
            'НК: нет пользователя-администратора для авторизации True API. '
            'Синхронизация пропущена.'
        )
        logger.warning(message)
        return {'status': 'skipped', 'is_error': True, 'message': message}

    # Межпроцессная блокировка: если синхронизация уже выполняется
    # (вручную на странице или другой фоновой задачей) — пропускаем запуск.
    from app_cz.services.nk_sync_state import (
        SyncProgress,
        try_start_sync,
        finish_sync,
    )
    acquired, lock_message = try_start_sync('scheduler')
    if not acquired:
        logger.warning(f'НК: синхронизация пропущена — {lock_message}')
        return {
            'status': 'skipped',
            'is_error': False,
            'message': lock_message,
        }

    from app_cz.services.national_catalog_client import sync_products
    from app_factory.services.nk_sync_service import sync_nk_to_products

    progress = SyncProgress()
    try:
        nk_result = sync_products(actor, progress=progress)
        product_result = sync_nk_to_products(user=actor)
        progress['product_sync'] = product_result

        message = (
            f'НК: синхронизировано {nk_result.get("total", 0)} товаров '
            f'(создано {nk_result.get("created", 0)}, обновлено {nk_result.get("updated", 0)}, '
            f'ошибок {nk_result.get("errors", 0)}); '
            f'продукты: создано {product_result.get("products_created", 0)}, '
            f'обновлено {product_result.get("products_updated", 0)}, '
            f'упаковок создано {product_result.get("packagings_created", 0)}, '
            f'SKU создано {product_result.get("skus_created", 0)}'
        )
        logger.info(message)
        finish_sync(message=message)
        return {
            'status': 'ok',
            'is_error': False,
            'message': message,
            'nk': nk_result,
            'products': product_result,
        }
    except Exception as e:
        logger.error(f'НК: ошибка синхронизации: {e}', exc_info=True)
        progress['error'] = str(e)
        finish_sync(message=f'Ошибка синхронизации НК: {e}')
        raise


# ==========================================
# Электронная почта (очередь 'emails').
# ==========================================

@task(queue_name='emails')
def send_email_task(
        subject: str,
        message: str,
        recipient_list: list,
        html_message: str = None,
) -> dict:
    """
    Отправка электронного письма в фоне (очередь 'emails').

    :param subject: Тема письма.
    :param message: Текст письма.
    :param recipient_list: Список получателей.
    :param html_message: HTML-версия письма (опционально).
    :return: Словарь с результатом.
    """
    from django.conf import settings
    from django.core.mail import send_mail

    recipients = [r for r in (recipient_list or []) if r]
    if not recipients:
        warning = 'Не указаны получатели письма.'
        logger.warning(warning)
        return {'sent': False, 'message': warning}

    try:
        sent = send_mail(
            subject=subject,
            message=message,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=recipients,
            html_message=html_message,
            fail_silently=False,
        )
        logger.info(f'Email отправлен: «{subject}» -> {recipients}')
        return {'sent': True, 'count': sent, 'recipients': recipients}
    except Exception as e:
        logger.error(f'Ошибка отправки email «{subject}»: {e}', exc_info=True)
        raise