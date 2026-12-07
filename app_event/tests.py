# app_event/tests.py

"""Тесты наблюдаемости: health-проверки, антидребезг, рассылка, очистка."""

from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from app_event.models import (
    EventLog, ExternalCallMetric, HealthCheck, NotificationRecipient,
    RequestMetric, SystemMetric,
)
from app_event.services import health as health_service
from app_event.services import retention
from app_helper import load_tracker, metrics

STATIC_OVERRIDE = override_settings(STORAGES={
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {
        'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'
    },
})

User = get_user_model()


def _fake_checks(ok: bool):
    """Набор результатов диагностики для подмены _diagnose."""
    return {
        'signatures': {
            'name': 'Сервис подписей',
            'ok': ok,
            'message': 'ОК' if ok else 'нет связи',
        },
    }


class HealthCheckTests(TestCase):
    def setUp(self):
        self.group, _ = Group.objects.get_or_create(name='Мониторинг')
        NotificationRecipient.objects.get_or_create(group=self.group)
        self.monitor = User.objects.create_user(
            username='monitor', password='pass', email='monitor@test.local',
        )
        self.monitor.groups.add(self.group)

    def test_first_run_does_not_alert_until_confirmed(self):
        """Первый сбой не шлёт письмо — ждём подтверждения (порог)."""
        with patch.object(
            health_service, '_diagnose', return_value=_fake_checks(False)
        ), patch.object(
            health_service, '_send_alert'
        ) as mock_alert:
            result = health_service.run_health_checks()

        self.assertEqual(HealthCheck.objects.filter(service='signatures').count(), 1)
        mock_alert.assert_not_called()
        self.assertEqual(result['failed'], [])

    def test_alert_after_confirmed_attempts(self):
        """Письмо о сбое — только когда серия неудач достигла порога."""
        with patch.object(health_service, '_confirm_attempts', return_value=3):
            with patch.object(
                health_service, '_diagnose', return_value=_fake_checks(False)
            ), patch.object(health_service, '_send_alert') as mock_alert:
                health_service.run_health_checks()  # 1
                health_service.run_health_checks()  # 2
                self.assertEqual(mock_alert.call_count, 0)

                result = health_service.run_health_checks()  # 3 — подтверждено

        mock_alert.assert_called_once()
        self.assertIn('СБОЙ', mock_alert.call_args[0][0])
        self.assertIn('signatures', result['failed'])

    def test_failure_event_contains_message_and_details(self):
        """В EventLog пишем не только service/failures, но и причину/детали."""
        checks = _fake_checks(False)
        checks['signatures']['details'] = {'probe': 'x', 'items': []}
        with patch.object(
            health_service, '_confirm_attempts', return_value=1,
        ), patch.object(
            health_service, '_diagnose', return_value=checks,
        ), patch.object(health_service, '_send_alert'):
            health_service.run_health_checks()

        event = EventLog.objects.filter(
            module='cz', level='critical',
        ).latest('created_at')
        self.assertEqual(event.metadata['service'], 'signatures')
        self.assertEqual(event.metadata['message'], 'нет связи')
        self.assertEqual(event.metadata['details']['probe'], 'x')

    def test_no_duplicate_alert_while_still_failing(self):
        """Повторные неудачи после подтверждения письма не шлют."""
        with patch.object(health_service, '_confirm_attempts', return_value=2):
            with patch.object(
                health_service, '_diagnose', return_value=_fake_checks(False)
            ), patch.object(health_service, '_send_alert') as mock_alert:
                health_service.run_health_checks()  # 1
                health_service.run_health_checks()  # 2 — письмо
                health_service.run_health_checks()  # 3 — без письма
                health_service.run_health_checks()  # 4 — без письма

        mock_alert.assert_called_once()

    def test_transient_failure_does_not_alert(self):
        """Одиночное «мигание» (успех после сбоя до порога) не шлёт писем."""
        with patch.object(health_service, '_confirm_attempts', return_value=3):
            with patch.object(
                health_service, '_diagnose', return_value=_fake_checks(False)
            ), patch.object(health_service, '_send_alert') as mock_alert:
                health_service.run_health_checks()  # 1 сбой

            with patch.object(
                health_service, '_diagnose', return_value=_fake_checks(True)
            ), patch.object(health_service, '_send_alert') as mock_alert:
                health_service.run_health_checks()  # успех

        mock_alert.assert_not_called()

    def test_recovery_includes_failure_details(self):
        """В письме о восстановлении — число сбоев и оформленный HTML."""
        with patch.object(health_service, '_confirm_attempts', return_value=2):
            with patch.object(
                health_service, '_diagnose', return_value=_fake_checks(False)
            ), patch.object(health_service, '_send_alert'):
                health_service.run_health_checks()
                health_service.run_health_checks()  # подтверждённый сбой

            with patch.object(
                health_service, '_diagnose', return_value=_fake_checks(True)
            ), patch.object(health_service, '_send_alert') as mock_alert:
                result = health_service.run_health_checks()  # восстановление

        self.assertIn('signatures', result['failed'])
        mock_alert.assert_called_once()
        subject, body = mock_alert.call_args[0][0], mock_alert.call_args[0][1]
        self.assertIn('ВОССТАНОВЛЕНО', subject)
        self.assertIn('Время восстановления', body)
        self.assertIn('Сбоев подряд перед восстановлением', body)
        # HTML передан третьим аргументом (html_message).
        html = mock_alert.call_args.kwargs.get('html_message')
        self.assertIn('<div', html)

    def test_no_alert_on_recovery_without_confirmed_failure(self):
        """Если подтверждённого сбоя не было — о восстановлении не пишем."""
        with patch.object(health_service, '_confirm_attempts', return_value=3):
            with patch.object(
                health_service, '_diagnose', return_value=_fake_checks(False)
            ), patch.object(health_service, '_send_alert'):
                health_service.run_health_checks()  # 1 сбой (не подтверждён)

            with patch.object(
                health_service, '_diagnose', return_value=_fake_checks(True)
            ), patch.object(health_service, '_send_alert') as mock_alert:
                result = health_service.run_health_checks()  # успех

        mock_alert.assert_not_called()
        self.assertEqual(result['failed'], [])

    def test_alert_on_recovery(self):
        with patch.object(health_service, '_confirm_attempts', return_value=2):
            with patch.object(
                health_service, '_diagnose', return_value=_fake_checks(False)
            ), patch.object(health_service, '_send_alert'):
                health_service.run_health_checks()
                health_service.run_health_checks()
            with patch.object(
                health_service, '_diagnose', return_value=_fake_checks(True)
            ), patch.object(health_service, '_send_alert') as mock_alert:
                result = health_service.run_health_checks()

        self.assertIn('signatures', result['failed'])
        mock_alert.assert_called_once()
        self.assertIn('ВОССТАНОВЛЕНО', mock_alert.call_args[0][0])

    def test_get_alert_recipients_from_group_users(self):
        # Пользователь без email не попадает.
        no_email = User.objects.create_user(
            username='noemail', password='pass', email='',
        )
        no_email.groups.add(self.group)

        recipients = health_service.get_alert_recipients()
        self.assertEqual(recipients, ['monitor@test.local'])

    def test_recipients_empty_when_inactive_recipient(self):
        NotificationRecipient.objects.filter(group=self.group).update(is_active=False)
        self.assertEqual(health_service.get_alert_recipients(), [])

    def test_recipients_empty_when_no_group_users(self):
        NotificationRecipient.objects.all().delete()
        self.assertEqual(health_service.get_alert_recipients(), [])

    def test_cleanup_removes_old_checks(self):
        old = HealthCheck.objects.create(
            service='signatures', name='Сервис подписей', is_ok=True,
        )
        HealthCheck.objects.filter(id=old.id).update(
            checked_at=timezone.now() - timedelta(days=40)
        )
        HealthCheck.objects.create(
            service='signatures', name='Сервис подписей', is_ok=True,
        )

        result = health_service.cleanup_old_health_checks()
        self.assertEqual(result['deleted'], 1)
        self.assertEqual(HealthCheck.objects.count(), 1)


