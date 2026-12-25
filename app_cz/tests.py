# app_cz/tests.py

"""
Тесты устойчивости синхронизации с внешним сервисом «Молвест.Маркировка».

Проверяют персональную для завода водяную метку (changed_since):
- успешная выгрузка двигает метку;
- сбой сети/ответа НЕ двигает метку (окно повторится);
- ошибки обработки заданий удерживают метку;
- сбой одного завода не влияет на другие.
"""

import json
from datetime import date, timedelta
from io import StringIO
from unittest.mock import Mock, patch
from django.contrib.auth.models import Permission, User
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from app_factory.models import (
    CardStateChoices,
    Factory,
    Line,
    NationalCatalogProduct,
    PackagingLevelChoices,
    Product,
    ProductGroupChoices,
    ProductPackaging,
    ProductProductionLocation,
    ProductSKU,
    StateConditionChoices,
    TypeFormationUIP,
    UserFactory,
    Workshop,
)
from app_uip.models import (
    PartyStatusChoices,
    ProductionParty,
    ProductionPartyStatusChoices,
    ProductionPartySyncStatusChoices,
    UIP,
)
from app_cz.models import (
    CISCode, SUZAccount, ProductionCodeStatusChoices, SUZTokenRecord,
)
from app_cz.services import code_sync
from app_cz.services import desync_resolution
from app_cz.services import party_service


class FetchExternalTasksChangedSinceTests(TestCase):
    """_fetch_external_tasks_changed_since: None при сбое, список при успехе."""

    def test_returns_none_on_network_error(self):
        with patch(
            'app_cz.services.code_sync.external_http.get',
            side_effect=code_sync.requests.exceptions.ConnectionError('boom'),
        ):
            result = code_sync._fetch_external_tasks_changed_since(
                'http://127.0.0.1:8000', timezone.now()
            )
        self.assertIsNone(result)

    def test_returns_none_on_error_payload(self):
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {'is_error': True, 'message': 'недоступно'}
        with patch('app_cz.services.code_sync.external_http.get', return_value=response):
            result = code_sync._fetch_external_tasks_changed_since(
                'http://127.0.0.1:8000', timezone.now()
            )
        self.assertIsNone(result)

    def test_returns_list_on_success(self):
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            'is_error': False, 'count': 1, 'result': [{'uuid_str': 'abc'}],
        }
        with patch('app_cz.services.code_sync.external_http.get', return_value=response):
            result = code_sync._fetch_external_tasks_changed_since(
                'http://127.0.0.1:8000', timezone.now()
            )
        self.assertEqual(result, [{'uuid_str': 'abc'}])

    def test_retries_transient_proxy_error(self):
        response_502 = Mock(status_code=502)
        response_200 = Mock(status_code=200)
        response_200.raise_for_status.return_value = None
        response_200.json.return_value = {
            'is_error': False, 'count': 0, 'result': [],
        }
        with patch(
            'app_cz.services.code_sync.external_http.get',
            side_effect=[response_502, response_200],
        ) as mock_get, patch.object(code_sync, 'sleep') as mock_sleep:
            result = code_sync._fetch_external_tasks_changed_since(
                'http://127.0.0.1:8000', timezone.now(),
            )

        self.assertEqual(result, [])
        self.assertEqual(mock_get.call_count, 2)
        mock_sleep.assert_called_once_with(code_sync.PROXY_RETRY_DELAY_SECONDS)

    def test_returns_empty_list_when_no_changes(self):
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {'is_error': False, 'count': 0, 'result': []}
        with patch('app_cz.services.code_sync.external_http.get', return_value=response):
            result = code_sync._fetch_external_tasks_changed_since(
                'http://127.0.0.1:8000', timezone.now()
            )
        self.assertEqual(result, [])


class SyncExternalPartiesWatermarkTests(TestCase):
    """Персональная водяная метка завода и её поведение при сбоях."""

    def setUp(self):
        self.factory = Factory.objects.create(
            name='Тестовый завод',
            ip_address='127.0.0.1',
            port_address=8000,
            is_active=True,
        )

    def _sync(self, fetch_result, receive_result=None):
        receive_result = receive_result or {
            'has_error': False, 'created': True, 'message': 'ok',
        }
        with patch.object(
            code_sync, '_fetch_external_tasks_changed_since',
            return_value=fetch_result,
        ), patch.object(
            code_sync, 'receive_external_task', return_value=receive_result,
        ), patch.object(
            code_sync, 'sync_all_external_tasks',
            return_value={'is_error': False, 'message': ''},
        ):
            return code_sync.sync_external_parties_and_codes(
                task_path='app_scheduler.tasks.sync_external_parties_codes_task'
            )

    def test_success_advances_watermark(self):
        before = timezone.now()
        result = self._sync([{'uuid_str': 'a'}])
        self.factory.refresh_from_db()

        self.assertFalse(result['is_error'])
        self.assertIsNotNone(self.factory.external_sync_changed_since)
        # Метка сохраняется «назад» на безопасный зазор, но не в будущее.
        self.assertLessEqual(self.factory.external_sync_changed_since, before)
        self.assertIsNotNone(self.factory.external_sync_success_at)
        self.assertEqual(self.factory.external_sync_error, '')

    def test_failure_does_not_advance_watermark(self):
        self._sync([])
        self.factory.refresh_from_db()
        first = self.factory.external_sync_changed_since
        self.assertIsNotNone(first)

        result = self._sync(None)
        self.factory.refresh_from_db()

        self.assertTrue(result['is_error'])
        self.assertEqual(self.factory.external_sync_changed_since, first)
        self.assertIn('Не удалось выгрузить', self.factory.external_sync_error)
        self.assertIn(self.factory.name, result['failed_factories'])

    def test_task_processing_errors_hold_watermark(self):
        self._sync([])
        self.factory.refresh_from_db()
        first = self.factory.external_sync_changed_since

        result = self._sync(
            [{'uuid_str': 'a'}],
            receive_result={'has_error': True, 'message': 'db error'},
        )
        self.factory.refresh_from_db()

        self.assertTrue(result['is_error'])
        self.assertEqual(self.factory.external_sync_changed_since, first)
        self.assertIn(self.factory.name, result['failed_factories'])

    def test_no_factories_does_not_crash(self):
        Factory.objects.all().delete()
        result = code_sync.sync_external_parties_and_codes()
        self.assertFalse(result['is_error'])
        self.assertIn('Нет действующих заводов', result['message'])

    def test_per_factory_isolation(self):
        other = Factory.objects.create(
            name='Второй завод',
            ip_address='10.0.0.1',
            port_address=9000,
            is_active=True,
        )

        def fake_fetch(url, changed_since):
            return None if ':9000' in url else []

        with patch.object(
            code_sync, '_fetch_external_tasks_changed_since',
            side_effect=fake_fetch,
        ), patch.object(
            code_sync, 'sync_all_external_tasks',
            return_value={'is_error': False, 'message': ''},
        ):
            result = code_sync.sync_external_parties_and_codes()

        self.factory.refresh_from_db()
        other.refresh_from_db()

        self.assertIsNotNone(self.factory.external_sync_changed_since)
        self.assertIsNone(other.external_sync_changed_since)
        self.assertIn(other.name, result['failed_factories'])
        self.assertNotIn(self.factory.name, result['failed_factories'])


class SyncCodesErrorDetailsTests(TestCase):
    """sync_all_external_tasks собирает детали ошибок кодов."""

    def setUp(self):
        from app_factory.models import Line, Workshop

        self.factory = Factory.objects.create(
            name='Завод кодов', ip_address='127.0.0.1', port_address=8010,
        )
        workshop = Workshop.objects.create(factory=self.factory, name='Цех')
        self.line = Line.objects.create(workshop=workshop, name='Линия')
        self.sku = _create_sku()
        self.uip = UIP.objects.create(
            product_sku=self.sku,
            number='04601751026019260101500320000000',
            status=PartyStatusChoices.RESERVED_LOCAL,
        )
        self.party = ProductionParty.objects.create(
            uip=self.uip,
            line=self.line,
            production_party='1',
            external_number_task='task-1',
            is_external=True,
            status=ProductionPartyStatusChoices.WORK,
            external_created_at=timezone.now(),
        )

    def test_error_details_collected(self):
        with patch.object(
            code_sync, 'sync_codes_for_party',
            return_value={'has_error': True, 'message': 'сервер завода недоступен'},
        ):
            result = code_sync.sync_all_external_tasks()

        self.assertTrue(result['is_error'])
        self.assertEqual(result['errors'], 1)
        self.assertEqual(result['error_details'][0]['party'], 'task-1')
        self.assertEqual(result['error_details'][0]['factory'], 'Завод кодов')
        self.assertEqual(result['error_details'][0]['url'], 'http://127.0.0.1:8010')
        self.assertIn('сервер завода недоступен', result['error_details'][0]['message'])

    def test_fallback_packaging_when_unit_inactive(self):
        """Нет активной UNIT — берётся любая активная упаковка, ошибки нет."""
        from app_factory.models import ProductPackaging

        # Гасим UNIT-упаковку продукта, оставляем активную GROUP.
        ProductPackaging.objects.filter(
            product=self.sku.product, level=1,
        ).update(is_active=False)
        ProductPackaging.objects.create(
            product=self.sku.product,
            level=2,
            gtin='04601751026099',
            quantity_inside=6,
        )

        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            'is_error': False, 'sntins_camera': [], 'sntins_printer': [],
        }
        with patch('app_cz.services.code_sync.external_http.get', return_value=response):
            result = code_sync.sync_codes_task(
                url='http://127.0.0.1:8010',
                task_id='task-1',
                production_party_id=str(self.party.id),
            )

        self.assertFalse(result.get('has_error'))
        self.party.refresh_from_db()
        self.assertNotIn('потребительская упаковка', self.party.last_sync_message or '')

    @override_settings(EXTERNAL_CODES_FETCH_TIMEOUT=123)
    def test_codes_fetch_uses_configured_timeout(self):
        response = Mock()
        response.status_code = 200
        response.raise_for_status.return_value = None
        response.json.return_value = {
            'is_error': False, 'sntins_camera': [], 'sntins_printer': [],
        }
        with patch(
            'app_cz.services.code_sync.external_http.get',
            return_value=response,
        ) as mock_get:
            result = code_sync.sync_codes_task(
                url='http://127.0.0.1:8010',
                task_id='task-1',
                production_party_id=str(self.party.id),
            )

        self.assertFalse(result.get('has_error'))
        self.assertEqual(mock_get.call_args.kwargs['timeout'], 123)

    def test_transient_502_retried_successfully(self):
        response_502 = Mock(status_code=502)
        response_502.raise_for_status.side_effect = (
            code_sync.requests.exceptions.HTTPError('502 Bad Gateway')
        )
        response_200 = Mock(status_code=200)
        response_200.raise_for_status.return_value = None
        response_200.json.return_value = {
            'is_error': False, 'sntins_camera': [], 'sntins_printer': [],
        }
        with patch(
            'app_cz.services.code_sync.external_http.get',
            side_effect=[response_502, response_200],
        ) as mock_get, patch.object(code_sync, 'sleep') as mock_sleep:
            result = code_sync.sync_codes_task(
                url='http://127.0.0.1:8010',
                task_id='task-1',
                production_party_id=str(self.party.id),
            )

        self.assertFalse(result.get('has_error'))
        self.assertEqual(mock_get.call_count, 2)
        self.assertEqual(mock_sleep.call_count, 1)
        self.party.refresh_from_db()
        self.assertEqual(
            self.party.sync_status,
            ProductionPartySyncStatusChoices.SYNCED,
        )

    def test_persistent_502_returns_error_after_retries(self):
        responses = []
        for _ in range(code_sync.PROXY_RETRY_ATTEMPTS):
            response = Mock(status_code=502)
            response.raise_for_status.side_effect = (
                code_sync.requests.exceptions.HTTPError('502 Bad Gateway')
            )
            responses.append(response)
        with patch(
            'app_cz.services.code_sync.external_http.get',
            side_effect=responses,
        ) as mock_get, patch.object(code_sync, 'sleep'):
            result = code_sync.sync_codes_task(
                url='http://127.0.0.1:8010',
                task_id='task-1',
                production_party_id=str(self.party.id),
            )

        self.assertTrue(result['has_error'])
        self.assertIn('502', result['message'])
        self.assertEqual(mock_get.call_count, code_sync.PROXY_RETRY_ATTEMPTS)
        self.party.refresh_from_db()
        self.assertEqual(
            self.party.sync_status,
            ProductionPartySyncStatusChoices.ERROR,
        )

    @override_settings(EXTERNAL_CODES_FETCH_TIMEOUT=7)
    def test_timeout_reports_wait_seconds(self):
        with patch(
            'app_cz.services.code_sync.external_http.get',
            side_effect=code_sync.requests.exceptions.ReadTimeout('read timed out'),
        ):
            result = code_sync.sync_codes_task(
                url='http://127.0.0.1:8010',
                task_id='task-1',
                production_party_id=str(self.party.id),
            )

        self.assertTrue(result['has_error'])
        self.assertIn('7 с', result['message'])
        self.assertNotIn('timed out', result['message'])


class CompletedTaskCodesNotFoundTests(TestCase):
    """404 по кодам завершённого задания не роняет синхронизацию."""

    def setUp(self):
        from app_factory.models import Line, Workshop

        self.factory = Factory.objects.create(
            name='Завод 404', ip_address='127.0.0.1', port_address=8011,
        )
        workshop = Workshop.objects.create(factory=self.factory, name='Цех')
        self.line = Line.objects.create(workshop=workshop, name='Линия')
        self.sku = _create_sku()
        self.uip = UIP.objects.create(
            product_sku=self.sku,
            number='04601751026019260101500320000000',
            status=PartyStatusChoices.RESERVED_LOCAL,
        )
        self.party = ProductionParty.objects.create(
            uip=self.uip,
            line=self.line,
            production_party='1',
            external_number_task='task-404',
            is_external=True,
            status=ProductionPartyStatusChoices.COMPLETED,
            sync_status=ProductionPartySyncStatusChoices.PENDING,
            external_created_at=timezone.now(),
        )

    def _call(self):
        response = Mock()
        response.status_code = 404
        with patch(
            'app_cz.services.code_sync.external_http.get',
            return_value=response,
        ):
            return code_sync.sync_codes_task(
                url='http://127.0.0.1:8011',
                task_id='task-404',
                production_party_id=str(self.party.id),
            )

    def test_completed_task_404_marks_synced(self):
        result = self._call()

        self.assertFalse(result['has_error'])
        self.assertTrue(result['not_found'])
        self.party.refresh_from_db()
        self.assertEqual(
            self.party.sync_status, ProductionPartySyncStatusChoices.SYNCED,
        )
        self.assertIn('404', self.party.last_sync_message)

    def test_active_task_404_is_error(self):
        self.party.status = ProductionPartyStatusChoices.WORK
        self.party.save(update_fields=['status'])

        result = self._call()

        self.assertTrue(result['has_error'])
        self.party.refresh_from_db()
        self.assertEqual(
            self.party.sync_status, ProductionPartySyncStatusChoices.ERROR,
        )

    def test_sync_all_does_not_fail_on_404(self):
        with patch.object(
            code_sync, 'sync_codes_for_party',
            return_value={
                'has_error': False, 'not_found': True, 'message': '404',
            },
        ):
            result = code_sync.sync_all_external_tasks()

        self.assertFalse(result['is_error'])
        self.assertEqual(result['errors'], 0)
        self.assertEqual(result['skipped_not_found'], 1)

    def test_backfill_does_not_fail_on_404(self):
        with patch.object(
            code_sync, 'sync_codes_for_party',
            return_value={
                'has_error': False, 'not_found': True, 'message': '404',
            },
        ):
            result = code_sync.backfill_completed_party_codes()

        self.assertFalse(result['is_error'])
        self.assertEqual(result['errors'], 0)
        self.assertEqual(result['skipped_not_found'], 1)


class GetFactoryChangedSinceTests(TestCase):
    """get_factory_changed_since: сохранённая метка имеет приоритет."""

    def setUp(self):
        self.factory = Factory.objects.create(
            name='Завод метки', ip_address='127.0.0.1', port_address=8001,
        )

    def test_uses_saved_watermark(self):
        ts = timezone.now() - timedelta(days=1)
        self.factory.external_sync_changed_since = ts
        self.assertEqual(code_sync.get_factory_changed_since(self.factory), ts)

    def test_falls_back_when_empty(self):
        with patch.object(
            code_sync, '_last_external_sync_changed_since',
            return_value='FALLBACK',
        ):
            self.assertEqual(
                code_sync.get_factory_changed_since(self.factory), 'FALLBACK'
            )


def _create_sku():
    product = Product.objects.create(
        group=ProductGroupChoices.MILK,
        name='Тестовый продукт',
        shelf_life_in_days=14,
        item_condition=StateConditionChoices.READY_ORDER_KM,
        card_status=CardStateChoices.PUBLISHED,
    )
    ProductPackaging.objects.create(
        product=product,
        level=PackagingLevelChoices.UNIT,
        gtin='04601751026019',
        quantity_inside=1,
    )
    return ProductSKU.objects.create(product=product, article='50032')


def _create_linked_sku_pair(gtin, factory, old_article='91229',
                            new_article='91307'):
    """
    Продукт с двумя артикулами на один GTIN.

    `new_article` привязан к заводу в `sku_links` (как в заданиях
    «Молвест.Маркировка»), `old_article` — устаревший, без привязки.
    """
    product = Product.objects.create(
        group=ProductGroupChoices.MILK,
        name=f'Продукт {new_article}',
        shelf_life_in_days=45,
        item_condition=StateConditionChoices.READY_ORDER_KM,
        card_status=CardStateChoices.PUBLISHED,
    )
    ProductPackaging.objects.create(
        product=product,
        level=PackagingLevelChoices.UNIT,
        gtin=gtin,
        quantity_inside=1,
    )
    old_sku = ProductSKU.objects.create(
        product=product, article=old_article,
    )
    new_sku = ProductSKU.objects.create(
        product=product,
        article=new_article,
        sku_links=[{
            'system': 'molvest',
            'molvest_uuid': str(product.id),
            'gtin': gtin,
            'article': new_article,
            'factory': str(factory.id),
            'factory_name': factory.name,
            'active': True,
        }],
    )
    return product, old_sku, new_sku


class SyncPartiesReserveReconciliationTests(TestCase):
    """Сверка резерва: локальные reserved_*, отсутствующие в ЧЗ → is_desync."""

    def setUp(self):
        self.sku = _create_sku()
        self.number_in_cz = '04601751026019260101500320000000'
        self.number_not_in_cz = '04601751026019260101500320000001'

    def _uip(self, number, status=PartyStatusChoices.RESERVED_LOCAL,
             is_desync=False):
        return UIP.objects.create(
            product_sku=self.sku,
            number=number,
            status=status,
            is_desync=is_desync,
        )

    def _sync(self, cz_parties, cises_statuses=None):
        with patch.object(
            party_service, 'get_all_reserved_parties',
            return_value={
                'is_error': False,
                'message_error': 'ОК',
                'lst_party_number_info': cz_parties,
            },
        ), patch(
            'app_cz.services.code_status.get_cises_statuses',
            return_value=cises_statuses or {},
        ):
            return party_service.sync_parties_from_cz()

    def test_local_reserved_missing_in_cz_marked_desync(self):
        uip_in = self._uip(self.number_in_cz)
        uip_missing = self._uip(self.number_not_in_cz)

        result = self._sync([{
            'partyNumber': self.number_in_cz,
            'gtin': '04601751026019',
        }])

        self.assertFalse(result['is_error'])
        self.assertEqual(result['desync'], 1)
        uip_in.refresh_from_db()
        uip_missing.refresh_from_db()
        self.assertFalse(uip_in.is_desync)
        self.assertTrue(uip_missing.is_desync)
        # Нет кодов → статус НЕ меняется, только рассинхрон.
        self.assertEqual(uip_missing.status, PartyStatusChoices.RESERVED_LOCAL)

    def test_missing_in_cz_with_applied_code_registers_uip(self):
        """Код УИП нанесён в ЧЗ → УИП регистрируется, а не помечается рассинхроном."""
        uip = self._uip(self.number_not_in_cz)
        party = ProductionParty.objects.create(
            uip=uip, production_party='1', external_number_task='task-1',
        )
        CISCode.objects.create(
            production_party=party,
            product_packaging=self.sku.product.packagings.first(),
            code='010460175102601921CODE0001',
            level=PackagingLevelChoices.UNIT,
        )

        result = self._sync(
            [],
            cises_statuses={'010460175102601921CODE0001': 'APPLIED'},
        )

        uip.refresh_from_db()
        self.assertEqual(uip.status, PartyStatusChoices.REGISTERED)
        self.assertFalse(uip.is_desync)
        self.assertEqual(result['desync'], 1)

    def test_desync_flag_cleared_when_back_in_cz(self):
        uip = self._uip(
            self.number_in_cz,
            status=PartyStatusChoices.RESERVED_LOCAL,
            is_desync=True,
        )

        result = self._sync([{
            'partyNumber': self.number_in_cz,
            'gtin': '04601751026019',
        }])

        uip.refresh_from_db()
        self.assertFalse(uip.is_desync)
        self.assertEqual(result['desync'], 0)

    def test_empty_cz_marks_all_local_reserved(self):
        self._uip(self.number_in_cz)
        self._uip(self.number_not_in_cz)

        result = self._sync([])

        self.assertEqual(result['desync'], 2)
        self.assertTrue(
            all(UIP.objects.values_list('is_desync', flat=True))
        )

    def test_draft_and_deleted_in_cz_not_marked_desync(self):
        draft = self._uip(self.number_in_cz, status=PartyStatusChoices.DRAFT)
        deleted = self._uip(self.number_not_in_cz, status=PartyStatusChoices.DELETED)

        self._sync([{
            'partyNumber': self.number_in_cz,
            'gtin': '04601751026019',
        }])

        draft.refresh_from_db()
        deleted.refresh_from_db()
        self.assertFalse(draft.is_desync)
        self.assertFalse(deleted.is_desync)

    def test_stale_desync_on_draft_and_deleted_cleared(self):
        draft = self._uip(
            self.number_in_cz, status=PartyStatusChoices.DRAFT, is_desync=True,
        )
        deleted = self._uip(
            self.number_not_in_cz, status=PartyStatusChoices.DELETED, is_desync=True,
        )

        self._sync([])

        draft.refresh_from_db()
        deleted.refresh_from_db()
        self.assertFalse(draft.is_desync)
        self.assertFalse(deleted.is_desync)


class MapCzStatusTests(SimpleTestCase):
    """Справочник «Статусы КИ» ЧЗ → внутренние статусы (code_status.map_cz_status)."""

    def test_documented_statuses_map(self):
        from app_cz.models import CISCodesStatusChoices as C
        from app_cz.services.code_status import map_cz_status

        self.assertEqual(map_cz_status('EMITTED'), C.EMITTED)
        self.assertEqual(map_cz_status('APPLIED'), C.APPLIED)
        self.assertEqual(map_cz_status('INTRODUCED'), C.INTRODUCED_INTO_CIRCULATION)
        self.assertEqual(map_cz_status('WRITTEN_OFF'), C.WITHDRAWN_FROM_CIRCULATION)
        self.assertEqual(map_cz_status('RETIRED'), C.WITHDRAWN_FROM_CIRCULATION)
        self.assertEqual(map_cz_status('WITHDRAWN'), C.WITHDRAWN_FROM_CIRCULATION)
        self.assertEqual(map_cz_status('DISAGGREGATION'), C.WITHDRAWN_FROM_CIRCULATION)
        self.assertEqual(map_cz_status('DISAGGREGATED'), C.WITHDRAWN_FROM_CIRCULATION)
        # Неизвестный статус трактуется как «не нанесён».
        self.assertEqual(map_cz_status('SOMETHING_NEW'), C.EMITTED)

    def test_desync_recognises_used_code_statuses(self):
        from app_cz.services.code_status import map_cz_status
        from app_cz.services.desync_resolution import APPLIED_STATUSES

        # Нанесён, в обороте и выведен из оборота — код использован.
        for raw in (
            'APPLIED', 'INTRODUCED', 'WRITTEN_OFF', 'RETIRED',
            'WITHDRAWN', 'DISAGGREGATION',
        ):
            self.assertIn(map_cz_status(raw), APPLIED_STATUSES)
        # Только выпущенный код ещё не использован.
        self.assertNotIn(map_cz_status('EMITTED'), APPLIED_STATUSES)


class GetCisesStatusesTests(SimpleTestCase):
    """Проверка статусов кодов в ЧЗ: Bearer-токен True API, нормализация КИ."""

    def _response(self, items):
        response = Mock()
        response.status_code = 200
        response.json.return_value = items
        response.raise_for_status.return_value = None
        return response

    def test_uses_bearer_and_normalizes_codes(self):
        from app_cz.services import code_status
        from app_cz.suz_config import SUZ

        response = self._response([{
            'cisInfo': {
                'requestedCis': '010460175102601921CODE00',
                'cis': '010460175102601921CODE00',
                'status': 'APPLIED',
            },
        }])
        # Код с GS + AI 93 (агрегация) — должен обрезаться до 24 символов.
        stored_code = '010460175102601921CODE00\x1d93ABCDEF'

        with patch.object(code_status, 'CISES_INFO_PAUSE_SECONDS', 0), patch(
            'app_cz.services.suz_client.get_true_api_session_token',
            return_value={'token': 'TEST-TOKEN', 'message': 'ok'},
        ), patch.object(code_status.external_http, 'post', return_value=response) as post:
            result = code_status.get_cises_statuses([stored_code], 'milk')

        # Статус возвращается по исходному (полному) коду.
        self.assertEqual(result, {stored_code: 'APPLIED'})
        _, kwargs = post.call_args
        self.assertEqual(kwargs['headers']['Authorization'], 'Bearer TEST-TOKEN')
        self.assertNotIn('clientToken', kwargs['headers'])
        self.assertEqual(post.call_args.args[1], SUZ.cises_info)
        self.assertEqual(kwargs['params'], {'pg': 'milk'})
        self.assertEqual(kwargs['json'], ['010460175102601921CODE00'])

    def test_no_token_returns_empty(self):
        from app_cz.services import code_status

        with patch(
            'app_cz.services.suz_client.get_true_api_session_token',
            return_value={'token': None, 'message': 'нет токена'},
        ):
            self.assertEqual(
                code_status.get_cises_statuses(['x' * 24], 'milk'), {},
            )

    def test_normalize_cis_strips_control_chars_and_truncates(self):
        from app_cz.services.code_status import normalize_cis

        self.assertEqual(
            normalize_cis('010460175102601921CODE00\x1d93ABCDEF', 'milk'),
            '010460175102601921CODE00',
        )
        # Для неизвестной группы не обрезаем, только чистим управляющие символы.
        self.assertEqual(normalize_cis('abc\x1d93', 'other'), 'abc93')


