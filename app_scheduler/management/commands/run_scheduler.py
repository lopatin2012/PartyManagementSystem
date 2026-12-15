# app_scheduler/management/commands/run_scheduler.py


"""
Планировщик периодических задач.

Запуск:
    python manage.py run_scheduler
    python manage.py run_scheduler --interval 60  # проверка каждую минуту
"""

import time
import logging
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

logger = logging.getLogger(__name__)


# Константы для расписания
MINUTE = timedelta(minutes=1)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
WEEK = timedelta(weeks=1)

# Быстрый повтор задач, завершившихся ошибкой: вместо полного интервала
# (например, часа) повторяем через FAST_RETRY_INTERVAL. Так система быстрее
# восстанавливается после временной недоступности внешнего сервиса/сети.
FAST_RETRY_INTERVAL = 5 * MINUTE
FAST_RETRY_TASKS = {
    'sync_external_parties_codes',
}

# Задача считается зависшей, если она RUNNING дольше этого времени.
STALE_TASK_TIMEOUT = 30 * MINUTE
# Но если прогресс задачи обновлялся недавно — она ещё жива, не трогаем.
STALE_PROGRESS_TIMEOUT = 10 * MINUTE

# Задачи с фиксированным местным временем запуска (ЧЧ, ММ). Для них интервал из
# SCHEDULE не используется: задача запускается один раз в сутки, начиная с
# указанного времени (первая же проверка планировщика после него). Пока задача
# не завершилась после сегодняшнего времени — повторно в тот же день не идёт.
FIXED_DAILY_TIMES = {
    'accumulate_short_shelf_life_reserve': (0, 30),  # 00:30
}


def _local_moment(value):
    """Приводит datetime к местному времени (учитывает USE_TZ)."""
    if value is None:
        value = timezone.now()
    try:
        return timezone.localtime(value)
    except (ValueError, AttributeError):
        # Naive datetime (USE_TZ=False) — уже местное.
        return value


def _fixed_daily_target(name, reference=None):
    """Целевое местное время задачи на дату reference (по умолчанию — сегодня)."""
    hour, minute = FIXED_DAILY_TIMES[name]
    moment = _local_moment(reference)
    return moment.replace(hour=hour, minute=minute, second=0, microsecond=0)


def _last_finished_at(last_run):
    """Время последнего запуска: поддерживает объект и словарь."""
    if isinstance(last_run, dict):
        return last_run.get('finished_at')
    return getattr(last_run, 'finished_at', None)


def is_fixed_daily_due(name, last_run, now=None) -> bool:
    """Пора ли запускать задачу с фиксированным временем."""
    if now is None:
        now = timezone.now()
    target = _fixed_daily_target(name, now)
    if _local_moment(now) < target:
        return False
    last_finished = _last_finished_at(last_run)
    if last_finished and last_finished >= target:
        return False
    return True


def next_fixed_daily_run(name, last_run, now=None):
    """Следующее время запуска задачи с фиксированным временем (для отображения)."""
    if now is None:
        now = timezone.now()
    target = _fixed_daily_target(name, now)
    last_finished = _last_finished_at(last_run)
    if last_finished and last_finished >= target:
        target = target + timedelta(days=1)
    return target


def effective_interval(name, interval, last_run):
    """
    Интервал до следующего запуска задачи.

    Для задач из FAST_RETRY_TASKS, последний запуск которых завершился
    ошибкой (FAILED), возвращается сокращённый интервал повтора.
    """
    if last_run is None or name not in FAST_RETRY_TASKS:
        return interval
    try:
        from django_tasks.base import TaskResultStatus
        failed_status = TaskResultStatus.FAILED
    except Exception:
        failed_status = 'FAILED'
    if getattr(last_run, 'status', None) == failed_status:
        return min(interval, FAST_RETRY_INTERVAL)
    return interval


