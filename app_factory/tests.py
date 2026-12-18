# app_factory/tests.py

"""
Тесты проверки активности продуктов через серверы «Молвест.Маркировка».

`sync_product_activity` запрашивает product-list с сервера каждого завода
и деактивирует SKU, отсутствующие в списке или помеченные `active=false`.
"""

from unittest.mock import Mock, patch

from django.test import SimpleTestCase, TestCase

from app_factory.gtin import (
    is_valid_gtin,
    normalize_gtin,
    normalize_gtin_strict,
)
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
    Workshop,
)
from app_factory.services.nk_sync_service import sync_nk_to_products
from app_factory.services.product_activity_sync import sync_product_activity
from app_factory.selectors import find_sku_for_factory, prefer_linked_skus


def create_sku_with_line(factory, article, gtin):
    """Создаёт продукт + SKU + потребительскую упаковку + место производства."""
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
    ProductProductionLocation.objects.create(
        product_sku=sku,
        line=factory.workshop_set.first().line_set.first(),
    )
    return product, sku


class GtinNormalizationTests(SimpleTestCase):
    """Единая нормализация GTIN для НК и Молвеста."""

    def test_normalize_gtin_pads_short_digit_values(self):
        self.assertEqual(normalize_gtin('4601751029270'), '04601751029270')
        self.assertEqual(normalize_gtin(' 4601751029270 '), '04601751029270')
        self.assertEqual(normalize_gtin('04601751029270'), '04601751029270')

    def test_normalize_gtin_keeps_invalid_values(self):
        self.assertEqual(normalize_gtin(''), '')
        self.assertEqual(normalize_gtin(None), '')
        self.assertEqual(normalize_gtin('abc'), 'abc')

    def test_strict_accepts_only_8_13_and_14_digits(self):
        self.assertEqual(
            normalize_gtin_strict('4601751029270'), '04601751029270',
        )
        self.assertEqual(
            normalize_gtin_strict('4601751020611'), '04601751020611',
        )
        self.assertEqual(
            normalize_gtin_strict('12345670'), '00000012345670',
        )
        self.assertIsNone(normalize_gtin_strict('123'))
        self.assertIsNone(normalize_gtin_strict('123456789012345'))
        self.assertIsNone(normalize_gtin_strict('abc'))

    def test_strict_rejects_bad_check_digit(self):
        self.assertTrue(is_valid_gtin('4601751020611'))
        self.assertTrue(is_valid_gtin('04601751020611'))
        self.assertFalse(is_valid_gtin('4601751020612'))
        self.assertIsNone(normalize_gtin_strict('4601751020612'))
        self.assertIsNone(normalize_gtin_strict('04601751020612'))

class PackagingValidationTests(TestCase):
    def test_packaging_validator_rejects_bad_check_digit(self):
        product = Product.objects.create(
            group=ProductGroupChoices.MILK,
            name='Творог',
            shelf_life_in_days=14,
            item_condition=StateConditionChoices.READY_ORDER_KM,
            card_status=CardStateChoices.PUBLISHED,
        )
        packaging = ProductPackaging(
            product=product,
            level=PackagingLevelChoices.UNIT,
            gtin='04601751020612',
            quantity_inside=1,
        )
        with self.assertRaises(Exception) as ctx:
            packaging.full_clean()
        self.assertIn('контрольная сумма', str(ctx.exception))