class ResolveDesyncUipsTests(TestCase):
    """Разбор УИП в рассинхроне по кодам из внешних заданий."""

    def setUp(self):
        self.sku = _create_sku()
        self.sku.product.shelf_life_in_days = 45
        self.sku.product.save(update_fields=['shelf_life_in_days'])
        self.packaging = self.sku.product.packagings.first()

    def _uip(self, number, status=PartyStatusChoices.RESERVED_LOCAL,
             is_desync=True, reservation_date=None):
        return UIP.objects.create(
            product_sku=self.sku,
            number=number,
            status=status,
            is_desync=is_desync,
            reservation_date=reservation_date,
        )

    def _party_with_code(self, uip, code, index='1',
                         production_status=ProductionCodeStatusChoices.FREE):
        party = ProductionParty.objects.create(
            uip=uip,
            production_party=index,
            external_number_task=f'task-{index}',
        )
        CISCode.objects.create(
            production_party=party,
            product_packaging=self.packaging,
            code=code,
            level=PackagingLevelChoices.UNIT,
            production_status=production_status,
        )
        return party

    def _resolve(self, statuses=None, reserved=()):
        with patch(
            'app_cz.services.code_status.get_cises_statuses',
            return_value=statuses or {},
        ), patch(
            'app_cz.services.party_service.get_reserved_party_numbers',
            return_value=None if reserved is None else set(reserved),
        ):
            return desync_resolution.resolve_desync_uips()

    def test_reserved_with_applied_code_becomes_registered(self):
        uip = self._uip('04601751026019260101500320000000')
        self._party_with_code(uip, '010460175102601921CODE0001')

        result = self._resolve({'010460175102601921CODE0001': 'APPLIED'})

        self.assertEqual(result['registered'], 1)
        uip.refresh_from_db()
        self.assertEqual(uip.status, PartyStatusChoices.REGISTERED)
        self.assertFalse(uip.is_desync)

    def test_reserved_with_introduced_code_becomes_registered(self):
        """Код «В обороте» (INTRODUCED) тоже означает сформированный отчёт."""
        uip = self._uip('04601751026019260101500320000000')
        self._party_with_code(uip, '010460175102601921CODE0001')

        result = self._resolve({'010460175102601921CODE0001': 'INTRODUCED'})

        self.assertEqual(result['registered'], 1)
        uip.refresh_from_db()
        self.assertEqual(uip.status, PartyStatusChoices.REGISTERED)
        self.assertFalse(uip.is_desync)

    def test_registered_still_in_cz_clears_flag_only(self):
        """Case A: УИП уже registered, но ЧЗ держит его в резерве."""
        uip = self._uip(
            '04601751026019260101500320000000',
            status=PartyStatusChoices.REGISTERED,
        )
        self._party_with_code(uip, '010460175102601921CODE0001')

        result = self._resolve({'010460175102601921CODE0001': 'INTRODUCED'})

        self.assertEqual(result['registered'], 0)
        self.assertEqual(result['desync_cleared'], 1)
        uip.refresh_from_db()
        self.assertEqual(uip.status, PartyStatusChoices.REGISTERED)
        self.assertFalse(uip.is_desync)

    def test_any_applied_code_registers_uip(self):
        """Достаточно одного нанесённого кода из нескольких."""
        uip = self._uip('04601751026019260101500320000000')
        self._party_with_code(uip, '010460175102601921CODE0001', index='1')
        self._party_with_code(uip, '010460175102601921CODE0002', index='2')

        result = self._resolve({
            '010460175102601921CODE0001': 'EMITTED',
            '010460175102601921CODE0002': 'APPLIED',
        })

        self.assertEqual(result['registered'], 1)
        uip.refresh_from_db()
        self.assertEqual(uip.status, PartyStatusChoices.REGISTERED)

    def test_local_codes_prefers_applied(self):
        """Для проверки берутся нанесённые коды, а не первые напечатанные."""
        from app_cz.services.desync_resolution import _local_codes

        uip = self._uip('04601751026019260101500320000000')
        self._party_with_code(
            uip, '010460175102601921PENDING1', index='1',
        )
        applied_code = '010460175102601921APPLIED1'
        self._party_with_code(
            uip, applied_code, index='2',
            production_status=ProductionCodeStatusChoices.APPLIED,
        )

        self.assertEqual(_local_codes(uip), [applied_code])

    def test_collect_uip_codes_prefers_applied(self):
        """Один код для sync_parties тоже берётся нанесённый."""
        from app_cz.services.party_service import _collect_uip_codes

        uip = self._uip('04601751026019260101500320000000')
        self._party_with_code(
            uip, '010460175102601921PENDING1', index='1',
        )
        applied_code = '010460175102601921APPLIED1'
        self._party_with_code(
            uip, applied_code, index='2',
            production_status=ProductionCodeStatusChoices.APPLIED,
        )

        # Ключ — строка: id из БД и id только что созданного объекта имеют
        # разные UUID-классы (uuid.UUID и uuid_utils.UUID).
        self.assertEqual(
            _collect_uip_codes([uip])[str(uip.id)], applied_code,
        )

    def test_collect_uip_codes_prefers_registration_code(self):
        """Код из отчёта (в т.ч. общего резерва) проверяется первым."""
        from app_cz.services.party_service import _collect_uip_codes

        uip = self._uip('04601751026019260101500320000000')
        self._party_with_code(
            uip, '010460175102601921PENDING1', index='1',
        )
        uip.registration_code = '010460175102601921REPORT1'
        uip.save(update_fields=['registration_code'])

        self.assertEqual(
            _collect_uip_codes([uip])[str(uip.id)],
            '010460175102601921REPORT1',
        )

    def test_register_with_applied_code_uses_db_uuid_type(self):
        """Регистрация по коду работает и для только что созданного УИП."""
        from app_cz.services.party_service import (
            _register_uips_with_applied_codes,
        )

        uip = self._uip('04601751026019260101500320000000')
        self._party_with_code(
            uip, '010460175102601921PENDING1', index='1',
        )
        applied_code = '010460175102601921APPLIED1'
        self._party_with_code(
            uip, applied_code, index='2',
            production_status=ProductionCodeStatusChoices.APPLIED,
        )

        with patch(
            'app_cz.services.code_status.get_cises_statuses',
            return_value={applied_code: 'APPLIED'},
        ):
            registered, not_registered = _register_uips_with_applied_codes(
                [uip],
            )

        self.assertEqual(registered, [uip])
        self.assertEqual(not_registered, [])

    def test_pending_code_keeps_desync(self):
        uip = self._uip('04601751026019260101500320000000')
        self._party_with_code(uip, '010460175102601921CODE0001')

        result = self._resolve({'010460175102601921CODE0001': 'EMITTED'})

        self.assertEqual(result['registered'], 0)
        self.assertEqual(result['remaining'], 1)
        uip.refresh_from_db()
        self.assertEqual(uip.status, PartyStatusChoices.RESERVED_LOCAL)
        self.assertTrue(uip.is_desync)

    def test_pending_code_absent_from_reserve_keeps_desync(self):
        """Код не нанесён и номера нет в резерве — без доказательств не регистрируем."""
        uip = self._uip(
            '04601751026019260101500320000000',
            reservation_date=timezone.now().date() - timedelta(days=5),
        )
        self._party_with_code(uip, '010460175102601921CODE0001')

        result = self._resolve(
            {'010460175102601921CODE0001': 'EMITTED'}, reserved=(),
        )

        self.assertEqual(result['registered'], 0)
        self.assertEqual(result['remaining'], 1)
        uip.refresh_from_db()
        self.assertEqual(uip.status, PartyStatusChoices.RESERVED_LOCAL)
        self.assertTrue(uip.is_desync)

    def test_pending_code_in_reserve_clears_desync(self):
        """Код не нанесён, но номер всё ещё в резерве ЧЗ — это норма."""
        uip = self._uip(
            '04601751026019260101500320000000',
            reservation_date=timezone.now().date() - timedelta(days=5),
        )
        self._party_with_code(uip, '010460175102601921CODE0001')

        result = self._resolve(
            {'010460175102601921CODE0001': 'EMITTED'},
            reserved={uip.number},
        )

        self.assertEqual(result['desync_cleared'], 1)
        uip.refresh_from_db()
        self.assertEqual(uip.status, PartyStatusChoices.RESERVED_LOCAL)
        self.assertFalse(uip.is_desync)

    def test_pending_code_absent_burned_reserve_keeps_desync(self):
        """Резерв старше 30 дней мог сгореть — не регистрируем."""
        uip = self._uip(
            '04601751026019260101500320000000',
            reservation_date=timezone.now().date() - timedelta(days=31),
        )
        self._party_with_code(uip, '010460175102601921CODE0001')

        result = self._resolve(
            {'010460175102601921CODE0001': 'EMITTED'}, reserved=(),
        )

        self.assertEqual(result['remaining'], 1)
        uip.refresh_from_db()
        self.assertTrue(uip.is_desync)

    def test_registration_code_confirms_without_local_codes(self):
        """Сохранённый код отчёта проверяется в ЧЗ, даже если CISCode нет."""
        uip = self._uip(
            '04601751026019260101500320000000',
            reservation_date=timezone.now().date() - timedelta(days=5),
        )
        uip.registration_code = '010460175102601921REPORT1'
        uip.save(update_fields=['registration_code'])

        result = self._resolve(
            {'010460175102601921REPORT1': 'APPLIED'}, reserved=(),
        )

        self.assertEqual(result['registered'], 1)
        uip.refresh_from_db()
        self.assertEqual(uip.status, PartyStatusChoices.REGISTERED)
        self.assertFalse(uip.is_desync)

    def test_no_codes_and_list_unavailable_keeps_desync(self):
        uip = self._uip('04601751026019260101500320000000')

        result = self._resolve(reserved=None)

        self.assertEqual(result['remaining'], 1)
        uip.refresh_from_db()
        self.assertTrue(uip.is_desync)

    def test_no_codes_in_reserve_clears_desync(self):
        uip = self._uip('04601751026019260101500320000000')

        result = self._resolve(reserved={uip.number})

        self.assertEqual(result['desync_cleared'], 1)
        uip.refresh_from_db()
        self.assertFalse(uip.is_desync)
        self.assertEqual(uip.status, PartyStatusChoices.RESERVED_LOCAL)

    def test_no_codes_absent_from_reserve_keeps_desync(self):
        """Без даты резерва нельзя утверждать, что УИП зарегистрирован."""
        uip = self._uip('04601751026019260101500320000000')

        result = self._resolve(reserved=())

        self.assertEqual(result['registered'], 0)
        self.assertEqual(result['remaining'], 1)
        uip.refresh_from_db()
        self.assertEqual(uip.status, PartyStatusChoices.RESERVED_LOCAL)
        self.assertTrue(uip.is_desync)

    def test_no_codes_absent_fresh_reserve_keeps_desync(self):
        """Без кодов и вне резерва регистрацию подтверждает проверка по номеру."""
        uip = self._uip(
            '04601751026019260101500320000000',
            reservation_date=timezone.now().date() - timedelta(days=5),
        )

        result = self._resolve(reserved=())

        self.assertEqual(result['registered'], 0)
        self.assertEqual(result['remaining'], 1)
        uip.refresh_from_db()
        self.assertEqual(uip.status, PartyStatusChoices.RESERVED_LOCAL)
        self.assertTrue(uip.is_desync)

    def test_no_codes_absent_exactly_30_days_keeps_desync(self):
        """Ровно 30 дней — уже не «точно не сгорел»."""
        uip = self._uip(
            '04601751026019260101500320000000',
            reservation_date=timezone.now().date() - timedelta(days=30),
        )

        result = self._resolve(reserved=())

        self.assertEqual(result['registered'], 0)
        self.assertEqual(result['remaining'], 1)
        uip.refresh_from_db()
        self.assertTrue(uip.is_desync)

    def test_no_codes_absent_short_shelf_keeps_desync(self):
        """Срок годности <=40 до 01.03.2027 — автоматически не регистрируем."""
        self.sku.product.shelf_life_in_days = 14
        self.sku.product.save(update_fields=['shelf_life_in_days'])
        uip = self._uip(
            '04601751026019260101500320000000',
            reservation_date=timezone.now().date() - timedelta(days=5),
        )

        result = self._resolve(reserved=())

        self.assertEqual(result['registered'], 0)
        self.assertEqual(result['remaining'], 1)
        uip.refresh_from_db()
        self.assertTrue(uip.is_desync)

    def test_burned_reserved_uip_is_not_auto_rere_reserved(self):
        """Сгоревший резерв автоматически не перерезервируется."""
        today = timezone.now().date()
        uip = self._uip(
            '04601751026019260101500320000000',
            reservation_date=today - timedelta(days=31),
        )

        with patch(
            'app_cz.services.party_service.reserve_party_numbers_cz',
        ) as reserve:
            result = self._resolve(reserved=())

        reserve.assert_not_called()
        self.assertEqual(result['reserved'], 0)
        self.assertEqual(result['remaining'], 1)
        uip.refresh_from_db()
        self.assertEqual(uip.status, PartyStatusChoices.RESERVED_LOCAL)
        self.assertTrue(uip.is_desync)

    def test_burned_uip_with_used_code_still_registers(self):
        """Если код использован, регистрация подтверждена даже после сгорания."""
        today = timezone.now().date()
        uip = self._uip(
            '04601751026019260101500320000000',
            reservation_date=today - timedelta(days=31),
        )
        self._party_with_code(uip, '010460175102601921CODE0001')

        with patch(
            'app_cz.services.party_service.reserve_party_numbers_cz',
        ) as reserve:
            result = self._resolve(
                {'010460175102601921CODE0001': 'APPLIED'}, reserved=(),
            )

        reserve.assert_not_called()
        self.assertEqual(result['registered'], 1)
        uip.refresh_from_db()
        self.assertEqual(uip.status, PartyStatusChoices.REGISTERED)

    def test_withdrawn_code_confirms_registration(self):
        """Код «Выведен из оборота» тоже означает, что УИП использован."""
        uip = self._uip('04601751026019260101500320000000')
        self._party_with_code(uip, '010460175102601921CODE0001')

        result = self._resolve({'010460175102601921CODE0001': 'WITHDRAWN'})

        self.assertEqual(result['registered'], 1)
        uip.refresh_from_db()
        self.assertEqual(uip.status, PartyStatusChoices.REGISTERED)

    def test_registered_without_codes_clears_flag_only(self):
        """Уже registered/closed/archived: без кодов снимаем только флаг."""
        uip = self._uip(
            '04601751026019260101500320000000',
            status=PartyStatusChoices.REGISTERED,
        )

        result = self._resolve(reserved=())

        self.assertEqual(result['desync_cleared'], 1)
        uip.refresh_from_db()
        self.assertEqual(uip.status, PartyStatusChoices.REGISTERED)
        self.assertFalse(uip.is_desync)

    def test_external_code_fetched_when_no_local_codes(self):
        uip = self._uip('04601751026019260101500320000000')
        ProductionParty.objects.create(
            uip=uip, production_party='1', external_number_task='task-1',
        )
        with patch.object(
            desync_resolution, '_fetch_external_code',
            return_value='010460175102601921EXTERN01',
        ), patch(
            'app_cz.services.code_status.get_cises_statuses',
            return_value={'010460175102601921EXTERN01': 'APPLIED'},
        ):
            result = desync_resolution.resolve_desync_uips()

        self.assertEqual(result['registered'], 1)
        uip.refresh_from_db()
        self.assertEqual(uip.status, PartyStatusChoices.REGISTERED)
        self.assertFalse(uip.is_desync)

    def test_external_fetch_capped_per_run(self):
        """Число внешних запросов кода за прогон ограничено MAX_EXTERNAL_FETCHES."""
        for i in range(3):
            uip = self._uip(f'04601751026019260101500320000{i:02d}')
            ProductionParty.objects.create(
                uip=uip, production_party=str(i + 1),
                external_number_task=f'task-{i + 1}',
            )

        with patch.object(
            desync_resolution, 'MAX_EXTERNAL_FETCHES', 1,
        ), patch.object(
            desync_resolution, '_fetch_external_code', return_value=None,
        ) as fetch, patch(
            'app_cz.services.party_service.get_reserved_party_numbers',
            return_value=None,
        ):
            result = desync_resolution.resolve_desync_uips()

        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(result['remaining'], 3)

    def test_deleted_uip_ignored(self):
        uip = self._uip(
            '04601751026019260101500320000000',
            status=PartyStatusChoices.DELETED,
        )
        self._party_with_code(uip, '010460175102601921CODE0001')

        result = self._resolve({'010460175102601921CODE0001': 'APPLIED'})

        self.assertEqual(result['checked'], 0)
        uip.refresh_from_db()
        self.assertEqual(uip.status, PartyStatusChoices.DELETED)
        self.assertTrue(uip.is_desync)


class ReconcileDesyncUipsTests(TestCase):
    """Быстрая сверка desync-УИПов со списком резерва ЧЗ."""

    NUMBER = '04601751026019260101500320000000'

    def setUp(self):
        self.sku = _create_sku()

    def _uip(self, status=PartyStatusChoices.RESERVED_LOCAL):
        return UIP.objects.create(
            product_sku=self.sku,
            number=self.NUMBER,
            status=status,
            is_desync=True,
            reservation_date=timezone.now().date(),
            production_date=timezone.now().date(),
        )

    def _reconcile(self, reserved):
        with patch(
            'app_cz.services.party_service.get_reserved_party_numbers',
            return_value=reserved,
        ):
            return desync_resolution.reconcile_desync_uips()

    def test_reserved_number_in_cz_clears_desync(self):
        uip = self._uip()

        result = self._reconcile({self.NUMBER})

        self.assertEqual(result['checked'], 1)
        self.assertEqual(result['confirmed'], 1)
        self.assertEqual(result['desync_cleared'], 1)
        self.assertEqual(result['remaining'], 0)
        uip.refresh_from_db()
        self.assertTrue(uip.is_reserved)
        self.assertFalse(uip.is_desync)

    def test_absent_number_stays_desync(self):
        """Регистрацию по возрасту резерва больше не угадываем."""
        uip = self._uip()

        result = self._reconcile(set())

        self.assertEqual(result['confirmed'], 0)
        self.assertEqual(result['remaining'], 1)
        uip.refresh_from_db()
        self.assertEqual(uip.status, PartyStatusChoices.RESERVED_LOCAL)
        self.assertTrue(uip.is_desync)

    def test_absent_registered_status_clears_flag_only(self):
        uip = self._uip(status=PartyStatusChoices.REGISTERED)

        result = self._reconcile(set())

        self.assertEqual(result['desync_cleared'], 1)
        uip.refresh_from_db()
        self.assertEqual(uip.status, PartyStatusChoices.REGISTERED)
        self.assertFalse(uip.is_desync)

    def test_registered_in_reserve_stays_desync(self):
        uip = self._uip(status=PartyStatusChoices.REGISTERED)

        result = self._reconcile({self.NUMBER})

        self.assertEqual(result['mismatch'], 1)
        self.assertEqual(result['remaining'], 1)
        uip.refresh_from_db()
        self.assertEqual(uip.status, PartyStatusChoices.REGISTERED)
        self.assertTrue(uip.is_desync)

    def test_no_desync_skips_cz_request(self):
        with patch(
            'app_cz.services.party_service.get_reserved_party_numbers',
        ) as reserved:
            result = desync_resolution.reconcile_desync_uips()

        self.assertEqual(result['checked'], 0)
        reserved.assert_not_called()


class CleanupExpiredReservedNoDateTests(TestCase):
    """Удаление reserved_* без даты резерва по created_at."""

    def setUp(self):
        self.sku = _create_sku()

    def _uip(self, created_at=None, status=PartyStatusChoices.RESERVED_LOCAL,
             is_desync=False):
        uip = UIP.objects.create(
            product_sku=self.sku,
            number='04601751026019260101500320000000',
            status=status,
            is_desync=is_desync,
        )
        if created_at is not None:
            UIP.objects.filter(pk=uip.pk).update(created_at=created_at)
            uip.refresh_from_db()
        return uip

    def test_old_no_reservation_date_deleted(self):
        from app_scheduler.tasks import cleanup_expired_reserved_uips_task
        from app_uip.models import UIPStatusLog

        uip = self._uip(
            created_at=timezone.now() - timedelta(days=31),
            is_desync=True,
        )

        result = cleanup_expired_reserved_uips_task.func()

        self.assertEqual(result['desync_cleared'], 1)
        uip.refresh_from_db()
        self.assertEqual(uip.status, PartyStatusChoices.DELETED)
        self.assertFalse(uip.is_desync)
        log = UIPStatusLog.objects.get(uip=uip)
        self.assertIn('снят флаг рассинхрона', log.note)
        from app_event.models import EventLog

        self.assertTrue(
            EventLog.objects.filter(module='uip').exists()
        )

    def test_recent_no_reservation_date_kept(self):
        from app_scheduler.tasks import cleanup_expired_reserved_uips_task

        uip = self._uip()

        cleanup_expired_reserved_uips_task.func()

        uip.refresh_from_db()
        self.assertEqual(uip.status, PartyStatusChoices.RESERVED_LOCAL)

    def test_exactly_30_days_reservation_deleted(self):
        from app_scheduler.tasks import cleanup_expired_reserved_uips_task

        uip = self._uip()
        uip.reservation_date = timezone.now().date() - timedelta(days=30)
        uip.save(update_fields=['reservation_date'])

        cleanup_expired_reserved_uips_task.func()

        uip.refresh_from_db()
        self.assertEqual(uip.status, PartyStatusChoices.DELETED)
        self.assertFalse(uip.is_desync)

    def test_existing_deleted_desync_cleared_with_log(self):
        from app_scheduler.tasks import cleanup_expired_reserved_uips_task
        from app_uip.models import UIPStatusLog

        uip = self._uip(
            status=PartyStatusChoices.DELETED,
            is_desync=True,
        )

        result = cleanup_expired_reserved_uips_task.func()

        self.assertEqual(result['desync_cleared'], 1)
        uip.refresh_from_db()
        self.assertEqual(uip.status, PartyStatusChoices.DELETED)
        self.assertFalse(uip.is_desync)
        log = UIPStatusLog.objects.get(uip=uip)
        self.assertEqual(log.from_status, PartyStatusChoices.DELETED)
        self.assertEqual(log.to_status, PartyStatusChoices.DELETED)
        self.assertIn('Сброс рассинхрона', log.note)
        from app_event.models import EventLog

        self.assertTrue(
            EventLog.objects.filter(module='uip').exists()
        )


class VerifyDesyncUipsTests(TestCase):
    """Проверка регистрации УИП в рассинхроне методом /party-numbers/check."""

    NUMBER = '04601751026019260101500320000000'

    def setUp(self):
        self.sku = _create_sku()

    def _uip(self, index=0, reservation_date=None, production_date=None,
             status=PartyStatusChoices.RESERVED_LOCAL):
        return UIP.objects.create(
            product_sku=self.sku,
            number=f'{self.NUMBER[:-2]}{index:02d}',
            status=status,
            is_desync=True,
            reservation_date=reservation_date,
            production_date=production_date or timezone.now().date(),
        )

    def _verify(self, check_result, reserved=(), max_uips=200):
        with patch(
            'app_cz.services.party_service.check_registered_party_numbers',
            return_value=check_result,
        ) as check, patch(
            'app_cz.services.party_service.get_reserved_party_numbers',
            return_value=set(reserved),
        ):
            return desync_resolution.verify_desync_uips(max_uips), check

    def test_found_in_gis_mt_registers_uip(self):
        uip = self._uip()

        result, _check = self._verify({
            'is_error': False,
            'registered': {uip.number: True},
            'details': {},
        })

        self.assertEqual(result['checked'], 1)
        self.assertEqual(result['registered'], 1)
        self.assertEqual(result['desync'], 0)
        uip.refresh_from_db()
        self.assertEqual(uip.status, PartyStatusChoices.REGISTERED)
        self.assertFalse(uip.is_desync)

    def test_found_for_registered_clears_flag_only(self):
        uip = self._uip(status=PartyStatusChoices.REGISTERED)

        result, _check = self._verify({
            'is_error': False,
            'registered': {uip.number: True},
            'details': {},
        })

        self.assertEqual(result['registered'], 1)
        uip.refresh_from_db()
        self.assertEqual(uip.status, PartyStatusChoices.REGISTERED)
        self.assertFalse(uip.is_desync)

    def test_not_found_but_reserved_sets_reserved(self):
        uip = self._uip()

        result, _check = self._verify(
            {
                'is_error': False,
                'registered': {uip.number: False},
                'details': {},
            },
            reserved={uip.number},
        )

        self.assertEqual(result['reserved'], 1)
        self.assertEqual(result['desync'], 0)
        uip.refresh_from_db()
        self.assertIn(
            uip.status,
            (PartyStatusChoices.RESERVED_CZ, PartyStatusChoices.RESERVED_LOCAL),
        )
        self.assertFalse(uip.is_desync)

    def test_not_found_and_not_reserved_stays_desync(self):
        uip = self._uip()

        result, _check = self._verify(
            {
                'is_error': False,
                'registered': {uip.number: False},
                'details': {},
            },
            reserved=set(),
        )

        self.assertEqual(result['desync'], 1)
        uip.refresh_from_db()
        self.assertTrue(uip.is_desync)

    def test_not_found_burned_uip_deleted(self):
        uip = self._uip(
            reservation_date=timezone.now().date() - timedelta(days=30),
        )

        result, _check = self._verify(
            {
                'is_error': False,
                'registered': {uip.number: False},
                'details': {},
            },
            reserved=set(),
        )

        self.assertEqual(result['deleted'], 1)
        self.assertEqual(result['desync'], 0)
        uip.refresh_from_db()
        self.assertEqual(uip.status, PartyStatusChoices.DELETED)
        self.assertFalse(uip.is_desync)

    def test_check_error_keeps_desync(self):
        uip = self._uip()

        result, _check = self._verify({
            'is_error': True,
            'message_error': 'Сервис ЧЗ недоступен',
            'registered': {},
            'details': {},
        })

        self.assertTrue(result['is_error'])
        self.assertEqual(result['errors'], 1)
        self.assertEqual(result['desync'], 1)
        uip.refresh_from_db()
        self.assertTrue(uip.is_desync)

    def test_check_error_does_not_delete_burned_uip(self):
        uip = self._uip(
            reservation_date=timezone.now().date() - timedelta(days=30),
        )

        result, _check = self._verify({
            'is_error': True,
            'message_error': 'Сервис ЧЗ недоступен',
            'registered': {},
            'details': {},
        })

        self.assertEqual(result['deleted'], 0)
        self.assertEqual(result['desync'], 1)
        uip.refresh_from_db()
        self.assertEqual(uip.status, PartyStatusChoices.RESERVED_LOCAL)
        self.assertTrue(uip.is_desync)

    def test_reserve_list_unavailable_still_registers_found(self):
        uip = self._uip()

        with patch(
            'app_cz.services.party_service.check_registered_party_numbers',
            return_value={
                'is_error': False,
                'registered': {uip.number: True},
                'details': {},
            },
        ), patch(
            'app_cz.services.party_service.get_reserved_party_numbers',
            return_value=None,
        ):
            result = desync_resolution.verify_desync_uips()

        self.assertEqual(result['registered'], 1)
        self.assertTrue(result['is_error'])
        uip.refresh_from_db()
        self.assertEqual(uip.status, PartyStatusChoices.REGISTERED)
        self.assertFalse(uip.is_desync)

    def test_checks_without_reservation_date_and_past_production(self):
        uip = self._uip(
            reservation_date=None,
            production_date=timezone.now().date() - timedelta(days=1),
        )

        result, check = self._verify(
            {
                'is_error': False,
                'registered': {uip.number: False},
                'details': {},
            },
            reserved=set(),
        )

        check.assert_called_once()
        self.assertEqual(result['checked'], 1)
        uip.refresh_from_db()
        self.assertTrue(uip.is_desync)

    def test_limit_batch(self):
        uips = [
            self._uip(index=index)
            for index in range(3)
        ]

        result, check = self._verify(
            {
                'is_error': False,
                'registered': {uip.number: True for uip in uips[:2]},
                'details': {},
            },
            max_uips=2,
        )

        self.assertEqual(result['checked'], 2)
        self.assertEqual(len(check.call_args.args[0]), 2)


class CheckDesyncUipsCommandTests(TestCase):
    """Команда массовой проверки desync-УИПов в ЧЗ."""

    def setUp(self):
        self.sku = _create_sku()
        self.sku.product.shelf_life_in_days = 45
        self.sku.product.save(update_fields=['shelf_life_in_days'])
        self.uip = UIP.objects.create(
            product_sku=self.sku,
            number='04601751026019260101500320000000',
            status=PartyStatusChoices.RESERVED_LOCAL,
            is_desync=True,
            reservation_date=timezone.now().date(),
            production_date=timezone.now().date(),
        )

    @patch(
        'app_cz.services.party_service.get_reserved_party_numbers',
        return_value=set(),
    )
    @patch(
        'app_cz.services.desync_resolution.check_uip_in_cz',
        return_value={
            'is_error': False,
            'result': 'registered',
            'message': '',
            'number': '04601751026019260101500320000000',
            'new_status': PartyStatusChoices.REGISTERED,
        },
    )
    def test_command_checks_desync_uips(self, mock_check, mock_reserved):
        out = StringIO()

        call_command('check_desync_uips', stdout=out)

        mock_check.assert_called_once()
        self.assertIn('Проверено: 1', out.getvalue())
        self.assertIn('зарегистрировано: 1', out.getvalue())


class ReservePartyNumbersCzErrorKindTests(SimpleTestCase):
    """Классификация отказа проверки резерва в ЧЗ."""

    PARTY = '04601751028990261011134240000000'

    def _call(self, response):
        with patch.object(
            party_service, 'get_true_api_session_token',
            return_value={'token': 't'},
        ), patch(
            'app_cz.services.party_service.external_http.post',
            return_value=response,
        ):
            return party_service.reserve_party_numbers_cz(
                product_group='milk', party_numbers=[self.PARTY],
            )

    def _response(self, status_code, body):
        response = Mock(status_code=status_code, text=json.dumps(body))
        response.json.return_value = body
        return response

    def test_occupied_number_is_cz_error(self):
        result = self._call(self._response(400, {
            'error_message': 'Номер партии уже занят',
        }))

        self.assertEqual(result['error_kind'], 'cz')

    def test_limit_error_is_not_occupancy(self):
        result = self._call(self._response(400, {
            'error_message': 'Превышен доступный лимит резерва партий',
        }))

        self.assertEqual(result['error_kind'], 'validation')

    def test_network_error_is_network(self):
        import requests

        with patch.object(
            party_service, 'get_true_api_session_token',
            return_value={'token': 't'},
        ), patch(
            'app_cz.services.party_service.external_http.post',
            side_effect=requests.exceptions.ConnectionError('boom'),
        ):
            result = party_service.reserve_party_numbers_cz(
                product_group='milk', party_numbers=[self.PARTY],
            )

        self.assertEqual(result['error_kind'], 'network')