# ==========================================
# РАСПИСАНИЕ ЗАДАЧ
# ==========================================
# Формат: (task, interval_seconds, description)
SCHEDULE = [
    # Работа с ЧЗ.
    # Каждые 6 часов — обновление токена СУЗ (он живёт 8 часов)
    ('refresh_suz_token', 6 * HOUR, 'Обновление токена СУЗ'),

    # Работа со статусами УИП.
    ('cleanup_expired_reserved', 1 * DAY, 'Удаление УИП без регистрации (30 дней)'),
    ('cleanup_stale_drafts', 1 * DAY, 'Удаление устаревших черновиков УИП (30 дней после даты производства)'),
    ('close_unused_registered', 1 * DAY, 'Закрытие УИП без использования (15 дней)'),
    ('archive_stale_closed', 1 * DAY, 'Архивация закрытых УИП (30+ дней)'),

    # Очистка данных.
    ('cleanup_old_logs', 1 * DAY, 'Очистка старых логов статусов (365 дней)'),
    ('cleanup_event_logs', 1 * DAY, 'Очистка событий EventLog (90 дней)'),
    ('cleanup_old_task_results', 1 * DAY, 'Очистка устаревших записей dbtaskresult (30 дней)'),
    ('cleanup_old_token_records', 1 * DAY, 'Очистка записей о полученных токенах (1 день)'),
    ('prune_request_metrics', 1 * DAY, 'Очистка метрик HTTP-запросов (14 дней)'),

    # Синхронизация с внешним сервисом (Молвест.Маркировка).
    # Производственные партии и их коды — раз в 3 часа.
    ('sync_external_parties_codes', 3 * HOUR, 'Синхронизация партий и кодов с внешним сервисом (3 часа)'),

    # Справочники (цеха, линии, продукты) — раз в сутки.
    ('sync_molvest_reference', 1 * DAY, 'Синхронизация справочников с внешним сервисом (1 сутки)'),

    # Проверка активности продуктов на серверах заводов (раз в сутки).
    # Выполняется перед накоплением резерва УИП.
    ('sync_product_activity', 1 * DAY, 'Проверка активности продуктов на заводах (1 сутки)'),

    # Мониторинг резерва УИП.
    # >60% — предупреждение, >75% — тревога, >95% — снятие устаревших УИП.
    ('check_uip_reserve', 1 * HOUR, 'Проверка резерва УИП и уведомления по почте (1 час)'),

    # Контроль сгорания УИП.
    # До сгорания осталось менее 7 дней — предупреждение по почте.
    ('check_uip_burn', 1 * DAY, 'Проверка сгорания УИП и уведомления по почте'),

    # Проверка числа активных заказов кодов в СУЗ (раз в час).
    ('check_suz_orders', 1 * HOUR, 'Проверка количества активных заказов СУЗ (1 час)'),

    # Регистрация зарезервированных УИП через отчёт о нанесении отключена
    # (26.11.2026): задача автоматически отправляла отчёты в ЧЗ. Функция и
    # сервис сохранены; для возврата раскомментировать строку и вернуть
    # задачу в app_scheduler/registry.py.
    # ('register_reserved_uips', 1 * DAY, 'Регистрация зарезервированных УИП через отчёт о нанесении'),
    ('reserve_required_drafts', 1 * DAY, 'Резервирование черновиков УИП (41–45 — всегда, ≤40 — с 01.03.2027)'),

    # Накопление резерва УИП на несколько дней вперёд для короткоживущей
    # продукции обычного формата (раз в сутки).
    ('accumulate_short_shelf_life_reserve', 1 * DAY, 'Накопление резерва УИП на дни вперёд'),

    # Синхронизация Национального каталога раз в сутки.
    ('sync_national_catalog', 1 * DAY, 'Синхронизация Национального каталога (1 сутки)'),

    # Архивация устаревших кодов маркировки раз в сутки.
    ('archive_old_codes', 1 * DAY, 'Архивация устаревших кодов маркировки (1 сутки)'),

    # Сверка резерва УИП с ЧЗ — каждые 10 минут.
    # УИП, ушедшие из резерва ЧЗ (напр., после отчёта о нанесении),
    # помечаются is_desync.
    ('sync_parties', 10 * MINUTE, 'Синхронизация УИП с ЧЗ (10 минут)'),

    # Быстрая сверка desync-УИПов со списком резерва ЧЗ — каждые 10 минут.
    # Снимает флаг у тех, кто реально числится в резерве; регистрацию
    # подтверждает verify_desync_uips методом /party-numbers/check.
    ('reconcile_desync_uips', 10 * MINUTE, 'Сверка УИП в рассинхроне с ЧЗ (10 минут)'),

    # Проверка регистрации УИП в рассинхроне — каждые 10 минут, до 200 за прогон.
    # Метод ЧЗ /party-numbers/check: найденные партии регистрируются, остальные
    # проверяются по списку резерва. Резерв не восстанавливаем.
    ('verify_desync_uips', 10 * MINUTE, 'Проверка регистрации УИП в рассинхроне (10 минут)'),

    # Разбор УИП в рассинхроне по кодам из внешних заданий — раз в час.
    # Если отчёт о нанесении сформирован (код нанесён в ЧЗ), reserved_*
    # становится registered, а у registered/closed/archived снимается is_desync.
    ('resolve_desync_uips', 1 * HOUR, 'Разбор УИП в рассинхроне (1 час)'),

    # Проверка состояния системы (БД, СУЗ, подписи, заводы) — каждые 5 минут.
    ('check_system_health', 5 * MINUTE, 'Проверка состояния системы (5 минут)'),

    # # Раз в сутки в 3:00 — архивация УИП
    # ('archive_stale_uips', 24 * 3600, 'Архивация УИП без активности'),
    #
    # # Раз в неделю — очистка старых логов
    # ('cleanup_old_logs', 7 * 24 * 3600, 'Очистка старых логов статусов'),
]