class ProductActivitySyncTests(TestCase):
    def setUp(self):
        self.factory = Factory.objects.create(
            name='Тестовый завод',
            ip_address='127.0.0.1',
            port_address=8000,
            is_active=True,
        )
        workshop = Workshop.objects.create(factory=self.factory, name='Цех 1')
        Line.objects.create(workshop=workshop, name='Линия 1')

    def _sync(self, product_list):
        with patch(
            'app_factory.services.product_activity_sync.fetch_factory_products',
            return_value=product_list,
        ):
            return sync_product_activity()

    def test_activity_from_molvest_activates_and_deactivates(self):
        _, sku_active = create_sku_with_line(
            self.factory, 'A1', '04601751026011',
        )
        _, sku_disabled = create_sku_with_line(
            self.factory, 'A2', '04601751026012',
        )
        _, sku_missing = create_sku_with_line(
            self.factory, 'A3', '04601751026013',
        )
        # A3 выключен в СУП, но в Молвест активен — должен включиться.
        sku_missing.is_active = False
        sku_missing.save(update_fields=['is_active'])

        result = self._sync([
            {'code': 'A1', 'name': 'A1', 'gtin': '04601751026011',
             'uuid_str': str(sku_active.product_id), 'active': True},
            {'code': 'A2', 'name': 'A2', 'gtin': '04601751026012',
             'uuid_str': str(sku_disabled.product_id), 'active': False},
            {'code': 'A3', 'name': 'A3', 'gtin': '04601751026013',
             'uuid_str': str(sku_missing.product_id), 'active': True},
        ])

        self.assertFalse(result['is_error'])
        sku_active.refresh_from_db()
        sku_disabled.refresh_from_db()
        sku_missing.refresh_from_db()
        self.assertTrue(sku_active.is_active)
        self.assertFalse(sku_disabled.is_active)
        self.assertTrue(sku_missing.is_active)

    def test_sku_links_filled_per_factory(self):
        _, sku = create_sku_with_line(self.factory, 'L1', '04601751026051')

        self._sync([
            {'code': 'L1', 'name': 'L1', 'gtin': '04601751026051',
             'uuid_str': str(sku.product_id), 'active': True},
        ])

        sku.refresh_from_db()
        self.assertEqual(len(sku.sku_links), 1)
        link = sku.sku_links[0]
        self.assertEqual(link['system'], 'molvest')
        self.assertEqual(link['article'], 'L1')
        self.assertEqual(link['gtin'], '04601751026051')
        self.assertEqual(link['factory'], str(self.factory.id))
        self.assertTrue(link['active'])

    def test_sku_links_normalizes_gtin(self):
        _, sku = create_sku_with_line(self.factory, 'L2', '04601751020611')

        result = self._sync([
            {'code': 'L2', 'name': 'L2', 'gtin': '4601751020611',
             'uuid_str': str(sku.product_id), 'active': True},
        ])

        sku.refresh_from_db()
        self.assertEqual(sku.sku_links[0]['gtin'], '04601751020611')
        self.assertEqual(result['warnings'], [])

    def test_sku_links_warns_about_invalid_gtin(self):
        _, sku = create_sku_with_line(self.factory, 'L3', '04601751026051')

        result = self._sync([
            {'code': 'L3', 'name': 'L3', 'gtin': '04601751026051',
             'uuid_str': str(sku.product_id), 'active': True},
        ])

        sku.refresh_from_db()
        self.assertEqual(sku.sku_links[0]['gtin'], '04601751026051')
        self.assertEqual(len(result['warnings']), 1)
        self.assertIn('некорректный GTIN', result['warnings'][0])

    def test_creates_missing_sku_by_article(self):
        product, _ = create_sku_with_line(self.factory, 'N1', '04601751026061')

        self._sync([
            {'code': 'N1', 'name': 'N1', 'gtin': '04601751026061',
             'uuid_str': str(product.id), 'active': True},
            # Второй артикул того же продукта (пластинка сменилась).
            {'code': 'N1-1', 'name': 'N1 (новая)', 'gtin': '04601751026061',
             'uuid_str': str(product.id), 'active': True},
        ])

        self.assertTrue(
            ProductSKU.objects.filter(product=product, article='N1-1').exists()
        )

    def test_product_deactivated_when_no_active_sku(self):
        product, sku = create_sku_with_line(
            self.factory, 'B1', '04601751026021',
        )

        self._sync([
            {'code': 'B1', 'name': 'B1', 'gtin': '04601751026021',
             'uuid_str': str(product.id), 'active': False},
        ])

        product.refresh_from_db()
        sku.refresh_from_db()
        self.assertFalse(sku.is_active)
        self.assertFalse(product.is_active)

    def test_failed_factory_does_not_deactivate(self):
        _, sku = create_sku_with_line(self.factory, 'D1', '04601751026041')

        result = self._sync(None)  # сервер недоступен

        sku.refresh_from_db()
        self.assertTrue(result['is_error'])
        self.assertIn(str(self.factory.id), result['failed_factories'])
        self.assertTrue(sku.is_active)

    def test_live_uip_protects_sku_from_deactivation(self):
        from app_uip.models import UIP, PartyStatusChoices

        product, sku = create_sku_with_line(self.factory, 'P1', '04601751026071')
        UIP.objects.create(
            product_sku=sku,
            number='04601751026071260101500320000000',
            status=PartyStatusChoices.RESERVED_LOCAL,
        )

        result = self._sync([
            {'code': 'P1', 'name': 'P1', 'gtin': '04601751026071',
             'uuid_str': str(product.id), 'active': False},
        ])

        sku.refresh_from_db()
        product.refresh_from_db()
        self.assertTrue(sku.is_active)      # защищён живым УИП
        self.assertTrue(product.is_active)
        self.assertEqual(result['skus_protected'], 1)

    def _push_patch(self, return_value=True):
        return patch(
            'app_factory.services.product_activity_sync.push_product_uip_type',
            return_value=return_value,
        )

    def test_uip_type_pushed_when_molvest_differs(self):
        _, sku = create_sku_with_line(self.factory, 'T1', '04601751026081')
        sku.type_formation_uip = TypeFormationUIP.party_beginning
        sku.save(update_fields=['type_formation_uip'])

        with self._push_patch() as mock_push:
            result = self._sync([
                {'code': 'T1', 'name': 'T1', 'gtin': '04601751026081',
                 'uuid_str': str(sku.product_id), 'active': True,
                 'type_formation_uip': TypeFormationUIP.general.value},
            ])

        mock_push.assert_called_once_with(
            'http://127.0.0.1:8000', 'T1', TypeFormationUIP.party_beginning.value,
        )
        self.assertEqual(result['uip_types_pushed'], 1)
        self.assertEqual(result['uip_types_failed'], 0)

    def test_uip_type_not_pushed_when_equal(self):
        _, sku = create_sku_with_line(self.factory, 'T2', '04601751026082')

        with self._push_patch() as mock_push:
            result = self._sync([
                {'code': 'T2', 'name': 'T2', 'gtin': '04601751026082',
                 'uuid_str': str(sku.product_id), 'active': True,
                 'type_formation_uip': TypeFormationUIP.general.value},
            ])

        mock_push.assert_not_called()
        self.assertEqual(result['uip_types_pushed'], 0)

    def test_uip_type_skipped_when_molvest_field_absent(self):
        _, sku = create_sku_with_line(self.factory, 'T3', '04601751026083')
        sku.type_formation_uip = TypeFormationUIP.natura
        sku.save(update_fields=['type_formation_uip'])

        with self._push_patch() as mock_push:
            result = self._sync([
                {'code': 'T3', 'name': 'T3', 'gtin': '04601751026083',
                 'uuid_str': str(sku.product_id), 'active': True},
            ])

        mock_push.assert_not_called()
        self.assertEqual(result['uip_types_pushed'], 0)
        self.assertEqual(result['uip_types_failed'], 0)

    def test_uip_type_push_failure_counted(self):
        _, sku = create_sku_with_line(self.factory, 'T4', '04601751026084')
        sku.type_formation_uip = TypeFormationUIP.party_end
        sku.save(update_fields=['type_formation_uip'])

        with self._push_patch(return_value=False):
            result = self._sync([
                {'code': 'T4', 'name': 'T4', 'gtin': '04601751026084',
                 'uuid_str': str(sku.product_id), 'active': True,
                 'type_formation_uip': TypeFormationUIP.general.value},
            ])

        self.assertEqual(result['uip_types_failed'], 1)
        self.assertTrue(result['is_error'])