class CheckRegisteredPartyNumbersTests(SimpleTestCase):
    """Проверка выпущенных партий через /party-numbers/check."""

    PARTY_OK = '04601751028990261011134240000000'
    PARTY_404 = '04601751028990261011134240000001'
    PARTY_422 = '04601751028990261011134240000002'

    def _response(self, status_code, body):
        response = Mock(status_code=status_code, text=json.dumps(body))
        response.json.return_value = body
        return response

    def test_maps_found_and_error_items(self):
        from app_cz.suz_config import SUZ

        body = {
            'partyNumberInfo': [
                {'partyNumber': self.PARTY_OK, 'gtin': '04601751028990'},
                {
                    'partyNumber': self.PARTY_404,
                    'errorCode': 404,
                    'errorMessage': 'Партия не найдена в реестре',
                },
                {
                    'partyNumber': self.PARTY_422,
                    'errorCode': 422,
                    'errorMessage': 'Не найдены сведения о нанесении кодов',
                },
            ],
        }
        with patch.object(
            party_service, 'get_true_api_session_token',
            return_value={'token': 't'},
        ), patch(
            'app_cz.services.party_service.external_http.post',
            return_value=self._response(200, body),
        ) as mock_post:
            result = party_service.check_registered_party_numbers([
                self.PARTY_OK, self.PARTY_404, self.PARTY_422,
            ])

        self.assertFalse(result['is_error'])
        self.assertEqual(result['registered'], {
            self.PARTY_OK: True,
            self.PARTY_404: False,
            self.PARTY_422: False,
        })
        self.assertEqual(result['details'][self.PARTY_OK]['gtin'], '04601751028990')
        self.assertEqual(mock_post.call_args.args[1], SUZ.check_party_numbers)

    def test_network_error_is_reported(self):
        import requests

        with patch.object(
            party_service, 'get_true_api_session_token',
            return_value={'token': 't'},
        ), patch(
            'app_cz.services.party_service.external_http.post',
            side_effect=requests.exceptions.ConnectionError('boom'),
        ):
            result = party_service.check_registered_party_numbers([
                self.PARTY_OK,
            ])

        self.assertTrue(result['is_error'])
        self.assertEqual(result['error_kind'], 'network')
        self.assertEqual(result['registered'], {})

    def test_missing_token_is_reported(self):
        with patch.object(
            party_service, 'get_true_api_session_token',
            return_value={'message': 'нет токена'},
        ):
            result = party_service.check_registered_party_numbers([
                self.PARTY_OK,
            ])

        self.assertTrue(result['is_error'])
        self.assertEqual(result['error_kind'], 'token')

    def test_long_list_is_split_into_chunks_of_50(self):
        numbers = [f'{i:032d}' for i in range(51)]

        with patch.object(
            party_service, 'get_true_api_session_token',
            return_value={'token': 't'},
        ), patch.object(
            party_service, '_check_party_numbers_chunk',
            side_effect=[
                {'is_error': False, 'registered': {n: True for n in numbers[:50]}},
                {'is_error': False, 'registered': {numbers[50]: True}},
            ],
        ) as mock_chunk:
            result = party_service.check_registered_party_numbers(numbers)

        self.assertFalse(result['is_error'])
        self.assertEqual(mock_chunk.call_count, 2)
        self.assertEqual(len(mock_chunk.call_args_list[0].args[0]), 50)
        self.assertEqual(len(mock_chunk.call_args_list[1].args[0]), 1)
        self.assertEqual(len(result['registered']), 51)

    def test_http_error_keeps_partial_results(self):
        numbers = [f'{i:032d}' for i in range(51)]

        with patch.object(
            party_service, 'get_true_api_session_token',
            return_value={'token': 't'},
        ), patch.object(
            party_service, '_check_party_numbers_chunk',
            side_effect=[
                {
                    'is_error': False,
                    'registered': {n: True for n in numbers[:50]},
                },
                {
                    'is_error': True,
                    'error_kind': 'network',
                    'message_error': 'boom',
                    'registered': {},
                },
            ],
        ):
            result = party_service.check_registered_party_numbers(numbers)

        self.assertTrue(result['is_error'])
        self.assertEqual(result['error_kind'], 'network')
        self.assertEqual(len(result['registered']), 50)
        self.assertEqual(result['registered'][numbers[0]], True)


class SyncPartiesFormatDetectionTests(TestCase):
    """Пункт 2: формат УИП из ЧЗ (локальный vs сгенерированный ЧЗ)."""

    def setUp(self):
        self.sku = _create_sku()
        from app_cz.services.party_service import build_local_party_number
        self.local_number = build_local_party_number(
            '04601751026019',
            date(2026, 1, 15),
            article='50032',
            party='000',
            type_formation_uip=TypeFormationUIP.general.value,
        )

    def _sync(self, cz_parties):
        with patch.object(
            party_service, 'get_all_reserved_parties',
            return_value={
                'is_error': False,
                'message_error': 'ОК',
                'lst_party_number_info': cz_parties,
            },
        ), patch(
            'app_cz.services.code_status.get_cises_statuses',
            return_value={},
        ):
            return party_service.sync_parties_from_cz()

    def test_local_format_number_created_as_reserved_local(self):
        result = self._sync([{
            'partyNumber': self.local_number,
            'gtin': '04601751026019',
            'productionDate': '2026-01-15',
        }])

        self.assertEqual(result['created'], 1)
        uip = UIP.objects.get(number=self.local_number)
        self.assertEqual(uip.status, PartyStatusChoices.RESERVED_LOCAL)

    def test_cz_format_number_created_as_reserved_cz(self):
        result = self._sync([{
            'partyNumber': '0460175102601926011520AB12XYZ999',
            'gtin': '04601751026019',
            'productionDate': '2026-01-15',
        }])

        self.assertEqual(result['created'], 1)
        uip = UIP.objects.get(number='0460175102601926011520AB12XYZ999')
        self.assertEqual(uip.status, PartyStatusChoices.RESERVED_CZ)

    def test_duplicate_cz_number_created_once(self):
        party = {
            'partyNumber': self.local_number,
            'gtin': '04601751026019',
            'productionDate': '2026-01-15',
        }

        result = self._sync([party, dict(party)])

        self.assertFalse(result['is_error'])
        self.assertEqual(
            UIP.objects.filter(number=self.local_number).count(), 1,
        )


class GenerateUipManualEndpointTests(TestCase):
    """POST /cz/uip/generate/ в режиме mode=manual."""

    def setUp(self):
        self.sku = _create_sku()
        self.url = '/cz/uip/generate/'
        self.admin = User.objects.create_superuser(
            username='admin', password='pass', email='a@a.a'
        )

    def test_manual_generate_creates_reserved_uip(self):
        self.client.force_login(self.admin)
        with patch(
            'app_cz.services.party_service.reserve_parties_honest_sign'
        ) as mock_reserve:
            mock_reserve.return_value = {
                'is_error': False, 'message_error': 'ОК',
                'lst_party_number_info': [],
            }
            response = self.client.post(
                self.url,
                {
                    'product_sku_id': str(self.sku.id),
                    'production_date': '2026-01-15',
                    'mode': 'manual',
                    'party_number': 'ABC123456789',
                },
                content_type='application/json',
            )

        self.assertEqual(response.status_code, 200)
        number = '04601751026019' + '260115' + 'ABC123456789'
        self.assertTrue(UIP.objects.filter(number=number).exists())

    def test_manual_generate_wrong_length_returns_400(self):
        self.client.force_login(self.admin)
        response = self.client.post(
            self.url,
            {
                'product_sku_id': str(self.sku.id),
                'production_date': '2026-01-15',
                'mode': 'manual',
                'party_number': 'A',
            },
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)


class GenerateUipCzEndpointTests(TestCase):
    """POST /cz/uip/generate/ в режиме mode=cz (генерация через ЧЗ)."""

    def setUp(self):
        self.sku = _create_sku()
        self.url = '/cz/uip/generate/'
        self.admin = User.objects.create_superuser(
            username='admin', password='pass', email='a@a.a'
        )

    def test_cz_generate_creates_reserved_cz_uip(self):
        """Регресс: mode=cz не должен падать 500 (sku передаётся объектом)."""
        self.client.force_login(self.admin)
        number = '04601751026019261002000000000000'
        with patch(
            'app_cz.services.party_service.generate_party_numbers',
            return_value={
                'is_error': False,
                'lst_party_number_info': [
                    {'partyNumber': number, 'gtin': '04601751026019'},
                ],
            },
        ):
            response = self.client.post(
                self.url,
                {
                    'product_sku_id': str(self.sku.id),
                    'production_date': '2026-10-02',
                    'mode': 'cz',
                },
                content_type='application/json',
            )

        self.assertEqual(response.status_code, 200, response.content.decode())
        uip = UIP.objects.get(number=number)
        self.assertEqual(uip.status, PartyStatusChoices.RESERVED_CZ)


class GenerateUipTypeSyncTests(TestCase):
    """Внешний generate-uip: расхождение типа УИП синхронизирует продукт в Молвест."""

    def setUp(self):
        self.sku = _create_sku()
        self.sku.type_formation_uip = TypeFormationUIP.party_end.value
        self.sku.save(update_fields=['type_formation_uip'])
        # Завод с IP тестового клиента — для поиска при синхронизации.
        Factory.objects.create(
            name='Тест-завод', ip_address='127.0.0.1', port_address=8000, is_active=True,
        )
        self.url = '/cz/api/v1/generate-uip/'

    def _post(self, type_value, party=''):
        body = {
            'gtin': self.sku.product.consumer_gtin,
            'production_date': '2026-01-15',
            'mode': 'local',
            'skip_cz': True,
            'type_formation_uip': type_value,
        }
        if party:
            body['party'] = party
        return self.client.post(self.url, body, content_type='application/json')

    def test_party_used_in_number(self):
        """Переданная партия попадает в номер для типов «с партией»."""
        response = self._post(int(self.sku.type_formation_uip), party='7')

        self.assertEqual(response.status_code, 200)
        # party_end: партия '7' добивается до 3 и идёт в конце.
        self.assertTrue(response.json()['number'].endswith('007'))

    def test_mismatch_pushes_sup_type(self):
        with patch(
            'app_factory.services.product_activity_sync.push_product_uip_type',
            return_value=True,
        ) as mock_push:
            response = self._post(TypeFormationUIP.general.value)

        self.assertEqual(response.status_code, 200)
        mock_push.assert_called_once()
        args = mock_push.call_args.args
        self.assertEqual(args[1], self.sku.article)
        self.assertEqual(int(args[2]), int(self.sku.type_formation_uip))

    def test_match_does_not_push(self):
        with patch(
            'app_factory.services.product_activity_sync.push_product_uip_type',
        ) as mock_push:
            response = self._post(int(self.sku.type_formation_uip))

        self.assertEqual(response.status_code, 200)
        mock_push.assert_not_called()

    def test_natura_valid_party_ok(self):
        """НатураПРО: 7 цифр партии → УИП 32 символа."""
        self.sku.type_formation_uip = TypeFormationUIP.natura.value
        self.sku.save(update_fields=['type_formation_uip'])

        response = self._post(int(self.sku.type_formation_uip), party='2635798')

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['number'].endswith('-2635798'))

    def test_natura_short_party_rejected(self):
        """НатураПРО: партия не 7 цифр → УИП не 32 символа → 400."""
        self.sku.type_formation_uip = TypeFormationUIP.natura.value
        self.sku.save(update_fields=['type_formation_uip'])

        response = self._post(int(self.sku.type_formation_uip), party='123')

        self.assertEqual(response.status_code, 400)

    def test_natura_auto_builds_party_from_date(self):
        """НатураПРО (авто): партия не передаётся, строится из даты."""
        self.sku.type_formation_uip = TypeFormationUIP.natura_auto.value
        self.sku.save(update_fields=['type_formation_uip'])

        response = self._post(int(self.sku.type_formation_uip))

        self.assertEqual(response.status_code, 200, response.content.decode())
        number = response.json()['number']
        self.assertEqual(len(number), 32)
        # 15.01.2026: ГГ(26) + ISO-неделя(03) + день недели(4) + «00».
        self.assertTrue(number.endswith('-2603400'))

    def test_natura_01_valid_five_digit_party_ok(self):
        self.sku.type_formation_uip = TypeFormationUIP.natura_01.value
        self.sku.save(update_fields=['type_formation_uip'])

        response = self._post(int(self.sku.type_formation_uip), party='26357')

        self.assertEqual(response.status_code, 200, response.content.decode())
        number = response.json()['number']
        self.assertEqual(len(number), 32)
        self.assertTrue(number.endswith('-2635701'))

    def test_natura_02_valid_five_digit_party_ok(self):
        self.sku.type_formation_uip = TypeFormationUIP.natura_02.value
        self.sku.save(update_fields=['type_formation_uip'])

        response = self._post(int(self.sku.type_formation_uip), party='26357')

        self.assertEqual(response.status_code, 200, response.content.decode())
        number = response.json()['number']
        self.assertEqual(len(number), 32)
        self.assertTrue(number.endswith('-2635702'))

    def test_natura_variant_short_party_rejected(self):
        self.sku.type_formation_uip = TypeFormationUIP.natura_01.value
        self.sku.save(update_fields=['type_formation_uip'])

        response = self._post(int(self.sku.type_formation_uip), party='1234')

        self.assertEqual(response.status_code, 400)
        self.assertIn('5–8 цифр', response.json()['message'])


class GenerateUipByTypeEndpointTests(TestCase):
    """generate-uip-by-type: тип действует на один запрос и не меняет SKU."""

    def setUp(self):
        self.sku = _create_sku()
        self.sku.type_formation_uip = TypeFormationUIP.party_end.value
        self.sku.save(update_fields=['type_formation_uip'])
        self.url = '/cz/api/v1/generate-uip-by-type/'

    def _post(self, type_value, party='', **extra):
        body = {
            'gtin': self.sku.product.consumer_gtin,
            'article': self.sku.article,
            'production_date': '2026-01-15',
            'mode': 'local',
            'skip_cz': True,
        }
        if type_value is not None:
            body['type_formation_uip'] = type_value
        if party:
            body['party'] = party
        body.update(extra)
        return self.client.post(
            self.url, body, content_type='application/json',
        )

    def test_generates_by_requested_type_and_keeps_sku_type(self):
        """«НатураПРО» по запросу, тип SKU остаётся «партия в конце»."""
        with patch(
            'app_factory.services.product_activity_sync.push_product_uip_type',
        ) as mock_push:
            response = self._post(TypeFormationUIP.natura.value, party='2635798')

        self.assertEqual(response.status_code, 200, response.content.decode())
        data = response.json()
        self.assertTrue(data['number'].endswith('-2635798'))
        self.assertEqual(
            data['type_formation_uip'], TypeFormationUIP.natura.value,
        )
        self.assertEqual(
            data['sku_type_formation_uip'],
            TypeFormationUIP.party_end.value,
        )
        self.sku.refresh_from_db()
        self.assertEqual(
            self.sku.type_formation_uip,
            TypeFormationUIP.party_end.value,
        )
        mock_push.assert_not_called()
        self.assertTrue(UIP.objects.filter(number=data['number']).exists())

    def test_accepts_extra_sku_code_from_molvest(self):
        """Лишнее поле sku_code (совместимость со старым клиентом) не мешает."""
        response = self._post(
            TypeFormationUIP.general.value,
            sku_code=self.sku.article,
        )

        self.assertEqual(response.status_code, 200, response.content.decode())
        self.assertFalse(response.json()['is_error'])

    def test_type_is_required(self):
        response = self._post(None)

        self.assertEqual(response.status_code, 400)
        self.assertIn('type_formation_uip', response.json()['message_error'])

    def test_unknown_type_is_rejected(self):
        response = self._post(99)

        self.assertEqual(response.status_code, 400)

    def test_short_natura_party_returns_400(self):
        response = self._post(TypeFormationUIP.natura.value, party='123')

        self.assertEqual(response.status_code, 400)
        self.assertTrue(response.json()['is_error'])

    def test_natura_variant_long_party_with_g_uses_first_five_digits(self):
        """Молвест передаёт 5–8 цифр + g; в УИП идут первые 5 + суффикс."""
        for party, suffix in (
            ('2651106g', '2651102'),
            ('25510001g', '2551002'),
            ('26357g', '2635702'),
        ):
            with self.subTest(party=party):
                response = self._post(
                    TypeFormationUIP.natura_02.value, party=party,
                )
                self.assertEqual(
                    response.status_code, 200, response.content.decode(),
                )
                number = response.json()['number']
                self.assertEqual(len(number), 32)
                self.assertTrue(number.endswith('-' + suffix), number)

    def test_cz_mode_is_rejected(self):
        """Тип применяется только к локальному формату, mode=cz не поддержан."""
        response = self._post(TypeFormationUIP.general.value, mode='cz')

        self.assertEqual(response.status_code, 400)
        self.assertIn('mode=local', response.json()['message'])

    def test_unknown_product_returns_404(self):
        response = self.client.post(
            self.url,
            {
                'article': 'NOPE-404',
                'production_date': '2026-01-15',
                'mode': 'local',
                'skip_cz': True,
                'type_formation_uip': TypeFormationUIP.general.value,
            },
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 404)


class GenerateUipSetTests(TestCase):
    """Внешний generate-uip поддерживает набор: GTIN из НК, SKU из 1С."""

    def setUp(self):
        self.nk = NationalCatalogProduct.objects.create(
            good_id=700101,
            gtin='04601751030566',
            name='Набор ассорти',
            card_state=CardStateChoices.PUBLISHED,
            state_condition=StateConditionChoices.READY_ORDER_KM,
            product_group='milk',
            raw_data={'is_set': True, 'set_gtins': []},
        )
        self.product = Product.objects.create(
            group=ProductGroupChoices.MILK,
            name='Набор ассорти',
            shelf_life_in_days=25,
            item_condition=StateConditionChoices.READY_ORDER_KM,
            card_status=CardStateChoices.PUBLISHED,
            national_product=self.nk,
        )
        self.url = '/cz/api/v1/generate-uip/'

    def test_generate_creates_set_sku_and_uip(self):
        response = self.client.post(
            self.url,
            {
                'article': 'SET-1',
                'gtin': self.nk.gtin,
                'production_date': '2026-12-01',
                'mode': 'local',
                'skip_cz': True,
                'type_formation_uip': TypeFormationUIP.party_end.value,
                'party': '7',
            },
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200, response.content.decode())
        sku = ProductSKU.objects.get(article='SET-1')
        self.assertEqual(str(sku.product_id), str(self.product.id))
        self.assertEqual(
            sku.type_formation_uip, TypeFormationUIP.party_end.value,
        )
        number = response.json()['number']
        self.assertTrue(number.startswith('04601751030566'))
        self.assertTrue(number.endswith('007'))
        self.assertTrue(UIP.objects.filter(number=number, product_sku=sku).exists())


class GenerateUipInactiveProductTests(TestCase):
    """Внешний generate-uip активирует неактивный продукт и создаёт УИП."""

    def setUp(self):
        self.sku = _create_sku()
        self.sku.is_active = False
        self.sku.save(update_fields=['is_active'])
        self.sku.product.is_active = False
        self.sku.product.save(update_fields=['is_active'])
        self.url = '/cz/api/v1/generate-uip/'

    def _post(self, body):
        return self.client.post(
            self.url, body, content_type='application/json',
        )

    def test_inactive_product_activated_and_uip_created(self):
        response = self._post({
            'gtin': self.sku.product.consumer_gtin,
            'production_date': '2026-01-15',
            'mode': 'local',
            'skip_cz': True,
        })

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['is_error'])
        self.sku.refresh_from_db()
        self.sku.product.refresh_from_db()
        self.assertTrue(self.sku.is_active)
        self.assertTrue(self.sku.product.is_active)
        self.assertTrue(
            UIP.objects.filter(number=response.json()['number']).exists()
        )

    def test_unknown_product_still_404(self):
        response = self._post({
            'article': 'НЕСУЩЕСТВУЮЩИЙ',
            'production_date': '2026-01-15',
            'mode': 'local',
            'skip_cz': True,
        })

        self.assertEqual(response.status_code, 404)


class CheckUipNumberEndpointTests(TestCase):
    """GET /cz/uip/check-number/ — проверка номера в СУП и ЧЗ."""

    def setUp(self):
        self.sku = _create_sku()
        self.url = '/cz/uip/check-number/'
        self.admin = User.objects.create_superuser(
            username='admin', password='pass', email='a@a.a'
        )
        self.number = '04601751026019260101500320000000'

    def test_in_sup(self):
        self.client.force_login(self.admin)
        UIP.objects.create(
            product_sku=self.sku, number=self.number,
            status=PartyStatusChoices.RESERVED_LOCAL,
        )
        with patch(
            'app_cz.views.get_all_reserved_parties',
            return_value={'is_error': False, 'lst_party_number_info': []},
        ):
            response = self.client.get(self.url, {'number': self.number})
        data = response.json()
        self.assertTrue(data['in_sup'])
        self.assertFalse(data['in_cz'])

    def test_in_cz(self):
        self.client.force_login(self.admin)
        with patch(
            'app_cz.views.get_all_reserved_parties',
            return_value={
                'is_error': False,
                'lst_party_number_info': [{'partyNumber': self.number}],
            },
        ):
            response = self.client.get(
                self.url, {'number': self.number, 'check_cz': '1'},
            )
        data = response.json()
        self.assertFalse(data['in_sup'])
        self.assertTrue(data['in_cz'])

    def test_local_check_does_not_call_cz(self):
        self.client.force_login(self.admin)
        with patch('app_cz.views.get_all_reserved_parties') as mock_cz:
            response = self.client.get(self.url, {'number': self.number})
        data = response.json()
        self.assertFalse(data['in_sup'])
        self.assertFalse(data['in_cz'])
        mock_cz.assert_not_called()

    def test_cz_unavailable_does_not_crash(self):
        self.client.force_login(self.admin)
        with patch(
            'app_cz.views.get_all_reserved_parties',
            side_effect=RuntimeError('нет связи с сервисом подписей'),
        ):
            response = self.client.get(
                self.url, {'number': self.number, 'check_cz': '1'},
            )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertFalse(data['in_cz'])
        self.assertTrue(data['cz_unavailable'])


class ReportUipEndpointTests(TestCase):
    """Пункт 4: кнопка/эндпоинт отправки отчёта о нанесении."""

    def setUp(self):
        self.sku = _create_sku()
        self.uip = UIP.objects.create(
            product_sku=self.sku,
            number='04601751026019260101500320000000',
            status=PartyStatusChoices.RESERVED_LOCAL,
        )
        self.url = '/cz/api/report-uip/'

    def _login(self, superuser=True):
        user = User.objects.create_superuser(
            username='admin', password='pass', email='a@a.a'
        )
        self.client.force_login(user)
        return user

    def test_requires_admin(self):
        response = self.client.post(
            self.url, data={'uip_id': str(self.uip.id)},
            content_type='application/json',
        )
        self.assertIn(response.status_code, (401, 403))

    def test_no_task_returns_400(self):
        self._login()
        response = self.client.post(
            self.url, data={'uip_id': str(self.uip.id)},
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)

    def test_successful_report_registers_uip(self):
        self._login()
        ProductionParty.objects.create(
            uip=self.uip, production_party='1', external_number_task='task-1',
            expiration_datetime=timezone.now(),
        )
        self.uip.production_date = date(2026, 1, 15)
        self.uip.save(update_fields=['production_date'])

        with patch(
            'app_cz.services.reserve_monitor.send_application_report',
            return_value={'has_error': False, 'status_close': True, 'responses': []},
        ), patch(
            'app_cz.services.reserve_monitor._fetch_code_for_task',
            return_value='010460175102601921CODE0001',
        ), patch(
            'app_cz.services.party_service.get_reserved_party_numbers',
            return_value=set(),
        ):
            response = self.client.post(
                self.url, data={'uip_id': str(self.uip.id)},
                content_type='application/json',
            )

        self.assertEqual(response.status_code, 200)
        self.uip.refresh_from_db()
        self.assertEqual(self.uip.status, PartyStatusChoices.REGISTERED)


class RegisterUipMarkingDateTests(TestCase):
    """Дата маркировки в отчёте не может быть в будущем (min(production_date, today))."""

    def setUp(self):
        self.sku = _create_sku()
        self.uip = UIP.objects.create(
            product_sku=self.sku,
            number='04601751026019260101500320000000',
            status=PartyStatusChoices.RESERVED_LOCAL,
        )
        ProductionParty.objects.create(
            uip=self.uip, production_party='1', external_number_task='task-1',
        )

    def _register(self, production_date):
        from app_cz.services.reserve_monitor import register_uip

        self.uip.production_date = production_date
        self.uip.save(update_fields=['production_date'])
        with patch(
            'app_cz.services.reserve_monitor.send_application_report',
            return_value={'has_error': False, 'status_close': True, 'responses': []},
        ) as mock_report, patch(
            'app_cz.services.reserve_monitor._fetch_code_for_task',
            return_value='010460175102601921CODE0001',
        ), patch(
            'app_cz.services.party_service.get_reserved_party_numbers',
            return_value=set(),
        ):
            register_uip(self.uip)
        return mock_report.call_args.kwargs

    def test_future_production_date_clamped_to_today(self):
        future = timezone.now().date() + timedelta(days=5)
        kwargs = self._register(future)
        self.assertEqual(kwargs['marking_date'], timezone.now().date().isoformat())
        # Срок годности задания нет → fallback = ограниченная дата.
        self.assertEqual(kwargs['exp_date'], timezone.now().date().isoformat())

    def test_past_production_date_kept(self):
        past = timezone.now().date() - timedelta(days=5)
        kwargs = self._register(past)
        self.assertEqual(kwargs['marking_date'], past.isoformat())


class RegisterUipReserveConfirmationTests(TestCase):
    """registered ставится только если номер ушёл из резерва ЧЗ (≤ 30 дней)."""

    NUMBER = '04601751026019260101500320000000'

    def setUp(self):
        self.sku = _create_sku()
        self.uip = UIP.objects.create(
            product_sku=self.sku,
            number=self.NUMBER,
            status=PartyStatusChoices.RESERVED_LOCAL,
            reservation_date=timezone.now().date(),
            production_date=timezone.now().date(),
        )
        ProductionParty.objects.create(
            uip=self.uip, production_party='1', external_number_task='task-1',
        )

    def _register(self, reserved_numbers):
        from app_cz.services.reserve_monitor import register_uip

        with patch(
            'app_cz.services.reserve_monitor.send_application_report',
            return_value={'has_error': False, 'status_close': True, 'responses': []},
        ), patch(
            'app_cz.services.reserve_monitor._fetch_code_for_task',
            return_value='010460175102601921CODE0001',
        ), patch(
            'app_cz.services.party_service.get_reserved_party_numbers',
            return_value=reserved_numbers,
        ):
            return register_uip(self.uip)

    def test_registered_when_left_reserve_in_30_days(self):
        result = self._register(set())

        self.assertTrue(result['registered'])
        self.uip.refresh_from_db()
        self.assertEqual(self.uip.status, PartyStatusChoices.REGISTERED)
        self.assertEqual(
            self.uip.registration_code, '010460175102601921CODE0001',
        )

    def test_not_registered_when_still_reserved(self):
        result = self._register({self.NUMBER})

        self.assertFalse(result['registered'])
        self.assertIn('остаётся в списке резерва', result['reason'])
        self.uip.refresh_from_db()
        self.assertEqual(self.uip.status, PartyStatusChoices.RESERVED_LOCAL)

    def test_not_registered_when_reserve_list_unavailable(self):
        result = self._register(None)

        self.assertFalse(result['registered'])
        self.assertIn('недоступен', result['reason'])
        self.uip.refresh_from_db()
        self.assertEqual(self.uip.status, PartyStatusChoices.RESERVED_LOCAL)

    def test_not_registered_when_burned_after_30_days(self):
        self.uip.reservation_date = timezone.now().date() - timedelta(days=31)
        self.uip.save(update_fields=['reservation_date'])

        result = self._register(set())

        self.assertFalse(result['registered'])
        self.assertIn('сгорел', result['reason'])
        self.uip.refresh_from_db()
        self.assertEqual(self.uip.status, PartyStatusChoices.RESERVED_LOCAL)


class ReleaseUipCodeSourceTests(TestCase):
    """Аварийное снятие с резерва: 1 код = 1 УИП, локальные коды в приоритете."""

    NUMBER = '04601751026019260101500320000000'

    def setUp(self):
        self.sku = _create_sku()
        self.packaging = self.sku.product.packagings.first()
        self.uip = UIP.objects.create(
            product_sku=self.sku,
            number=self.NUMBER,
            status=PartyStatusChoices.RESERVED_LOCAL,
            reservation_date=timezone.now().date(),
            production_date=timezone.now().date(),
        )
        self.party = ProductionParty.objects.create(
            uip=self.uip,
            production_party='1',
            external_number_task='task-1',
            expiration_datetime=timezone.now(),
        )

    def _release(self, gtin_code='GTINCODE', task_code='TASKCODE'):
        from app_cz.services import reserve_monitor

        with patch.object(
            reserve_monitor, 'send_application_report',
            return_value={'has_error': False},
        ) as report, patch.object(
            reserve_monitor, '_fetch_code_by_gtin', return_value=gtin_code,
        ) as gtin, patch.object(
            reserve_monitor, '_fetch_code_for_task', return_value=task_code,
        ) as task, patch(
            'app_cz.services.party_service.get_reserved_party_numbers',
            return_value=set(),
        ):
            result = reserve_monitor._release_uip(self.uip)

        return result, report, gtin, task

    def test_uses_local_task_code_before_factory(self):
        CISCode.objects.create(
            production_party=self.party,
            product_packaging=self.packaging,
            code='010460175102601921LOCAL001',
            level=PackagingLevelChoices.UNIT,
            production_status=ProductionCodeStatusChoices.PENDING,
        )

        result, report, gtin, task = self._release()

        self.assertTrue(result['released'])
        self.assertEqual(
            report.call_args.kwargs['sntins'],
            ['010460175102601921LOCAL001'],
        )
        task.assert_not_called()
        gtin.assert_not_called()

    def test_uses_task_code_when_no_local_codes(self):
        result, report, gtin, task = self._release()

        self.assertTrue(result['released'])
        self.assertEqual(report.call_args.kwargs['sntins'], ['TASKCODE'])
        task.assert_called_once()
        gtin.assert_not_called()

    def test_falls_back_to_general_reserve_without_task_code(self):
        result, report, gtin, task = self._release(task_code=None)

        self.assertTrue(result['released'])
        self.assertEqual(report.call_args.kwargs['sntins'], ['GTINCODE'])
        task.assert_called_once()
        gtin.assert_called_once()

    def test_emergency_release_batch_is_1000(self):
        from app_cz.services import reserve_monitor

        self.assertEqual(reserve_monitor.RELEASE_BATCH_SIZE, 1000)