class HealthEndpointTests(TestCase):
    """Публичный GET /health/."""

    def test_ok_returns_200(self):
        with patch(
            'app_helper.views.diagnose_service',
            return_value={'is_available': True, 'checks': {}},
        ):
            response = self.client.get('/health/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['status'], 'ok')

    def test_fail_returns_503(self):
        with patch(
            'app_helper.views.diagnose_service',
            return_value={'is_available': False, 'checks': {'suz': {'ok': False}}},
        ):
            response = self.client.get('/health/')
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()['status'], 'fail')


@STATIC_OVERRIDE
class MonitoringDashboardTests(TestCase):
    """Дашборд нагрузки /monitoring/ и его JSON-API."""

    def setUp(self):
        metrics.reset()
        load_tracker.reset()
        RequestMetric.objects.all().delete()
        self.admin = User.objects.create_superuser(
            username='mon-admin', password='pass', email='mon@test.local',
        )
        self.viewer = User.objects.create_user(
            username='mon-viewer', password='pass',
        )

    def tearDown(self):
        metrics.reset()
        load_tracker.reset()

    def _status_patches(self):
        return (
            patch(
                'config.context_processors.check_factories',
                return_value={'is_ok': True, 'factories': []},
            ),
            patch(
                'app_helper.service_helper.diagnose_service',
                return_value={
                    'is_available': True,
                    'checks': {
                        'load': {'name': 'Нагрузка', 'ok': True, 'message': 'ok'},
                        'summary': {'name': 'Общая сводка', 'ok': True},
                        'factories': {'ok': True, 'items': []},
                    },
                },
            ),
        )

    def _get_page(self, user):
        self.client.force_login(user)
        factories_patch, diagnose_patch = self._status_patches()
        with factories_patch, diagnose_patch:
            return self.client.get('/monitoring/')

    def test_page_requires_login(self):
        response = self.client.get('/monitoring/')

        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login/', response['Location'])

    def test_page_forbidden_for_non_admin(self):
        response = self._get_page(self.viewer)

        self.assertEqual(response.status_code, 403)

    def test_page_renders_for_admin(self):
        response = self._get_page(self.admin)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Мониторинг нагрузки')
        self.assertContains(response, 'monRequestsChart')
        self.assertContains(response, 'services-status-panel')
        self.assertContains(response, 'СУЗ (Честный Знак)')

    def test_api_returns_series_and_summary(self):
        metrics.record_request_metric(
            group='uip_list', method='GET', status_class='2xx',
            traffic_class=load_tracker.TRAFFIC_USER, duration_ms=50,
        )
        metrics.flush_metrics()
        self.client.force_login(self.admin)

        response = self.client.get('/monitoring/api/metrics/?range=1h')
        data = response.json()

        self.assertEqual(response.status_code, 200)
        self.assertFalse(data['is_error'])
        self.assertEqual(data['range'], '1h')
        self.assertEqual(data['resolution'], 'minute')
        self.assertEqual(
            sum(point['user'] for point in data['series']), 1,
        )
        self.assertEqual(data['summary']['source'], 'db')

    def test_api_rejects_invalid_range_with_default(self):
        self.client.force_login(self.admin)

        response = self.client.get('/monitoring/api/metrics/?range=bad')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['range'], metrics.DEFAULT_RANGE)

    def test_api_forbidden_for_non_admin(self):
        self.client.force_login(self.viewer)

        response = self.client.get('/monitoring/api/metrics/')

        self.assertEqual(response.status_code, 403)
        self.assertTrue(response.json()['is_error'])