class NKShelfLifeTests(TestCase):
    """Срок годности продукта берётся из атрибутов карточки НК."""

    def test_extract_shelf_life_days(self):
        from app_factory.services.nk_sync_service import _extract_shelf_life_days

        raw = {'good_attrs': [
            {'attr_name': 'Срок годности', 'attr_value': '180'},
        ]}
        self.assertEqual(_extract_shelf_life_days(raw), 180)

    def test_extract_shelf_life_missing_returns_none(self):
        from app_factory.services.nk_sync_service import _extract_shelf_life_days

        self.assertIsNone(_extract_shelf_life_days({'good_attrs': []}))
        self.assertIsNone(
            _extract_shelf_life_days(
                {'good_attrs': [{'attr_name': 'Что-то', 'attr_value': '5'}]}
            )
        )

    def test_extract_shelf_life_parses_prefixed_value(self):
        from app_factory.services.nk_sync_service import _extract_shelf_life_days

        raw = {'good_attrs': [
            {'attr_name': 'Срок годности', 'attr_value': '90 суток'},
        ]}
        self.assertEqual(_extract_shelf_life_days(raw), 90)

    def test_extract_shelf_life_hours_to_days(self):
        """72 часа из НК — это 3 дня, а не 72 дня."""
        from app_factory.services.nk_sync_service import _extract_shelf_life_days

        raw = {'good_attrs': [{
            'attr_name': 'Срок годности',
            'attr_value': '72',
            'attr_value_type': 'ч.',
        }]}
        self.assertEqual(_extract_shelf_life_days(raw), 3)

    def test_extract_shelf_life_hours_from_value(self):
        from app_factory.services.nk_sync_service import _extract_shelf_life_days

        raw = {'good_attrs': [{
            'attr_name': 'Срок годности',
            'attr_value': '72 ч.',
        }]}
        self.assertEqual(_extract_shelf_life_days(raw), 3)

    def test_extract_shelf_life_hours_rounds_up(self):
        from app_factory.services.nk_sync_service import _extract_shelf_life_days

        raw = {'good_attrs': [{
            'attr_name': 'Срок годности',
            'attr_value': '25',
            'attr_value_type': 'час.',
        }]}
        self.assertEqual(_extract_shelf_life_days(raw), 2)

    def test_extract_shelf_life_minutes_to_days(self):
        from app_factory.services.nk_sync_service import _extract_shelf_life_days

        raw = {'good_attrs': [{
            'attr_name': 'Срок годности',
            'attr_value': '30',
            'attr_value_type': 'мин.',
        }]}
        self.assertEqual(_extract_shelf_life_days(raw), 1)