class ReleaseObsoleteReservedUipsTests(TestCase):
    """Массовое снятие: список резерва запрашивается один раз на пакет."""

    NUMBER = '04601751026019260101500320000000'

    def setUp(self):
        self.sku = _create_sku()
        self.uips = []
        for index in (1, 2):
            uip = UIP.objects.create(
                product_sku=self.sku,
                number=f'{self.NUMBER[:-2]}{index:02d}',
                status=PartyStatusChoices.RESERVED_LOCAL,
                # Попадает в порог снятия (за 5 дней до сгорания), но ещё
                # не сгорел: до 30 дней с резервирования остаётся запас.
                reservation_date=timezone.now().date() - timedelta(days=26),
                production_date=timezone.now().date(),
            )
            ProductionParty.objects.create(
                uip=uip,
                production_party=str(index),
                external_number_task=f'task-{index}',
                expiration_datetime=timezone.now(),
            )
            self.uips.append(uip)

    def test_single_reserve_list_request_for_batch(self):
        from app_cz.services import reserve_monitor

        with patch.object(
            reserve_monitor, 'send_application_report',
            return_value={'has_error': False},
        ) as report, patch.object(
            reserve_monitor, '_fetch_code_for_task', return_value='CODE',
        ), patch(
            'app_cz.services.party_service.get_reserved_party_numbers',
            return_value=set(),
        ) as reserved:
            result = reserve_monitor.release_obsolete_reserved_uips(
                max_uips=10,
            )

        self.assertEqual(result['total'], 2)
        self.assertEqual(result['released'], 2)
        self.assertEqual(result['failed'], 0)
        self.assertEqual(report.call_count, 2)
        self.assertEqual(reserved.call_count, 1)
        for uip in self.uips:
            uip.refresh_from_db()
            self.assertEqual(uip.status, PartyStatusChoices.REGISTERED)

    def test_reserve_list_requested_per_chunk(self):
        """Подтверждение идёт чанками — при падении теряется не весь пакет."""
        from app_cz.services import reserve_monitor

        third = UIP.objects.create(
            product_sku=self.sku,
            number=f'{self.NUMBER[:-2]}03',
            status=PartyStatusChoices.RESERVED_LOCAL,
            reservation_date=timezone.now().date() - timedelta(days=26),
            production_date=timezone.now().date(),
        )
        ProductionParty.objects.create(
            uip=third,
            production_party='3',
            external_number_task='task-3',
            expiration_datetime=timezone.now(),
        )

        with patch.object(
            reserve_monitor, 'RELEASE_CONFIRM_CHUNK_SIZE', 2,
        ), patch.object(
            reserve_monitor, 'send_application_report',
            return_value={'has_error': False},
        ), patch.object(
            reserve_monitor, '_fetch_code_for_task', return_value='CODE',
        ), patch(
            'app_cz.services.party_service.get_reserved_party_numbers',
            return_value=set(),
        ) as reserved:
            result = reserve_monitor.release_obsolete_reserved_uips(
                max_uips=10,
            )

        self.assertEqual(result['total'], 3)
        self.assertEqual(result['released'], 3)
        self.assertEqual(reserved.call_count, 2)


class BuildLocalPartyNumberNaturaTests(TestCase):
    """Локальный УИП формата «НатураПРО» (type_formation_uip=4)."""

    def _build(self, gtin, production_date, party):
        from app_cz.services.party_service import build_local_party_number

        return build_local_party_number(
            gtin,
            production_date,
            article='14362',
            party=party,
            type_formation_uip=TypeFormationUIP.natura.value,
        )

    def test_natura_format_matches_spec(self):
        # GTIN(14) + ГГММДД(6) + «0000-» + внутренний номер партии.
        number = self._build('04601751029980', date(2026, 7, 24), '2619520')

        self.assertEqual(number, '046017510299802607240000-2619520')
        self.assertEqual(len(number), 32)
        from app_cz.services.party_service import validate_party_number
        self.assertTrue(validate_party_number(number))

    def test_natura_strips_line_marker_suffix(self):
        # В графе «Партия» может быть маркер линии в конце («2635798g»).
        number = self._build('04601751024831', date(2026, 9, 29), '2635798g')

        self.assertEqual(number, '046017510248312609290000-2635798')

    def test_natura_full_number_from_report(self):
        # Полный номер из обращения: внутренний номер партии идёт в УИП
        # как есть (7 цифр), без авто-добавления год/неделя/день.
        number = self._build('04601751024930', date(2026, 10, 1), '2640501')

        self.assertEqual(number, '046017510249302610010000-2640501')
        self.assertEqual(len(number), 32)


class BuildLocalPartyNumberNaturaVariantTests(TestCase):
    """Локальный УИП «НатураПРО (01)/(02)» (типы 6 и 7)."""

    GTIN = '04601751029980'

    def _build(self, type_value, party, production_date=None):
        from app_cz.services.party_service import build_local_party_number

        return build_local_party_number(
            self.GTIN,
            production_date or date(2026, 7, 24),
            article='14362',
            party=party,
            type_formation_uip=type_value,
        )

    def test_natura_01_format(self):
        number = self._build(TypeFormationUIP.natura_01.value, '26357')

        self.assertEqual(number, '046017510299802607240000-2635701')
        self.assertEqual(len(number), 32)
        from app_cz.services.party_service import validate_party_number
        self.assertTrue(validate_party_number(number))

    def test_natura_02_format(self):
        number = self._build(TypeFormationUIP.natura_02.value, '26357')

        self.assertEqual(number, '046017510299802607240000-2635702')
        self.assertEqual(len(number), 32)

    def test_natura_variant_strips_line_marker_suffix(self):
        self.assertEqual(
            self._build(TypeFormationUIP.natura_01.value, '26357g'),
            '046017510299802607240000-2635701',
        )
        self.assertEqual(
            self._build(TypeFormationUIP.natura_01.value, '25510001g'),
            '046017510299802607240000-2551001',
        )

    def test_natura_variant_long_party_truncated_to_first_five_digits(self):
        for party, expected in (
            ('12345', '046017510299802607240000-1234501'),
            ('123456', '046017510299802607240000-1234501'),
            ('1234567', '046017510299802607240000-1234501'),
            ('12345678', '046017510299802607240000-1234501'),
        ):
            with self.subTest(party=party):
                number = self._build(
                    TypeFormationUIP.natura_01.value, party,
                )
                self.assertEqual(number, expected)
                self.assertEqual(len(number), 32)

    def test_natura_02_party_with_extra_digits_and_g(self):
        """Регрессия: «2651106g» для (02) даёт …-2651102 (как в задании)."""
        from app_cz.services.party_service import build_local_party_number

        number = build_local_party_number(
            '04601751024787',
            date(2026, 12, 15),
            article='91310',
            party='2651106g',
            type_formation_uip=TypeFormationUIP.natura_02.value,
        )

        self.assertEqual(number, '046017510247872612150000-2651102')
        self.assertEqual(len(number), 32)

    def test_natura_variant_requires_five_to_eight_digits(self):
        for party in ('2635', '123456789', '', 'g26357'):
            with self.subTest(party=party):
                self.assertEqual(
                    self._build(TypeFormationUIP.natura_01.value, party),
                    '',
                )

    def test_natura_variant_rejects_wrong_total_length(self):
        # Короткий GTIN не даёт 32 символа — номер не формируется.
        from app_cz.services.party_service import build_local_party_number

        number = build_local_party_number(
            '0460175102998',
            date(2026, 7, 24),
            article='14362',
            party='26357',
            type_formation_uip=TypeFormationUIP.natura_01.value,
        )
        self.assertEqual(number, '')


class BuildLocalPartyNumberNaturaAutoTests(TestCase):
    """Локальный УИП «НатураПРО (авто)» (type_formation_uip=5)."""

    GTIN = '04601751029980'

    def _build(self, production_date, party='000'):
        from app_cz.services.party_service import build_local_party_number

        return build_local_party_number(
            self.GTIN,
            production_date,
            article='14362',
            party=party,
            type_formation_uip=TypeFormationUIP.natura_auto.value,
        )

    def test_party_built_from_production_date(self):
        # ГГ(26) + ISO-неделя(30) + день недели(5) + «00».
        number = self._build(date(2026, 7, 24))

        self.assertEqual(number, '046017510299802607240000-2630500')
        self.assertEqual(len(number), 32)
        from app_cz.services.party_service import validate_party_number
        self.assertTrue(validate_party_number(number))

    def test_party_input_ignored(self):
        # Партия не вводится: переданное значение на номер не влияет.
        self.assertEqual(
            self._build(date(2026, 7, 24), party='2619520'),
            '046017510299802607240000-2630500',
        )
        self.assertEqual(
            self._build(date(2026, 7, 24), party=None),
            '046017510299802607240000-2630500',
        )

    def test_calendar_year_at_iso_week_boundary(self):
        # 03.01.2027 — 27 + 53-я ISO-неделя + воскресенье (7) + «00».
        number = self._build(date(2027, 1, 3))

        self.assertEqual(number, '046017510299802701030000-2753700')

    def test_iso_week_at_year_boundary_keeps_calendar_year(self):
        # 01.01.2027 — 53-я ISO-неделя, но ГГ — календарный год (27, не 26).
        number = self._build(date(2027, 1, 1))

        self.assertEqual(number, '046017510299802701010000-2753500')

    def test_december_week_belongs_to_next_iso_year(self):
        # 29.12.2025 — понедельник 1-й ISO-недели, но ГГ календарный (25).
        number = self._build(date(2025, 12, 29))

        self.assertEqual(number, '046017510299802512290000-2501100')

    def test_article_prefix_is_empty(self):
        # Артикула в номере нет — как у «НатураПРО».
        from app_cz.services.party_service import article_prefix_from_local_number

        self.assertEqual(
            article_prefix_from_local_number(self._build(date(2026, 7, 24))),
            '',
        )


class BuildLocalPartyNumberArticleTruncationTests(TestCase):
    """Артикул в локальном УИП обрезается до первых 5 символов."""

    GTIN = '04601751026019'
    PRODUCTION_DATE = date(2026, 1, 15)

    def _build(self, article, type_formation_uip, party='000'):
        from app_cz.services.party_service import build_local_party_number

        return build_local_party_number(
            self.GTIN,
            self.PRODUCTION_DATE,
            article=article,
            party=party,
            type_formation_uip=type_formation_uip,
        )

    def test_general_article_truncated_to_five(self):
        number = self._build('12345-1', TypeFormationUIP.general.value)

        self.assertEqual(number, '04601751026019260115123450000000')
        self.assertNotIn('12345-1', number)

    def test_article_shorter_than_five_kept(self):
        number = self._build('12345', TypeFormationUIP.general.value)

        self.assertEqual(number, '04601751026019260115123450000000')

    def test_party_beginning_article_truncated(self):
        number = self._build(
            '12345-1', TypeFormationUIP.party_beginning.value, party='7',
        )

        self.assertEqual(number, '04601751026019260115123457000000')
        self.assertNotIn('12345-1', number)

    def test_party_end_article_truncated(self):
        number = self._build(
            '12345-1', TypeFormationUIP.party_end.value, party='7',
        )

        self.assertEqual(number, '04601751026019260115123450000007')
        self.assertNotIn('12345-1', number)


class SplitLocalPartyNumberTests(SimpleTestCase):
    """Разбор номера УИП: GTIN(14) + дата(6) + партия(12)."""

    GTIN = '04601751026019'

    def test_parts_are_gtin_date_party(self):
        number = self.GTIN + '260115' + '123450000000'
        parts, legend = party_service.split_local_party_number(number)

        self.assertEqual([p['cls'] for p in parts], ['gtin', 'date', 'party'])
        self.assertEqual(parts[0]['text'], self.GTIN)
        self.assertEqual(parts[1]['text'], '260115')
        self.assertEqual(parts[2]['text'], '123450000000')
        self.assertEqual(''.join(p['text'] for p in parts), number)
        self.assertEqual(legend, 'GTIN(14) + дата ГГММДД(6) + партия(12)')

    def test_cz_alphanumeric_serial_lands_in_party(self):
        number = self.GTIN + '260115' + 'ABCDEF123456'
        parts, _ = party_service.split_local_party_number(number)

        self.assertEqual(parts[2]['cls'], 'party')
        self.assertEqual(parts[2]['text'], 'ABCDEF123456')
        self.assertEqual(''.join(p['text'] for p in parts), number)

    def test_short_number_does_not_break(self):
        number = self.GTIN + '260115' + '1'
        parts, _ = party_service.split_local_party_number(number)

        self.assertEqual(parts[2]['text'], '1')
        self.assertEqual(''.join(p['text'] for p in parts), number)

    def test_empty_number(self):
        parts, legend = party_service.split_local_party_number('')

        self.assertEqual([p['text'] for p in parts], ['', '', ''])
        self.assertIn('партия(12)', legend)


class ReceiveExternalTaskEndpointTests(TestCase):
    """POST /cz/api/tasks/receive/ — 400 только для реальных ошибок."""

    URL = '/cz/api/tasks/receive/'

    def _post(self, payload):
        return self.client.post(
            self.URL, data=payload, content_type='application/json',
        )

    def test_task_without_any_id_is_bad_request(self):
        response = self._post({'status': 'Создано'})

        self.assertEqual(response.status_code, 400)
        self.assertTrue(response.json()['has_error'])

    def test_task_with_only_numeric_id_returns_200_skipped(self):
        # Только что созданное задание: uuid ещё нет, кодов (amount) 0.
        response = self._post({
            'task_id': '12345',
            'status': 'Создано',
            'amount': '',
            'plan_amount': '0',
        })

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['skipped_no_uuid'])

    def test_task_with_uuid_is_created(self):
        uuid_str = '11111111-1111-1111-1111-111111111111'
        response = self._post({'uuid_str': uuid_str, 'status': 'Создано'})

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertFalse(body['has_error'])
        self.assertTrue(body['created'])
        self.assertTrue(
            ProductionParty.objects.filter(
                external_number_task=uuid_str
            ).exists()
        )

    def test_save_error_still_returns_400(self):
        with patch(
            'app_cz.views.receive_external_task',
            return_value={'has_error': True, 'message': 'Ошибка сохранения'},
        ):
            response = self._post({
                'uuid_str': '11111111-1111-1111-1111-111111111111',
                'status': 'Создано',
            })

        self.assertEqual(response.status_code, 400)


class DeletedTaskSyncStatusTests(TestCase):
    """Удалённое задание считается синхронизированным («Ожидают» не висит)."""

    def test_receive_deleted_marks_synced(self):
        result = code_sync.receive_external_task({
            'uuid_str': 'task-deleted-1',
            'status': 'Удалено',
        })

        self.assertFalse(result['has_error'])
        party = ProductionParty.objects.get(external_number_task='task-deleted-1')
        self.assertEqual(party.status, ProductionPartyStatusChoices.DELETED)
        self.assertEqual(
            party.sync_status, ProductionPartySyncStatusChoices.SYNCED,
        )

    def test_receive_work_still_pending(self):
        code_sync.receive_external_task({
            'uuid_str': 'task-work-1',
            'status': 'В работе',
        })

        party = ProductionParty.objects.get(external_number_task='task-work-1')
        self.assertEqual(party.status, ProductionPartyStatusChoices.WORK)
        self.assertEqual(
            party.sync_status, ProductionPartySyncStatusChoices.PENDING,
        )

    def test_sync_all_marks_existing_deleted_synced(self):
        party = ProductionParty.objects.create(
            production_party='1',
            external_number_task='task-deleted-2',
            is_external=True,
            status=ProductionPartyStatusChoices.DELETED,
            sync_status=ProductionPartySyncStatusChoices.PENDING,
        )

        with patch.object(code_sync, 'sync_codes_for_party') as mock_sync:
            code_sync.sync_all_external_tasks()

        party.refresh_from_db()
        self.assertEqual(
            party.sync_status, ProductionPartySyncStatusChoices.SYNCED,
        )
        mock_sync.assert_not_called()


class SyncProgressReportingTests(TestCase):
    """Синхронизация пишет прогресс для окна «Фоновые задачи»."""

    def setUp(self):
        self.factory = Factory.objects.create(
            name='Завод прогресса', ip_address='127.0.0.1', port_address=8020,
        )
        ProductionParty.objects.create(
            production_party='1',
            external_number_task='task-progress-1',
            is_external=True,
            status=ProductionPartyStatusChoices.WORK,
            external_created_at=timezone.now(),
        )

    def test_sync_all_reports_codes_phase(self):
        with patch(
            'app_scheduler.progress.set_task_progress',
        ) as mock_progress, patch.object(
            code_sync, 'sync_codes_for_party',
            return_value={'has_error': False, 'synced_count': 0, 'updated_count': 0},
        ):
            code_sync.sync_all_external_tasks(
                progress_name='sync_external_parties_codes',
            )

        mock_progress.assert_called()
        first = mock_progress.call_args_list[0]
        self.assertEqual(first[0][0], 'sync_external_parties_codes')
        self.assertEqual(first[1]['phase'], 'Синхронизация кодов')
        self.assertEqual(first[1]['total'], 1)

    def test_sync_parties_reports_factory_phase(self):
        with patch(
            'app_scheduler.progress.set_task_progress',
        ) as mock_progress, patch.object(
            code_sync, '_fetch_external_tasks_changed_since', return_value=[],
        ), patch.object(
            code_sync, 'sync_all_external_tasks',
            return_value={'is_error': False, 'message': ''},
        ):
            code_sync.sync_external_parties_and_codes(
                progress_name='sync_external_parties_codes',
            )

        phases = [call[1].get('phase') for call in mock_progress.call_args_list]
        self.assertIn('Выгрузка заданий', phases)

    @override_settings(EXTERNAL_SYNC_TIME_BUDGET_SECONDS=10)
    def test_time_budget_stops_after_current_party(self):
        ProductionParty.objects.create(
            production_party='2',
            external_number_task='task-progress-2',
            is_external=True,
            status=ProductionPartyStatusChoices.WORK,
            external_created_at=timezone.now(),
        )

        with patch.object(
            code_sync, 'monotonic', side_effect=[0, 0, 11],
        ), patch.object(
            code_sync, 'sync_codes_for_party',
            return_value={'has_error': False, 'synced_count': 0, 'updated_count': 0},
        ) as sync_codes:
            result = code_sync.sync_all_external_tasks()

        self.assertEqual(sync_codes.call_count, 1)
        self.assertTrue(result['time_budget_exceeded'])
        self.assertIn('лимиту времени', result['message'])



class TrueApiSessionTokenTests(TestCase):
    """Получение токена TrueAPI: безопасный контракт (без исключений)."""

    def setUp(self):
        from app_cz.models import SUZAccount
        self.account = SUZAccount.objects.create(
            is_active=True,
            certificate_name='Тестовый сертификат',
            serial_number='0123456789ABCDEF',
            inn='7701234567',
            oms_id='oms-1',
            device_name='Устройство',
            connection_identifier='conn-1',
        )

    def _ok_response(self, payload):
        response = Mock()
        response.status_code = 200
        response.json.return_value = payload
        response.text = str(payload)
        return response

    @patch('app_cz.services.suz_client.attached_signed_data',
           return_value=('data', 'SIGNED'))
    @patch('app_cz.services.suz_client.get_true_api_auth_key',
           return_value={'uuid': 'u-1', 'data': 'data'})
    @patch('app_cz.services.suz_client.external_http.post')
    def test_returns_uuid_token_when_united_token(self, mock_post, *_):
        """При unitedToken читаем uuidToken (как в «Молвест.Маркировка»)."""
        from app_cz.services.suz_client import get_true_api_session_token

        mock_post.return_value = self._ok_response({
            'uuidToken': '123e4567-e89b-12d3-a456-426655440000',
        })

        result = get_true_api_session_token()

        self.assertEqual(
            result['token'], '123e4567-e89b-12d3-a456-426655440000',
        )
        self.assertTrue(result['uuid'])

    @patch('app_cz.services.suz_client.attached_signed_data',
           return_value=('data', 'SIGNED'))
    @patch('app_cz.services.suz_client.get_true_api_auth_key',
           return_value={'uuid': 'u-1', 'data': 'data'})
    @patch('app_cz.services.suz_client.external_http.post')
    def test_falls_back_to_token_field(self, mock_post, *_):
        from app_cz.services.suz_client import get_true_api_session_token

        mock_post.return_value = self._ok_response({'token': 'TOKEN-PLAIN'})

        result = get_true_api_session_token()
        self.assertEqual(result['token'], 'TOKEN-PLAIN')

    @patch('app_cz.services.suz_client.attached_signed_data',
           return_value=('data', 'SIGNED'))
    @patch('app_cz.services.suz_client.get_true_api_auth_key',
           return_value={'uuid': 'u-1', 'data': 'data'})
    @patch('app_cz.services.suz_client.external_http.post')
    def test_invalid_uuid_token_not_saved(self, mock_post, *_):
        """Невалидный uuidToken не сохраняем и не подменяем полем token."""
        from app_cz.services.suz_client import get_true_api_session_token

        mock_post.return_value = self._ok_response({
            'uuidToken': 'not-a-uuid',
            'token': 'JWT-TOKEN',
        })

        result = get_true_api_session_token()

        self.assertIsNone(result['token'])
        self.assertIn('UUID', result['message'])
        self.account.refresh_from_db()
        self.assertIsNone(self.account.true_api_token)

    @patch('app_cz.services.suz_client.get_true_api_auth_key',
           side_effect=Exception('Сервис Честного Знака не отвечает'))
    def test_auth_key_error_returns_no_token_not_raise(self, *_):
        """Сбой /auth/key не бросает — возвращает token=None и message."""
        from app_cz.services.suz_client import get_true_api_session_token

        result = get_true_api_session_token()

        self.assertIsNone(result['token'])
        self.assertIn('не отвечает', result['message'])

    @patch('app_cz.services.suz_client.attached_signed_data',
           side_effect=RuntimeError('Сервис подписей недоступен'))
    @patch('app_cz.services.suz_client.get_true_api_auth_key',
           return_value={'uuid': 'u-1', 'data': 'data'})
    def test_sign_error_returns_no_token_not_raise(self, *_):
        from app_cz.services.suz_client import get_true_api_session_token

        result = get_true_api_session_token()

        self.assertIsNone(result['token'])
        self.assertIn('подпис', result['message'].lower())

    @patch('app_cz.services.suz_client.attached_signed_data',
           return_value=('data', 'SIGNED'))
    @patch('app_cz.services.suz_client.get_true_api_auth_key',
           return_value={'uuid': 'u-1', 'data': 'data'})
    @patch('app_cz.services.suz_client.external_http.post')
    def test_http_error_returns_message(self, mock_post, *_):
        from app_cz.services.suz_client import get_true_api_session_token

        response = Mock()
        response.status_code = 401
        response.json.return_value = {'error_message': 'Неверная подпись'}
        response.text = '{"error_message": "Неверная подпись"}'
        mock_post.return_value = response

        result = get_true_api_session_token()

        self.assertIsNone(result['token'])
        self.assertIn('Неверная подпись', result['message'])


class TrueApiClientTokenTests(SimpleTestCase):
    """TrueAPIClient получает токен из общего кэша suz_client."""

    @patch('app_cz.services.true_api_client.get_true_api_session_token',
           return_value={'token': 'UUID-TOKEN', 'message': 'ok'})
    def test_returns_shared_token(self, mock_get):
        from app_cz.services.true_api_client import TrueAPIClient

        self.assertEqual(TrueAPIClient().get_token(), 'UUID-TOKEN')
        mock_get.assert_called_once()

    @patch('app_cz.services.true_api_client.get_true_api_session_token',
           return_value={'token': None, 'message': 'нет токена'})
    def test_raises_without_token(self, mock_get):
        from app_cz.services.true_api_client import TrueAPIClient

        with self.assertRaisesMessage(ValueError, 'нет токена'):
            TrueAPIClient().get_token()


class TrueApiTokenCacheTests(TestCase):
    """Единый UUID-токен кэшируется в SUZAccount и переиспользуется."""

    def setUp(self):
        from app_cz.models import SUZAccount
        self.account = SUZAccount.objects.create(
            is_active=True,
            certificate_name='Тестовый сертификат',
            serial_number='0123456789ABCDEF',
            inn='7701234567',
            oms_id='oms-1',
            device_name='Устройство',
            connection_identifier='conn-1',
        )

    def _ok_response(self, payload):
        response = Mock()
        response.status_code = 200
        response.json.return_value = payload
        response.text = str(payload)
        return response

    def _cache(self, token, expires_delta):
        self.account.true_api_token = token
        self.account.true_api_token_expires_at = (
            timezone.now() + expires_delta
        )
        self.account.save(update_fields=[
            'true_api_token', 'true_api_token_expires_at',
        ])

    @patch('app_cz.services.suz_client.attached_signed_data',
           return_value=('data', 'SIGNED'))
    @patch('app_cz.services.suz_client.get_true_api_auth_key',
           return_value={'uuid': 'u-1', 'data': 'data'})
    @patch('app_cz.services.suz_client.external_http.post')
    def test_reuses_cached_token(self, mock_post, *_):
        from app_cz.services.suz_client import get_true_api_session_token

        token = '123e4567-e89b-12d3-a456-426655440001'
        mock_post.return_value = self._ok_response({'uuidToken': token})

        first = get_true_api_session_token()
        second = get_true_api_session_token()

        self.assertEqual(first['token'], token)
        self.assertEqual(second['token'], token)
        self.assertEqual(mock_post.call_count, 1)
        self.account.refresh_from_db()
        self.assertEqual(self.account.true_api_token, token)
        self.assertIsNotNone(self.account.true_api_token_expires_at)

    @patch('app_cz.services.suz_client.attached_signed_data',
           return_value=('data', 'SIGNED'))
    @patch('app_cz.services.suz_client.get_true_api_auth_key',
           return_value={'uuid': 'u-1', 'data': 'data'})
    @patch('app_cz.services.suz_client.external_http.post')
    def test_expired_token_is_refreshed(self, mock_post, *_):
        from app_cz.services.suz_client import get_true_api_session_token

        new_token = '123e4567-e89b-12d3-a456-426655440001'
        self._cache('OLD', -timedelta(minutes=1))
        mock_post.return_value = self._ok_response({'uuidToken': new_token})

        result = get_true_api_session_token()

        self.assertEqual(result['token'], new_token)
        self.assertEqual(mock_post.call_count, 1)

    @patch('app_cz.services.suz_client.attached_signed_data',
           return_value=('data', 'SIGNED'))
    @patch('app_cz.services.suz_client.get_true_api_auth_key',
           return_value={'uuid': 'u-1', 'data': 'data'})
    @patch('app_cz.services.suz_client.external_http.post')
    def test_force_refresh_ignores_cache(self, mock_post, *_):
        from app_cz.services.suz_client import get_true_api_session_token

        new_token = '123e4567-e89b-12d3-a456-426655440002'
        self._cache('OLD', timedelta(hours=1))
        mock_post.return_value = self._ok_response({'uuidToken': new_token})

        result = get_true_api_session_token(force_refresh=True)

        self.assertEqual(result['token'], new_token)
        self.assertEqual(mock_post.call_count, 1)

    @patch('app_cz.services.suz_client.get_true_api_auth_key',
           side_effect=Exception('нет сети'))
    def test_refresh_failure_uses_still_valid_cached_token(self, *_):
        from app_cz.services.suz_client import get_true_api_session_token

        self._cache('CACHED', timedelta(hours=1))

        result = get_true_api_session_token(force_refresh=True)

        self.assertEqual(result['token'], 'CACHED')
        self.assertIn('кэша', result['message'])

    @patch('app_cz.services.suz_client.attached_signed_data',
           return_value=('data', 'SIGNED'))
    @patch('app_cz.services.suz_client.get_true_api_auth_key',
           return_value={'uuid': 'u-1', 'data': 'data'})
    @patch('app_cz.services.suz_client.external_http.post')
    def test_expire_date_limits_cache_ttl(self, mock_post, *_):
        from app_cz.services.suz_client import get_true_api_session_token

        mock_post.return_value = self._ok_response({
            'uuidToken': '123e4567-e89b-12d3-a456-426655440003',
            'expireDate': '2099-01-01T00:00:00.000Z',
        })

        get_true_api_session_token()

        self.account.refresh_from_db()
        expires = self.account.true_api_token_expires_at
        now = timezone.now()
        if timezone.is_aware(expires):
            expires = timezone.make_naive(
                expires, timezone.get_current_timezone()
            )
        if timezone.is_aware(now):
            now = timezone.make_naive(now, timezone.get_current_timezone())
        # 2099-й ограничен TTL 10 ч, минус запас 30 мин.
        self.assertGreater(expires, now + timedelta(hours=9))
        self.assertLessEqual(expires, now + timedelta(hours=10))

    def test_true_api_client_reuses_cached_token(self):
        from app_cz.services.true_api_client import TrueAPIClient

        cached = '123e4567-e89b-12d3-a456-426655440002'
        self._cache(cached, timedelta(hours=1))

        with patch(
            'app_cz.services.suz_client.external_http.get'
        ) as mock_get, patch(
            'app_cz.services.suz_client.external_http.post'
        ) as mock_post:
            self.assertEqual(TrueAPIClient().get_token(), cached)

        mock_get.assert_not_called()
        mock_post.assert_not_called()


class AppliedCodesSingleTokenTests(SimpleTestCase):
    """Один токен на весь прогон _applied_codes, а не на группу."""

    @patch('app_cz.services.code_status.get_cises_statuses', return_value={})
    @patch('app_cz.services.suz_client.get_true_api_session_token',
           return_value={'token': 'UUID'})
    def test_fetches_token_once_for_all_groups(self, mock_token, mock_statuses):
        from app_cz.services.desync_resolution import _applied_codes

        def _uip(uip_id, group):
            return Mock(
                product_sku_id=uip_id,
                product_sku=Mock(product=Mock(group=group)),
            )

        _applied_codes(
            {'a': ['1'], 'b': ['2'], 'c': ['3']},
            {
                'a': _uip('a', 'milk'),
                'b': _uip('b', 'milk'),
                'c': _uip('c', 'water'),
            },
        )

        self.assertEqual(mock_token.call_count, 1)
        self.assertEqual(mock_statuses.call_count, 2)
        for call in mock_statuses.call_args_list:
            self.assertEqual(call.kwargs['token'], 'UUID')


class ReservePartiesTokenFailureTests(TestCase):
    """Резерв партий не падает 500 при сбое получения токена TrueAPI."""

    def test_reserve_returns_error_dict_on_token_failure(self):
        with patch.object(
            party_service,
            'get_true_api_session_token',
            return_value={'uuid': None, 'token': None,
                          'message': 'Сервис ЧЗ не отвечает'},
        ):
            result = party_service.reserve_parties_honest_sign(
                product_group='milk',
                party_numbers=['046017510249302610010000-2640501'],
            )

        self.assertTrue(result['is_error'])
        self.assertIn('Сервис ЧЗ не отвечает', result['message_error'])