class Command(BaseCommand):
    help = 'Запускает планировщик периодических задач django-tasks'

    def _get_next_run_info(self, task_map, DBTaskResult, TaskResultStatus):
        """
        Возвращает список словарей с информацией о следующем запуске каждой задачи.
        Используется при старте планировщика и в API.
        """
        now = timezone.now()
        schedule_info = []

        for name, interval, description in SCHEDULE:
            task_func = task_map.get(name)
            if not task_func:
                continue

            original_func = task_func.func
            task_path = f'{original_func.__module__}.{original_func.__name__}'

            # Ищем последнее завершённое выполнение.
            last_run = (
                DBTaskResult.objects
                .filter(task_path=task_path)
                .filter(status__in=[TaskResultStatus.SUCCESSFUL, TaskResultStatus.FAILED])
                .order_by('-finished_at')
                .first()
            )

            # Задача с фиксированным временем суток (например, 00:30).
            if name in FIXED_DAILY_TIMES:
                hour, minute = FIXED_DAILY_TIMES[name]
                target = next_fixed_daily_run(name, last_run, now)
                schedule_info.append({
                    'name': name,
                    'description': description,
                    'interval': str(interval),
                    'interval_display': f'ежедневно {hour:02d}:{minute:02d}',
                    'last_run': (
                        last_run.finished_at.strftime('%d.%m.%Y %H:%M:%S')
                        if last_run and last_run.finished_at else 'никогда'
                    ),
                    'next_run': (
                        'сейчас (при следующей проверке)'
                        if target <= now
                        else target.strftime('%d.%m.%Y %H:%M:%S')
                    ),
                    'next_run_dt': target,
                })
                continue

            if last_run and last_run.finished_at:
                next_run = last_run.finished_at + effective_interval(
                    name, interval, last_run
                )
                # Если время уже прошло — задача будет запущена при следующей проверке.
                if next_run <= now:
                    next_run_display = 'сейчас (при следующей проверке)'
                    next_run_dt = now
                else:
                    next_run_display = next_run.strftime('%d.%m.%Y %H:%M:%S')
                    next_run_dt = next_run
                last_run_display = last_run.finished_at.strftime('%d.%m.%Y %H:%M:%S')
            else:
                next_run_display = 'первый запуск (сейчас)'
                next_run_dt = now
                last_run_display = 'никогда'

            schedule_info.append({
                'name': name,
                'description': description,
                'interval': str(interval),
                'interval_display': self._format_interval(int(interval.total_seconds())),
                'last_run': last_run_display,
                'next_run': next_run_display,
                'next_run_dt': next_run_dt,
            })

        return schedule_info

    def add_arguments(self, parser):
        parser.add_argument(
            '--interval',
            type=int,
            default=60,
            help='Интервал проверки расписания в секундах (по умолчанию 60)',
        )
        parser.add_argument(
            '--once',
            action='store_true',
            help='Выполнить все задачи один раз и выйти (для тестирования)',
        )

    def handle(self, *args, **options):
        from django_tasks_db.models import DBTaskResult
        from django_tasks.base import TaskResultStatus

        from app_scheduler.registry import get_scheduled_tasks

        # Маппинг имён задач на функции (единый реестр).
        task_map = get_scheduled_tasks()

        check_interval = options['interval']
        run_once = options['once']

        self.stdout.write(self.style.SUCCESS(
            f'\nПланировщик запущен. Интервал проверки: {check_interval} сек.\n'
        ))

        # === Вывод расписания с временами следующего запуска ===
        self.stdout.write(self.style.MIGRATE_HEADING('Расписание задач:'))
        self.stdout.write('─' * 100)
        self.stdout.write(f'{"Задача":<45} {"Интервал":<12} {"Последний запуск":<22} {"Следующий запуск":<22}')
        self.stdout.write('─' * 100)

        schedule_info = self._get_next_run_info(task_map, DBTaskResult, TaskResultStatus)
        for info in schedule_info:
            self.stdout.write(
                f'{info["description"]:<45} '
                f'{info["interval_display"]:<12} '
                f'{info["last_run"]:<22} '
                f'{info["next_run"]:<22}'
            )

        self.stdout.write('─' * 100)
        self.stdout.write('')

        try:
            while True:
                self._check_and_enqueue(task_map, DBTaskResult, TaskResultStatus)
                if run_once:
                    self.stdout.write(self.style.SUCCESS('Режим --once: выход'))
                    break
                time.sleep(check_interval)
        except KeyboardInterrupt:
            self.stdout.write(self.style.WARNING('\nПланировщик остановлен'))

    def _cleanup_stale_tasks(
            self, DBTaskResult, TaskResultStatus, task_map=None,
    ):
        """
        Очищает задачи, застрявшие в статусе RUNNING дольше 30 минут.

        Если задача пишет heartbeat в `TaskProgress` и обновляла его
        недавно — она ещё выполняется, не помечаем её зависшей.
        """
        now = timezone.now()
        stale_threshold = now - STALE_TASK_TIMEOUT
        stale_tasks = DBTaskResult.objects.filter(
            status=TaskResultStatus.RUNNING,
            started_at__lt=stale_threshold,
        )

        # Не трогаем задачи со свежим heartbeat прогресса.
        try:
            from app_scheduler.models import TaskProgress

            fresh_names = set(
                TaskProgress.objects
                .filter(updated_at__gte=now - STALE_PROGRESS_TIMEOUT)
                .values_list('task_name', flat=True)
            )
        except Exception:
            fresh_names = set()

        if fresh_names:
            if task_map is None:
                from app_scheduler.registry import get_scheduled_tasks

                task_map = get_scheduled_tasks()
            fresh_paths = []
            for name, task_func in task_map.items():
                if name not in fresh_names:
                    continue
                original_func = task_func.func
                fresh_paths.append(
                    f'{original_func.__module__}.{original_func.__name__}'
                )
            if fresh_paths:
                stale_tasks = stale_tasks.exclude(task_path__in=fresh_paths)

        count = stale_tasks.count()
        if count > 0:
            stale_tasks.update(
                status=TaskResultStatus.FAILED,
                exception_class_path='TimeOutError',
                traceback=(
                    'Автоматическая очистка: задача зависла дольше '
                    f'{int(STALE_TASK_TIMEOUT.total_seconds() // 60)} минут'
                ),
                finished_at=now,
            )
            logger.warning(f'Планировщик: очищено {count} зависших задач')
            self.stdout.write(
                self.style.WARNING(f'[{now:%H:%M:%S}] Очищено {count} зависших задач')
            )

    def _check_and_enqueue(self, task_map, DBTaskResult, TaskResultStatus):
        """Проверяет каждую задачу в расписании и ставит её в очередь, если нужно."""
        now = timezone.now()

        # Очистка зависших задач перед проверкой расписания.
        self._cleanup_stale_tasks(
            DBTaskResult, TaskResultStatus, task_map=task_map,
        )

        for name, interval, description in SCHEDULE:
            task_func = task_map.get(name)
            if not task_func:
                continue

            # Получаем путь к задаче через оригинальную функцию.
            original_func = task_func.func
            task_path = f'{original_func.__module__}.{original_func.__name__}'

            # Защита от дублирования.
            pending = (
                DBTaskResult.objects
                .filter(task_path=task_path)
                .filter(status__in=[TaskResultStatus.READY, TaskResultStatus.RUNNING])
                .exists()
            )
            if pending:
                logger.debug(f'Планировщик: {description} уже в очереди, пропускаем')
                continue

            # Ищем последнее завершённое выполнение.
            last_run = (
                DBTaskResult.objects
                .filter(task_path=task_path)
                .filter(status__in=[TaskResultStatus.SUCCESSFUL, TaskResultStatus.FAILED])
                .order_by('-finished_at')
                .first()
            )

            # Задача с фиксированным временем суток (например, 00:30).
            if name in FIXED_DAILY_TIMES:
                if is_fixed_daily_due(name, last_run, now):
                    hour, minute = FIXED_DAILY_TIMES[name]
                    self._enqueue(
                        task_func,
                        description,
                        f'по расписанию {hour:02d}:{minute:02d}',
                    )
                continue

            # Если это первый запуск — выполняем сразу.
            if not last_run:
                self._enqueue(task_func, description, 'первый запуск')
                continue

            # Проверяем, прошло ли достаточно времени.
            # Для упавших задач из FAST_RETRY_TASKS интервал сокращённый.
            interval_to_use = effective_interval(name, interval, last_run)
            time_since = (now - last_run.finished_at).total_seconds()
            if time_since >= interval_to_use.total_seconds():
                self._enqueue(
                    task_func,
                    description,
                    f'прошло {self._format_interval(int(time_since))}',
                )
            else:
                time_left = interval_to_use.total_seconds() - time_since
                logger.debug(
                    f'Планировщик: {description} — ещё рано '
                    f'(осталось {self._format_interval(int(time_left))})'
                )

    def _enqueue(self, task_func, description, reason):
        """Ставит задачу в очередь и логирует."""
        try:
            result = task_func.enqueue()
            logger.info(f'Планировщик: {description} поставлена в очередь ({reason})')
            self.stdout.write(
                f'[{timezone.now():%H:%M:%S}] ✓ {description} ({reason})'
            )
        except Exception as e:
            logger.error(f'Планировщик: ошибка при постановке {description}: {e}')
            self.stderr.write(self.style.ERROR(
                f'[{timezone.now():%H:%M:%S}] ✗ Ошибка: {description}: {e}'
            ))

    def _format_interval(self, seconds: int) -> str:
        """Форматирует секунды в читаемый вид."""
        if seconds < 60:
            return f'{seconds} сек'
        if seconds < 3600:
            return f'{seconds // 60} мин'
        if seconds < 86400:
            hours = seconds // 3600
            return f'{hours} ч'
        days = seconds // 86400
        return f'{days} дн'