class PackagingSharedAcrossArticlesTests(TestCase):
    """Упаковка по GTIN общая для артикулов; активность артикула её не гасит."""

    def _product(self, name):
        return Product.objects.create(
            group=ProductGroupChoices.MILK,
            name=name,
            shelf_life_in_days=14,
            item_condition=StateConditionChoices.READY_ORDER_KM,
            card_status=CardStateChoices.PUBLISHED,
        )

    def test_second_article_does_not_deactivate_packaging(self):
        from app_factory.services.molvest_reference_sync import (
            _sync_product_details,
        )

        product = self._product('Творог')
        summary = {
            'skus_created': 0, 'packagings_created': 0,
            'locations_created': 0, 'skipped': 0,
        }
        lines = {}

        # Первый артикул активен → создаётся UNIT-упаковка.
        _sync_product_details(
            product,
            {'code': '15652', 'gtin': '04601751027917', 'active': True},
            '15652', '04601751027917', True, summary, lines,
        )
        packaging = ProductPackaging.objects.get(gtin='04601751027917')
        self.assertTrue(packaging.is_active)

        # Второй (архивный) артикул того же GTIN не должен гасить упаковку.
        _sync_product_details(
            product,
            {'code': '15638', 'gtin': '04601751027917', 'active': False},
            '15638', '04601751027917', False, summary, lines,
        )
        packaging.refresh_from_db()
        self.assertTrue(packaging.is_active)
        # Упаковка одна (по GTIN), не задублирована.
        self.assertEqual(
            ProductPackaging.objects.filter(gtin='04601751027917').count(), 1
        )