class CzErrorMessagesTests(TestCase):
    """Ошибки ЧЗ/TrueAPI должны быть информативными (HTTP + тело/поля)."""

    PARTY = '04601751028990261011134240000000'

    def _resp(self, status_code, body=None, raw=None):
        resp = Mock()
        resp.status_code = status_code
        if body is None:
            resp.json.side_effect = ValueError
        else:
            resp.json.return_value = body
        resp.text = (
            raw if raw is not None
            else json.dumps(body or {}, ensure_ascii=False)
        )
        return resp

    def test_reserve_error_includes_http_status_and_fields(self):
        resp = self._resp(400, {
            'error_message': 'Ошибка при выполнении запроса',
            'code': 400,
        })
        with patch.object(
            party_service, 'get_true_api_session_token',
            return_value={'token': 't'},
        ), patch(
            'app_cz.services.party_service.external_http.post',
            return_value=resp,
        ):
            result = party_service.reserve_parties_honest_sign(
                product_group='milk', party_numbers=[self.PARTY],
            )

        self.assertTrue(result['is_error'])
        self.assertEqual(result['http_status'], 400)
        self.assertIn('HTTP 400', result['message_error'])
        self.assertIn('Ошибка при выполнении запроса', result['message_error'])
        self.assertIn('код 400', result['message_error'])

    def test_reserve_error_uses_raw_body_when_no_fields(self):
        resp = self._resp(502, None, raw='Bad gateway from proxy')
        with patch.object(
            party_service, 'get_true_api_session_token',
            return_value={'token': 't'},
        ), patch(
            'app_cz.services.party_service.external_http.post',
            return_value=resp,
        ):
            result = party_service.reserve_parties_honest_sign(
                product_group='milk', party_numbers=[self.PARTY],
            )

        self.assertIn('HTTP 502', result['message_error'])
        self.assertIn('Bad gateway from proxy', result['message_error'])

    def test_reserve_error_is_logged_with_response_and_numbers(self):
        from django.core.cache import cache
        from app_event.models import EventLog

        cache.clear()
        resp = self._resp(
            500, {'error_message': 'Internal error'}, raw='boom-500',
        )
        with patch.object(
            party_service, 'get_true_api_session_token',
            return_value={'token': 't'},
        ), patch(
            'app_cz.services.party_service.external_http.post',
            return_value=resp,
        ):
            party_service.reserve_parties_honest_sign(
                product_group='milk', party_numbers=[self.PARTY],
            )

        event = EventLog.objects.filter(
            module='cz', level='error',
        ).latest('created_at')
        self.assertIn('Internal error', event.message)
        self.assertEqual(event.metadata['http_status'], 500)
        self.assertEqual(event.metadata['product_group'], 'milk')
        self.assertEqual(event.metadata['party_numbers'], [self.PARTY])
        self.assertEqual(event.metadata['party_count'], 1)
        self.assertIn('boom-500', event.metadata['response'])

    def test_pg_json_error_is_validation(self):
        resp = self._resp(400, {
            'error_message': (
                'Некорректный JSON. Данные ошибки: '
                'ReservationRequest["pg"]'
            ),
        })
        with patch.object(
            party_service, 'get_true_api_session_token',
            return_value={'token': 't'},
        ), patch(
            'app_cz.services.party_service.external_http.post',
            return_value=resp,
        ):
            result = party_service.reserve_parties_honest_sign(
                product_group='milk', party_numbers=[self.PARTY],
            )

        self.assertEqual(result['error_kind'], 'validation')
        self.assertIn('ReservationRequest', result['message_error'])

    def test_token_failure_is_marked_and_has_hint(self):
        with patch.object(
            party_service, 'get_true_api_session_token',
            return_value={
                'token': None,
                'message': 'HTTP 400: Ошибка при выполнении запроса',
            },
        ):
            result = party_service.reserve_parties_honest_sign(
                product_group='milk', party_numbers=[self.PARTY],
            )

        self.assertEqual(result['error_kind'], 'token')
        self.assertIn('HTTP 400', result['message_error'])
        self.assertIn('Проверьте активную учётную запись', result['message_error'])

    def test_generate_uip_reports_token_failure_separately(self):
        sku = _create_sku()
        with patch.object(
            party_service, 'get_true_api_session_token',
            return_value={
                'token': None,
                'message': 'HTTP 400: Ошибка при выполнении запроса',
            },
        ):
            result = party_service.generate_uip(
                sku, date(2026, 1, 1), 'local', skip_cz=False,
            )

        self.assertTrue(result['is_error'])
        self.assertIn('Не удалось получить токен СУЗ', result['message'])
        self.assertNotIn('ЧЗ отклонил резервирование', result['message'])
        self.assertIn('Проверьте активную учётную запись', result['message'])


class TrueApiErrorExtractionTests(SimpleTestCase):
    """_extract_true_api_error: поля description/code и фрагмент тела."""

    def test_description_and_code(self):
        from app_cz.services.suz_client import _extract_true_api_error

        response = Mock(
            status_code=400,
            text='{"description": "Некорректный запрос", "code": 400}',
        )
        response.json.return_value = {
            'description': 'Некорректный запрос', 'code': 400,
        }

        message = _extract_true_api_error(response)

        self.assertIn('HTTP 400', message)
        self.assertIn('Некорректный запрос', message)
        self.assertIn('код 400', message)

    def test_raw_body_fallback(self):
        from app_cz.services.suz_client import _extract_true_api_error

        response = Mock(status_code=502, text='Bad gateway')
        response.json.side_effect = ValueError

        message = _extract_true_api_error(response)

        self.assertIn('HTTP 502', message)
        self.assertIn('Bad gateway', message)


class ReserveProductGroupValidationTests(TestCase):
    """ЧЗ не принимает пустую/невыбранную товарную группу (pg)."""

    PARTY = '04601751028990261011134240000000'

    def test_missing_group_is_rejected_locally(self):
        result = party_service.reserve_parties_honest_sign(
            product_group='null', party_numbers=[self.PARTY],
        )

        self.assertTrue(result['is_error'])
        self.assertEqual(result['error_kind'], 'validation')
        self.assertIn('товарн', result['message_error'])

    def test_empty_group_is_rejected_locally(self):
        result = party_service.reserve_parties_honest_sign(
            product_group=None, party_numbers=[self.PARTY],
        )

        self.assertTrue(result['is_error'])
        self.assertEqual(result['error_kind'], 'validation')


class ReservePartiesDuplicatesTests(TestCase):
    """ЧЗ отклоняет весь батч при дубликатах — повторяем с остатком."""

    def _resp(self, status_code, payload):
        resp = Mock()
        resp.status_code = status_code
        resp.json.return_value = payload
        resp.text = json.dumps(payload, ensure_ascii=False)
        return resp

    def test_duplicates_dropped_and_retried(self):
        dup = '04601751028990261011134240000000'
        ok = '04601751028990261012134240000000'
        first = self._resp(400, {
            'errorMessage': 'В списке партий содержатся дубликаты',
            'errorResult': {'partyNumber': [dup]},
        })
        second = self._resp(200, {'partyNumberInfo': [{'partyNumber': ok}]})

        with patch.object(
            party_service, 'get_true_api_session_token',
            return_value={'uuid': 'u', 'token': 't'},
        ), patch(
            'app_cz.services.party_service.external_http.post',
            side_effect=[first, second],
        ) as mock_post:
            result = party_service.reserve_parties_honest_sign(
                product_group='milk', party_numbers=[dup, ok],
            )

        self.assertFalse(result['is_error'])
        self.assertEqual(mock_post.call_count, 2)
        second_body = json.loads(mock_post.call_args_list[1].kwargs['data'])
        self.assertEqual(second_body['partyNumber'], [ok])
        self.assertEqual(result['already_reserved'], [dup])

    def test_all_duplicates_returns_success(self):
        dup = '04601751028990261011134240000000'
        resp = self._resp(400, {
            'errorMessage': 'В списке партий содержатся дубликаты',
            'errorResult': {'partyNumber': [dup]},
        })

        with patch.object(
            party_service, 'get_true_api_session_token',
            return_value={'uuid': 'u', 'token': 't'},
        ), patch(
            'app_cz.services.party_service.external_http.post',
            return_value=resp,
        ):
            result = party_service.reserve_parties_honest_sign(
                product_group='milk', party_numbers=[dup],
            )

        self.assertFalse(result['is_error'])
        self.assertEqual(result['already_reserved'], [dup])


class CodeSyncFilterTests(TestCase):
    """Синхронизация кодов: активные в окне и завершённые задания."""

    def setUp(self):
        from app_factory.models import Line, Workshop

        self.factory = Factory.objects.create(
            name='Завод фильтра', ip_address='127.0.0.1', port_address=8030,
        )
        workshop = Workshop.objects.create(factory=self.factory, name='Цех')
        self.line = Line.objects.create(workshop=workshop, name='Линия')
        self.packaging = _create_sku().product.packagings.first()

    def _party(self, number, status, created, **kwargs):
        return ProductionParty.objects.create(
            line=self.line,
            production_party=number,
            external_number_task=number,
            is_external=True,
            status=status,
            external_created_at=created,
            **kwargs,
        )

    def _code(self, party, code):
        CISCode.objects.create(
            production_party=party,
            product_packaging=self.packaging,
            code=code,
            level=PackagingLevelChoices.UNIT,
        )

    def _synced_numbers(self):
        synced = []

        def _fake(party):
            synced.append(party.external_number_task)
            return {'has_error': False, 'synced_count': 0, 'updated_count': 0}

        with patch.object(code_sync, 'sync_codes_for_party', side_effect=_fake):
            code_sync.sync_all_external_tasks()
        return synced

    def test_work_closed_and_completed_recent(self):
        now = timezone.now()
        self._party('work', ProductionPartyStatusChoices.WORK, now)
        self._party('closed', ProductionPartyStatusChoices.CLOSED, now)
        self._party('created', ProductionPartyStatusChoices.CREATED, now)
        self._party('completed', ProductionPartyStatusChoices.COMPLETED, now)

        synced = self._synced_numbers()

        self.assertIn('work', synced)
        self.assertIn('closed', synced)
        self.assertIn('completed', synced)
        self.assertNotIn('created', synced)

    def test_old_work_tasks_excluded(self):
        from datetime import timedelta as _td
        now = timezone.now()
        self._party('today', ProductionPartyStatusChoices.WORK, now)
        self._party('d3', ProductionPartyStatusChoices.WORK, now - _td(days=3))
        self._party('d4', ProductionPartyStatusChoices.WORK, now - _td(days=4))

        synced = self._synced_numbers()

        self.assertIn('today', synced)
        self.assertIn('d3', synced)
        self.assertNotIn('d4', synced)

    def test_old_completed_pending_included(self):
        """Завершённое задание в «Ожидают» добирается без окна 3 дня."""
        from datetime import timedelta as _td
        old = timezone.now() - _td(days=10)
        self._party(
            'completed-pending', ProductionPartyStatusChoices.COMPLETED, old,
            sync_status=ProductionPartySyncStatusChoices.PENDING,
        )

        self.assertIn('completed-pending', self._synced_numbers())

    def test_old_completed_error_retried(self):
        """Завершённое задание с ошибкой синхронизации повторяется."""
        from datetime import timedelta as _td
        old = timezone.now() - _td(days=10)
        self._party(
            'completed-error', ProductionPartyStatusChoices.COMPLETED, old,
            sync_status=ProductionPartySyncStatusChoices.ERROR,
            last_sync_at=timezone.now(),
        )

        self.assertIn('completed-error', self._synced_numbers())

    def test_old_completed_without_codes_backfilled(self):
        """Ранее «синхронизированное» завершённое задание без кодов добирается."""
        from datetime import timedelta as _td
        old = timezone.now() - _td(days=10)
        self._party(
            'no-codes', ProductionPartyStatusChoices.COMPLETED, old,
            sync_status=ProductionPartySyncStatusChoices.SYNCED,
        )
        self._party(
            'empty-synced', ProductionPartyStatusChoices.COMPLETED, old,
            sync_status=ProductionPartySyncStatusChoices.SYNCED,
            last_sync_at=timezone.now(),
        )
        with_codes = self._party(
            'with-codes', ProductionPartyStatusChoices.COMPLETED, old,
            sync_status=ProductionPartySyncStatusChoices.SYNCED,
        )
        self._code(with_codes, '010460175102601921CODE0001')
        too_old = timezone.now() - _td(days=40)
        self._party(
            'too-old', ProductionPartyStatusChoices.COMPLETED, too_old,
            sync_status=ProductionPartySyncStatusChoices.SYNCED,
        )

        synced = self._synced_numbers()

        self.assertIn('no-codes', synced)
        self.assertNotIn('empty-synced', synced)
        self.assertNotIn('with-codes', synced)
        self.assertNotIn('too-old', synced)

    def test_ineligible_tasks_not_left_pending(self):
        """Необрабатываемые задания не остаются в «Ожидают синхронизации»."""
        from datetime import timedelta as _td
        now = timezone.now()
        work = self._party('work-p', ProductionPartyStatusChoices.WORK, now)
        created = self._party('created-p', ProductionPartyStatusChoices.CREATED, now)
        completed = self._party(
            'completed-p', ProductionPartyStatusChoices.COMPLETED, now,
        )
        old = self._party(
            'old-p', ProductionPartyStatusChoices.WORK, now - _td(days=5),
        )

        self._synced_numbers()

        for party in (created, old):
            party.refresh_from_db()
            self.assertEqual(
                party.sync_status, ProductionPartySyncStatusChoices.SYNCED,
            )
        # Обрабатываемые задания остаются PENDING до реальной синхронизации
        # (в тесте sync замокан и статус не проставляет).
        for party in (work, completed):
            party.refresh_from_db()
            self.assertEqual(
                party.sync_status, ProductionPartySyncStatusChoices.PENDING,
            )

    def test_receive_maps_datetime_create(self):
        code_sync.receive_external_task({
            'uuid_str': 'task-dt-1',
            'status': 'В работе',
            'datetime_create': '2026-10-01T12:30:00.000Z',
        })

        party = ProductionParty.objects.get(external_number_task='task-dt-1')
        self.assertIsNotNone(party.external_created_at)
        self.assertEqual(party.external_created_at.year, 2026)
        self.assertEqual(party.external_created_at.month, 10)
        self.assertEqual(party.external_created_at.day, 1)


class BackfillCompletedPartyCodesTests(TestCase):
    """Разовая досинхронизация кодов завершённых заданий."""

    def _party(self, number, created, sync_status, last_sync_at=None):
        return ProductionParty.objects.create(
            production_party=number,
            external_number_task=number,
            is_external=True,
            status=ProductionPartyStatusChoices.COMPLETED,
            external_created_at=created,
            sync_status=sync_status,
            last_sync_at=last_sync_at,
        )

    def test_dry_run_counts_candidates_without_requests(self):
        self._party(
            'candidate', timezone.now(),
            ProductionPartySyncStatusChoices.SYNCED,
        )

        with patch.object(code_sync, 'sync_codes_for_party') as sync:
            result = code_sync.backfill_completed_party_codes(dry_run=True)

        self.assertTrue(result['dry_run'])
        self.assertEqual(result['total'], 1)
        sync.assert_not_called()

    def test_processes_candidates_and_reports_codes(self):
        self._party(
            'candidate', timezone.now(),
            ProductionPartySyncStatusChoices.SYNCED,
        )

        with patch.object(
            code_sync, 'sync_codes_for_party',
            return_value={
                'has_error': False, 'synced_count': 5, 'updated_count': 2,
            },
        ) as sync:
            result = code_sync.backfill_completed_party_codes()

        sync.assert_called_once()
        self.assertEqual(result['processed'], 1)
        self.assertEqual(result['codes_created'], 5)
        self.assertEqual(result['codes_updated'], 2)
        self.assertFalse(result['is_error'])

    def test_limit_and_error_reporting(self):
        now = timezone.now()
        for index in range(3):
            self._party(
                f'candidate-{index}', now,
                ProductionPartySyncStatusChoices.SYNCED,
            )

        with patch.object(
            code_sync, 'sync_codes_for_party',
            return_value={'has_error': True, 'message': 'нет связи'},
        ):
            result = code_sync.backfill_completed_party_codes(limit=2)

        self.assertEqual(result['total'], 3)
        self.assertEqual(result['processed'], 2)
        self.assertEqual(result['errors'], 2)
        self.assertTrue(result['is_error'])
        self.assertIn('нет связи', result['error_details'][0]['message'])

    def test_command_dry_run(self):
        self._party(
            'candidate', timezone.now(),
            ProductionPartySyncStatusChoices.SYNCED,
        )
        out = StringIO()

        call_command(
            'sync_completed_party_codes', '--dry-run', stdout=out,
        )

        self.assertIn('Кандидатов на досинхронизацию: 1', out.getvalue())



class AvailableProductsInfoTests(TestCase):
    """Список продуктов для генерации УИП: полная карточка без N+1."""

    GTIN_UNIT = '04601751026061'
    GTIN_GROUP = '04601751026062'

    def setUp(self):
        self.factory = Factory.objects.create(name='Калач')
        workshop = Workshop.objects.create(factory=self.factory, name='Цех 1')
        line = Line.objects.create(workshop=workshop, name='Линия 1')
        product = Product.objects.create(
            group=ProductGroupChoices.MILK,
            name='Сыр Natura "Сливочный" 400 г',
            shelf_life_in_days=45,
            item_condition=StateConditionChoices.READY_ORDER_KM,
            card_status=CardStateChoices.PUBLISHED,
        )
        ProductPackaging.objects.create(
            product=product, level=PackagingLevelChoices.UNIT,
            gtin=self.GTIN_UNIT, quantity_inside=1,
        )
        ProductPackaging.objects.create(
            product=product, level=PackagingLevelChoices.GROUP,
            gtin=self.GTIN_GROUP, quantity_inside=10,
        )
        self.sku = ProductSKU.objects.create(
            product=product, article='91307',
            type_formation_uip=TypeFormationUIP.general,
        )
        ProductProductionLocation.objects.create(
            product_sku=self.sku, line=line,
        )

    def test_full_product_info(self):
        products = party_service.get_available_products()

        self.assertEqual(len(products), 1)
        item = products[0]
        self.assertEqual(item['sku_id'], str(self.sku.id))
        self.assertEqual(item['product_id'], str(self.sku.product_id))
        self.assertEqual(item['name'], 'Сыр Natura "Сливочный" 400 г')
        self.assertEqual(item['article'], '91307')
        self.assertEqual(item['gtin'], self.GTIN_UNIT)
        self.assertEqual(item['group_label'], 'Молочная продукция')
        self.assertEqual(item['type_label'], 'Обычный')
        self.assertEqual(item['shelf_life_in_days'], 45)
        self.assertEqual(item['factories'], ['Калач'])
        self.assertEqual(
            {packing['level'] for packing in item['packagings']},
            {PackagingLevelChoices.UNIT, PackagingLevelChoices.GROUP},
        )

    def test_no_n_plus_one_queries(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        # Пять продуктов: с prefetch число запросов не должно расти.
        for index in range(4):
            product = Product.objects.create(
                group=ProductGroupChoices.MILK,
                name=f'Продукт {index}',
                shelf_life_in_days=14,
                item_condition=StateConditionChoices.READY_ORDER_KM,
                card_status=CardStateChoices.PUBLISHED,
            )
            ProductPackaging.objects.create(
                product=product, level=PackagingLevelChoices.UNIT,
                gtin=f'0460175102607{index}', quantity_inside=1,
            )
            ProductSKU.objects.create(product=product, article=f'P{index}')

        with CaptureQueriesContext(connection) as context:
            products = party_service.get_available_products()

        self.assertEqual(len(products), 5)
        self.assertLessEqual(len(context.captured_queries), 6)


class SuzManagementPermissionsTests(TestCase):
    """Управление СУЗ доступно только суперпользователю."""

    def setUp(self):
        self.account = SUZAccount.objects.create(
            is_active=True,
            certificate_name='Сертификат',
            serial_number='SN-SUZ-PERM',
            inn='1234567890',
            oms_id='oms',
            device_name='device',
            connection_identifier='conn',
            dynamic_token='token',
            token_expires_at=timezone.now() + timedelta(hours=2),
            true_api_token='123e4567-e89b-12d3-a456-426655440000',
            true_api_token_expires_at=timezone.now() + timedelta(hours=5),
        )
        self.staff = User.objects.create_user(
            username='suz-perm-staff', password='pass', is_staff=True,
        )
        self.superuser = User.objects.create_superuser(
            username='suz-perm-root', password='pass', email='root@test.local',
        )

    def test_certificates_require_superuser(self):
        self.client.force_login(self.staff)

        response = self.client.get('/cz/api/get-suz-certificates/')

        self.assertIn(response.status_code, (401, 403))

    def test_setup_requires_superuser(self):
        self.client.force_login(self.staff)

        with patch('app_cz.views.get_list_certificates') as certs:
            response = self.client.post(
                '/cz/api/setup-suz-account/',
                data={'serial_number': 'SN-SUZ-PERM'},
                content_type='application/json',
            )

        self.assertEqual(response.status_code, 403)
        certs.assert_not_called()

    def test_reset_requires_superuser(self):
        self.client.force_login(self.staff)

        response = self.client.post('/cz/api/reset-suz-account/')

        self.assertEqual(response.status_code, 403)
        self.account.refresh_from_db()
        self.assertTrue(self.account.is_active)

    def test_reset_works_for_superuser(self):
        self.client.force_login(self.superuser)

        response = self.client.post('/cz/api/reset-suz-account/')

        self.assertEqual(response.status_code, 200)
        self.account.refresh_from_db()
        self.assertFalse(self.account.is_active)
        self.assertIsNone(self.account.dynamic_token)
        self.assertIsNone(self.account.token_expires_at)
        self.assertIsNone(self.account.true_api_token)
        self.assertIsNone(self.account.true_api_token_expires_at)

    def test_setup_clears_tokens_when_identity_changes(self):
        self.client.force_login(self.superuser)
        cert = {
            'serial_number': 'SN-SUZ-PERM',
            'fio': 'Новый сертификат',
            'valid_from': '01-01-2026',
            'valid_for': '01-01-2027',
        }

        with patch(
            'app_cz.views.get_list_certificates', return_value=[cert]
        ):
            response = self.client.post(
                '/cz/api/setup-suz-account/',
                data={
                    'serial_number': 'SN-SUZ-PERM',
                    'inn': '1234567890',
                    'oms_id': 'oms',
                    'device_name': 'device',
                    'connection_identifier': 'conn',
                },
                content_type='application/json',
            )

        self.assertEqual(response.status_code, 200)
        self.account.refresh_from_db()
        self.assertEqual(self.account.certificate_name, 'Новый сертификат')
        self.assertIsNone(self.account.dynamic_token)
        self.assertIsNone(self.account.true_api_token)

    def test_setup_keeps_tokens_when_identity_unchanged(self):
        self.client.force_login(self.superuser)
        cert = {
            'serial_number': 'SN-SUZ-PERM',
            'fio': 'Сертификат',
            'valid_from': '01-01-2026',
            'valid_for': '01-01-2027',
        }

        with patch(
            'app_cz.views.get_list_certificates', return_value=[cert]
        ):
            response = self.client.post(
                '/cz/api/setup-suz-account/',
                data={
                    'serial_number': 'SN-SUZ-PERM',
                    'inn': '1234567890',
                    'oms_id': 'oms',
                    'device_name': 'device',
                    'connection_identifier': 'conn',
                },
                content_type='application/json',
            )

        self.assertEqual(response.status_code, 200)
        self.account.refresh_from_db()
        self.assertEqual(self.account.dynamic_token, 'token')
        self.assertEqual(
            self.account.true_api_token,
            '123e4567-e89b-12d3-a456-426655440000',
        )

    def test_auth_key_requires_superuser(self):
        self.client.force_login(self.staff)

        response = self.client.get('/cz/api/get-auth-key/')

        self.assertEqual(response.status_code, 403)

    def test_refresh_requires_superuser(self):
        self.client.force_login(self.staff)

        with patch('app_cz.views.refresh_suz_dynamic_token') as refresh:
            response = self.client.post('/cz/api/refresh-suz-token/')

        self.assertEqual(response.status_code, 403)
        refresh.assert_not_called()

    def test_refresh_works_for_superuser(self):
        self.client.force_login(self.superuser)

        with patch(
            'app_cz.views.refresh_suz_dynamic_token', return_value=True,
        ):
            response = self.client.post('/cz/api/refresh-suz-token/')

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['success'])

    def test_anonymous_denied(self):
        for url in (
            '/cz/api/get-suz-certificates/',
            '/cz/api/get-auth-key/',
        ):
            response = self.client.get(url)
            self.assertIn(response.status_code, (401, 403), url)


class GenerateLocalUipFromCutoffTests(TestCase):
    """С 01.03.2027 локальный УИП резервируется в ЧЗ, даже если просили черновик."""

    def test_reserves_from_cutoff_even_with_skip_cz(self):
        sku = _create_sku()

        with patch.object(
            party_service, 'get_true_api_session_token',
            return_value={'token': 't'},
        ), patch.object(
            party_service, 'reserve_parties_honest_sign',
            return_value={
                'is_error': False,
                'message_error': 'Ошибки отсутствуют',
                'lst_party_number_info': [],
            },
        ) as reserve:
            result = party_service.generate_uip(
                sku, date(2027, 3, 1), 'local', skip_cz=True,
            )

        self.assertFalse(result['is_error'])
        reserve.assert_called_once()
        uip = UIP.objects.get(product_sku=sku)
        self.assertEqual(uip.status, PartyStatusChoices.RESERVED_LOCAL)
        self.assertIsNotNone(uip.reservation_date)

    def test_band_41_45_reserves_always(self):
        sku = _create_sku()
        sku.product.shelf_life_in_days = 45
        sku.product.save(update_fields=['shelf_life_in_days'])

        with patch.object(
            party_service, 'get_true_api_session_token',
            return_value={'token': 't'},
        ), patch.object(
            party_service, 'reserve_parties_honest_sign',
            return_value={
                'is_error': False,
                'message_error': 'Ошибки отсутствуют',
                'lst_party_number_info': [],
            },
        ) as reserve:
            result = party_service.generate_uip(
                sku, date(2026, 10, 1), 'local', skip_cz=True,
            )

        self.assertFalse(result['is_error'])
        reserve.assert_called_once()
        uip = UIP.objects.get(product_sku=sku)
        self.assertEqual(uip.status, PartyStatusChoices.RESERVED_LOCAL)

    def test_draft_before_cutoff(self):
        sku = _create_sku()

        with patch.object(
            party_service, 'reserve_parties_honest_sign',
        ) as reserve:
            result = party_service.generate_uip(
                sku, date(2027, 2, 28), 'local', skip_cz=True,
            )

        self.assertFalse(result['is_error'])
        reserve.assert_not_called()
        uip = UIP.objects.get(product_sku=sku)
        self.assertEqual(uip.status, PartyStatusChoices.DRAFT)
        self.assertIsNone(uip.reservation_date)


class GenerateCzUipFormatTests(TestCase):
    """Генерация через ЧЗ отправляет productionDate полным ISO 8601 (…Z)."""

    def setUp(self):
        self.sku = _create_sku()

    def test_generate_party_numbers_sends_iso_datetime(self):
        response = Mock()
        response.status_code = 200
        response.json.return_value = {
            'inn': '7701234567',
            'partyNumberInfo': [{
                'partyNumber': '04601751026019261002000000000000',
                'gtin': '04601751026019',
                'productionDate': '2026-10-02T00:00:00.000Z',
            }],
        }
        response.text = ''

        with patch.object(
            party_service, 'get_true_api_session_token',
            return_value={'uuid': 'u', 'token': 'T', 'message': 'ok'},
        ), patch(
            'app_cz.services.party_service.external_http.post', return_value=response,
        ) as mock_post:
            result = party_service.generate_party_numbers(
                party_info_list=[{
                    'gtin': '04601751026019',
                    'productionDate': '2026-10-02T00:00:00.000Z',
                    'count': 1,
                }],
                product_group='milk',
            )

        self.assertFalse(result['is_error'])
        sent = mock_post.call_args.kwargs['data']
        self.assertIn('T00:00:00.000Z', sent)

    def test_cz_uip_uses_iso_production_date(self):
        from datetime import date as _date

        captured = {}

        def _fake_generate(party_info_list, product_group):
            captured['info'] = party_info_list
            return {
                'is_error': False,
                'lst_party_number_info': [{
                    'partyNumber': '04601751026019261002000000000000',
                }],
            }

        with patch.object(
            party_service, 'generate_party_numbers', side_effect=_fake_generate,
        ):
            result = party_service._generate_cz_uip(
                self.sku, self.sku.product.consumer_gtin, _date(2026, 10, 2),
            )

        self.assertFalse(result.get('is_error'))
        info = captured['info'][0]
        self.assertEqual(info['productionDate'], '2026-10-02T00:00:00.000Z')