class RetentionTests(TestCase):
    """Сроки хранения логов: старые записи удаляются, свежие остаются."""

    def _event(self, days_ago):
        event = EventLog.objects.create(
            module='system', level='info', message='событие',
        )
        EventLog.objects.filter(pk=event.pk).update(
            created_at=timezone.now() - timedelta(days=days_ago),
        )
        return event

    def _health(self, days_ago):
        row = HealthCheck.objects.create(
            service='load', name='Нагрузка', is_ok=True, message='ok',
        )
        HealthCheck.objects.filter(pk=row.pk).update(
            checked_at=timezone.now() - timedelta(days=days_ago),
        )
        return row

    def _task(self, finished_days_ago):
        from django_tasks.base import TaskResultStatus
        from django_tasks_db.models import DBTaskResult

        now = timezone.now()
        task = DBTaskResult.objects.create(
            status=TaskResultStatus.SUCCESSFUL,
            args_kwargs={},
            task_path='app_scheduler.tasks.some_task',
            backend_name='default',
            queue_name='default',
            run_after=now,
        )
        DBTaskResult.objects.filter(pk=task.pk).update(
            started_at=now - timedelta(days=finished_days_ago),
            finished_at=now - timedelta(days=finished_days_ago),
        )
        return task

    @override_settings(EVENT_LOG_RETENTION_DAYS=90)
    def test_old_events_removed(self):
        old = self._event(120)
        fresh = self._event(1)

        result = retention.cleanup_old_events()

        self.assertEqual(result['deleted'], 1)
        self.assertFalse(EventLog.objects.filter(pk=old.pk).exists())
        self.assertTrue(EventLog.objects.filter(pk=fresh.pk).exists())

    @override_settings(HEALTH_RETENTION_DAYS=14)
    def test_old_health_checks_removed(self):
        old = self._health(20)
        fresh = self._health(1)

        result = retention.cleanup_old_health_checks()

        self.assertEqual(result['deleted'], 1)
        self.assertFalse(HealthCheck.objects.filter(pk=old.pk).exists())
        self.assertTrue(HealthCheck.objects.filter(pk=fresh.pk).exists())

    @override_settings(TASK_RESULT_RETENTION_DAYS=30)
    def test_old_task_results_removed(self):
        from django_tasks_db.models import DBTaskResult

        old = self._task(40)
        fresh = self._task(1)

        result = retention.cleanup_old_task_results()

        self.assertEqual(result['deleted'], 1)
        self.assertFalse(DBTaskResult.objects.filter(pk=old.pk).exists())
        self.assertTrue(DBTaskResult.objects.filter(pk=fresh.pk).exists())

    @override_settings(EVENT_LOG_RETENTION_DAYS=90)
    def test_report_and_cleanup_command(self):
        self._event(120)

        report = StringIO()
        call_command('cleanup_logs', stdout=report)
        self.assertIn('EventLog', report.getvalue())
        self.assertIn('90', report.getvalue())

        cleanup = StringIO()
        call_command('cleanup_logs', '--cleanup', stdout=cleanup)
        self.assertIn('EventLog', cleanup.getvalue())
        self.assertFalse(EventLog.objects.exists())