class SkuFactoryLinkTests(TestCase):
    """Несколько артикулов на один GTIN: выбор по привязке к заводу."""

    def setUp(self):
        self.factory = Factory.objects.create(name='Калач')
        self.other_factory = Factory.objects.create(name='Другой завод')
        self.product = Product.objects.create(
            group=ProductGroupChoices.MILK,
            name='Сыр Natura',
            shelf_life_in_days=45,
            item_condition=StateConditionChoices.READY_ORDER_KM,
            card_status=CardStateChoices.PUBLISHED,
        )
        # Старый артикул — первый по алфавиту, без привязки к Молвест.
        self.old_sku = ProductSKU.objects.create(
            product=self.product, article='91229',
        )
        # Актуальный артикул завода «Калач».
        self.new_sku = ProductSKU.objects.create(
            product=self.product,
            article='91307',
            sku_links=[{
                'system': 'molvest',
                'molvest_uuid': str(self.product.id),
                'gtin': '04601751024916',
                'article': '91307',
                'factory': str(self.factory.id),
                'factory_name': 'Калач',
                'active': True,
            }],
        )

    def test_find_sku_for_factory_by_id(self):
        self.assertEqual(
            str(find_sku_for_factory(self.product, self.factory).id),
            str(self.new_sku.id),
        )

    def test_find_sku_for_factory_by_name(self):
        # Другой id, но то же имя завода — сопоставление по имени.
        same_name = Factory(name='Калач')
        self.assertEqual(
            str(find_sku_for_factory(self.product, same_name).id),
            str(self.new_sku.id),
        )

    def test_find_sku_for_factory_unknown_factory(self):
        self.assertIsNone(
            find_sku_for_factory(self.product, self.other_factory),
        )

    def test_find_sku_for_factory_without_product(self):
        self.assertIsNone(find_sku_for_factory(None, self.factory))

    def test_find_sku_for_factory_prefers_article_prefix(self):
        # Оба артикула привязаны к заводу: артикул из задания важнее алфавита.
        self.old_sku.sku_links = [{
            'system': 'molvest',
            'factory': str(self.factory.id),
            'factory_name': 'Калач',
            'active': True,
        }]
        self.old_sku.save(update_fields=['sku_links'])

        self.assertEqual(
            str(find_sku_for_factory(
                self.product, self.factory, article_prefix='91229',
            ).id),
            str(self.old_sku.id),
        )
        self.assertEqual(
            str(find_sku_for_factory(
                self.product, self.factory, article_prefix='91307',
            ).id),
            str(self.new_sku.id),
        )

    def test_prefer_linked_skus_puts_linked_first(self):
        articles = [
            sku.article for sku in prefer_linked_skus(self.product.skus.all())
        ]
        self.assertEqual(articles, ['91307', '91229'])

    def test_prefer_linked_skus_active_link_before_inactive(self):
        # У «старого» артикула привязка неактивная — он остаётся позади.
        self.old_sku.sku_links = [{
            'system': 'molvest',
            'factory': str(self.other_factory.id),
            'factory_name': 'Другой завод',
            'active': False,
        }]
        self.old_sku.save(update_fields=['sku_links'])

        articles = [
            sku.article for sku in prefer_linked_skus(self.product.skus.all())
        ]
        self.assertEqual(articles, ['91307', '91229'])


class NationalCatalogSetShelfLifeTests(TestCase):
    """Срок годности набора = минимум по вложенным товарам."""

    @staticmethod
    def _raw(gtin, shelf_life=None, set_gtins=None):
        raw = {
            'identified_by': [{
                'type': 'gtin',
                'level': 'trade-unit',
                'value': gtin,
                'multiplier': 1,
            }],
            'good_attrs': [],
        }
        if shelf_life is not None:
            raw['good_attrs'].append({
                'attr_name': 'Срок годности',
                'attr_value': str(shelf_life),
                'attr_value_type': 'сут.',
            })
        if set_gtins is not None:
            raw['is_set'] = True
            raw['set_gtins'] = set_gtins
        return raw

    def _nk(self, good_id, gtin, name, **kwargs):
        return NationalCatalogProduct.objects.create(
            good_id=good_id,
            gtin=gtin,
            name=name,
            card_state=CardStateChoices.PUBLISHED,
            state_condition=StateConditionChoices.READY_ORDER_KM,
            product_group='milk',
            raw_data=self._raw(gtin, **kwargs),
        )

    def test_set_shelf_life_is_minimum_of_children(self):
        self._nk(
            100,
            '04601751030566',
            'Набор сыров',
            set_gtins=[
                {'gtin': '4601751029270', 'quantity': 1},
                {'gtin': '4601751029256', 'quantity': 2},
            ],
        )
        self._nk(
            101,
            '04601751029270',
            'Сыр 45 дней',
            shelf_life=45,
        )
        self._nk(
            102,
            '04601751029256',
            'Сыр 30 дней',
            shelf_life=30,
        )

        result = sync_nk_to_products()

        set_product = Product.objects.get(
            national_product__good_id=100,
        )
        self.assertEqual(set_product.shelf_life_in_days, 30)
        self.assertGreaterEqual(result['products_created'], 3)