class GenerateExistingUipReserveTests(TestCase):
    """Черновик/сгоревший УИП резервируется только по запросу."""

    def setUp(self):
        from app_cz.services.party_service import build_local_party_number

        self.sku = _create_sku()
        self.production_date = date(2026, 11, 2)
        self.number = build_local_party_number(
            '04601751026019',
            self.production_date,
            article='50032',
            party='000',
            type_formation_uip=TypeFormationUIP.general.value,
        )

    def _uip(self, status, reservation_date=None):
        return UIP.objects.create(
            product_sku=self.sku,
            number=self.number,
            status=status,
            production_date=self.production_date,
            reservation_date=reservation_date,
        )

    @staticmethod
    def _cz_success():
        return {
            'is_error': False,
            'message_error': 'Ошибки отсутствуют',
            'lst_party_number_info': [],
        }

    def test_draft_existing_is_reserved_on_request(self):
        uip = self._uip(PartyStatusChoices.DRAFT)
        today = timezone.now().date()

        with patch.object(
            party_service, 'get_true_api_session_token',
            return_value={'token': 't'},
        ), patch.object(
            party_service, 'reserve_parties_honest_sign',
            return_value=self._cz_success(),
        ) as reserve:
            result = party_service.generate_uip(
                self.sku, self.production_date, 'local', skip_cz=False,
            )

        self.assertFalse(result['is_error'])
        reserve.assert_called_once()
        uip.refresh_from_db()
        self.assertEqual(uip.status, PartyStatusChoices.RESERVED_LOCAL)
        self.assertEqual(uip.reservation_date, today)
        self.assertEqual(UIP.objects.filter(number=self.number).count(), 1)

    def test_burned_reserved_is_rere_reserved_on_request(self):
        today = timezone.now().date()
        uip = self._uip(
            PartyStatusChoices.RESERVED_LOCAL,
            reservation_date=today - timedelta(days=31),
        )

        with patch.object(
            party_service, 'get_true_api_session_token',
            return_value={'token': 't'},
        ), patch.object(
            party_service, 'reserve_parties_honest_sign',
            return_value=self._cz_success(),
        ) as reserve:
            result = party_service.generate_uip(
                self.sku, self.production_date, 'local', skip_cz=False,
            )

        self.assertFalse(result['is_error'])
        reserve.assert_called_once()
        uip.refresh_from_db()
        self.assertEqual(uip.status, PartyStatusChoices.RESERVED_LOCAL)
        self.assertEqual(uip.reservation_date, today)

    def test_fresh_reserved_is_not_reserved_again(self):
        today = timezone.now().date()
        uip = self._uip(
            PartyStatusChoices.RESERVED_LOCAL, reservation_date=today,
        )

        with patch.object(
            party_service, 'reserve_parties_honest_sign',
        ) as reserve:
            result = party_service.generate_uip(
                self.sku, self.production_date, 'local',
                skip_cz=False, is_external_service=True,
            )

        reserve.assert_not_called()
        self.assertFalse(result['is_error'])
        self.assertIn('уже существует', result['message'])
        uip.refresh_from_db()
        self.assertEqual(uip.reservation_date, today)

    def test_burned_reserve_failure_keeps_status(self):
        today = timezone.now().date()
        old_date = today - timedelta(days=31)
        uip = self._uip(
            PartyStatusChoices.RESERVED_LOCAL, reservation_date=old_date,
        )

        with patch.object(
            party_service, 'get_true_api_session_token',
            return_value={'token': 't'},
        ), patch.object(
            party_service, 'reserve_parties_honest_sign',
            return_value={
                'is_error': True,
                'error_kind': 'cz',
                'message_error': 'HTTP 400: Номер занят',
            },
        ):
            result = party_service.generate_uip(
                self.sku, self.production_date, 'local', skip_cz=False,
            )

        self.assertTrue(result['is_error'])
        uip.refresh_from_db()
        self.assertEqual(uip.status, PartyStatusChoices.RESERVED_LOCAL)
        self.assertEqual(uip.reservation_date, old_date)

    def test_terminal_target_status_is_rejected(self):
        result = party_service.generate_uip(
            self.sku,
            self.production_date,
            'local',
            target_status=PartyStatusChoices.REGISTERED,
            skip_cz=True,
            is_external_service=True,
        )

        self.assertTrue(result['is_error'])
        self.assertIn('Недопустимый начальный статус', result['message'])
        self.assertFalse(UIP.objects.filter(number=self.number).exists())

    def test_draft_without_request_stays_draft(self):
        uip = self._uip(PartyStatusChoices.DRAFT)

        with patch.object(
            party_service, 'reserve_parties_honest_sign',
        ) as reserve:
            result = party_service.generate_uip(
                self.sku, self.production_date, 'local',
                skip_cz=True, is_external_service=True,
            )

        reserve.assert_not_called()
        self.assertFalse(result['is_error'])
        uip.refresh_from_db()
        self.assertEqual(uip.status, PartyStatusChoices.DRAFT)


class CheckUipCzEndpointTests(TestCase):
    """POST /cz/api/check-uip-cz/ — проверка УИП по номеру в ЧЗ."""

    NUMBER = '04601751026019260101500320000000'

    def setUp(self):
        self.sku = _create_sku()
        self.uip = UIP.objects.create(
            product_sku=self.sku,
            number=self.NUMBER,
            status=PartyStatusChoices.RESERVED_LOCAL,
            is_desync=True,
        )
        self.url = '/cz/api/check-uip-cz/'

    def _login(self):
        user = User.objects.create_superuser(
            username='admin', password='pass', email='a@a.a'
        )
        self.client.force_login(user)
        return user

    def _post(self, check_result, reserved_numbers=None):
        self._login()
        with patch(
            'app_cz.services.party_service.check_registered_party_numbers',
            return_value=check_result,
        ), patch(
            'app_cz.services.party_service.get_reserved_party_numbers',
            return_value=reserved_numbers,
        ):
            return self.client.post(
                self.url, data={'uip_id': str(self.uip.id)},
                content_type='application/json',
            )

    def test_requires_admin(self):
        response = self.client.post(
            self.url, data={'uip_id': str(self.uip.id)},
            content_type='application/json',
        )
        self.assertIn(response.status_code, (401, 403))

    def test_found_in_gis_mt_registers_uip(self):
        response = self._post({
            'is_error': False,
            'registered': {self.NUMBER: True},
            'details': {},
        })

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertFalse(body['is_error'])
        self.assertEqual(body['result'], 'registered')
        self.uip.refresh_from_db()
        self.assertEqual(self.uip.status, PartyStatusChoices.REGISTERED)
        self.assertFalse(self.uip.is_desync)

    def test_found_for_already_registered_clears_flag_only(self):
        self.uip.status = PartyStatusChoices.REGISTERED
        self.uip.save(update_fields=['status'])

        response = self._post({
            'is_error': False,
            'registered': {self.NUMBER: True},
            'details': {},
        })

        self.assertEqual(response.json()['result'], 'registered')
        self.uip.refresh_from_db()
        self.assertEqual(self.uip.status, PartyStatusChoices.REGISTERED)
        self.assertFalse(self.uip.is_desync)

    def test_not_found_but_in_cz_reserve_keeps_reserved(self):
        response = self._post(
            {
                'is_error': False,
                'registered': {self.NUMBER: False},
                'details': {},
            },
            reserved_numbers={self.NUMBER},
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertFalse(body['is_error'])
        self.assertEqual(body['result'], 'reserved')
        self.uip.refresh_from_db()
        self.assertEqual(self.uip.status, PartyStatusChoices.RESERVED_LOCAL)
        self.assertFalse(self.uip.is_desync)

    def test_not_found_and_not_reserved_stays_desync(self):
        response = self._post(
            {
                'is_error': False,
                'registered': {self.NUMBER: False},
                'details': {},
            },
            reserved_numbers=set(),
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertFalse(body['is_error'])
        self.assertEqual(body['result'], 'desync')
        self.uip.refresh_from_db()
        self.assertEqual(self.uip.status, PartyStatusChoices.RESERVED_LOCAL)
        self.assertTrue(self.uip.is_desync)

    def test_not_found_burned_uip_deleted(self):
        self.uip.reservation_date = timezone.now().date() - timedelta(days=30)
        self.uip.save(update_fields=['reservation_date'])

        response = self._post(
            {
                'is_error': False,
                'registered': {self.NUMBER: False},
                'details': {},
            },
            reserved_numbers=set(),
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertFalse(body['is_error'])
        self.assertEqual(body['result'], 'deleted')
        self.uip.refresh_from_db()
        self.assertEqual(self.uip.status, PartyStatusChoices.DELETED)
        self.assertFalse(self.uip.is_desync)

    def test_check_error_keeps_desync(self):
        response = self._post({
            'is_error': True,
            'message_error': 'Сервис ЧЗ недоступен',
            'registered': {},
            'details': {},
        })

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body['is_error'])
        self.assertEqual(body['result'], 'desync')
        self.assertIn('недоступен', body['message'])
        self.uip.refresh_from_db()
        self.assertTrue(self.uip.is_desync)

    def test_reserve_list_unavailable_keeps_desync(self):
        response = self._post(
            {
                'is_error': False,
                'registered': {self.NUMBER: False},
                'details': {},
            },
            reserved_numbers=None,
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertFalse(body['is_error'])
        self.assertEqual(body['result'], 'desync')
        self.assertIn('список резерва', body['message'].lower())
        self.uip.refresh_from_db()
        self.assertTrue(self.uip.is_desync)

    def test_registered_but_still_in_reserve_stays_desync(self):
        self.uip.status = PartyStatusChoices.REGISTERED
        self.uip.save(update_fields=['status'])

        response = self._post(
            {
                'is_error': False,
                'registered': {self.NUMBER: False},
                'details': {},
            },
            reserved_numbers={self.NUMBER},
        )

        self.assertEqual(response.json()['result'], 'desync')
        self.uip.refresh_from_db()
        self.assertEqual(self.uip.status, PartyStatusChoices.REGISTERED)
        self.assertTrue(self.uip.is_desync)


class CheckUipNumberEndpointTests(TestCase):
    """POST /cz/api/check-uip-number/ — проверка номера без локальной записи."""

    URL = '/cz/api/check-uip-number/'
    NUMBER = '04601751026019260101500320000000'

    def _login(self):
        user = User.objects.create_superuser(
            username='number-admin', password='pass', email='a@a.a',
        )
        self.client.force_login(user)

    def test_anonymous_allowed(self):
        with patch(
            'app_cz.services.party_service.check_registered_party_numbers',
            return_value={
                'is_error': False,
                'registered': {self.NUMBER: True},
                'details': {},
            },
        ):
            response = self.client.post(
                self.URL, {'number': self.NUMBER},
                content_type='application/json',
            )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['found'])

    def test_found_in_gis_mt(self):
        self._login()
        with patch(
            'app_cz.services.party_service.check_registered_party_numbers',
            return_value={
                'is_error': False,
                'registered': {self.NUMBER: True},
                'details': {},
            },
        ):
            response = self.client.post(
                self.URL, {'number': self.NUMBER},
                content_type='application/json',
            )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertFalse(body['is_error'])
        self.assertTrue(body['found'])
        self.assertEqual(body['status'], 'registered')

    def test_not_found_in_gis_mt(self):
        self._login()
        with patch(
            'app_cz.services.party_service.check_registered_party_numbers',
            return_value={
                'is_error': False,
                'registered': {self.NUMBER: False},
                'details': {},
            },
        ):
            response = self.client.post(
                self.URL, {'number': self.NUMBER},
                content_type='application/json',
            )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertFalse(body['is_error'])
        self.assertFalse(body['found'])
        self.assertEqual(body['status'], 'not_found')

    def test_check_error_returns_message(self):
        self._login()
        with patch(
            'app_cz.services.party_service.check_registered_party_numbers',
            return_value={
                'is_error': True,
                'message_error': 'Сервис ЧЗ недоступен',
                'registered': {},
                'details': {},
            },
        ):
            response = self.client.post(
                self.URL, {'number': self.NUMBER},
                content_type='application/json',
            )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body['is_error'])
        self.assertIsNone(body['found'])
        self.assertIn('недоступен', body['message'])

    def test_invalid_number_returns_400(self):
        self._login()
        response = self.client.post(
            self.URL, {'number': '123'},
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertTrue(response.json()['is_error'])


class CISCodeAdminConfigTests(SimpleTestCase):
    """Админка кодов маркировки оптимизирована под большие таблицы."""

    def test_ciscode_admin_orders_by_id(self):
        # created_at без индекса → сортировка миллионов строк; -id использует PK.
        from app_cz.admin import CISCodeAdmin

        self.assertEqual(CISCodeAdmin.ordering, ('-id',))

    def test_archive_admin_uses_fast_paginator(self):
        from app_cz.admin import CISCodeArchiveAdmin, LargeTablePaginator

        self.assertIs(CISCodeArchiveAdmin.paginator, LargeTablePaginator)
        self.assertFalse(CISCodeArchiveAdmin.show_full_result_count)

    def test_ciscode_str_keeps_full_code(self):
        from app_cz.models import CISCode

        code = '0104601751030498215t=TOH938VIM'
        self.assertEqual(
            str(CISCode(code=code)),
            f'{code} (Эмитирован)',
        )

    def test_archive_str_keeps_full_code(self):
        from app_cz.models import CISCodeArchive

        code = '0104601751030498215t=TOH938VIM'
        self.assertEqual(str(CISCodeArchive(code=code)), f'{code} (архив)')

    def test_admin_code_columns_do_not_truncate(self):
        from types import SimpleNamespace

        from app_cz.admin import CISCodeAdmin, CISCodeArchiveAdmin

        code = '0104601751030498215t=TOH938VIM'
        obj = SimpleNamespace(code=code)

        for admin_class in (CISCodeAdmin, CISCodeArchiveAdmin):
            rendered = str(admin_class.code_display(None, obj))
            self.assertIn(code, rendered)
            self.assertNotIn('...', rendered)


class LargeTablePaginatorTests(TestCase):
    """Пагинатор берёт приблизительный count из pg_class, а не COUNT(*)."""

    def test_uses_reltuples_from_queryset_table(self):
        from app_cz.admin import LargeTablePaginator

        cursor = Mock()
        cursor.__enter__ = Mock(return_value=cursor)
        cursor.__exit__ = Mock(return_value=False)
        cursor.fetchone.return_value = (555000,)
        connections = Mock()
        connections.__getitem__ = Mock(
            return_value=Mock(cursor=Mock(return_value=cursor))
        )
        with patch('app_cz.admin.connections', connections):
            paginator = LargeTablePaginator(CISCode.objects.all(), 100)
            self.assertEqual(paginator.count, 555000)

        # Таблица взята из queryset (для архива — своя таблица/БД).
        self.assertIn('app_cz_ciscode', cursor.execute.call_args.args[1])

    def test_falls_back_to_real_count_on_error(self):
        from app_cz.admin import LargeTablePaginator

        with patch('app_cz.admin.connections') as connections:
            connections.__getitem__.side_effect = Exception('нет связи')
            paginator = LargeTablePaginator(CISCode.objects.all(), 100)
            self.assertEqual(paginator.count, 0)


class UipBurnEmailTests(TestCase):
    """Письмо о сгорании УИП: полное имя продукта, без лишних строк."""

    def test_burn_email_content(self):
        from app_cz.services import reserve_monitor

        product = Product.objects.create(
            group=ProductGroupChoices.MILK,
            name='Напиток кисломолочный пастеризованный',
            shelf_life_in_days=14,
            item_condition=StateConditionChoices.READY_ORDER_KM,
            card_status=CardStateChoices.PUBLISHED,
        )
        ProductPackaging.objects.create(
            product=product,
            level=PackagingLevelChoices.UNIT,
            gtin='04601751028945',
            quantity_inside=1,
        )
        sku = ProductSKU.objects.create(product=product, article='13426')
        today = timezone.now().date()
        UIP.objects.create(
            product_sku=sku,
            number='04601751028945260923134260000000',
            status=PartyStatusChoices.RESERVED_LOCAL,
            reservation_date=today - timedelta(days=23),
        )

        with patch.object(
            reserve_monitor, '_notify', return_value={'sent': True},
        ) as notify:
            result = reserve_monitor.check_uip_burn_and_notify()

        self.assertEqual(result['at_risk_count'], 1)
        subject, body, _recipients = notify.call_args.args
        html = notify.call_args.kwargs.get('html_message')

        self.assertIn('не более 7 дней', subject)
        # Полное наименование (Product.__str__ обрезал бы до 20 символов).
        self.assertIn('Напиток кисломолочный пастеризованный', body)
        self.assertNotIn('...', body)
        self.assertNotIn('30 дней после резервирования', body)
        # Больше не «простыня» из столбцов через «|».
        self.assertNotIn(' | ', body)
        self.assertIn('осталось: 7 дн.', body)

        # HTML-версия: таблица с заголовками и данными.
        self.assertIsNotNone(html)
        self.assertIn('<table', html)
        self.assertIn('Осталось дней', html)
        self.assertIn('04601751028945260923134260000000', html)
        self.assertIn('Напиток кисломолочный пастеризованный', html)
        reserve = today - timedelta(days=23)
        burn = reserve + timedelta(days=30)
        self.assertIn(f'{reserve:%d.%m.%Y}', html)
        self.assertIn(f'{burn:%d.%m.%Y}', html)


class UipBurnWindowTests(TestCase):
    """В письмо о сгорании попадают только предстоящие сгорания."""

    def setUp(self):
        product = Product.objects.create(
            group=ProductGroupChoices.MILK,
            name='Напиток кисломолочный пастеризованный',
            shelf_life_in_days=14,
            item_condition=StateConditionChoices.READY_ORDER_KM,
            card_status=CardStateChoices.PUBLISHED,
        )
        ProductPackaging.objects.create(
            product=product,
            level=PackagingLevelChoices.UNIT,
            gtin='04601751028945',
            quantity_inside=1,
        )
        self.sku = ProductSKU.objects.create(product=product, article='13427')

    def _uip(self, number, days_ago):
        return UIP.objects.create(
            product_sku=self.sku,
            number=number,
            status=PartyStatusChoices.RESERVED_LOCAL,
            reservation_date=timezone.now().date() - timedelta(days=days_ago),
        )

    def test_burned_uip_is_not_reported(self):
        """УИП с датой сгорания в прошлом в письмо не попадает."""
        from app_cz.services import reserve_monitor

        self._uip('04601751028945260923134270000000', days_ago=31)

        with patch.object(
            reserve_monitor, '_notify', return_value={'sent': True},
        ) as notify:
            result = reserve_monitor.check_uip_burn_and_notify()

        self.assertFalse(result['is_error'])
        self.assertEqual(result['at_risk_count'], 0)
        notify.assert_not_called()

    def test_uip_burning_today_is_reported(self):
        """На границе окна (сгорание сегодня) остаток равен нулю."""
        from app_cz.services import reserve_monitor

        self._uip('04601751028945260923134270000001', days_ago=30)

        with patch.object(
            reserve_monitor, '_notify', return_value={'sent': True},
        ) as notify:
            result = reserve_monitor.check_uip_burn_and_notify()

        self.assertEqual(result['at_risk_count'], 1)
        _subject, body, _recipients = notify.call_args.args
        self.assertIn('осталось: 0 дн.', body)

    def test_burned_uip_without_reservation_date_is_not_reported(self):
        """Без даты резервирования окно считается от даты создания."""
        from app_cz.services import reserve_monitor

        uip = self._uip('04601751028945260923134270000002', days_ago=0)
        uip.reservation_date = None
        uip.save(update_fields=['reservation_date'])
        UIP.objects.filter(pk=uip.pk).update(
            created_at=timezone.now() - timedelta(days=31),
        )

        with patch.object(
            reserve_monitor, '_notify', return_value={'sent': True},
        ) as notify:
            result = reserve_monitor.check_uip_burn_and_notify()

        self.assertEqual(result['at_risk_count'], 0)
        notify.assert_not_called()


class ReservedPartyApiLookupTests(TestCase):
    """Публичный API УИП: 32-значный номер не должен приниматься за UUID."""

    def setUp(self):
        self.sku = _create_sku()
        self.number = '04601751026019260101500320000000'
        self.uip = UIP.objects.create(
            product_sku=self.sku,
            number=self.number,
            status=PartyStatusChoices.RESERVED_LOCAL,
            production_date=date(2026, 1, 1),
            reservation_date=date(2026, 1, 1),
        )

    def test_list_returns_uip(self):
        response = self.client.get(
            '/cz/api/v1/reserved_parties/', {'search': self.number},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['count'], 1)

    def test_detail_by_number(self):
        response = self.client.get(
            f'/cz/api/v1/reserved_parties/{self.number}/'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['party_number'], self.number)

    def test_detail_by_uuid(self):
        response = self.client.get(
            f'/cz/api/v1/reserved_parties/{self.uip.id}/'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['party_number'], self.number)

    def test_codes_by_number(self):
        response = self.client.get(
            f'/cz/api/v1/reserved_parties/{self.number}/codes/'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['party_number'], self.number)


class SuzAccountAdminTests(SimpleTestCase):
    """Поля единого токена True API видны в админке и только для чтения."""

    def test_true_api_token_fields_are_exposed(self):
        from django.contrib import admin
        from app_cz.admin import SUZAccountAdmin
        from app_cz.models import SUZAccount

        model_admin = SUZAccountAdmin(SUZAccount, admin.site)
        fields = [
            field
            for _, options in model_admin.fieldsets
            for field in options['fields']
        ]
        for field in ('true_api_token', 'true_api_token_expires_at'):
            self.assertIn(field, fields)
            self.assertIn(field, model_admin.readonly_fields)


class CheckSuzTokenMessageTests(TestCase):
    """check_suz_token сообщает и состояние единого токена True API."""

    def setUp(self):
        self.account = SUZAccount.objects.create(
            is_active=True,
            certificate_name='Сертификат',
            serial_number='SN-CHECK',
            inn='1234567890',
            oms_id='oms',
            device_name='device',
            connection_identifier='conn',
            dynamic_token='token',
            token_expires_at=timezone.now() + timedelta(hours=2),
            true_api_token='123e4567-e89b-12d3-a456-426655440004',
            true_api_token_expires_at=timezone.now() + timedelta(hours=5),
        )

    def test_reports_true_api_token_expiry(self):
        from app_helper.service_helper import check_suz_token

        result = check_suz_token()

        self.assertTrue(result['is_ok'])
        self.assertIn('True API токен до', result['message'])

    def test_reports_missing_true_api_token(self):
        from app_helper.service_helper import check_suz_token

        self.account.true_api_token = None
        self.account.true_api_token_expires_at = None
        self.account.save(update_fields=[
            'true_api_token', 'true_api_token_expires_at',
        ])

        result = check_suz_token()

        self.assertTrue(result['is_ok'])
        self.assertIn('ещё не запрашивался', result['message'])

    def test_reports_malformed_true_api_token(self):
        from app_helper.service_helper import check_suz_token

        self.account.true_api_token = 'not-a-uuid'
        self.account.save(update_fields=['true_api_token'])

        result = check_suz_token()

        self.assertTrue(result['is_ok'])
        self.assertIn('некорректном формате', result['message'])


class SuzActiveAccountTokenTests(TestCase):
    """_active_account обновляет токен заранее и не отдаёт просроченный."""

    def setUp(self):
        self.account = SUZAccount.objects.create(
            is_active=True,
            certificate_name='Сертификат',
            serial_number='SN-ACTIVE',
            inn='1234567890',
            oms_id='oms',
            device_name='device',
            connection_identifier='conn',
            dynamic_token='token',
            token_expires_at=timezone.now() + timedelta(minutes=30),
        )

    @patch('app_cz.services.suz_client.ensure_suz_token_valid')
    def test_refreshes_token_near_expiry(self, mock_ensure):
        from app_cz.services.order_service import _active_account

        account, error = _active_account()

        self.assertIsNone(error)
        self.assertIsNotNone(account)
        mock_ensure.assert_called_once()

    @patch('app_cz.services.suz_client.ensure_suz_token_valid')
    def test_rejects_expired_token(self, mock_ensure):
        from app_cz.services.order_service import _active_account

        self.account.token_expires_at = timezone.now() - timedelta(minutes=1)
        self.account.save(update_fields=['token_expires_at'])

        account, error = _active_account()

        self.assertIsNone(account)
        self.assertIn('истёк', error)


class SendReportTokenTests(TestCase):
    """Отчёт о нанесении не уходит с просроченным токеном СУЗ."""

    def setUp(self):
        SUZAccount.objects.create(
            is_active=True,
            certificate_name='Сертификат',
            serial_number='SN-REPORT',
            inn='1234567890',
            oms_id='oms',
            device_name='device',
            connection_identifier='conn',
            dynamic_token='token',
            token_expires_at=timezone.now() - timedelta(minutes=1),
        )

    @patch('app_cz.services.suz_client.ensure_suz_token_valid')
    def test_expired_token_raises(self, mock_ensure):
        from app_cz.services.code_client import send_application_report

        with self.assertRaisesMessage(ValueError, 'истёк'):
            send_application_report(
                sntins=['010460175102601921CODE0001'],
                exp_date='2027-01-01',
                batch_number='1',
            )


class SuzRequestRateLimitTests(TestCase):
    """Массовые запросы к СУЗ/ЧЗ идут через лимит 10 запросов в секунду."""

    def setUp(self):
        SUZAccount.objects.create(
            is_active=True,
            certificate_name='Сертификат',
            serial_number='SN-RATE',
            inn='1234567890',
            oms_id='oms',
            device_name='device',
            connection_identifier='conn',
            dynamic_token='token',
            token_expires_at=timezone.now() + timedelta(hours=2),
        )

    @patch('app_cz.services.code_client.wait_suz_request')
    @patch('app_cz.services.code_client.external_http.post')
    @patch(
        'app_cz.services.code_client.unpinned_signed_data',
        return_value=(None, 'signature'),
    )
    def test_utilisation_report_waits(self, mock_sign, mock_post, mock_wait):
        from app_cz.services.code_client import send_application_report

        response = Mock(status_code=200, text='')
        response.json.return_value = {}
        mock_post.return_value = response

        result = send_application_report(
            sntins=['010460175102601921CODE0001'],
            exp_date='2027-01-01',
            batch_number='1',
        )

        self.assertFalse(result['has_error'])
        mock_wait.assert_called_once_with('/api/v3/utilisation')

    @patch('app_cz.services.party_service.wait_suz_request')
    @patch('app_cz.services.party_service.external_http.get')
    @patch('app_cz.services.party_service.get_true_api_session_token')
    def test_reserve_list_waits(self, mock_token, mock_get, mock_wait):
        from app_cz.services.party_service import get_all_reserved_parties

        mock_token.return_value = {'token': 'token'}
        response = Mock(status_code=200, text='')
        response.json.return_value = {'partyNumberInfo': []}
        mock_get.return_value = response

        result = get_all_reserved_parties()

        self.assertFalse(result['is_error'])
        mock_wait.assert_called_once_with(
            '/api/v3/true-api/party-numbers/list'
        )


class NationalCatalogClientTests(TestCase):
    """Клиент АНК: отдельный хост, /v3-методы, лимиты, ETag и парсинг карточки."""

    def _client(self):
        from app_cz.services.national_catalog_client import NationalCatalogClient

        with patch(
            'app_cz.services.true_api_client.get_true_api_session_token',
            return_value={'token': 'UUID'},
        ):
            return NationalCatalogClient(user=None)

    def test_uses_nk_host_and_v3_paths(self):
        from django.conf import settings
        from app_cz.suz_config import SUZ, SUZEnvironment, SUZUrls

        client = self._client()
        self.assertEqual(client.base_url, SUZ.nk_api.rstrip('/'))
        if settings.DEBUG:
            self.assertEqual(
                SUZUrls(SUZEnvironment.SANDBOX).nk_api,
                'https://api.nk.sandbox.crptech.ru',
            )
        else:
            self.assertIn('национальный-каталог.рф', SUZ.nk_api)
        with patch.object(client, '_make_request', return_value={}) as req:
            client.get_etags_list()
            self.assertEqual(req.call_args.args[:2], ('GET', '/v3/etagslist'))
        with patch.object(client, '_make_request', return_value={}) as req:
            client.get_products(good_ids=[1, 2])
            self.assertEqual(req.call_args.args[:2], ('GET', '/v3/feed-product'))
            self.assertEqual(req.call_args.kwargs['params']['good_ids'], '1;2')
        with patch.object(client, '_make_request', return_value={}) as req:
            client.get_product(good_id=5)
            self.assertEqual(req.call_args.args[:2], ('GET', '/v3/feed-product'))

    def test_upsert_parses_brand_and_detailed_status(self):
        from app_cz.services.national_catalog_client import upsert_product

        item = {
            'good_id': 777,
            'good_name': 'Товар',
            'brand_name': 'Бренд',
            'good_status': 'draft',
            'good_detailed_status': ['moderation'],
            'good_mark_flag': True,
            'identified_by': [{
                'type': 'gtin', 'value': '04601751020611', 'level': 'trade-unit',
            }],
        }
        obj, _ = upsert_product(item, etag='hash-1')
        self.assertEqual(obj.brand_name, 'Бренд')
        self.assertEqual(obj.card_state, 'on_moderation')
        self.assertEqual(obj.state_condition, 'ready_order_km')

    def test_sync_products_skips_unchanged_etags(self):
        from app_cz.services import national_catalog_client as ncc
        from app_factory.models import NationalCatalogProduct

        NationalCatalogProduct.objects.create(
            good_id=1, etag='same', raw_data={'good_id': 1},
            gtin='04601751020611', name='Старый',
        )
        fake_client = Mock()
        fake_client.get_all_products.return_value = [
            {'good_id': 1, 'etag': 'same'},
            {'good_id': 2, 'etag': 'new'},
        ]
        fake_client.get_categories.return_value = []
        fake_client.fetch_products_resilient.return_value = ([{
            'good_id': 2,
            'good_name': 'Новый',
            'good_status': 'published',
            'identified_by': [{
                'type': 'gtin', 'value': '04601751020611',
                'level': 'trade-unit',
            }],
        }], [])

        with patch.object(
            ncc, 'NationalCatalogClient', return_value=fake_client,
        ):
            result = ncc.sync_products(
                user=Mock(username='admin'), owner_inn='1234567890',
            )

        self.assertEqual(result['total'], 2)
        self.assertEqual(result['created'], 1)
        self.assertEqual(result['skipped'], 1)
        fake_client.fetch_products_resilient.assert_called_once()
        call_args = fake_client.fetch_products_resilient.call_args
        self.assertEqual(call_args.args[0], [2])
        self.assertTrue(
            NationalCatalogProduct.objects.filter(
                good_id=2, name='Новый',
            ).exists()
        )

    def test_nk_rate_limits_match_docs(self):
        from app_cz.services import rate_limit

        with patch.object(
            rate_limit.true_api_limiter, 'wait',
        ) as wait:
            rate_limit.wait_nk_endpoint('/v3/feed-product')
            keys = [call.args[0] for call in wait.call_args_list]
            self.assertEqual(keys, ['nk:global', 'nk:/v3/feed-product'])

        with patch.object(
            rate_limit.true_api_limiter, 'wait',
        ) as wait:
            rate_limit.wait_nk_endpoint('/v3/etagslist')
            keys = [call.args[0] for call in wait.call_args_list]
            self.assertEqual(keys, ['nk:global'])

    def test_resilient_split_only_on_400(self):
        import requests

        client = self._client()
        response_503 = Mock(status_code=503, text='')
        err_503 = requests.exceptions.HTTPError('503', response=response_503)
        with patch.object(client, 'get_products', side_effect=err_503):
            with self.assertRaises(requests.exceptions.HTTPError):
                client.fetch_products_resilient([1, 2])

        response_400 = Mock(status_code=400, text='')
        response_400.json.return_value = {'errorMessage': 'bad id 1'}
        response_400.text = '{"errorMessage": "bad id 1"}'
        err_400 = requests.exceptions.HTTPError('400', response=response_400)

        def fake_get_products(good_ids=None, gtins=None):
            if good_ids == [1, 2]:
                raise err_400
            if good_ids == [2]:
                return [{'good_id': 2}]
            raise AssertionError(f'unexpected ids: {good_ids}')

        with patch.object(
            client, 'get_products', side_effect=fake_get_products,
        ):
            items, failed = client.fetch_products_resilient([1, 2])
        self.assertEqual(items, [{'good_id': 2}])
        self.assertEqual(failed, [1])

    def test_429_honors_retry_after(self):
        client = self._client()
        limited = Mock(
            status_code=429, text='', headers={'Retry-After': '7'},
        )
        limited.json.return_value = {}
        ok = Mock(status_code=200, text='', headers={})
        ok.json.return_value = {'result': []}
        with patch(
            'app_cz.services.national_catalog_client.external_http.request',
            side_effect=[limited, ok],
        ) as request, patch.object(
            client.true_api_client, 'get_token', return_value='UUID',
        ), patch(
            'app_cz.services.national_catalog_client.wait_nk_endpoint',
        ), patch(
            'app_cz.services.national_catalog_client.time.sleep',
        ) as sleep:
            result = client._make_request('GET', '/v3/etagslist')

        self.assertEqual(result, {'result': []})
        self.assertEqual(request.call_count, 2)
        sleep.assert_called_once_with(7.0)


@override_settings(STORAGES={
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {
        'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage',
    },
})
class NationalCatalogCreateButtonTests(TestCase):
    """На /cz/nk/ кнопка «Создать» скрыта для уже существующих продуктов."""

    def setUp(self):
        self.admin = User.objects.create_superuser(
            username='nk-admin', password='pass', email='a@a.a',
        )
        self.client.force_login(self.admin)
        self._patchers = [
            patch(
                'config.context_processors.check_factories',
                return_value={'is_ok': True, 'factories': []},
            ),
            patch(
                'app_helper.service_helper.diagnose_service',
                return_value={'is_available': True, 'checks': {'summary': {'ok': True}}},
            ),
        ]
        for patcher in self._patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _nk(self, good_id, gtin, name):
        return NationalCatalogProduct.objects.create(
            good_id=good_id,
            gtin=gtin,
            name=name,
            product_group='milk',
            product_group_name='Молочная продукция',
            card_state=CardStateChoices.PUBLISHED,
            state_condition=StateConditionChoices.READY_ORDER_KM,
        )

    def test_create_button_hidden_when_product_exists(self):
        from django.urls import reverse

        linked_nk = self._nk(101, '04601751020611', 'Товар 1')
        Product.objects.create(
            group=ProductGroupChoices.MILK,
            name='Товар 1',
            shelf_life_in_days=14,
            item_condition=StateConditionChoices.READY_ORDER_KM,
            card_status=CardStateChoices.PUBLISHED,
            national_product=linked_nk,
        )
        gtin_nk = self._nk(102, '04601751020612', 'Товар 2')
        existing = Product.objects.create(
            group=ProductGroupChoices.MILK,
            name='Товар 2 (локально)',
            shelf_life_in_days=14,
            item_condition=StateConditionChoices.READY_ORDER_KM,
            card_status=CardStateChoices.PUBLISHED,
        )
        ProductPackaging.objects.create(
            product=existing,
            level=PackagingLevelChoices.UNIT,
            gtin=gtin_nk.gtin,
            quantity_inside=1,
        )
        free_nk = self._nk(103, '04601751020613', 'Новый товар')

        response = self.client.get(reverse('national_catalog'))

        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn(f"createProductFromNK('{free_nk.id}', this)", content)
        self.assertNotIn(f"createProductFromNK('{linked_nk.id}', this)", content)
        self.assertNotIn(f"createProductFromNK('{gtin_nk.id}', this)", content)


class NationalCatalogTokenRetryTests(SimpleTestCase):
    """НК: на 401 токен обновляется принудительно и запрос повторяется."""

    @patch('app_cz.services.national_catalog_client.external_http.request')
    @patch('app_cz.services.national_catalog_client.get_true_api_session_token')
    @patch('app_cz.services.true_api_client.get_true_api_session_token')
    @patch('app_cz.services.national_catalog_client.wait_nk_endpoint')
    def test_401_refreshes_token_once(
            self, mock_wait, mock_client_token, mock_nc_token, mock_request):
        from app_cz.services.national_catalog_client import NationalCatalogClient

        mock_client_token.return_value = {'token': 'UUID'}
        mock_nc_token.return_value = {'token': 'UUID'}

        unauthorized = Mock(status_code=401, text='')
        unauthorized.json.return_value = {}
        ok = Mock(status_code=200, text='')
        ok.json.return_value = {'ok': True}
        mock_request.side_effect = [unauthorized, ok]

        result = NationalCatalogClient(user=None)._make_request(
            'GET', '/nk/test'
        )

        self.assertEqual(result, {'ok': True})
        self.assertEqual(mock_request.call_count, 2)
        mock_nc_token.assert_any_call(force_refresh=True)
        mock_wait.assert_called()


class RefreshSuzTokenRetryTests(TestCase):
    """Обновление динамического токена СУЗ: повторы и проактивность."""

    def setUp(self):
        from app_cz.models import SUZAccount
        self.account = SUZAccount.objects.create(
            is_active=True,
            certificate_name='Сертификат',
            serial_number='0123456789ABCDEF',
            inn='7701234567',
            oms_id='oms-1',
            device_name='Устройство',
            connection_identifier='conn-1',
        )

    def test_refresh_retries_three_times_then_stops(self):
        from app_cz.services import suz_client

        with patch.object(
            suz_client, '_refresh_suz_dynamic_token_once', return_value=False,
        ) as mock_once:
            result = suz_client.refresh_suz_dynamic_token()

        self.assertFalse(result)
        self.assertEqual(mock_once.call_count, 3)

    def test_refresh_stops_after_first_success(self):
        from app_cz.services import suz_client

        with patch.object(
            suz_client, '_refresh_suz_dynamic_token_once', return_value=True,
        ) as mock_once:
            result = suz_client.refresh_suz_dynamic_token()

        self.assertTrue(result)
        self.assertEqual(mock_once.call_count, 1)

    def test_ensure_refreshes_within_one_hour(self):
        from app_cz.services import suz_client

        self.account.dynamic_token = 'TOKEN'
        self.account.token_expires_at = timezone.now() + timedelta(minutes=30)
        self.account.save(update_fields=['dynamic_token', 'token_expires_at'])

        with patch.object(
            suz_client, 'refresh_suz_dynamic_token', return_value=True,
        ) as mock_refresh:
            result = suz_client.ensure_suz_token_valid()

        self.assertTrue(mock_refresh.called)
        self.assertTrue(result['refreshed'])

    def test_ensure_skips_when_token_fresh(self):
        from app_cz.services import suz_client

        self.account.dynamic_token = 'TOKEN'
        self.account.token_expires_at = timezone.now() + timedelta(hours=5)
        self.account.save(update_fields=['dynamic_token', 'token_expires_at'])

        with patch.object(
            suz_client, 'refresh_suz_dynamic_token', return_value=True,
        ) as mock_refresh:
            result = suz_client.ensure_suz_token_valid()

        self.assertFalse(mock_refresh.called)
        self.assertTrue(result['skipped'])

    def test_ensure_refreshes_when_no_token(self):
        from app_cz.services import suz_client

        with patch.object(
            suz_client, 'refresh_suz_dynamic_token', return_value=True,
        ) as mock_refresh:
            result = suz_client.ensure_suz_token_valid()

        self.assertTrue(mock_refresh.called)
        self.assertTrue(result['refreshed'])

    def test_refresh_skips_when_token_still_valid(self):
        from app_cz.services import suz_client

        self.account.dynamic_token = 'TOKEN'
        self.account.token_expires_at = timezone.now() + timedelta(hours=5)
        self.account.save(update_fields=['dynamic_token', 'token_expires_at'])

        with patch.object(
            suz_client, 'get_true_api_auth_key',
        ) as mock_key:
            result = suz_client._refresh_suz_dynamic_token_once()

        self.assertTrue(result)
        mock_key.assert_not_called()

    def test_force_refresh_ignores_valid_token(self):
        from app_cz.services import suz_client

        self.account.dynamic_token = 'TOKEN'
        self.account.token_expires_at = timezone.now() + timedelta(hours=5)
        self.account.save(update_fields=['dynamic_token', 'token_expires_at'])

        new_token = '123e4567-e89b-12d3-a456-426655440003'
        with patch.object(
            suz_client, 'get_true_api_auth_key',
            return_value={'uuid': 'u-1', 'data': 'data'},
        ), patch.object(
            suz_client, 'attached_signed_data',
            return_value=('data', 'SIGNED'),
        ), patch.object(
            suz_client, 'get_true_api_dynamic_token',
            return_value=new_token,
        ):
            result = suz_client._refresh_suz_dynamic_token_once(force=True)

        self.assertTrue(result)
        self.account.refresh_from_db()
        self.assertEqual(self.account.dynamic_token, new_token)

    def test_invalid_token_value_is_not_logged(self):
        from app_cz.services import suz_client

        with patch.object(
            suz_client, 'get_true_api_auth_key',
            return_value={'uuid': 'u-1', 'data': 'data'},
        ), patch.object(
            suz_client, 'attached_signed_data',
            return_value=('data', 'SIGNED'),
        ), patch.object(
            suz_client, 'get_true_api_dynamic_token',
            return_value='SECRET-TOKEN-VALUE',
        ), self.assertLogs(
            'app_cz.services.suz_client', level='ERROR',
        ) as logs:
            result = suz_client._refresh_suz_dynamic_token_once(force=True)

        self.assertFalse(result)
        self.assertNotIn('SECRET-TOKEN-VALUE', '\n'.join(logs.output))


class SUZTokenRecordTests(TestCase):
    """Записи о полученных токенах СУЗ и True API: сохранение, очистка, админка."""

    def setUp(self):
        self.account = SUZAccount.objects.create(
            is_active=True,
            certificate_name='Сертификат',
            serial_number='0123456789ABCDEF',
            inn='7701234567',
            oms_id='oms-1',
            device_name='Устройство',
            connection_identifier='conn-1',
        )

    def _ok_response(self, payload):
        response = Mock()
        response.status_code = 200
        response.json.return_value = payload
        response.text = str(payload)
        return response

    def test_true_api_token_issue_is_recorded_once(self):
        from app_cz.services.suz_client import get_true_api_session_token

        token = '123e4567-e89b-12d3-a456-426655440010'
        with patch(
            'app_cz.services.suz_client.get_true_api_auth_key',
            return_value={'uuid': 'u-1', 'data': 'data'},
        ), patch(
            'app_cz.services.suz_client.attached_signed_data',
            return_value=('data', 'SIGNED'),
        ), patch(
            'app_cz.services.suz_client.external_http.post',
            return_value=self._ok_response({'uuidToken': token}),
        ):
            first = get_true_api_session_token()
            second = get_true_api_session_token()

        self.assertEqual(first['token'], token)
        self.assertEqual(second['token'], token)
        record = SUZTokenRecord.objects.get()
        self.assertEqual(
            record.token_type, SUZTokenRecord.TokenType.TRUE_API,
        )
        self.assertEqual(record.token, token)
        self.assertEqual(record.account_id, self.account.id)
        self.assertIsNotNone(record.expires_at)

    def test_suz_dynamic_token_issue_is_recorded(self):
        from app_cz.services import suz_client

        token = '123e4567-e89b-12d3-a456-426655440011'
        with patch.object(
            suz_client, 'get_true_api_auth_key',
            return_value={'uuid': 'u-1', 'data': 'data'},
        ), patch.object(
            suz_client, 'attached_signed_data',
            return_value=('data', 'SIGNED'),
        ), patch.object(
            suz_client, 'get_true_api_dynamic_token',
            return_value=token,
        ):
            result = suz_client._refresh_suz_dynamic_token_once(force=True)

        self.assertTrue(result)
        record = SUZTokenRecord.objects.get()
        self.assertEqual(record.token_type, SUZTokenRecord.TokenType.SUZ)
        self.assertEqual(record.token, token)
        self.assertEqual(record.account_id, self.account.id)
        self.assertIsNotNone(record.expires_at)

    def test_cleanup_removes_records_older_than_day(self):
        from app_cz.services.token_log import cleanup_old_token_records

        old = SUZTokenRecord.objects.create(
            token_type=SUZTokenRecord.TokenType.SUZ,
            token='OLD',
            account=self.account,
        )
        fresh = SUZTokenRecord.objects.create(
            token_type=SUZTokenRecord.TokenType.TRUE_API,
            token='FRESH',
            account=self.account,
        )
        SUZTokenRecord.objects.filter(pk=old.pk).update(
            created_at=timezone.now() - timedelta(days=2),
        )

        result = cleanup_old_token_records()

        self.assertEqual(result['deleted'], 1)
        self.assertFalse(SUZTokenRecord.objects.filter(pk=old.pk).exists())
        self.assertTrue(SUZTokenRecord.objects.filter(pk=fresh.pk).exists())

    def test_cleanup_task_runs_daily(self):
        from datetime import timedelta

        from app_scheduler.management.commands.run_scheduler import SCHEDULE

        entries = {name: interval for name, interval, _ in SCHEDULE}
        self.assertEqual(
            entries['cleanup_old_token_records'], timedelta(days=1),
        )

    @override_settings(STORAGES={
        'default': {
            'BACKEND': 'django.core.files.storage.FileSystemStorage',
        },
        'staticfiles': {
            'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage',
        },
    })
    def test_admin_lists_and_filters_token_records(self):
        from django.urls import reverse

        suz_record = SUZTokenRecord.objects.create(
            token_type=SUZTokenRecord.TokenType.SUZ,
            token='SUZ-TOKEN-VALUE',
            account=self.account,
        )
        true_record = SUZTokenRecord.objects.create(
            token_type=SUZTokenRecord.TokenType.TRUE_API,
            token='TRUE-API-TOKEN-VALUE',
            account=self.account,
        )
        admin_user = User.objects.create_superuser(
            username='token-admin', password='pass', email='a@a.a',
        )
        self.client.force_login(admin_user)
        url = reverse('admin:app_cz_suztokenrecord_changelist')

        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, suz_record.token)
        self.assertContains(response, true_record.token)

        filtered = self.client.get(url, {'token_type': 'true_api'})
        self.assertEqual(filtered.status_code, 200)
        self.assertContains(filtered, true_record.token)
        self.assertNotContains(filtered, suz_record.token)

    def test_admin_config_has_required_filters(self):
        from django.contrib import admin

        from app_cz.admin import SUZTokenRecordAdmin

        self.assertIn('token_type', SUZTokenRecordAdmin.list_filter)
        self.assertIn('account', SUZTokenRecordAdmin.list_filter)
        self.assertIn(
            ('created_at', admin.DateFieldListFilter),
            SUZTokenRecordAdmin.list_filter,
        )


class GenerateUipFactoryScopeTests(TestCase):
    """Генерация УИП: привязанный к заводу пользователь — только свой завод."""

    def setUp(self):
        self.factory_a = Factory.objects.create(name='Завод A')
        self.factory_b = Factory.objects.create(name='Завод B')
        self.sku_a = self._make_sku(self.factory_a, 'A-1', '04601751026021')
        self.sku_b = self._make_sku(self.factory_b, 'B-1', '04601751026022')

        self.user = User.objects.create_user(username='gen', password='pass')
        UserFactory.objects.create(user=self.user, factory=self.factory_a)
        self.user.user_permissions.add(Permission.objects.get(
            content_type__app_label='app_uip', codename='add_uip',
        ))
        self.client.force_login(self.user)

    @staticmethod
    def _make_sku(factory, article, gtin):
        workshop = Workshop.objects.create(factory=factory, name=f'Цех {article}')
        line = Line.objects.create(workshop=workshop, name=f'Линия {article}')
        product = Product.objects.create(
            group=ProductGroupChoices.MILK,
            name=f'Продукт {article}',
            shelf_life_in_days=14,
            item_condition=StateConditionChoices.READY_ORDER_KM,
            card_status=CardStateChoices.PUBLISHED,
        )
        ProductPackaging.objects.create(
            product=product,
            level=PackagingLevelChoices.UNIT,
            gtin=gtin,
            quantity_inside=1,
        )
        sku = ProductSKU.objects.create(product=product, article=article)
        ProductProductionLocation.objects.create(product_sku=sku, line=line)
        return sku

    def _generate(self, sku):
        return self.client.post(
            '/cz/uip/generate/',
            data=json.dumps({
                'product_sku_id': str(sku.id),
                'production_date': '2026-01-01',
                'mode': 'local',
            }),
            content_type='application/json',
        )

    @override_settings(UIP_DRAFT_MODE=True)
    def test_foreign_sku_forbidden(self):
        response = self._generate(self.sku_b)

        self.assertEqual(response.status_code, 403)
        self.assertTrue(response.json()['is_error'])

    @override_settings(UIP_DRAFT_MODE=True)
    def test_own_sku_allowed(self):
        response = self._generate(self.sku_a)

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['is_error'])


class GenerateUipShelfLifeReserveTests(TestCase):
    """Ручная локальная генерация: резерв в ЧЗ по сроку годности (>40 дней)."""

    def setUp(self):
        self.admin = User.objects.create_superuser(
            username='gen-life', password='pass', email='a@a.a',
        )
        self.client.force_login(self.admin)

    @staticmethod
    def _make_sku(article, gtin, shelf_life):
        product = Product.objects.create(
            group=ProductGroupChoices.MILK,
            name=f'Продукт {article}',
            shelf_life_in_days=shelf_life,
            item_condition=StateConditionChoices.READY_ORDER_KM,
            card_status=CardStateChoices.PUBLISHED,
        )
        ProductPackaging.objects.create(
            product=product,
            level=PackagingLevelChoices.UNIT,
            gtin=gtin,
            quantity_inside=1,
        )
        return ProductSKU.objects.create(product=product, article=article)

    def _generate_local(self, sku):
        return self.client.post(
            '/cz/uip/generate/',
            data=json.dumps({
                'product_sku_id': str(sku.id),
                'production_date': '2026-01-01',
                'mode': 'local',
            }),
            content_type='application/json',
        )

    @override_settings(UIP_DRAFT_MODE=True)
    def test_long_shelf_life_reserved_in_cz(self):
        sku = self._make_sku('L45', '04601751026071', 45)

        with patch(
            'app_cz.services.party_service.reserve_parties_honest_sign',
        ) as mock_reserve:
            mock_reserve.return_value = {
                'is_error': False,
                'message_error': 'ОК',
                'lst_party_number_info': [],
            }
            response = self._generate_local(sku)

        self.assertEqual(response.status_code, 200)
        mock_reserve.assert_called()
        uip = UIP.objects.get(product_sku=sku)
        self.assertEqual(uip.status, PartyStatusChoices.RESERVED_LOCAL)

    @override_settings(UIP_DRAFT_MODE=True)
    def test_short_shelf_life_stays_draft(self):
        sku = self._make_sku('S14', '04601751026072', 14)

        with patch(
            'app_cz.services.party_service.reserve_parties_honest_sign',
        ) as mock_reserve:
            response = self._generate_local(sku)

        self.assertEqual(response.status_code, 200)
        mock_reserve.assert_not_called()
        uip = UIP.objects.get(product_sku=sku)
        self.assertEqual(uip.status, PartyStatusChoices.DRAFT)