class ProductAdminSetTests(TestCase):
    """В админке набор не показывает упаковки, но показывает GTIN набора."""

    def setUp(self):
        from django.test import RequestFactory

        self.request = RequestFactory().get('/admin/')
        self.request.user = Mock(is_active=True, is_staff=True, is_superuser=True)
        self.request.user.has_perm.return_value = True

        self.nk = NationalCatalogProduct.objects.create(
            good_id=700201,
            gtin='04601751030566',
            name='Набор',
            raw_data={'is_set': True},
        )
        self.product = Product.objects.create(
            group=ProductGroupChoices.MILK,
            name='Набор',
            shelf_life_in_days=25,
            item_condition=StateConditionChoices.READY_ORDER_KM,
            card_status=CardStateChoices.PUBLISHED,
            national_product=self.nk,
        )

    def test_set_hides_packaging_inline_and_shows_gtin(self):
        from django.contrib import admin

        from app_factory.admin import ProductAdmin

        model_admin = ProductAdmin(Product, admin.site)

        self.assertEqual(model_admin.get_inlines(self.request, self.product), [])
        self.assertIn(
            'set_gtin_display',
            model_admin.get_fields(self.request, self.product),
        )
        self.assertIn(
            'set_gtin_display',
            model_admin.get_readonly_fields(self.request, self.product),
        )

    def test_packaging_admin_hides_set_gtin(self):
        from django.contrib import admin

        from app_factory.admin import ProductPackagingAdmin

        ProductPackaging.objects.create(
            product=self.product,
            level=PackagingLevelChoices.UNIT,
            gtin='04601751030566',
            quantity_inside=1,
        )
        model_admin = ProductPackagingAdmin(ProductPackaging, admin.site)
        queryset = model_admin.get_queryset(self.request)

        self.assertFalse(queryset.filter(product=self.product).exists())
        packaging = ProductPackaging.objects.get(product=self.product)
        self.assertFalse(
            model_admin.has_change_permission(self.request, packaging),
        )
        self.assertFalse(
            model_admin.has_delete_permission(self.request, packaging),
        )


class ProductSkuAdminTypeChoicesTests(SimpleTestCase):
    """Новый тип формирования УИП доступен в админке без отдельной правки."""

    def test_natura_auto_choice_in_form(self):
        from unittest.mock import Mock

        from django.contrib import admin
        from django.test import RequestFactory

        from app_factory.admin import ProductSKUAdmin

        request = RequestFactory().get('/admin/')
        request.user = Mock(is_active=True, is_staff=True, is_superuser=True)
        request.user.has_perm.return_value = True

        model_admin = ProductSKUAdmin(ProductSKU, admin.site)
        form_class = model_admin.get_form(request)
        choices = dict(form_class.base_fields['type_formation_uip'].choices)

        self.assertIn(TypeFormationUIP.natura_auto.value, choices)
        self.assertEqual(
            choices[TypeFormationUIP.natura_auto.value], 'НатураПРО (авто)',
        )
        self.assertEqual(
            choices[TypeFormationUIP.natura_01.value], 'НатураПРО (01)',
        )
        self.assertEqual(
            choices[TypeFormationUIP.natura_02.value], 'НатураПРО (02)',
        )