class AdminBypassesFactoryScopeTests(TestCase):
    """Админ не ограничивается заводом ни в генерации, ни в действиях."""

    def setUp(self):
        self.factory_a = Factory.objects.create(name='Завод A')
        self.factory_b = Factory.objects.create(name='Завод B')
        self.sku_b = self._make_sku(self.factory_b, 'B-7', '04601751026031')

        self.uip_draft_b = UIP.objects.create(
            product_sku=self.sku_b,
            number='04601751026031001015003200000003',
            status=PartyStatusChoices.DRAFT,
        )
        self.uip_res_b = UIP.objects.create(
            product_sku=self.sku_b,
            number='04601751026031001015003200000004',
            status=PartyStatusChoices.RESERVED_LOCAL,
        )

        self.admin = User.objects.create_superuser(
            username='adm', password='pass', email='a@a.a',
        )
        # Привязан к заводу A, но действовать должен по любому заводу.
        UserFactory.objects.create(user=self.admin, factory=self.factory_a)
        self.client.force_login(self.admin)

    @staticmethod
    def _make_sku(factory, article, gtin):
        workshop = Workshop.objects.create(factory=factory, name=f'Цех {article}')
        line = Line.objects.create(workshop=workshop, name=f'Линия {article}')
        product = Product.objects.create(
            group=ProductGroupChoices.MILK,
            name=f'Продукт {article}',
            shelf_life_in_days=14,
            item_condition=StateConditionChoices.READY_ORDER_KM,
            card_status=CardStateChoices.PUBLISHED,
        )
        ProductPackaging.objects.create(
            product=product,
            level=PackagingLevelChoices.UNIT,
            gtin=gtin,
            quantity_inside=1,
        )
        sku = ProductSKU.objects.create(product=product, article=article)
        ProductProductionLocation.objects.create(product_sku=sku, line=line)
        return sku

    @override_settings(UIP_DRAFT_MODE=True)
    def test_admin_generates_for_foreign_sku(self):
        response = self.client.post(
            '/cz/uip/generate/',
            data=json.dumps({
                'product_sku_id': str(self.sku_b.id),
                'production_date': '2026-01-01',
                'mode': 'local',
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['is_error'])

    def test_admin_reserves_foreign_draft(self):
        with patch(
            'app_cz.views.reserve_parties_honest_sign',
            return_value={
                'is_error': False,
                'message_error': 'ОК',
                'lst_party_number_info': [],
            },
        ) as mock_reserve:
            response = self.client.post(
                '/cz/api/reserve-draft-uip/',
                data=json.dumps({'uip_id': str(self.uip_draft_b.id)}),
                content_type='application/json',
            )

        self.assertEqual(response.status_code, 200)
        mock_reserve.assert_called()
        self.uip_draft_b.refresh_from_db()
        self.assertEqual(
            self.uip_draft_b.status, PartyStatusChoices.RESERVED_LOCAL,
        )

    def test_admin_checks_foreign_uip_in_cz(self):
        with patch(
            'app_cz.services.party_service.check_registered_party_numbers',
            return_value={
                'is_error': False,
                'registered': {self.uip_res_b.number: True},
                'details': {},
            },
        ) as mock_check:
            response = self.client.post(
                '/cz/api/check-uip-cz/',
                data=json.dumps({'uip_id': str(self.uip_res_b.id)}),
                content_type='application/json',
            )

        self.assertEqual(response.status_code, 200)
        mock_check.assert_called_once()


class SuzOrdersServiceTests(TestCase):
    """Заказы кодов маркировки из СУЗ (POST /api/v3/orders/search)."""

    def setUp(self):
        self.account = SUZAccount.objects.create(
            is_active=True,
            certificate_name='Тестовый сертификат',
            serial_number='SN-TEST-1',
            inn='1234567890',
            oms_id='cdf12109-10d3-11e6-8b6f-0050569977a1',
            device_name='device',
            connection_identifier='conn',
            dynamic_token='token-123',
        )

    def _response(self, status_code=200, payload=None):
        response = Mock()
        response.status_code = status_code
        response.json.return_value = payload or {}
        return response

    def test_parses_orders_and_sends_filters(self):
        from app_cz.services import order_service

        payload = {
            'totalCount': 1,
            'results': [{
                'orderId': 'order-1',
                'orderStatus': 'READY',
                'createdTimestamp': 1737000000000,
                'serviceProviderId': 'SRV1',
                'productGroup': 'milk',
                'buffers': [{
                    'gtin': '04601751026019',
                    'totalCodes': 100,
                    'availableCodes': 90,
                }],
            }],
        }
        response = self._response(payload=payload)

        with patch.object(
            order_service.external_http, 'post', return_value=response,
        ) as post:
            result = order_service.get_suz_orders(
                page=2, limit=10, status='READY', order_id='order-1',
            )

        self.assertFalse(result['is_error'])
        self.assertEqual(result['total_count'], 1)
        self.assertEqual(result['orders'][0]['orderId'], 'order-1')

        kwargs = post.call_args.kwargs
        self.assertEqual(post.call_args.args[1], order_service.SUZ.order_search)
        self.assertEqual(kwargs['params'], {'omsId': self.account.oms_id})
        self.assertEqual(kwargs['headers']['clientToken'], 'token-123')
        self.assertEqual(kwargs['json'], {
            'filter': {
                'orderStatuses': ['READY'],
                'orderIds': ['order-1'],
            },
            'limit': 10,
            'page': 2,
        })

    def test_defaults_to_active_statuses(self):
        from app_cz.services import order_service

        response = self._response(payload={'totalCount': 0, 'results': []})
        with patch.object(
            order_service.external_http, 'post', return_value=response,
        ) as post:
            order_service.get_suz_orders()

        self.assertEqual(
            post.call_args.kwargs['json']['filter'],
            {'orderStatuses': list(order_service.ACTIVE_ORDER_STATUSES)},
        )

    def test_all_statuses_omits_filter(self):
        from app_cz.services import order_service

        response = self._response(payload={'totalCount': 0, 'results': []})
        with patch.object(
            order_service.external_http, 'post', return_value=response,
        ) as post:
            order_service.get_suz_orders(status='all')

        self.assertEqual(post.call_args.kwargs['json']['filter'], {})

    def test_requires_active_account(self):
        from app_cz.services import order_service

        SUZAccount.objects.update(is_active=False)
        result = order_service.get_suz_orders()

        self.assertTrue(result['is_error'])
        self.assertIn('не найдена', result['message'])

    def test_requires_token(self):
        from app_cz.services import order_service

        self.account.dynamic_token = ''
        self.account.save(update_fields=['dynamic_token'])
        result = order_service.get_suz_orders()

        self.assertTrue(result['is_error'])
        self.assertIn('токен', result['message'].lower())

    def test_http_error_is_returned(self):
        from app_cz.services import order_service

        response = self._response(
            status_code=401,
            payload={'errorMessage': 'Токен не действителен'},
        )
        with patch.object(order_service.external_http, 'post', return_value=response):
            result = order_service.get_suz_orders()

        self.assertTrue(result['is_error'])
        self.assertIn('401', result['message'])
        self.assertIn('Токен не действителен', result['message'])

    def test_network_error_is_returned(self):
        from app_cz.services import order_service

        with patch.object(
            order_service.external_http, 'post',
            side_effect=order_service.requests.exceptions.ConnectionError('boom'),
        ):
            result = order_service.get_suz_orders()

        self.assertTrue(result['is_error'])
        self.assertIn('соединения', result['message'])

    def test_close_order_sends_signed_request(self):
        from app_cz.services import order_service

        response = self._response(payload={'omsId': self.account.oms_id})
        with patch.object(
            order_service, 'unpinned_signed_data',
            return_value=(None, 'signature-b64'),
        ) as signer, patch.object(
            order_service.external_http, 'post', return_value=response,
        ) as post:
            result = order_service.close_suz_order('order-1')

        self.assertFalse(result['is_error'])
        signer.assert_called_once_with('{"orderId":"order-1"}')

        kwargs = post.call_args.kwargs
        self.assertEqual(post.call_args.args[1], order_service.SUZ.order_close)
        self.assertEqual(kwargs['params'], {'omsId': self.account.oms_id})
        self.assertEqual(kwargs['headers']['clientToken'], 'token-123')
        self.assertEqual(kwargs['headers']['X-Signature'], 'signature-b64')
        self.assertEqual(kwargs['data'], '{"orderId":"order-1"}')

    def test_close_order_requires_id(self):
        from app_cz.services import order_service

        result = order_service.close_suz_order('')

        self.assertTrue(result['is_error'])
        self.assertIn('идентификатор', result['message'].lower())

    def test_close_order_http_error(self):
        from app_cz.services import order_service

        response = self._response(
            status_code=400, payload={'errorMessage': 'Нельзя закрыть'},
        )
        with patch.object(
            order_service, 'unpinned_signed_data', return_value=(None, 'sig'),
        ), patch.object(order_service.external_http, 'post', return_value=response):
            result = order_service.close_suz_order('order-1')

        self.assertTrue(result['is_error'])
        self.assertIn('Нельзя закрыть', result['message'])

    def test_close_many_orders_aggregates_results(self):
        from app_cz.services import order_service

        def fake_close(order_id):
            if order_id == 'bad':
                return {'is_error': True, 'message': 'нельзя'}
            return {'is_error': False, 'message': ''}

        with patch.object(
            order_service, 'close_suz_order', side_effect=fake_close,
        ) as close:
            result = order_service.close_suz_orders(
                ['order-1', 'bad', 'order-2', 'order-1'],
            )

        self.assertFalse(result['is_error'])
        self.assertEqual(result['closed'], ['order-1', 'order-2'])
        self.assertEqual(
            result['failed'], [{'order_id': 'bad', 'message': 'нельзя'}],
        )
        self.assertEqual(
            [call.args[0] for call in close.call_args_list],
            ['order-1', 'bad', 'order-2'],
        )

    def test_close_many_requires_selection(self):
        from app_cz.services import order_service

        result = order_service.close_suz_orders([])

        self.assertTrue(result['is_error'])
        self.assertIn('Не выбрано', result['message'])

    def test_providers_mapping(self):
        from django.core.cache import cache

        from app_cz.services import order_service

        cache.delete('suz_providers')
        response = self._response(payload={
            'providers': [{
                'serviceProviderId': 'SRV1',
                'providerName': 'ООО "ПК ФЛЕКСО"',
                'taxIdentificationNumber': '4725008621',
            }],
        })

        with patch.object(
            order_service.external_http, 'get', return_value=response,
        ) as get:
            labels = order_service.get_suz_providers()

        self.assertEqual(
            labels, {'SRV1': 'ООО "ПК ФЛЕКСО" / 4725008621'},
        )
        self.assertEqual(get.call_args.args[1], order_service.SUZ.providers)
        self.assertEqual(
            get.call_args.kwargs['params'], {'omsId': self.account.oms_id},
        )
        self.assertEqual(
            get.call_args.kwargs['headers']['clientToken'], 'token-123',
        )
        cache.delete('suz_providers')


class SuzOrderCodesDownloadTests(TestCase):
    """Скачивание доступных кодов заказа из СУЗ в TXT."""

    def setUp(self):
        self.account = SUZAccount.objects.create(
            is_active=True,
            certificate_name='Тестовый сертификат',
            serial_number='SN-TEST-1',
            inn='1234567890',
            oms_id='cdf12109-10d3-11e6-8b6f-0050569977a1',
            device_name='device',
            connection_identifier='conn',
            dynamic_token='token-123',
        )

    def _order_result(self, buffers, order_id='order-1'):
        return {
            'is_error': False,
            'message': '',
            'total_count': 1,
            'orders': [{'orderId': order_id, 'buffers': buffers}],
            'page': 1,
            'limit': 1,
        }

    def _codes_response(self, codes, status_code=200, payload=None):
        response = Mock()
        response.status_code = status_code
        response.json.return_value = (
            payload if payload is not None else {'codes': codes}
        )
        return response

    def test_downloads_available_codes_as_txt(self):
        from app_cz.services import order_service

        order = self._order_result([{
            'gtin': '04601751026019',
            'availableCodes': 2,
            'bufferStatus': 'ACTIVE',
        }])
        response = self._codes_response(['code1', 'code2'])

        with patch.object(
            order_service, 'get_suz_orders', return_value=order,
        ), patch.object(
            order_service.external_http, 'get', return_value=response,
        ) as get:
            result = order_service.get_suz_order_codes('order-1')

        self.assertFalse(result['is_error'])
        self.assertEqual(result['count'], 2)
        self.assertEqual(result['content'], 'code1\r\ncode2\r\n')
        self.assertTrue(
            result['filename'].startswith('04601751026019_2_')
        )
        self.assertTrue(result['filename'].endswith('.txt'))

        kwargs = get.call_args.kwargs
        self.assertEqual(
            get.call_args.args[1],
            order_service.SUZ.download_codes_from_order,
        )
        self.assertEqual(kwargs['params'], {
            'omsId': self.account.oms_id,
            'orderId': 'order-1',
            'quantity': 2,
            'gtin': '04601751026019',
        })
        self.assertEqual(kwargs['headers']['clientToken'], 'token-123')

    def test_preserves_gs_separator_in_file(self):
        from app_cz.services import order_service

        order = self._order_result([{
            'gtin': '04601751026019',
            'availableCodes': 1,
        }])
        response = self._codes_response(['code1\x1d93tail'])

        with patch.object(
            order_service, 'get_suz_orders', return_value=order,
        ), patch.object(
            order_service.external_http, 'get', return_value=response,
        ):
            result = order_service.get_suz_order_codes('order-1')

        self.assertEqual(result['content'], 'code1\x1d93tail\r\n')

    def test_fetches_all_available_in_one_request(self):
        from app_cz.services import order_service

        order = self._order_result([{
            'gtin': '04601751026019',
            'availableCodes': 5,
        }])
        response = self._codes_response(['c1', 'c2', 'c3', 'c4', 'c5'])

        with patch.object(
            order_service, 'get_suz_orders', return_value=order,
        ), patch.object(
            order_service.external_http, 'get', return_value=response,
        ) as get:
            result = order_service.get_suz_order_codes('order-1')

        self.assertEqual(result['count'], 5)
        self.assertEqual(
            result['content'], 'c1\r\nc2\r\nc3\r\nc4\r\nc5\r\n',
        )
        self.assertEqual(get.call_count, 1)
        self.assertEqual(
            get.call_args.kwargs['params']['quantity'], 5,
        )

    def test_no_available_codes_returns_error(self):
        from app_cz.services import order_service

        order = self._order_result([{
            'gtin': '04601751026019',
            'availableCodes': 0,
            'bufferStatus': 'ACTIVE',
        }])

        with patch.object(
            order_service, 'get_suz_orders', return_value=order,
        ), patch.object(order_service.external_http, 'get') as get:
            result = order_service.get_suz_order_codes('order-1')

        self.assertTrue(result['is_error'])
        self.assertIn('нет доступных', result['message'].lower())
        get.assert_not_called()

    def test_service_provider_order_cannot_download(self):
        from app_cz.services import order_service

        order = self._order_result([{
            'gtin': '04601751026019',
            'availableCodes': 10,
            'bufferStatus': 'ACTIVE',
        }])
        order['orders'][0]['serviceProviderId'] = 'SRV1'

        with patch.object(
            order_service, 'get_suz_orders', return_value=order,
        ), patch.object(order_service.external_http, 'get') as get:
            result = order_service.get_suz_order_codes('order-1')

        self.assertTrue(result['is_error'])
        self.assertIn('сервис-провайдера', result['message'])
        get.assert_not_called()

    def test_closed_order_cannot_download(self):
        from app_cz.services import order_service

        order = self._order_result([{
            'gtin': '04601751026019',
            'availableCodes': 10,
            'bufferStatus': 'ACTIVE',
        }])
        order['orders'][0]['orderStatus'] = 'CLOSED'

        with patch.object(
            order_service, 'get_suz_orders', return_value=order,
        ), patch.object(order_service.external_http, 'get') as get:
            result = order_service.get_suz_order_codes('order-1')

        self.assertTrue(result['is_error'])
        self.assertIn('закрыт', result['message'].lower())
        get.assert_not_called()

    def test_closed_buffer_is_skipped(self):
        from app_cz.services import order_service

        order = self._order_result([{
            'gtin': '04601751026019',
            'availableCodes': 10,
            'bufferStatus': 'CLOSED',
        }])

        with patch.object(
            order_service, 'get_suz_orders', return_value=order,
        ), patch.object(order_service.external_http, 'get') as get:
            result = order_service.get_suz_order_codes('order-1')

        self.assertTrue(result['is_error'])
        get.assert_not_called()

    def test_multiple_gtins_are_combined(self):
        from app_cz.services import order_service

        order = self._order_result([
            {'gtin': '04601751026019', 'availableCodes': 1},
            {'gtin': '04601751026020', 'availableCodes': 1},
        ])
        responses = [
            self._codes_response(['c1']),
            self._codes_response(['c2']),
        ]

        with patch.object(
            order_service, 'get_suz_orders', return_value=order,
        ), patch.object(
            order_service.external_http, 'get', side_effect=responses,
        ) as get:
            result = order_service.get_suz_order_codes('order-1')

        self.assertEqual(result['count'], 2)
        self.assertEqual(result['content'], 'c1\r\nc2\r\n')
        self.assertTrue(result['filename'].startswith('order-1_2_'))
        self.assertEqual(get.call_count, 2)

    def test_suz_error_is_reported(self):
        from app_cz.services import order_service

        order = self._order_result([{
            'gtin': '04601751026019',
            'availableCodes': 10,
        }])
        response = self._codes_response(
            [],
            status_code=400,
            payload={'globalErrors': [{'error': 'Нет доступных кодов'}]},
        )

        with patch.object(
            order_service, 'get_suz_orders', return_value=order,
        ), patch.object(
            order_service.external_http, 'get', return_value=response,
        ):
            result = order_service.get_suz_order_codes('order-1')

        self.assertTrue(result['is_error'])
        self.assertIn('Нет доступных кодов', result['message'])

    def test_order_not_found(self):
        from app_cz.services import order_service

        with patch.object(
            order_service, 'get_suz_orders',
            return_value={
                'is_error': False,
                'orders': [],
                'total_count': 0,
            },
        ):
            result = order_service.get_suz_order_codes('order-404')

        self.assertTrue(result['is_error'])
        self.assertIn('не найден', result['message'])

    def test_requires_active_account(self):
        from app_cz.services import order_service

        SUZAccount.objects.update(is_active=False)
        order = self._order_result([{
            'gtin': '04601751026019',
            'availableCodes': 1,
        }])

        with patch.object(
            order_service, 'get_suz_orders', return_value=order,
        ):
            result = order_service.get_suz_order_codes('order-1')

        self.assertTrue(result['is_error'])
        self.assertIn('не найдена', result['message'])


@override_settings(
    SUZ_ACTIVE_ORDERS_LIMIT=90,
    SUZ_ORDERS_NOTIFICATION_EMAILS=['ops@test.local'],
)
class SuzOrdersNotificationTests(TestCase):
    """Уведомление о превышении числа активных заказов СУЗ."""

    def _orders_result(self, count, orders=None):
        return {
            'is_error': False,
            'message': '',
            'total_count': count,
            'orders': orders or [],
            'page': 1,
            'limit': 1,
        }

    def test_no_email_at_or_below_limit(self):
        from app_cz.services import order_service

        with patch.object(
            order_service, 'get_suz_orders',
            return_value=self._orders_result(90),
        ), patch('app_cz.services.reserve_monitor._notify') as notify:
            result = order_service.check_suz_active_orders_and_notify()

        self.assertFalse(result['is_error'])
        self.assertFalse(result['notified'])
        notify.assert_not_called()

    def test_email_above_limit(self):
        from app_cz.services import order_service

        orders = [{
            'orderId': 'order-1',
            'orderStatus': 'READY',
            'createdTimestamp': 1737000000000,
            'buffers': [{'totalCodes': 1200}],
        }]
        with patch.object(
            order_service, 'get_suz_orders',
            return_value=self._orders_result(91, orders),
        ), patch(
            'app_cz.services.reserve_monitor._notify',
            return_value={'sent': True},
        ) as notify:
            result = order_service.check_suz_active_orders_and_notify()

        self.assertTrue(result['notified'])
        self.assertFalse(result['is_error'])

        args, kwargs = notify.call_args
        subject, body, recipients = args
        self.assertIn('91', subject)
        self.assertIn('order-1', body)
        self.assertEqual(recipients, ['ops@test.local'])
        html = kwargs.get('html_message')
        self.assertIn('<table', html)
        self.assertIn('order-1', html)

    def test_email_sent_on_every_check(self):
        from app_cz.services import order_service

        orders = [{'orderId': 'order-1', 'orderStatus': 'READY', 'buffers': []}]
        with patch.object(
            order_service, 'get_suz_orders',
            return_value=self._orders_result(91, orders),
        ), patch(
            'app_cz.services.reserve_monitor._notify',
            return_value={'sent': True},
        ) as notify:
            first = order_service.check_suz_active_orders_and_notify()
            second = order_service.check_suz_active_orders_and_notify()

        self.assertTrue(first['notified'])
        self.assertTrue(second['notified'])
        self.assertEqual(notify.call_count, 2)

    def test_suz_error_returns_error_without_email(self):
        from app_cz.services import order_service

        with patch.object(
            order_service, 'get_suz_orders',
            return_value={
                'is_error': True,
                'message': 'нет токена',
                'total_count': 0,
                'orders': [],
                'page': 1,
                'limit': 1,
            },
        ), patch('app_cz.services.reserve_monitor._notify') as notify:
            result = order_service.check_suz_active_orders_and_notify()

        self.assertTrue(result['is_error'])
        notify.assert_not_called()

    def test_no_recipients_does_not_send(self):
        from app_cz.services import order_service

        with override_settings(SUZ_ORDERS_NOTIFICATION_EMAILS=[]), patch.object(
            order_service, 'get_suz_orders',
            return_value=self._orders_result(91, [{'orderId': 'o1'}]),
        ):
            result = order_service.check_suz_active_orders_and_notify()

        self.assertFalse(result['notified'])
        self.assertTrue(result['is_error'])
        self.assertIn('Письмо отправлено: False', result['message'])


class FindSkuPreferenceTests(TestCase):
    """Выбор SKU по GTIN: приоритет у артикула, привязанного к Молвест."""

    GTIN = '04601751026081'

    def setUp(self):
        self.factory = Factory.objects.create(name='Калач')
        self.product, self.old_sku, self.new_sku = _create_linked_sku_pair(
            self.GTIN, self.factory,
        )

    def test_find_sku_by_gtin_prefers_linked_article(self):
        self.assertEqual(
            str(party_service.find_sku_by_gtin(self.GTIN).id),
            str(self.new_sku.id),
        )

    def test_find_any_sku_by_gtin_prefers_linked_inactive(self):
        self.new_sku.is_active = False
        self.new_sku.save(update_fields=['is_active'])

        self.assertEqual(
            str(party_service.find_any_sku_by_gtin(self.GTIN).id),
            str(self.new_sku.id),
        )

    def test_find_sku_by_gtin_without_links_takes_first_article(self):
        self.new_sku.sku_links = []
        self.new_sku.save(update_fields=['sku_links'])

        self.assertEqual(
            str(party_service.find_sku_by_gtin(self.GTIN).id),
            str(self.old_sku.id),
        )


class ReceiveExternalTaskRelinksSkuTests(TestCase):
    """Задание завода перепривязывает УИП к артикулу этого завода."""

    GTIN = '04601751026082'
    NUMBER = '046017510260822610150000-0000001'

    def setUp(self):
        self.factory = Factory.objects.create(name='Калач')
        workshop = Workshop.objects.create(factory=self.factory, name='Цех 1')
        self.line = Line.objects.create(
            workshop=workshop, name='Линия-10 GEA-Робот',
        )
        self.product, self.old_sku, self.new_sku = _create_linked_sku_pair(
            self.GTIN, self.factory,
        )
        self.uip = UIP.objects.create(
            product_sku=self.old_sku,
            number=self.NUMBER,
            status=PartyStatusChoices.RESERVED_LOCAL,
        )

    def _receive(self, line_name=None, **extra):
        payload = {
            'uuid_str': 'task-relink-1',
            'status': 'В работе',
            'uip': self.NUMBER,
            'line': {'name': line_name or self.line.name},
        }
        payload.update(extra)
        return code_sync.receive_external_task(payload)

    def test_uip_relinked_to_factory_article(self):
        result = self._receive()

        self.assertFalse(result['has_error'])
        self.uip.refresh_from_db()
        self.assertEqual(str(self.uip.product_sku_id), str(self.new_sku.id))

    def test_unknown_factory_keeps_article(self):
        other = Factory.objects.create(name='Другой завод')
        other_line = Line.objects.create(
            workshop=Workshop.objects.create(factory=other, name='Цех 2'),
            name='Линия-2',
        )

        self._receive(line_name=other_line.name)

        self.uip.refresh_from_db()
        self.assertEqual(str(self.uip.product_sku_id), str(self.old_sku.id))

    def test_number_article_wins_when_both_skus_linked(self):
        # К заводу привязаны оба артикула, в задании артикула нет —
        # ориентируемся на артикул из номера УИП (91307), а не на алфавит.
        self.old_sku.sku_links = [{
            'system': 'molvest',
            'factory': str(self.factory.id),
            'factory_name': 'Калач',
            'active': True,
        }]
        self.old_sku.save(update_fields=['sku_links'])
        number = '04601751026082261015913070000000'
        uip = UIP.objects.create(
            product_sku=self.old_sku,
            number=number,
            status=PartyStatusChoices.RESERVED_LOCAL,
        )

        self._receive(uip=number)

        uip.refresh_from_db()
        self.assertEqual(str(uip.product_sku_id), str(self.new_sku.id))


class RelinkUipSkusCommandTests(TestCase):
    """Команда relink_uip_skus перепривязывает существующие УИП."""

    GTIN = '04601751026083'

    def setUp(self):
        self.factory = Factory.objects.create(name='Калач')
        workshop = Workshop.objects.create(factory=self.factory, name='Цех 1')
        self.line = Line.objects.create(workshop=workshop, name='Линия-1')
        self.product, self.old_sku, self.new_sku = _create_linked_sku_pair(
            self.GTIN, self.factory,
        )
        self.uip_1 = self._uip('046017510260832610150000-0000001')
        self.uip_2 = self._uip('046017510260832610150000-0000002')

    def _uip(self, number):
        uip = UIP.objects.create(
            product_sku=self.old_sku,
            number=number,
            status=PartyStatusChoices.RESERVED_LOCAL,
        )
        ProductionParty.objects.create(
            uip=uip,
            production_party='1',
            external_number_task=f'task-{number}',
            line=self.line,
        )
        return uip

    def test_command_relinks_uips(self):
        out = StringIO()

        call_command('relink_uip_skus', stdout=out)

        self.uip_1.refresh_from_db()
        self.uip_2.refresh_from_db()
        self.assertEqual(
            str(self.uip_1.product_sku_id), str(self.new_sku.id),
        )
        self.assertEqual(
            str(self.uip_2.product_sku_id), str(self.new_sku.id),
        )
        self.assertIn('перепривязано 2', out.getvalue())

    def test_dry_run_does_not_change(self):
        out = StringIO()

        call_command('relink_uip_skus', '--dry-run', stdout=out)

        self.uip_1.refresh_from_db()
        self.assertEqual(
            str(self.uip_1.product_sku_id), str(self.old_sku.id),
        )
        self.assertIn('перепривязано 2', out.getvalue())

    def test_limit_processes_only_first(self):
        call_command('relink_uip_skus', '--limit', '1', stdout=StringIO())

        self.uip_1.refresh_from_db()
        self.uip_2.refresh_from_db()
        self.assertEqual(
            str(self.uip_1.product_sku_id), str(self.new_sku.id),
        )
        self.assertEqual(
            str(self.uip_2.product_sku_id), str(self.old_sku.id),
        )

    def test_article_filter_limits_scope(self):
        self.uip_1.product_sku = self.new_sku
        self.uip_1.save(update_fields=['product_sku'])
        out = StringIO()

        call_command('relink_uip_skus', '--article', '91229', stdout=out)

        self.uip_1.refresh_from_db()
        self.uip_2.refresh_from_db()
        self.assertEqual(
            str(self.uip_1.product_sku_id), str(self.new_sku.id),
        )
        self.assertEqual(
            str(self.uip_2.product_sku_id), str(self.new_sku.id),
        )
        self.assertIn('проверено УИП 1', out.getvalue())

    def test_number_article_wins_when_both_skus_linked(self):
        # Оба артикула привязаны к заводу; номер УИП собран из 91307.
        self.old_sku.sku_links = [{
            'system': 'molvest',
            'factory': str(self.factory.id),
            'factory_name': 'Калач',
            'active': True,
        }]
        self.old_sku.save(update_fields=['sku_links'])
        number = '04601751026083261015913070000000'
        uip = self._uip(number)

        call_command('relink_uip_skus', '--number', number, stdout=StringIO())

        uip.refresh_from_db()
        self.assertEqual(str(uip.product_sku_id), str(self.new_sku.id))


class ReceiveExternalTaskLineResolutionTests(TestCase):
    """Линия внешнего задания сопоставляется устойчиво (имя/цех/завод/uuid)."""

    def setUp(self):
        self.factory_a = Factory.objects.create(
            name='Калач', ip_address='127.0.0.1', port_address=8000,
        )
        self.ws_a = Workshop.objects.create(factory=self.factory_a, name='Цех A')
        self.line_a = Line.objects.create(
            workshop=self.ws_a, name='Линия 12 весовой сыр 5',
        )
        self.factory_b = Factory.objects.create(name='Другой завод')
        self.ws_b = Workshop.objects.create(factory=self.factory_b, name='Цех B')
        self.line_b = Line.objects.create(
            workshop=self.ws_b, name='Линия 12 весовой сыр 5',
        )

    def _receive(self, **payload):
        payload.setdefault('status', 'В работе')
        return code_sync.receive_external_task(payload)

    def _party(self, task_uuid):
        return ProductionParty.objects.get(external_number_task=task_uuid)

    def test_normalizes_name_case_and_spaces(self):
        result = self._receive(
            uuid_str='task-line-norm',
            line={'name': '  линия 12   ВЕСОВОЙ сыр 5 '},
            workshop={'name': 'цех a'},
        )

        self.assertFalse(result['has_error'])
        self.assertEqual(
            str(self._party('task-line-norm').line_id), str(self.line_a.id),
        )

    def test_workshop_disambiguates_same_line_name(self):
        result = self._receive(
            uuid_str='task-line-ws',
            line={'name': self.line_b.name},
            workshop={'name': 'Цех B'},
        )

        self.assertFalse(result['has_error'])
        self.assertEqual(
            str(self._party('task-line-ws').line_id), str(self.line_b.id),
        )

    def test_source_factory_disambiguates_same_line_name(self):
        result = code_sync.receive_external_task({
            'uuid_str': 'task-line-factory',
            'status': 'В работе',
            'line': {'name': self.line_a.name},
        }, source_factory=self.factory_b)

        self.assertFalse(result['has_error'])
        self.assertEqual(
            str(self._party('task-line-factory').line_id),
            str(self.line_b.id),
        )

    def test_line_uuid_wins_over_renamed_name(self):
        result = self._receive(
            uuid_str='task-line-uuid',
            line={'name': 'Новое имя', 'uuid_str': str(self.line_a.id)},
        )

        self.assertFalse(result['has_error'])
        self.assertEqual(
            str(self._party('task-line-uuid').line_id), str(self.line_a.id),
        )

    def test_missing_line_inferred_from_uip_production_location(self):
        sku = _create_sku()
        line = Line.objects.create(workshop=self.ws_a, name='Линия для УИП')
        ProductProductionLocation.objects.create(product_sku=sku, line=line)
        uip = UIP.objects.create(
            product_sku=sku,
            number='04601751026019260101500320000000',
            status=PartyStatusChoices.RESERVED_LOCAL,
        )

        result = self._receive(
            uuid_str='task-line-uip',
            uip=uip.number,
            line=None,
        )

        self.assertFalse(result['has_error'])
        self.assertEqual(
            str(self._party('task-line-uip').line_id), str(line.id),
        )

    def test_get_factory_falls_back_to_uip_production_locations(self):
        sku = _create_sku()
        ProductProductionLocation.objects.create(
            product_sku=sku, line=self.line_a,
        )
        uip = UIP.objects.create(
            product_sku=sku,
            number='04601751026019260101500320000001',
            status=PartyStatusChoices.RESERVED_LOCAL,
        )
        party = ProductionParty.objects.create(
            uip=uip,
            production_party='1',
            external_number_task='task-line-fallback',
        )

        self.assertEqual(
            str(code_sync.get_factory_for_party(party).id),
            str(self.factory_a.id),
        )

    def test_get_factory_ambiguous_joint_production_returns_none(self):
        sku = _create_sku()
        ProductProductionLocation.objects.create(
            product_sku=sku, line=self.line_a,
        )
        ProductProductionLocation.objects.create(
            product_sku=sku, line=self.line_b,
        )
        uip = UIP.objects.create(
            product_sku=sku,
            number='04601751026019260101500320000002',
            status=PartyStatusChoices.RESERVED_LOCAL,
        )
        party = ProductionParty.objects.create(
            uip=uip,
            production_party='1',
            external_number_task='task-line-ambiguous',
        )

        self.assertIsNone(code_sync.get_factory_for_party(party))

    def test_get_factory_falls_back_to_other_party_same_uip(self):
        sku = _create_sku()
        uip = UIP.objects.create(
            product_sku=sku,
            number='04601751026019260101500320000005',
            status=PartyStatusChoices.RESERVED_LOCAL,
        )
        ProductionParty.objects.create(
            uip=uip,
            line=self.line_b,
            production_party='1',
            external_number_task='task-line-history-1',
        )
        party = ProductionParty.objects.create(
            uip=uip,
            production_party='2',
            external_number_task='task-line-history-2',
        )

        self.assertEqual(
            str(code_sync.get_factory_for_party(party).id),
            str(self.factory_b.id),
        )

    def test_renamed_line_falls_back_to_uip_location_at_source_factory(self):
        sku = _create_sku()
        line = Line.objects.create(workshop=self.ws_a, name='Линия старая')
        ProductProductionLocation.objects.create(product_sku=sku, line=line)
        uip = UIP.objects.create(
            product_sku=sku,
            number='04601751026019260101500320000004',
            status=PartyStatusChoices.RESERVED_LOCAL,
        )

        result = code_sync.receive_external_task({
            'uuid_str': 'task-line-renamed',
            'status': 'В работе',
            'uip': uip.number,
            'line': {'name': 'Линия новая'},
        }, source_factory=self.factory_a)

        self.assertFalse(result['has_error'])
        self.assertEqual(
            str(self._party('task-line-renamed').line_id), str(line.id),
        )

    def test_missing_line_created_in_known_workshop(self):
        result = code_sync.receive_external_task({
            'uuid_str': 'task-line-create',
            'status': 'В работе',
            'line': {'name': 'ULMA 300'},
            'workshop': {'name': 'Цех A'},
        }, source_factory=self.factory_a)

        self.assertFalse(result['has_error'])
        party = self._party('task-line-create')
        self.assertIsNotNone(party.line_id)
        self.assertEqual(party.line.name, 'ULMA 300')
        self.assertEqual(
            str(party.line.workshop_id), str(self.ws_a.id),
        )

    def test_missing_workshop_and_line_created_at_source_factory(self):
        result = code_sync.receive_external_task({
            'uuid_str': 'task-line-create-ws',
            'status': 'В работе',
            'line': {'name': 'Новая линия'},
            'workshop': {'name': 'Новый цех'},
        }, source_factory=self.factory_a)

        self.assertFalse(result['has_error'])
        party = self._party('task-line-create-ws')
        self.assertIsNotNone(party.line_id)
        self.assertEqual(party.line.name, 'Новая линия')
        self.assertEqual(party.line.workshop.name, 'Новый цех')
        self.assertEqual(
            str(party.line.workshop.factory_id), str(self.factory_a.id),
        )

    def test_sync_codes_infers_line_and_factory_url(self):
        sku = _create_sku()
        line = Line.objects.create(
            workshop=self.ws_a, name='Линия для синхронизации',
        )
        ProductProductionLocation.objects.create(product_sku=sku, line=line)
        uip = UIP.objects.create(
            product_sku=sku,
            number='04601751026019260101500320000003',
            status=PartyStatusChoices.RESERVED_LOCAL,
        )
        party = ProductionParty.objects.create(
            uip=uip,
            production_party='1',
            external_number_task='task-line-sync',
            is_external=True,
            status=ProductionPartyStatusChoices.WORK,
        )

        with patch.object(
            code_sync, 'sync_codes_task',
            return_value={'has_error': False},
        ) as mock_sync:
            code_sync.sync_codes_for_party(party)

        party.refresh_from_db()
        self.assertEqual(str(party.line_id), str(line.id))
        self.assertEqual(
            mock_sync.call_args.kwargs['url'], 'http://127.0.0.1:8000',
        )


class UpsertCodesParentLinksTests(TestCase):
    """Связи агрегации (parent_code) проставляются пакетно и корректно."""

    def test_links_children_to_parent(self):
        factory = Factory.objects.create(name='Завод')
        workshop = Workshop.objects.create(factory=factory, name='Цех')
        line = Line.objects.create(workshop=workshop, name='Линия')
        sku = _create_sku()
        sku.product.packagings.create(
            level=PackagingLevelChoices.GROUP,
            gtin='04601751026027',
            quantity_inside=6,
        )
        uip = UIP.objects.create(
            product_sku=sku,
            number='04601751026019260101500320000010',
            status=PartyStatusChoices.RESERVED_LOCAL,
        )
        party = ProductionParty.objects.create(
            uip=uip,
            line=line,
            production_party='1',
            external_number_task='task-parent-links',
        )
        default_packaging = sku.product.packagings.get(
            level=PackagingLevelChoices.UNIT,
        )

        stats = code_sync._upsert_codes(
            party,
            default_packaging,
            [
                {'code': 'GROUP001', 'level': PackagingLevelChoices.GROUP},
                {
                    'code': 'UNIT001',
                    'level': PackagingLevelChoices.UNIT,
                    'parent_code': 'GROUP001',
                },
                {
                    'code': 'UNIT002',
                    'level': PackagingLevelChoices.UNIT,
                    'parent_code': 'GROUP001',
                },
            ],
        )

        self.assertEqual(stats['created'], 3)
        group = CISCode.objects.get(code='GROUP001')
        unit_1 = CISCode.objects.get(code='UNIT001')
        unit_2 = CISCode.objects.get(code='UNIT002')
        self.assertIsNone(group.parent_id)
        self.assertEqual(unit_1.parent_id, group.id)
        self.assertEqual(unit_2.parent_id, group.id)