class MolvestReferenceSyncRenameTests(TestCase):
    """Синхронизация справочников обновляет переименованные цеха и линии."""

    def setUp(self):
        self.factory = Factory.objects.create(
            name='Калач', ip_address='127.0.0.1', port_address='8000',
        )
        self.workshop = Workshop.objects.create(
            factory=self.factory, name='Цех старый',
        )
        self.line = Line.objects.create(
            workshop=self.workshop, name='Линия старая',
        )

    def test_sync_workshops_renames_by_sup_uuid(self):
        from app_factory.services import molvest_reference_sync

        with patch.object(
            molvest_reference_sync, '_http_get',
            return_value=[{
                'name': 'Цех новый',
                'uuid_str': str(self.workshop.id),
            }],
        ), patch.object(
            molvest_reference_sync, '_push_uuid', return_value=True,
        ):
            summary = molvest_reference_sync._sync_workshops(
                'http://127.0.0.1:8000', self.factory, False,
            )

        self.workshop.refresh_from_db()
        self.assertEqual(self.workshop.name, 'Цех новый')
        self.assertEqual(summary['updated'], 1)

    def test_sync_workshops_dry_run_does_not_rename(self):
        from app_factory.services import molvest_reference_sync

        with patch.object(
            molvest_reference_sync, '_http_get',
            return_value=[{
                'name': 'Цех новый',
                'uuid_str': str(self.workshop.id),
            }],
        ), patch.object(
            molvest_reference_sync, '_push_uuid', return_value=True,
        ):
            molvest_reference_sync._sync_workshops(
                'http://127.0.0.1:8000', self.factory, True,
            )

        self.workshop.refresh_from_db()
        self.assertEqual(self.workshop.name, 'Цех старый')

    def test_sync_lines_renames_by_sup_uuid(self):
        from app_factory.services import molvest_reference_sync

        with patch.object(
            molvest_reference_sync, '_http_get',
            return_value=[{
                'name': 'Линия новая',
                'workshop_name': 'Цех старый',
                'uuid_str': str(self.line.id),
            }],
        ), patch.object(
            molvest_reference_sync, '_push_uuid', return_value=True,
        ):
            summary = molvest_reference_sync._sync_lines(
                'http://127.0.0.1:8000', self.factory, False,
            )

        self.line.refresh_from_db()
        self.assertEqual(self.line.name, 'Линия новая')
        self.assertEqual(summary['updated'], 1)

    def test_sync_lines_uses_renamed_workshop(self):
        from app_factory.services import molvest_reference_sync

        self.workshop.name = 'Цех новый'
        self.workshop.save(update_fields=['name'])
        with patch.object(
            molvest_reference_sync, '_http_get',
            return_value=[{
                'name': 'Линия новая',
                'workshop_name': 'Цех новый',
                'uuid_str': str(self.line.id),
            }],
        ), patch.object(
            molvest_reference_sync, '_push_uuid', return_value=True,
        ):
            summary = molvest_reference_sync._sync_lines(
                'http://127.0.0.1:8000', self.factory, False,
            )

        self.line.refresh_from_db()
        self.assertEqual(self.line.name, 'Линия новая')
        self.assertEqual(summary['updated'], 1)

    def test_sync_lines_creates_missing_line_from_product_refs(self):
        from app_factory.services import molvest_reference_sync

        products = [{
            'code': '33083',
            'name': 'Масса творожная',
            'lines': [{
                'id': 6,
                'uuid_str': None,
                'name': 'ULMA 300',
                'workshop': 'Цех старый',
            }],
        }]
        extra_refs = molvest_reference_sync._collect_product_line_refs(
            products,
        )
        with patch.object(
            molvest_reference_sync, '_http_get', return_value=[],
        ), patch.object(
            molvest_reference_sync, '_push_uuid', return_value=True,
        ) as push_uuid:
            summary = molvest_reference_sync._sync_lines(
                'http://127.0.0.1:8000', self.factory, False,
                extra_refs=extra_refs,
            )

        line = Line.objects.get(workshop=self.workshop, name='ULMA 300')
        self.assertEqual(summary['created'], 1)
        self.assertEqual(summary['uuids_pushed'], 1)
        push_uuid.assert_called_once_with(
            'http://127.0.0.1:8000',
            molvest_reference_sync.LINE_SET_UUID_PATH,
            {
                'name': 'ULMA 300',
                'uuid_str': None,
                'sup_uuid': str(line.id),
            },
        )

    def test_sync_reference_uses_product_list_lines_when_line_list_incomplete(self):
        from app_factory.services import molvest_reference_sync

        product_list = [{
            'code': '33083',
            'name': 'Масса творожная',
            'gtin': '04601751003676',
            'lines': [{
                'id': 6,
                'uuid_str': None,
                'name': 'ULMA 300',
                'workshop': 'Цех старый',
            }],
        }]

        def fake_get(url, path):
            return {
                molvest_reference_sync.WORKSHOP_LIST_PATH: [{
                    'name': 'Цех старый',
                    'uuid_str': str(self.workshop.id),
                }],
                molvest_reference_sync.LINE_LIST_PATH: [],
                molvest_reference_sync.PRODUCT_LIST_PATH: product_list,
            }[path]

        with patch.object(
            molvest_reference_sync, '_http_get', side_effect=fake_get,
        ) as http_get, patch.object(
            molvest_reference_sync, '_push_uuid', return_value=True,
        ):
            result = molvest_reference_sync.sync_molvest_reference(
                factory_ids=[str(self.factory.id)],
            )

        self.assertFalse(result['is_error'])
        self.assertTrue(
            Line.objects.filter(
                workshop=self.workshop, name='ULMA 300',
            ).exists()
        )
        product_calls = [
            call for call in http_get.call_args_list
            if call.args[1] == molvest_reference_sync.PRODUCT_LIST_PATH
        ]
        self.assertEqual(len(product_calls), 1)

    def _reference_products(self, products):
        from app_factory.services import molvest_reference_sync

        def fake_get(url, path):
            return {
                molvest_reference_sync.WORKSHOP_LIST_PATH: [{
                    'name': 'Цех старый',
                    'uuid_str': str(self.workshop.id),
                }],
                molvest_reference_sync.LINE_LIST_PATH: [],
                molvest_reference_sync.PRODUCT_LIST_PATH: products,
            }[path]

        with patch.object(
            molvest_reference_sync, '_http_get', side_effect=fake_get,
        ), patch.object(
            molvest_reference_sync, '_push_uuid', return_value=True,
        ):
            return molvest_reference_sync.sync_molvest_reference(
                factory_ids=[str(self.factory.id)],
            )

    def test_sync_reference_normalizes_13_digit_gtin(self):
        from app_factory.services import molvest_reference_sync

        self._reference_products([{
            'code': '33116',
            'name': 'Творог',
            'gtin': '4601751020611',
            'lines': [],
        }])

        packaging = ProductPackaging.objects.get(gtin='04601751020611')
        self.assertEqual(packaging.level, PackagingLevelChoices.UNIT)
        self.assertEqual(packaging.product.name, 'Творог')

    def test_sync_reference_skips_packaging_with_invalid_gtin(self):
        from app_factory.services import molvest_reference_sync

        result = self._reference_products([{
            'code': '33117',
            'name': 'Творог с плохим GTIN',
            'gtin': '04601751026051',
            'lines': [],
        }])

        self.assertFalse(
            ProductPackaging.objects.filter(
                product__skus__article='33117',
            ).exists()
        )
        self.assertEqual(len(result['warnings']), 1)
        self.assertIn('некорректный GTIN', result['warnings'][0])
        self.assertIn('упаковка пропущена', result['warnings'][0])
        self.assertEqual(
            result['products'][str(self.factory.id)]['skipped'], 1,
        )

    def test_sync_lines_moves_line_between_workshops(self):
        from app_factory.services import molvest_reference_sync

        new_workshop = Workshop.objects.create(
            factory=self.factory, name='Цех 2',
        )
        with patch.object(
            molvest_reference_sync, '_http_get',
            return_value=[{
                'name': 'Линия новая',
                'workshop_name': 'Цех 2',
                'uuid_str': str(self.line.id),
            }],
        ), patch.object(
            molvest_reference_sync, '_push_uuid', return_value=True,
        ):
            summary = molvest_reference_sync._sync_lines(
                'http://127.0.0.1:8000', self.factory, False,
            )

        self.line.refresh_from_db()
        self.assertEqual(self.line.name, 'Линия новая')
        self.assertEqual(
            str(self.line.workshop_id), str(new_workshop.id),
        )
        self.assertEqual(summary['updated'], 1)
