from datetime import date, timedelta
from unittest.mock import patch

from django.contrib.auth.models import Group, Permission, User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from app_factory.models import (
    Product,
    ProductPackaging,
    ProductSKU,
    PackagingLevelChoices,
    ProductGroupChoices,
    StateConditionChoices,
    CardStateChoices,
    TypeFormationUIP,
    Factory,
    Workshop,
    Line,
    NationalCatalogProduct,
)

from app_cz.models import CISCode, CISCodeArchive
from app_cz.services.party_service import (
    build_local_party_number,
    find_or_activate_sku_for_task,
    find_sku_by_gtin,
    get_available_products,
)

from app_helper.access import (
    ROLE_ADMIN,
    ROLE_VIEW,
    is_admin,
    can_view_uip,
    can_generate_uip,
)
from app_helper.search_helper import filter_codes_by_query, filter_uips_by_query

from app_uip.models import (
    UIP,
    ProductionParty,
    PartyStatusChoices,
    UIPStatusLog,
    UIPStatusTransitionError,
)
from app_uip.serializers import (
    UIPReserveItemSerializer,
    UIPReserveRequestSerializer,
)
from app_uip.services.uip_reserve import reserve_uips
from app_uip.services.reserve_accumulation import (
    accumulate_short_shelf_life_reserve,
    reserve_drafts_from_date,
    restore_pg_failed_drafts,
)


# ==========================================
# Fixtures.
# ==========================================

def create_product(article: str = '50032', gtin: str = '04601751026019') -> ProductSKU:
    """Создаёт продукт с потребительской упаковкой и SKU."""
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
        gtin=gtin,
        quantity_inside=1,
    )
    return ProductSKU.objects.create(
        product=product,
        article=article,
    )


# ==========================================
# Тесты сериализаторов.
# ==========================================

class UIPReserveItemSerializerTests(TestCase):
    """Проверка валидации одного запроса резервирования."""

    def test_generate_valid(self):
        serializer = UIPReserveItemSerializer(data={
            'article': '50032',
            'production_date': '2026-01-01',
            'mode': 'local',
        })
        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_generate_by_gtin_valid(self):
        serializer = UIPReserveItemSerializer(data={
            'gtin': '04601751026019',
            'production_date': '2026-01-01',
        })
        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_reserve_own_valid(self):
        serializer = UIPReserveItemSerializer(data={
            'product_group': 'milk',
            'party_numbers': ['04601751026019260101500320000000'],
        })
        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_missing_both_paths_invalid(self):
        serializer = UIPReserveItemSerializer(data={
            'production_date': '2026-01-01',
        })
        self.assertFalse(serializer.is_valid())
        self.assertIn(
            'Укажите article/gtin',
            ' '.join(str(e) for e in serializer.errors.get('non_field_errors', [])),
        )

    def test_both_paths_invalid(self):
        serializer = UIPReserveItemSerializer(data={
            'article': '50032',
            'production_date': '2026-01-01',
            'product_group': 'milk',
            'party_numbers': ['04601751026019260101500320000000'],
        })
        self.assertFalse(serializer.is_valid())

    def test_generate_requires_production_date(self):
        serializer = UIPReserveItemSerializer(data={
            'article': '50032',
        })
        self.assertFalse(serializer.is_valid())
        self.assertIn(
            'production_date',
            ' '.join(str(e) for e in serializer.errors.get('non_field_errors', [])),
        )

    def test_reserve_own_requires_product_group(self):
        serializer = UIPReserveItemSerializer(data={
            'party_numbers': ['04601751026019260101500320000000'],
        })
        self.assertFalse(serializer.is_valid())
        self.assertIn(
            'product_group',
            ' '.join(str(e) for e in serializer.errors.get('non_field_errors', [])),
        )


class UIPReserveRequestSerializerTests(TestCase):
    """Проверка приёма одного объекта или списка объектов."""

    def test_accepts_single_dict(self):
        serializer = UIPReserveRequestSerializer(data={
            'article': '50032',
            'production_date': '2026-01-01',
        })
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertIsInstance(serializer.validated_data, dict)

    def test_accepts_list(self):
        serializer = UIPReserveRequestSerializer(data=[
            {'article': '50032', 'production_date': '2026-01-01'},
            {'product_group': 'milk', 'party_numbers': ['04601751026019260101500320000000']},
        ])
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertIsInstance(serializer.validated_data, list)
        self.assertEqual(len(serializer.validated_data), 2)

    def test_rejects_invalid_element(self):
        serializer = UIPReserveRequestSerializer(data=[
            {'article': '50032'},
        ])
        self.assertFalse(serializer.is_valid())

    def test_rejects_other_type(self):
        serializer = UIPReserveRequestSerializer(data='article')
        self.assertFalse(serializer.is_valid())


# ==========================================
# Тесты сервиса reserve_uips.
# ==========================================

class ReserveUipsServiceTests(TestCase):
    """Проверка общего метода резервирования."""

    def setUp(self):
        self.sku = create_product()

    def test_single_generate_routes_through_generate_uip(self):
        with patch('app_uip.services.uip_reserve.generate_uip') as mock_generate:
            mock_generate.return_value = {
                'is_error': False,
                'number': '04601751026019260101500320000000',
                'uuid_uip': '00000000-0000-0000-0000-000000000001',
                'message': 'УИП создан',
            }
            result = reserve_uips({
                'article': '50032',
                'production_date': '2026-01-01',
                'mode': 'local',
            })

        self.assertFalse(result['is_error'])
        self.assertEqual(result['count'], 1)
        mock_generate.assert_called_once()
        self.assertIn('number', result['results'][0])

    def test_generate_without_sku_returns_error(self):
        result = reserve_uips({
            'article': 'НЕСУЩЕСТВУЮЩИЙ',
            'production_date': '2026-01-01',
        })
        self.assertTrue(result['is_error'])
        self.assertEqual(result['results'][0]['message'], 'Продукт не найден или неактивен (укажите article или gtin).')

    def test_generate_count_loops(self):
        with patch('app_uip.services.uip_reserve.generate_uip') as mock_generate:
            mock_generate.return_value = {
                'is_error': False,
                'number': '04601751026019260101500320000000',
                'uuid_uip': '00000000-0000-0000-0000-000000000001',
            }
            result = reserve_uips({
                'article': '50032',
                'production_date': '2026-01-01',
                'count': 3,
            })

        self.assertFalse(result['is_error'])
        self.assertEqual(mock_generate.call_count, 3)
        self.assertEqual(result['count'], 3)

    def test_generate_breaks_on_first_error(self):
        with patch('app_uip.services.uip_reserve.generate_uip') as mock_generate:
            mock_generate.return_value = {
                'is_error': True,
                'message': 'ЧЗ отклонил резервирование',
            }
            result = reserve_uips({
                'article': '50032',
                'production_date': '2026-01-01',
                'count': 3,
            })

        self.assertTrue(result['is_error'])
        mock_generate.assert_called_once()
        self.assertIn('ЧЗ отклонил резервирование', result['results'][0]['message'])

    def test_reserve_own_routes_through_reserve_parties_honest_sign(self):
        with patch('app_uip.services.uip_reserve.reserve_parties_honest_sign') as mock_reserve:
            mock_reserve.return_value = {
                'is_error': False,
                'message_error': 'Ошибки отсутствуют',
                'lst_party_number_info': [
                    {'partyNumber': '04601751026019260101500320000000'},
                ],
            }
            result = reserve_uips({
                'product_group': 'milk',
                'party_numbers': ['04601751026019260101500320000000'],
            })

        self.assertFalse(result['is_error'])
        self.assertEqual(result['count'], 1)
        mock_reserve.assert_called_once_with(
            product_group='milk',
            party_numbers=['04601751026019260101500320000000'],
        )

    def test_reserve_own_error_propagates(self):
        with patch('app_uip.services.uip_reserve.reserve_parties_honest_sign') as mock_reserve:
            mock_reserve.return_value = {
                'is_error': True,
                'message_error': 'ЧЗ отклонил резервирование',
            }
            result = reserve_uips({
                'product_group': 'milk',
                'party_numbers': ['04601751026019260101500320000000'],
            })

        self.assertTrue(result['is_error'])
        self.assertIn('ЧЗ отклонил резервирование', result['results'][0]['message'])

    def test_reserve_own_missing_product_group(self):
        result = reserve_uips({
            'party_numbers': ['04601751026019260101500320000000'],
        })
        self.assertTrue(result['is_error'])
        self.assertIn('product_group', result['results'][0]['message'])

    def test_dict_input_normalized_to_list(self):
        with patch('app_uip.services.uip_reserve.generate_uip') as mock_generate:
            mock_generate.return_value = {'is_error': False, 'number': 'x', 'uuid_uip': 'y'}
            result = reserve_uips({
                'article': '50032',
                'production_date': '2026-01-01',
            })
        self.assertFalse(result['is_error'])
        self.assertEqual(len(result['results']), 1)

    def test_list_of_mixed_requests(self):
        with patch('app_uip.services.uip_reserve.generate_uip') as mock_generate, \
             patch('app_uip.services.uip_reserve.reserve_parties_honest_sign') as mock_reserve:
            mock_generate.return_value = {'is_error': False, 'number': 'x', 'uuid_uip': 'y'}
            mock_reserve.return_value = {
                'is_error': False,
                'lst_party_number_info': [{'partyNumber': 'z'}],
            }
            result = reserve_uips([
                {'article': '50032', 'production_date': '2026-01-01'},
                {'product_group': 'milk', 'party_numbers': ['z']},
            ])

        self.assertFalse(result['is_error'])
        self.assertEqual(len(result['results']), 2)
        mock_generate.assert_called_once()
        mock_reserve.assert_called_once()

    def test_empty_list(self):
        result = reserve_uips([])
        self.assertTrue(result['is_error'])
        self.assertEqual(result['message'], 'Пустой список запросов на резервирование.')

    def test_non_dict_non_list_input(self):
        result = reserve_uips('article')
        self.assertTrue(result['is_error'])
        self.assertEqual(result['message'], 'Запрос должен быть объектом или списком объектов.')

    def test_skip_cz_generate_creates_draft_uip(self):
        """Полная проверка пути: реальный generate_uip с skip_cz создаёт черновик."""
        result = reserve_uips({
            'article': '50032',
            'production_date': '2026-01-01',
            'mode': 'local',
            'skip_cz': True,
        })

        self.assertFalse(result['is_error'])
        number = result['results'][0]['number']
        uip = UIP.objects.filter(number=number).first()
        self.assertIsNotNone(uip)
        self.assertEqual(uip.status, PartyStatusChoices.DRAFT)

    @override_settings(UIP_DRAFT_MODE=True)
    def test_draft_mode_setting_default_creates_draft(self):
        """Без явного skip_cz используется настройка UIP_DRAFT_MODE=True."""
        result = reserve_uips({
            'article': '50032',
            'production_date': '2026-01-01',
            'mode': 'local',
        })
        self.assertFalse(result['is_error'])
        uip = UIP.objects.get(number=result['results'][0]['number'])
        self.assertEqual(uip.status, PartyStatusChoices.DRAFT)

    @override_settings(UIP_DRAFT_MODE=False)
    def test_explicit_skip_cz_overrides_setting(self):
        """Явный skip_cz=True важнее настройки UIP_DRAFT_MODE=False."""
        result = reserve_uips({
            'article': '50032',
            'production_date': '2026-01-01',
            'mode': 'local',
            'skip_cz': True,
        })
        self.assertFalse(result['is_error'])
        uip = UIP.objects.get(number=result['results'][0]['number'])
        self.assertEqual(uip.status, PartyStatusChoices.DRAFT)


# ==========================================
# Тесты ручного ввода УИП.
# ==========================================

class ReserveManualUipTests(TestCase):
    """Проверка reserve_manual_uip (ручной ввод серийной части)."""

    def setUp(self):
        self.sku = create_product()

    def test_builds_and_reserves_number(self):
        from app_cz.services.party_service import reserve_manual_uip

        with patch(
            'app_cz.services.party_service.reserve_parties_honest_sign'
        ) as mock_reserve:
            mock_reserve.return_value = {
                'is_error': False,
                'message_error': 'ОК',
                'lst_party_number_info': [],
            }
            result = reserve_manual_uip(
                self.sku, date(2026, 1, 15), 'ABC123456789',
            )

        self.assertFalse(result['is_error'])
        number = '04601751026019' + '260115' + 'ABC123456789'
        self.assertEqual(result['number'], number)
        self.assertEqual(len(number), 32)
        uip = UIP.objects.get(number=number)
        self.assertEqual(uip.status, PartyStatusChoices.RESERVED_LOCAL)
        self.assertEqual(uip.production_date, date(2026, 1, 15))
        mock_reserve.assert_called_once()

    def test_invalid_serial_returns_error(self):
        from app_cz.services.party_service import reserve_manual_uip

        result = reserve_manual_uip(self.sku, date(2026, 1, 15), 'AB!@#')
        self.assertTrue(result['is_error'])
        self.assertEqual(UIP.objects.count(), 0)

    def test_wrong_length_returns_error(self):
        from app_cz.services.party_service import reserve_manual_uip

        # GTIN(14)+дата(6)=20, серийная 1 → 21, не 32.
        result = reserve_manual_uip(self.sku, date(2026, 1, 15), 'A')
        self.assertTrue(result['is_error'])
        self.assertIn('32', result['message'])

    def test_existing_number_returns_error(self):
        from app_cz.services.party_service import reserve_manual_uip

        number = '04601751026019' + '260115' + 'ABC123456789'
        UIP.objects.create(
            product_sku=self.sku, number=number,
            status=PartyStatusChoices.RESERVED_LOCAL,
        )
        result = reserve_manual_uip(self.sku, date(2026, 1, 15), 'ABC123456789')
        self.assertTrue(result['is_error'])
        self.assertIn('уже существует', result['message'])


class SetUipReserveTests(TestCase):
    """Набор из НК: GTIN берётся из карточки, SKU из 1С создаётся по запросу."""

    def setUp(self):
        self.nk = NationalCatalogProduct.objects.create(
            good_id=700001,
            gtin='04601751030566',
            name='Набор ассорти',
            card_state=CardStateChoices.PUBLISHED,
            state_condition=StateConditionChoices.READY_ORDER_KM,
            product_group='milk',
            raw_data={
                'is_set': True,
                'set_gtins': [],
                'identified_by': [{
                    'type': 'gtin',
                    'level': 'trade-unit',
                    'value': '04601751030566',
                    'multiplier': 1,
                }],
            },
        )
        self.product = Product.objects.create(
            group=ProductGroupChoices.MILK,
            name='Набор ассорти',
            shelf_life_in_days=25,
            item_condition=StateConditionChoices.READY_ORDER_KM,
            card_status=CardStateChoices.PUBLISHED,
            national_product=self.nk,
        )

    def test_consumer_gtin_is_set_gtin(self):
        self.assertEqual(self.product.consumer_gtin, '04601751030566')
        self.assertEqual(self.product.set_gtin, '04601751030566')
        self.assertTrue(self.product.is_set)

    def test_short_set_gtin_is_normalized(self):
        self.nk.gtin = '4601751030566'
        self.nk.save(update_fields=['gtin'])
        self.assertEqual(self.product.consumer_gtin, '04601751030566')

    def test_find_sku_by_set_gtin(self):
        sku = ProductSKU.objects.create(
            product=self.product, article='SET-1',
        )
        self.assertEqual(str(find_sku_by_gtin(self.nk.gtin).id), str(sku.id))

    def test_external_request_creates_set_sku(self):
        sku, activated = find_or_activate_sku_for_task(
            article='SET-1',
            gtin=self.nk.gtin,
            type_formation_uip=TypeFormationUIP.natura_auto.value,
        )
        self.assertFalse(activated)
        self.assertIsNotNone(sku)
        self.assertEqual(str(sku.product_id), str(self.product.id))
        self.assertEqual(
            sku.type_formation_uip, TypeFormationUIP.natura_auto.value,
        )

    def test_reserve_by_set_gtin_creates_draft_uip(self):
        result = reserve_uips({
            'article': 'SET-1',
            'gtin': self.nk.gtin,
            'production_date': '2026-12-01',
            'mode': 'local',
            'skip_cz': True,
            'type_formation_uip': TypeFormationUIP.party_end.value,
            'party': '7',
        })

        self.assertFalse(result['is_error'], result)
        sku = ProductSKU.objects.get(article='SET-1')
        self.assertEqual(str(sku.product_id), str(self.product.id))
        self.assertEqual(
            sku.type_formation_uip, TypeFormationUIP.party_end.value,
        )
        number = result['results'][0]['number']
        self.assertTrue(number.startswith('04601751030566'))
        self.assertTrue(number.endswith('007'))
        uip = UIP.objects.get(number=number)
        self.assertEqual(str(uip.product_sku_id), str(sku.id))
        self.assertEqual(uip.status, PartyStatusChoices.DRAFT)

    def test_available_products_include_set(self):
        ProductSKU.objects.create(product=self.product, article='SET-1')

        products = get_available_products()
        item = next(p for p in products if p['article'] == 'SET-1')

        self.assertEqual(item['gtin'], '04601751030566')
        self.assertTrue(item['is_set'])
        self.assertEqual(item['packagings'], [])
        self.assertEqual(item['shelf_life_in_days'], 25)


# ==========================================
# Тесты эндпоинта.
# ==========================================

class ReserveUipsEndpointTests(TestCase):
    """Проверка POST /uip/api/v1/reserve-uips/."""

    def setUp(self):
        self.sku = create_product()
        self.admin = User.objects.create_superuser(
            username='admin', email='admin@test.local', password='pass'
        )
        self.user = User.objects.create_user(
            username='user', email='user@test.local', password='pass'
        )
        self.url = '/uip/api/v1/reserve-uips/'

    def test_requires_admin(self):
        self.client.force_login(self.user)
        response = self.client.post(
            self.url,
            {'article': '50032', 'production_date': '2026-01-01'},
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 403)

    def test_single_generate_returns_200(self):
        self.client.force_login(self.admin)
        response = self.client.post(
            self.url,
            {'article': '50032', 'production_date': '2026-01-01', 'mode': 'local', 'skip_cz': True},
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertFalse(data['is_error'])
        self.assertEqual(data['count'], 1)

    def test_list_returns_200(self):
        self.client.force_login(self.admin)
        with patch('app_uip.services.uip_reserve.reserve_parties_honest_sign') as mock_reserve:
            mock_reserve.return_value = {
                'is_error': False,
                'message_error': 'Ошибки отсутствуют',
                'lst_party_number_info': [
                    {'partyNumber': '04601751026019260101500320000000'},
                ],
            }
            response = self.client.post(
                self.url,
                [
                    {'article': '50032', 'production_date': '2026-01-01', 'mode': 'local', 'skip_cz': True},
                    {'product_group': 'milk', 'party_numbers': ['04601751026019260101500320000000']},
                ],
                content_type='application/json',
            )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(len(data['results']), 2)

    def test_inactive_product_activated(self):
        """Внешнее задание резервирует УИП для неактивного продукта."""
        self.client.force_login(self.admin)
        self.sku.is_active = False
        self.sku.save(update_fields=['is_active'])
        self.sku.product.is_active = False
        self.sku.product.save(update_fields=['is_active'])

        response = self.client.post(
            self.url,
            {
                'article': '50032',
                'production_date': '2026-01-01',
                'mode': 'local',
                'skip_cz': True,
            },
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['is_error'])
        self.sku.refresh_from_db()
        self.sku.product.refresh_from_db()
        self.assertTrue(self.sku.is_active)
        self.assertTrue(self.sku.product.is_active)

    def test_invalid_payload_returns_400(self):
        self.client.force_login(self.admin)
        response = self.client.post(
            self.url,
            {'article': '50032'},
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)
        self.assertTrue(response.json()['is_error'])


class ReserveUipsSchemaTests(TestCase):
    """
    Проверка, что параметры эндпоинта резервирования видны в OpenAPI-схеме
    (/api/docs). Регрессионный тест: UIPReserveRequestSerializer должен
    объявлять поля, иначе drf-spectacular не сгенерирует requestBody.
    """

    PATH = '/uip/api/v1/reserve-uips/'
    EXPECTED_FIELDS = [
        'article',
        'gtin',
        'production_date',
        'mode',
        'count',
        'party',
        'target_status',
        'skip_cz',
        'type_formation_uip',
        'product_group',
        'party_numbers',
    ]

    def test_schema_includes_request_fields(self):
        from drf_spectacular.generators import SchemaGenerator

        schema = SchemaGenerator().get_schema(request=None, public=True)
        paths = schema.get('paths', {})

        self.assertIn(self.PATH, paths)
        post_operation = paths[self.PATH].get('post', {})
        self.assertIn('requestBody', post_operation)

        content = post_operation['requestBody']['content']
        self.assertIn('application/json', content)
        schema_ref = content['application/json']['schema']

        # Разыменовываем $ref до компонента схемы запроса.
        if '$ref' in schema_ref:
            ref_name = schema_ref['$ref'].rsplit('/', 1)[-1]
            component = schema['components']['schemas'].get(ref_name, {})
        else:
            component = schema_ref

        properties = component.get('properties', {})
        for field in self.EXPECTED_FIELDS:
            self.assertIn(field, properties, f'Поле "{field}" отсутствует в схеме запроса.')


# ==========================================
# Повторное резервирование сгоревших УИП.
# ==========================================

BURNED_GTIN = '04601751026019'
BURNED_ARTICLE = '50032'
BURNED_DATE = date(2026, 1, 1)


def burned_uip_number() -> str:
    """Детерминированный номер УИП тестового продукта (режим local)."""
    return build_local_party_number(
        BURNED_GTIN,
        BURNED_DATE,
        BURNED_ARTICLE,
        '000',
        TypeFormationUIP.general.value,
    )


@override_settings(UIP_DRAFT_MODE=False)
class ReReserveBurnedUipTests(TestCase):
    """
    УИП, «сгоревший» за 30 дней неиспользования (status=deleted), должен
    повторно резервироваться тем же номером, если по нему пришёл запрос
    на использование (генерация или резервирование своих номеров).
    """

    def setUp(self):
        self.sku = create_product(article=BURNED_ARTICLE, gtin=BURNED_GTIN)

    def _create_burned_uip(self, reservation_date=date(2025, 1, 1)):
        return UIP.objects.create(
            product_sku=self.sku,
            number=burned_uip_number(),
            status=PartyStatusChoices.DELETED,
            reservation_date=reservation_date,
        )

    def test_generate_re_reserves_burned_uip(self):
        uip = self._create_burned_uip()
        uip.is_desync = True
        uip.save(update_fields=['is_desync'])

        with patch(
            'app_cz.services.party_service.reserve_parties_honest_sign'
        ) as mock_reserve:
            mock_reserve.return_value = {
                'is_error': False,
                'message_error': 'Ошибки отсутствуют',
                'lst_party_number_info': [{'partyNumber': uip.number}],
            }
            result = reserve_uips({
                'article': BURNED_ARTICLE,
                'production_date': BURNED_DATE.isoformat(),
                'mode': 'local',
            })

        self.assertFalse(result['is_error'])
        self.assertEqual(result['count'], 1)
        mock_reserve.assert_called_once()

        uip.refresh_from_db()
        self.assertEqual(uip.status, PartyStatusChoices.RESERVED_LOCAL)
        self.assertEqual(uip.reservation_date, timezone.now().date())
        self.assertFalse(uip.is_desync)

    def test_generate_cz_rejection_keeps_uip_burned(self):
        uip = self._create_burned_uip()

        with patch(
            'app_cz.services.party_service.reserve_parties_honest_sign'
        ) as mock_reserve:
            mock_reserve.return_value = {
                'is_error': True,
                'message_error': 'УИП уже зарезервирован',
            }
            result = reserve_uips({
                'article': BURNED_ARTICLE,
                'production_date': BURNED_DATE.isoformat(),
                'mode': 'local',
            })

        self.assertTrue(result['is_error'])
        uip.refresh_from_db()
        self.assertEqual(uip.status, PartyStatusChoices.DELETED)
        self.assertEqual(uip.reservation_date, date(2025, 1, 1))

    def test_generate_existing_burned_uip_is_rere_reserved_on_request(self):
        """Сгоревший reserved_* перерезервируется по запросу (skip_cz=false)."""
        uip = self._create_burned_uip()
        uip.change_status(PartyStatusChoices.RESERVED_LOCAL, source='test')

        with patch(
            'app_cz.services.party_service.reserve_parties_honest_sign'
        ) as mock_reserve:
            mock_reserve.return_value = {
                'is_error': False,
                'message_error': 'Ошибки отсутствуют',
                'lst_party_number_info': [{'partyNumber': uip.number}],
            }
            result = reserve_uips({
                'article': BURNED_ARTICLE,
                'production_date': BURNED_DATE.isoformat(),
                'mode': 'local',
                'skip_cz': False,
            })

        self.assertFalse(result['is_error'])
        mock_reserve.assert_called_once()
        uip.refresh_from_db()
        self.assertEqual(uip.status, PartyStatusChoices.RESERVED_LOCAL)
        self.assertEqual(uip.reservation_date, timezone.now().date())

    def test_generate_existing_active_uip_not_re_reserved_without_request(self):
        """Без запроса (skip_cz=true) активный УИП не перерезервируется."""
        uip = self._create_burned_uip()
        uip.change_status(PartyStatusChoices.RESERVED_LOCAL, source='test')

        with patch(
            'app_cz.services.party_service.reserve_parties_honest_sign'
        ) as mock_reserve:
            result = reserve_uips({
                'article': BURNED_ARTICLE,
                'production_date': BURNED_DATE.isoformat(),
                'mode': 'local',
                'skip_cz': True,
            })

        self.assertTrue(result['is_error'])
        mock_reserve.assert_not_called()
        uip.refresh_from_db()
        self.assertEqual(uip.status, PartyStatusChoices.RESERVED_LOCAL)

    def test_reserve_own_restores_burned_uip(self):
        uip = self._create_burned_uip()

        with patch(
            'app_uip.services.uip_reserve.reserve_parties_honest_sign'
        ) as mock_reserve:
            mock_reserve.return_value = {
                'is_error': False,
                'message_error': 'Ошибки отсутствуют',
                'lst_party_number_info': [{'partyNumber': uip.number}],
            }
            result = reserve_uips({
                'product_group': 'milk',
                'party_numbers': [uip.number],
            })

        self.assertFalse(result['is_error'])
        self.assertEqual(result['results'][0]['restored'], [uip.number])

        uip.refresh_from_db()
        self.assertEqual(uip.status, PartyStatusChoices.RESERVED_LOCAL)
        self.assertEqual(uip.reservation_date, timezone.now().date())

    def test_reserve_own_does_not_touch_active_uip(self):
        uip = self._create_burned_uip()
        uip.change_status(PartyStatusChoices.RESERVED_CZ, source='test')

        with patch(
            'app_uip.services.uip_reserve.reserve_parties_honest_sign'
        ) as mock_reserve:
            mock_reserve.return_value = {
                'is_error': False,
                'message_error': 'Ошибки отсутствуют',
                'lst_party_number_info': [{'partyNumber': uip.number}],
            }
            result = reserve_uips({
                'product_group': 'milk',
                'party_numbers': [uip.number],
            })

        self.assertFalse(result['is_error'])
        self.assertEqual(result['results'][0]['restored'], [])
        uip.refresh_from_db()
        self.assertEqual(uip.status, PartyStatusChoices.RESERVED_CZ)
        self.assertEqual(uip.reservation_date, date(2025, 1, 1))


# ==========================================
# Единый поиск (УИП / код маркировки).
# ==========================================

class UIPSearchEndpointTests(TestCase):
    """Проверка GET /uip/api/v1/search/."""

    URL = '/uip/api/v1/search/'
    GTIN = '04601751026019'
    UIP_NUMBER = '04601751026019260101500320000000'
    CODE = '010460175102601921ABC123'

    def setUp(self):
        self.sku = create_product(gtin=self.GTIN)
        self.packaging = ProductPackaging.objects.get(gtin=self.GTIN)
        self.uip = UIP.objects.create(
            product_sku=self.sku,
            number=self.UIP_NUMBER,
            status=PartyStatusChoices.RESERVED_LOCAL,
        )
        self.party = ProductionParty.objects.create(
            uip=self.uip,
            production_party='1',
        )
        self.code = CISCode.objects.create(
            production_party=self.party,
            product_packaging=self.packaging,
            code=self.CODE,
            level=PackagingLevelChoices.UNIT,
        )

    def test_search_by_uip_number(self):
        response = self.client.get(self.URL, {'q': self.UIP_NUMBER})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['search_type'], 'uip')
        self.assertEqual(data['count'], 1)
        self.assertEqual(data['results'][0]['number'], self.UIP_NUMBER)

    def test_search_by_code(self):
        response = self.client.get(self.URL, {'q': self.CODE})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['search_type'], 'code')
        self.assertEqual(data['count'], 1)
        self.assertEqual(data['results'][0]['code'], self.CODE)
        self.assertEqual(data['results'][0]['uip_number'], self.UIP_NUMBER)
        self.assertEqual(data['results'][0]['gtin'], self.GTIN)

    def test_search_by_code_with_gs_separator(self):
        response = self.client.get(
            self.URL, {'q': '0104601751026019\x1D21ABC123'}
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['search_type'], 'code')
        self.assertEqual(data['count'], 1)
        self.assertEqual(data['results'][0]['code'], self.CODE)

    def test_type_override_forces_uip(self):
        response = self.client.get(self.URL, {'q': self.CODE, 'type': 'uip'})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['search_type'], 'uip')
        self.assertEqual(data['count'], 0)

    def test_missing_query_returns_400(self):
        response = self.client.get(self.URL)
        self.assertEqual(response.status_code, 400)
        self.assertTrue(response.json()['is_error'])

    def test_not_found_returns_empty(self):
        response = self.client.get(
            self.URL, {'q': '04601751026019260101500320999999'}
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['count'], 0)
        self.assertEqual(data['results'], [])

    def test_pagination(self):
        for suffix in ('4', '5'):
            CISCode.objects.create(
                production_party=self.party,
                product_packaging=self.packaging,
                code=f'010460175102601921ABC12{suffix}',
                level=PackagingLevelChoices.UNIT,
            )
        response = self.client.get(
            self.URL,
            {'q': '010460175102601921', 'page_size': 1, 'page': 2},
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['search_type'], 'code')
        self.assertEqual(data['count'], 3)
        self.assertEqual(data['page'], 2)
        self.assertEqual(data['page_size'], 1)
        self.assertEqual(len(data['results']), 1)


class ProductByGtinEndpointTests(TestCase):
    """Проверка GET /uip/api/v1/product-by-gtin/."""

    URL = '/uip/api/v1/product-by-gtin/'
    GTIN = '04601751026019'

    def setUp(self):
        self.sku = create_product(article='50032', gtin=self.GTIN)

    def test_returns_product_name_by_gtin(self):
        response = self.client.get(self.URL, {'gtin': self.GTIN})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertFalse(data['is_error'])
        self.assertEqual(data['gtin'], self.GTIN)
        self.assertEqual(data['name'], 'Тестовый продукт')
        self.assertEqual(data['article'], '50032')
        self.assertEqual(data['product_id'], str(self.sku.product_id))

    def test_missing_gtin_returns_400(self):
        response = self.client.get(self.URL)
        self.assertEqual(response.status_code, 400)
        self.assertTrue(response.json()['is_error'])

    def test_blank_gtin_returns_400(self):
        response = self.client.get(self.URL, {'gtin': '   '})
        self.assertEqual(response.status_code, 400)
        self.assertTrue(response.json()['is_error'])

    def test_unknown_gtin_returns_404(self):
        response = self.client.get(self.URL, {'gtin': '00000000000000'})
        self.assertEqual(response.status_code, 404)
        self.assertTrue(response.json()['is_error'])

    def test_inactive_sku_returns_404(self):
        self.sku.is_active = False
        self.sku.save(update_fields=['is_active'])
        response = self.client.get(self.URL, {'gtin': self.GTIN})
        self.assertEqual(response.status_code, 404)


class UIPActiveListEndpointTests(TestCase):
    """
    Регрессия: product_name должен браться из product_sku.product.name
    (у ProductSKU нет собственного поля name).
    """

    def test_active_list_includes_product_name(self):
        sku = create_product()
        UIP.objects.create(
            product_sku=sku,
            number='04601751026019260101500320000000',
            status=PartyStatusChoices.RESERVED_LOCAL,
        )
        response = self.client.get('/uip/api/v1/status_parties/active/')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['count'], 1)
        self.assertEqual(data['result'][0]['product_name'], 'Тестовый продукт')

    def test_active_list_respects_page_size(self):
        """page_size ограничивает выдачу (иначе с page_size=1000 ответ огромный)."""
        sku = create_product()
        for i in range(3):
            UIP.objects.create(
                product_sku=sku,
                number=f'046017510260192601015003200{i:02d}',
                status=PartyStatusChoices.RESERVED_LOCAL,
            )

        response = self.client.get(
            '/uip/api/v1/status_parties/active/?page_size=2&page=1'
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['count'], 3)
        self.assertEqual(data['page_size'], 2)
        self.assertEqual(len(data['result']), 2)

    def test_active_list_queries_do_not_grow_with_rows(self):
        """product_name не должен порождать N+1 запрос."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        sku = create_product()
        UIP.objects.create(
            product_sku=sku,
            number='04601751026019260101500320001',
            status=PartyStatusChoices.RESERVED_LOCAL,
        )
        with CaptureQueriesContext(connection) as one:
            self.client.get('/uip/api/v1/status_parties/active/?page_size=1000')

        for i in range(2, 6):
            UIP.objects.create(
                product_sku=sku,
                number=f'046017510260192601015003200{i:02d}',
                status=PartyStatusChoices.RESERVED_LOCAL,
            )
        with CaptureQueriesContext(connection) as many:
            self.client.get('/uip/api/v1/status_parties/active/?page_size=1000')

        self.assertEqual(
            len(one.captured_queries), len(many.captured_queries),
        )


class UIPStateMachineTests(TestCase):
    """Проверка допустимых переходов статусов УИП."""

    def setUp(self):
        self.sku = create_product()
        self.uip = UIP.objects.create(
            product_sku=self.sku,
            number='04601751026019260101500320000000',
            status=PartyStatusChoices.DRAFT,
        )

    def test_allowed_lifecycle_chain(self):
        self.assertTrue(self.uip.change_status(
            PartyStatusChoices.RESERVED_LOCAL, source='test',
        ))
        self.assertTrue(self.uip.change_status(
            PartyStatusChoices.REGISTERED, source='test',
        ))
        self.assertTrue(self.uip.change_status(
            PartyStatusChoices.CLOSED, source='test',
        ))
        self.assertIsNotNone(self.uip.closed_at)
        self.assertTrue(self.uip.change_status(
            PartyStatusChoices.ARCHIVED, source='test',
        ))
        self.assertIsNotNone(self.uip.archived_at)
        self.assertEqual(self.uip.status, PartyStatusChoices.ARCHIVED)

    def test_skip_closed_from_draft_is_forbidden(self):
        with self.assertRaises(UIPStatusTransitionError):
            self.uip.change_status(
                PartyStatusChoices.CLOSED, source='test',
            )

    def test_registered_cannot_be_downgraded(self):
        self.uip.change_status(
            PartyStatusChoices.RESERVED_LOCAL, source='test',
        )
        self.uip.change_status(
            PartyStatusChoices.REGISTERED, source='test',
        )

        with self.assertRaises(UIPStatusTransitionError):
            self.uip.change_status(
                PartyStatusChoices.RESERVED_LOCAL, source='test',
            )

    def test_archived_is_terminal(self):
        archived = UIP.objects.create(
            product_sku=self.sku,
            number='04601751026019260101500320000001',
            status=PartyStatusChoices.ARCHIVED,
        )

        with self.assertRaises(UIPStatusTransitionError):
            archived.change_status(
                PartyStatusChoices.REGISTERED, source='test',
            )

    def test_deleted_can_be_reserved_again(self):
        self.uip.change_status(
            PartyStatusChoices.RESERVED_LOCAL, source='test',
        )
        self.uip.change_status(
            PartyStatusChoices.DELETED, source='test',
        )

        self.assertTrue(self.uip.change_status(
            PartyStatusChoices.RESERVED_LOCAL, source='test',
        ))
        self.assertEqual(self.uip.status, PartyStatusChoices.RESERVED_LOCAL)

    def test_force_allows_correction_and_logs_it(self):
        self.uip.change_status(
            PartyStatusChoices.RESERVED_LOCAL, source='test',
        )
        self.uip.change_status(
            PartyStatusChoices.REGISTERED, source='test',
        )

        self.assertTrue(self.uip.change_status(
            PartyStatusChoices.DRAFT,
            source='test',
            note='Возврат в черновик',
            force=True,
        ))
        log = UIPStatusLog.objects.filter(
            uip=self.uip, to_status=PartyStatusChoices.DRAFT,
        ).latest('created_at')
        self.assertIn('принудительный переход', log.note)

    def test_direct_status_save_is_blocked(self):
        self.uip.change_status(
            PartyStatusChoices.RESERVED_LOCAL, source='test',
        )
        self.uip.change_status(
            PartyStatusChoices.REGISTERED, source='test',
        )
        self.uip.status = PartyStatusChoices.DRAFT

        with self.assertRaises(UIPStatusTransitionError):
            self.uip.save(update_fields=['status'])

    def test_unsaved_status_change_cannot_bypass_transition(self):
        self.uip.change_status(
            PartyStatusChoices.RESERVED_LOCAL, source='test',
        )
        self.uip.change_status(
            PartyStatusChoices.REGISTERED, source='test',
        )
        self.uip.status = PartyStatusChoices.DRAFT

        with self.assertRaises(UIPStatusTransitionError):
            self.uip.change_status(
                PartyStatusChoices.RESERVED_LOCAL, source='test',
            )

    def test_same_status_is_noop(self):
        self.assertFalse(self.uip.change_status(
            PartyStatusChoices.DRAFT, source='test',
        ))


class UIPAdminFormTests(TestCase):
    """Админка не должна обходить state machine."""

    def setUp(self):
        self.sku = create_product()
        self.uip = UIP.objects.create(
            product_sku=self.sku,
            number='04601751026019260101500320000000',
            status=PartyStatusChoices.DRAFT,
        )

    def _data(self, status):
        return {
            'product_sku': str(self.sku.pk),
            'number': self.uip.number,
            'status': status,
            'planned_quantity': 0,
            'produced_quantity': 0,
            'description': '',
            'is_desync': False,
            'registration_code': '',
            'production_date': '',
            'reservation_date': '',
            'closed_at': '',
            'archived_at': '',
        }

    def test_invalid_transition_is_rejected(self):
        from app_uip.admin import UIPAdminForm

        form = UIPAdminForm(
            instance=self.uip,
            data=self._data(PartyStatusChoices.CLOSED),
        )

        self.assertFalse(form.is_valid())
        self.assertIn('status', form.errors)

    def test_valid_transition_is_accepted(self):
        from app_uip.admin import UIPAdminForm

        form = UIPAdminForm(
            instance=self.uip,
            data=self._data(PartyStatusChoices.RESERVED_LOCAL),
        )

        self.assertTrue(form.is_valid(), form.errors)

    def test_new_uip_cannot_start_in_terminal_status(self):
        from app_uip.admin import UIPAdminForm

        new_uip = UIP(
            product_sku=self.sku,
            number='04601751026019260101500320000001',
            status=PartyStatusChoices.REGISTERED,
        )
        form = UIPAdminForm(instance=new_uip, data={
            'product_sku': str(self.sku.pk),
            'number': new_uip.number,
            'status': PartyStatusChoices.REGISTERED,
            'planned_quantity': 0,
            'produced_quantity': 0,
            'description': '',
            'is_desync': False,
            'registration_code': '',
            'production_date': '',
            'reservation_date': '',
            'closed_at': '',
            'archived_at': '',
        })

        self.assertFalse(form.is_valid())
        self.assertIn('status', form.errors)


class UIPStatusV2EndpointTests(TestCase):
    """Проверка GET/POST /uip/api/v2/status_parties/."""

    NUMBER = '04601751026019260101500320000000'
    DRAFT_NUMBER = '04601751026019260101500320000001'
    MISSING_NUMBER = '04601751026019260101500320000002'
    URL = '/uip/api/v2/status_parties/'

    def setUp(self):
        self.sku = create_product()
        self.uip = UIP.objects.create(
            product_sku=self.sku,
            number=self.NUMBER,
            status=PartyStatusChoices.REGISTERED,
            production_date=timezone.now().date(),
        )
        self.reserved_patcher = patch(
            'app_uip.views.get_reserved_party_numbers',
            return_value=set(),
        )
        self.mock_reserved = self.reserved_patcher.start()
        self.addCleanup(self.reserved_patcher.stop)

        from django.core.cache import cache
        cache.delete('uip_v2:cz_reserved_numbers')

    def test_registered_uip_returns_flag(self):
        with patch(
            'app_uip.views.check_registered_party_numbers',
            return_value={
                'is_error': False,
                'registered': {self.NUMBER: True},
            },
        ) as mock_check:
            response = self.client.get(f'{self.URL}{self.NUMBER}/')

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status'], 'registered')
        self.assertTrue(data['is_registered'])
        self.assertFalse(data['is_reserved'])
        self.assertTrue(data['is_active'])
        self.assertIn('зарегистрирован в ГИС МТ', data['status_description'])
        # registered/closed/archived не требуют запроса в ЧЗ,
        # но список резерва проверяется всегда.
        mock_check.assert_not_called()
        self.mock_reserved.assert_called_once_with()

    def test_cz_error_uses_local_status_for_reserved(self):
        self.uip.change_status(
            PartyStatusChoices.RESERVED_LOCAL, source='test', force=True,
        )
        self.mock_reserved.return_value = {self.NUMBER}

        with patch(
            'app_uip.views.check_registered_party_numbers',
            return_value={'is_error': True, 'registered': {}},
        ):
            response = self.client.get(f'{self.URL}{self.NUMBER}/')

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertFalse(data['is_registered'])
        self.assertTrue(data['is_reserved'])
        self.assertIn('зарезервирован в ЧЗ', data['status_description'])

    def test_closed_and_archived_are_registered(self):
        for status_value in (
            PartyStatusChoices.CLOSED,
            PartyStatusChoices.ARCHIVED,
        ):
            self.uip.status = status_value
            self.uip.save(update_fields=['status'])

            with patch(
                'app_uip.views.check_registered_party_numbers',
                return_value={
                    'is_error': False,
                    'registered': {self.NUMBER: False},
                },
            ):
                response = self.client.get(f'{self.URL}{self.NUMBER}/')

            self.assertEqual(response.status_code, 200)
            data = response.json()
            self.assertEqual(data['status'], status_value.value)
            self.assertTrue(
                data['is_registered'],
                msg=f'{status_value.value} должен считаться зарегистрированным',
            )

    def test_draft_returns_404_with_status(self):
        self.uip.change_status(
            PartyStatusChoices.DRAFT, source='test', force=True,
        )

        with patch(
            'app_uip.views.check_registered_party_numbers',
            return_value={
                'is_error': False,
                'registered': {self.NUMBER: False},
            },
        ):
            response = self.client.get(f'{self.URL}{self.NUMBER}/')

        self.assertEqual(response.status_code, 404)
        data = response.json()
        self.assertEqual(data['status'], 'draft')
        self.assertFalse(data['is_active'])
        self.assertFalse(data['is_registered'])
        self.assertFalse(data['is_reserved'])
        self.assertIn('Черновик', data['status_description'])
        self.assertTrue(data['detail'])

    def test_missing_uip_returns_404(self):
        with patch(
            'app_uip.views.check_registered_party_numbers',
        ) as mock_check:
            response = self.client.get(
                f'{self.URL}{self.MISSING_NUMBER}/'
            )

        self.assertEqual(response.status_code, 404)
        data = response.json()
        self.assertIsNone(data['status'])
        self.assertFalse(data['is_registered'])
        self.assertFalse(data['is_reserved'])
        self.assertIn('не найден', data['status_description'])
        mock_check.assert_not_called()

    def test_reserved_uses_cz_reserve_list(self):
        self.uip.change_status(
            PartyStatusChoices.RESERVED_LOCAL, source='test', force=True,
        )
        self.mock_reserved.return_value = {self.NUMBER}

        with patch(
            'app_uip.views.check_registered_party_numbers',
            return_value={
                'is_error': False,
                'registered': {self.NUMBER: False},
            },
        ):
            response = self.client.get(f'{self.URL}{self.NUMBER}/')

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['is_reserved'])
        self.mock_reserved.assert_called_once_with()

    def test_reserved_absent_from_cz_reserve_list(self):
        self.uip.change_status(
            PartyStatusChoices.RESERVED_LOCAL, source='test', force=True,
        )

        with patch(
            'app_uip.views.check_registered_party_numbers',
            return_value={
                'is_error': False,
                'registered': {self.NUMBER: False},
            },
        ):
            response = self.client.get(f'{self.URL}{self.NUMBER}/')

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['is_reserved'])
        self.mock_reserved.assert_called_once_with()

    def test_reserved_falls_back_to_local_when_cz_unavailable(self):
        self.uip.change_status(
            PartyStatusChoices.RESERVED_LOCAL, source='test', force=True,
        )
        self.mock_reserved.return_value = None

        with patch(
            'app_uip.views.check_registered_party_numbers',
            return_value={
                'is_error': False,
                'registered': {self.NUMBER: False},
            },
        ):
            response = self.client.get(f'{self.URL}{self.NUMBER}/')

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['is_reserved'])

    def test_reserved_list_is_cached_between_requests(self):
        self.mock_reserved.return_value = {self.NUMBER}

        self.client.get(f'{self.URL}{self.NUMBER}/')
        self.client.get(f'{self.URL}{self.NUMBER}/')

        self.mock_reserved.assert_called_once_with()

    @override_settings(UIP_V2_RESERVE_CACHE_TTL=0)
    def test_zero_ttl_disables_reserved_cache(self):
        self.mock_reserved.return_value = {self.NUMBER}

        self.client.get(f'{self.URL}{self.NUMBER}/')
        self.client.get(f'{self.URL}{self.NUMBER}/')

        self.assertEqual(self.mock_reserved.call_count, 2)

    def test_reserved_list_failure_is_negative_cached(self):
        self.mock_reserved.return_value = None

        self.client.get(f'{self.URL}{self.NUMBER}/')
        self.client.get(f'{self.URL}{self.NUMBER}/')

        self.mock_reserved.assert_called_once_with()

    def test_batch_returns_404_for_missing_or_inactive(self):
        UIP.objects.create(
            product_sku=self.sku,
            number=self.DRAFT_NUMBER,
            status=PartyStatusChoices.DRAFT,
        )

        with patch(
            'app_uip.views.check_registered_party_numbers',
            return_value={
                'is_error': False,
                'registered': {
                    self.NUMBER: True,
                    self.DRAFT_NUMBER: False,
                },
            },
        ) as mock_check:
            response = self.client.post(
                f'{self.URL}batch/',
                {
                    'numbers': [
                        self.NUMBER,
                        self.DRAFT_NUMBER,
                        self.MISSING_NUMBER,
                    ],
                },
                content_type='application/json',
            )

        self.assertEqual(response.status_code, 404)
        data = response.json()
        self.assertEqual(data['total'], 3)
        self.assertEqual(data['found'], 2)
        self.assertEqual(data['not_found'], [self.MISSING_NUMBER])
        self.assertEqual(len(data['details']), 2)
        details = {item['number']: item for item in data['details']}
        self.assertFalse(details[self.DRAFT_NUMBER]['is_active'])
        self.assertEqual(mock_check.call_count, 1)
        # registered в ЧЗ не проверяется, draft — проверяется.
        self.assertEqual(
            set(mock_check.call_args.args[0]),
            {self.DRAFT_NUMBER},
        )

    def test_batch_inactive_uip_returns_404(self):
        UIP.objects.create(
            product_sku=self.sku,
            number=self.DRAFT_NUMBER,
            status=PartyStatusChoices.DRAFT,
        )

        with patch(
            'app_uip.views.check_registered_party_numbers',
            return_value={
                'is_error': False,
                'registered': {
                    self.NUMBER: True,
                    self.DRAFT_NUMBER: False,
                },
            },
        ):
            response = self.client.post(
                f'{self.URL}batch/',
                {'numbers': [self.NUMBER, self.DRAFT_NUMBER]},
                content_type='application/json',
            )

        self.assertEqual(response.status_code, 404)
        data = response.json()
        self.assertEqual(data['not_found'], [])
        self.assertEqual(data['found'], 2)

    def test_batch_checks_cz_reserve_list(self):
        self.mock_reserved.return_value = {self.NUMBER}

        with patch(
            'app_uip.views.check_registered_party_numbers',
            return_value={
                'is_error': False,
                'registered': {self.NUMBER: True},
            },
        ):
            response = self.client.post(
                f'{self.URL}batch/',
                {'numbers': [self.NUMBER]},
                content_type='application/json',
            )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['details'][0]['is_reserved'])
        self.mock_reserved.assert_called_once_with()

    def test_active_list_returns_flags(self):
        with patch(
            'app_uip.views.check_registered_party_numbers',
        ) as mock_check:
            response = self.client.get(f'{self.URL}active/')

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['count'], 1)
        self.assertTrue(data['result'][0]['is_registered'])
        self.assertFalse(data['result'][0]['is_reserved'])
        self.assertIn(
            'зарегистрирован в ГИС МТ',
            data['result'][0]['status_description'],
        )
        # Список не проверяет is_registered в ЧЗ, но резерв сверяет.
        mock_check.assert_not_called()
        self.mock_reserved.assert_called_once_with()

    def test_active_list_queries_do_not_grow_with_rows(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as one:
            self.client.get(f'{self.URL}active/')

        for i in range(2, 6):
            UIP.objects.create(
                product_sku=self.sku,
                number=f'0460175102601926010150032000010{i}',
                status=PartyStatusChoices.RESERVED_LOCAL,
            )

        with CaptureQueriesContext(connection) as many:
            self.client.get(f'{self.URL}active/')

        self.assertEqual(
            len(one.captured_queries), len(many.captured_queries),
        )

    def test_active_list_checks_cz_reserve_once(self):
        UIP.objects.create(
            product_sku=self.sku,
            number=self.DRAFT_NUMBER,
            status=PartyStatusChoices.RESERVED_LOCAL,
        )
        self.mock_reserved.return_value = {self.DRAFT_NUMBER}

        response = self.client.get(f'{self.URL}active/')

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['count'], 2)
        flags = {
            item['number']: item['is_reserved']
            for item in data['result']
        }
        self.assertFalse(flags[self.NUMBER])
        self.assertTrue(flags[self.DRAFT_NUMBER])
        self.mock_reserved.assert_called_once_with()



# ==========================================
# Роли и доступ (группы Django).
# ==========================================

# В тестах DEBUG выключен, а ManifestStaticFilesStorage требует собранный
# манифест. Для рендер-тестов подменяем статику на простую.
STATIC_OVERRIDE = override_settings(STORAGES={
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
})


@STATIC_OVERRIDE
class UIPListReservedCountTests(TestCase):
    """Счётчик зарезервированных УИП на странице /uip/."""

    def test_reserved_count_excludes_drafts(self):
        sku = create_product()
        UIP.objects.create(
            product_sku=sku,
            number='04601751026019260101500320000000',
            status=PartyStatusChoices.RESERVED_LOCAL,
        )
        UIP.objects.create(
            product_sku=sku,
            number='04601751026019260101500320000001',
            status=PartyStatusChoices.RESERVED_CZ,
        )
        UIP.objects.create(
            product_sku=sku,
            number='04601751026019260101500320000002',
            status=PartyStatusChoices.DRAFT,
        )

        user = User.objects.create_superuser(
            username='admin', password='pass', email='a@a.a'
        )
        self.client.force_login(user)
        response = self.client.get('/uip/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['total_count'], 3)
        self.assertEqual(response.context['reserved_count'], 2)


class AccessRolesTests(TestCase):
    """Проверка ролевых хелперов (Админ / Просмотр)."""

    def setUp(self):
        self.admin_group, _ = Group.objects.get_or_create(name=ROLE_ADMIN)
        self.view_group, _ = Group.objects.get_or_create(name=ROLE_VIEW)

    def _user(self, username, groups=(), **extra):
        user = User.objects.create_user(username=username, password='pass', **extra)
        for group in groups:
            user.groups.add(group)
        return user

    def test_superuser_is_admin(self):
        root = User.objects.create_superuser('root', 'root@example.com', 'pass')
        self.assertTrue(is_admin(root))

    def test_admin_group_member_is_admin(self):
        user = self._user('adm', [self.admin_group])
        self.assertTrue(is_admin(user))
        self.assertTrue(can_generate_uip(user))

    def test_view_group_member_can_view_not_generate(self):
        user = self._user('viewer', [self.view_group])
        self.assertFalse(is_admin(user))
        self.assertTrue(can_view_uip(user))
        self.assertFalse(can_generate_uip(user))

    def test_viewer_with_add_uip_can_generate(self):
        user = self._user('viewer-writer', [self.view_group])
        user.user_permissions.add(
            Permission.objects.get(
                content_type__app_label='app_uip', codename='add_uip'
            )
        )
        self.assertTrue(can_generate_uip(user))

    def test_user_without_roles_has_no_uip_access(self):
        user = self._user('nobody')
        self.assertFalse(can_view_uip(user))
        self.assertFalse(can_generate_uip(user))


@STATIC_OVERRIDE
class UIPPageAccessTests(TestCase):
    """Доступ к странице УИП и генерации по ролям."""

    def setUp(self):
        self.view_group, _ = Group.objects.get_or_create(name=ROLE_VIEW)

    def _viewer(self, username, with_write=False):
        user = User.objects.create_user(username=username, password='pass')
        user.groups.add(self.view_group)
        if with_write:
            user.user_permissions.add(
                Permission.objects.get(
                    content_type__app_label='app_uip', codename='add_uip'
                )
            )
        return user

    def test_anonymous_redirected_to_login(self):
        response = self.client.get(reverse('uip_list'))
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login/', response.url)

    def test_viewer_can_open_uip_page(self):
        self.client.force_login(self._viewer('viewer'))
        self.assertEqual(self.client.get(reverse('uip_list')).status_code, 200)

    def test_superuser_can_open_uip_page(self):
        root = User.objects.create_superuser('root-uip', 'root-uip@example.com', 'pass')
        self.client.force_login(root)
        self.assertEqual(self.client.get(reverse('uip_list')).status_code, 200)

    def test_user_without_role_forbidden(self):
        user = User.objects.create_user(username='nobody', password='pass')
        self.client.force_login(user)
        response = self.client.get(reverse('uip_list'))
        self.assertEqual(response.status_code, 403)
        self.assertContains(response, 'Доступ запрещён', status_code=403)

    def test_viewer_without_write_cannot_generate(self):
        self.client.force_login(self._viewer('viewer-nowrite'))
        response = self.client.post(
            reverse('uip_generate'), data='{}', content_type='application/json'
        )
        self.assertEqual(response.status_code, 403)

    def test_viewer_with_write_can_reach_generate(self):
        self.client.force_login(self._viewer('viewer-write', with_write=True))
        response = self.client.post(
            reverse('uip_generate'), data='{}', content_type='application/json'
        )
        # Доступ есть: пустое тело даёт 400 (нет параметров), но не 403.
        self.assertEqual(response.status_code, 400)

    def test_admin_page_requires_admin(self):
        self.client.force_login(self._viewer('viewer-adminpage'))
        self.assertEqual(self.client.get(reverse('sync_tasks')).status_code, 403)


# ==========================================
# Результаты поиска — карточки и внешнее задание.
# ==========================================

@STATIC_OVERRIDE
class SearchResultsCardTests(TestCase):
    """Поиск отдаёт карточку с внешним номером задания и местом производства."""

    def setUp(self):
        self.sku = create_product()
        self.factory = Factory.objects.create(name='Завод Тестовый')
        self.workshop = Workshop.objects.create(factory=self.factory, name='Цех Тестовый')
        self.line = Line.objects.create(workshop=self.workshop, name='Линия Тестовая')
        self.uip = UIP.objects.create(
            product_sku=self.sku,
            number='04601751026019260101500320000000',
            status=PartyStatusChoices.RESERVED_LOCAL,
        )
        self.party = ProductionParty.objects.create(
            uip=self.uip,
            line=self.line,
            external_number_task='TASK-EXTERNAL-1',
            production_party='145',
        )
        packaging = self.sku.product.packagings.first()
        self.code = CISCode.objects.create(
            production_party=self.party,
            product_packaging=packaging,
            code='01046017510260192150abc',
            level=PackagingLevelChoices.UNIT,
        )

    def test_code_search_shows_external_task_and_place(self):
        response = self.client.get(reverse('search'), {'q': self.code.code})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['search_type'], 'code')
        self.assertContains(response, 'TASK-EXTERNAL-1')
        self.assertContains(response, 'Завод Тестовый')
        self.assertContains(response, 'Цех Тестовый')
        self.assertContains(response, 'Линия Тестовая')

    def test_uip_search_shows_external_task(self):
        response = self.client.get(reverse('search'), {'q': self.uip.number})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['search_type'], 'uip')
        self.assertContains(response, 'TASK-EXTERNAL-1')
        self.assertContains(response, 'Завод Тестовый')

    def test_search_result_has_quick_search_form(self):
        response = self.client.get(reverse('search'), {'q': self.uip.number})

        self.assertContains(response, 'search-again-form')
        self.assertContains(response, f'value="{self.uip.number}"')
        self.assertContains(response, 'btn-search-again')
        self.assertContains(response, '>Поиск</button>')
        self.assertNotContains(response, 'Новый поиск')

    def test_empty_search_page_has_search_form(self):
        response = self.client.get(reverse('search'))

        self.assertContains(response, 'search-again-form')
        self.assertContains(response, '>Поиск</button>')
        self.assertNotContains(response, 'Новый поиск')


@STATIC_OVERRIDE
class SearchNotFoundUipCheckTests(TestCase):
    """Если УИП не найден в системе, админ может проверить его в ЧЗ."""

    NUMBER = '04601751026019260101500320000000'

    def setUp(self):
        for patcher in (
            patch(
                'config.context_processors.check_factories',
                return_value={'is_ok': True, 'factories': []},
            ),
            patch(
                'app_helper.service_helper.diagnose_service',
                return_value={'is_available': True, 'checks': {'summary': {'ok': True}}},
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _login_admin(self):
        user = User.objects.create_superuser(
            username='search-admin', password='pass', email='a@a.a',
        )
        self.client.force_login(user)

    def test_admin_sees_check_button_for_missing_uip(self):
        self._login_admin()

        response = self.client.get(reverse('search'), {'q': self.NUMBER})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'УИП не найден в системе')
        self.assertContains(response, 'Проверить в ЧЗ')
        self.assertContains(response, f'data-number="{self.NUMBER}"')
        self.assertContains(response, reverse('api-check-uip-number'))

    def test_anonymous_sees_check_button(self):
        response = self.client.get(reverse('search'), {'q': self.NUMBER})

        self.assertContains(response, 'УИП не найден в системе')
        self.assertContains(response, 'Проверить в ЧЗ')
        self.assertContains(response, f'data-number="{self.NUMBER}"')

    def test_found_uip_has_no_check_button(self):
        sku = create_product()
        UIP.objects.create(
            product_sku=sku,
            number=self.NUMBER,
            status=PartyStatusChoices.RESERVED_LOCAL,
        )
        self._login_admin()

        response = self.client.get(reverse('search'), {'q': self.NUMBER})

        self.assertContains(response, self.NUMBER)
        self.assertNotContains(response, 'УИП не найден в системе')
        self.assertNotContains(response, 'Проверить в ЧЗ')


@STATIC_OVERRIDE
class SearchArchiveFallbackTests(TestCase):
    """Если кода нет в рабочей таблице, поиск идёт в архивную."""

    databases = {'default', 'archive'}

    def setUp(self):
        self.code = '01046017510260192150arch'
        CISCodeArchive.objects.using('archive').create(
            id=999999,
            code=self.code,
            level=PackagingLevelChoices.UNIT,
            cz_status=2,
            production_status=3,
            uip_number='04601751026019260101500320000000',
            party_number='145',
            product_name='Архивный продукт',
            sku_article='99999',
            gtin='04601751026019',
            created_at=timezone.now(),
            updated_at=timezone.now(),
        )

    def test_api_search_falls_back_to_archive(self):
        response = self.client.get(
            '/uip/api/v1/search/', {'q': self.code}
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['in_archive'])
        self.assertEqual(data['count'], 1)
        self.assertEqual(data['results'][0]['code'], self.code)
        self.assertTrue(data['results'][0]['archived'])

    def test_page_search_falls_back_to_archive(self):
        response = self.client.get(reverse('search'), {'q': self.code})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['in_archive'])
        self.assertContains(response, 'Архивный продукт')
        self.assertContains(response, 'Архив')


class SearchQueryHelpersTests(TestCase):
    """Точное совпадение вперёд, префикс и регистронезависимый запасной вариант."""

    def setUp(self):
        self.sku = create_product()
        self.uip = UIP.objects.create(
            product_sku=self.sku,
            number='04601751026019260101500320000000',
            status=PartyStatusChoices.RESERVED_LOCAL,
        )
        self.party = ProductionParty.objects.create(
            uip=self.uip,
            external_number_task='TASK-HELPER-1',
            production_party='145',
        )
        packaging = self.sku.product.packagings.first()
        self.code = CISCode.objects.create(
            production_party=self.party,
            product_packaging=packaging,
            code='01046017510260192150abc',
            level=PackagingLevelChoices.UNIT,
        )

    def test_codes_exact_match(self):
        qs = filter_codes_by_query(CISCode.objects.all(), self.code.code)
        self.assertEqual(list(qs.values_list('code', flat=True)), [self.code.code])

    def test_codes_prefix_fallback(self):
        qs = filter_codes_by_query(CISCode.objects.all(), self.code.code[:12])
        self.assertIn(self.code.code, list(qs.values_list('code', flat=True)))

    def test_codes_case_insensitive_fallback(self):
        # Точного совпадения нет (другой регистр) — срабатывает istartswith.
        qs = filter_codes_by_query(CISCode.objects.all(), self.code.code.upper())
        self.assertIn(self.code.code, list(qs.values_list('code', flat=True)))

    def test_codes_with_group_separator_match_raw_query(self):
        # В БД коды могут содержать GS (\x1d) перед AI 93. Сканер отдаёт код
        # «сырым» (с GS) — поиск обязан его находить.
        packaging = self.sku.product.packagings.first()
        gs_code = '0104601751029423215\x1djeWO93XhW8'
        CISCode.objects.create(
            production_party=self.party,
            product_packaging=packaging,
            code=gs_code,
            level=PackagingLevelChoices.UNIT,
        )
        qs = filter_codes_by_query(CISCode.objects.all(), gs_code)
        self.assertEqual(list(qs.values_list('code', flat=True)), [gs_code])

    def test_uips_exact_match(self):
        qs = filter_uips_by_query(UIP.objects.all(), self.uip.number)
        self.assertEqual(list(qs.values_list('number', flat=True)), [self.uip.number])

    def test_uips_no_match(self):
        qs = filter_uips_by_query(UIP.objects.all(), '0' * 32)
        self.assertEqual(qs.count(), 0)


# ==========================================
# Тесты накопления резерва УИП на дни вперёд.
# ==========================================

class ReserveAccumulationTests(TestCase):
    """Проверка app_uip.services.reserve_accumulation."""

    def setUp(self):
        self.sku = create_product()
        self.sku.reserve_days = 2
        self.sku.save(update_fields=['reserve_days'])
        self.today = timezone.now().date()

    @staticmethod
    def _cz_success():
        return {
            'is_error': False,
            'message_error': 'Ошибки отсутствуют',
            'lst_party_number_info': [],
        }

    def _make_product(self, article, gtin, shelf_life, type_formation=None,
                      is_active=True):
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
        return ProductSKU.objects.create(
            product=product,
            article=article,
            type_formation_uip=type_formation or TypeFormationUIP.general,
            is_active=is_active,
        )

    def _number_for(self, production_date):
        return build_local_party_number(
            '04601751026019',
            production_date,
            article='50032',
            party='000',
            type_formation_uip=TypeFormationUIP.general.value,
        )

    def test_default_mode_creates_drafts_without_cz(self):
        with patch(
            'app_uip.services.reserve_accumulation.reserve_parties_honest_sign'
        ) as mock_reserve:
            result = accumulate_short_shelf_life_reserve(pause_seconds=0)

        self.assertFalse(result['is_error'])
        self.assertEqual(result['drafted'], 3)
        self.assertEqual(result['reserved'], 0)
        self.assertEqual(result['created'], 3)  # сегодня, +1, +2
        mock_reserve.assert_not_called()  # в ЧЗ не обращаемся
        uips = UIP.objects.filter(product_sku=self.sku)
        self.assertEqual(uips.count(), 3)
        self.assertEqual(
            sorted(uips.values_list('production_date', flat=True)),
            [
                self.today,
                self.today + timedelta(days=1),
                self.today + timedelta(days=2),
            ],
        )
        self.assertEqual(
            set(uips.values_list('status', flat=True)),
            {PartyStatusChoices.DRAFT},
        )
        self.assertEqual(
            set(uips.values_list('reservation_date', flat=True)),
            {None},
        )

    def test_cz_mode_creates_reserved_uips(self):
        with patch(
            'app_uip.services.reserve_accumulation.reserve_parties_honest_sign'
        ) as mock_reserve:
            mock_reserve.return_value = self._cz_success()
            result = accumulate_short_shelf_life_reserve(
                pause_seconds=0, skip_cz=False
            )

        self.assertFalse(result['is_error'])
        self.assertEqual(result['reserved'], 3)
        self.assertEqual(result['created'], 3)
        mock_reserve.assert_called()
        uips = UIP.objects.filter(product_sku=self.sku)
        self.assertEqual(
            set(uips.values_list('status', flat=True)),
            {PartyStatusChoices.RESERVED_LOCAL},
        )

    def test_second_run_is_idempotent(self):
        with patch(
            'app_uip.services.reserve_accumulation.reserve_parties_honest_sign'
        ) as mock_reserve:
            mock_reserve.return_value = self._cz_success()
            accumulate_short_shelf_life_reserve(pause_seconds=0, skip_cz=False)
            result = accumulate_short_shelf_life_reserve(
                pause_seconds=0, skip_cz=False
            )

        self.assertEqual(result['created'], 0)
        self.assertEqual(result['restored'], 0)
        self.assertEqual(result['skipped_existing'], 3)
        self.assertEqual(UIP.objects.filter(product_sku=self.sku).count(), 3)

    def test_excludes_long_shelf_life_other_type_and_inactive(self):
        long_sku = self._make_product('LONG', '04601751026020', shelf_life=46)
        other_type = self._make_product(
            'OTHER', '04601751026021', shelf_life=14,
            type_formation=TypeFormationUIP.party_beginning,
        )
        inactive = self._make_product(
            'OFF', '04601751026022', shelf_life=14, is_active=False,
        )

        result = accumulate_short_shelf_life_reserve(pause_seconds=0)

        self.assertEqual(UIP.objects.filter(product_sku=long_sku).count(), 0)
        self.assertEqual(UIP.objects.filter(product_sku=other_type).count(), 0)
        self.assertEqual(UIP.objects.filter(product_sku=inactive).count(), 0)
        self.assertEqual(result['created'], 3)
        self.assertEqual(UIP.objects.filter(product_sku=self.sku).count(), 3)

    def test_shelf_life_band_41_to_45_reserved_in_cz(self):
        """41–45 дней — резерв в ЧЗ; короткий срок (self.sku=14) — черновик."""
        band_41 = self._make_product('B41', '04601751026040', shelf_life=41)
        band_45 = self._make_product('B45', '04601751026030', shelf_life=45)
        for sku in (band_41, band_45):
            sku.reserve_days = 2
            sku.save(update_fields=['reserve_days'])

        with patch(
            'app_uip.services.reserve_accumulation.reserve_parties_honest_sign'
        ) as mock_reserve:
            mock_reserve.return_value = self._cz_success()
            result = accumulate_short_shelf_life_reserve(pause_seconds=0)

        mock_reserve.assert_called()
        for sku in (band_41, band_45):
            self.assertEqual(
                set(UIP.objects.filter(product_sku=sku)
                    .values_list('status', flat=True)),
                {PartyStatusChoices.RESERVED_LOCAL},
            )
        self.assertEqual(result['reserved'], 6)  # band_41 + band_45
        self.assertEqual(result['drafted'], 3)   # self.sku (14)
        self.assertEqual(
            set(UIP.objects.filter(product_sku=self.sku)
                .values_list('status', flat=True)),
            {PartyStatusChoices.DRAFT},
        )

    def test_shelf_life_40_is_draft_41_is_reserved(self):
        """Граница: 40 — черновик, 41 — резерв в ЧЗ."""
        draft_40 = self._make_product('B40', '04601751026041', shelf_life=40)
        reserve_41 = self._make_product('B41b', '04601751026042', shelf_life=41)
        for sku in (draft_40, reserve_41):
            sku.reserve_days = 2
            sku.save(update_fields=['reserve_days'])

        with patch(
            'app_uip.services.reserve_accumulation.reserve_parties_honest_sign'
        ) as mock_reserve:
            mock_reserve.return_value = self._cz_success()
            accumulate_short_shelf_life_reserve(pause_seconds=0)

        self.assertEqual(
            set(UIP.objects.filter(product_sku=draft_40)
                .values_list('status', flat=True)),
            {PartyStatusChoices.DRAFT},
        )
        self.assertEqual(
            set(UIP.objects.filter(product_sku=reserve_41)
                .values_list('status', flat=True)),
            {PartyStatusChoices.RESERVED_LOCAL},
        )

    def test_long_shelf_life_reserved_even_with_skip_cz_true(self):
        """Диапазон важнее: 41–45 резервируются, даже если skip_cz=True."""
        reserve_45 = self._make_product('B45c', '04601751026043', shelf_life=45)
        reserve_45.reserve_days = 2
        reserve_45.save(update_fields=['reserve_days'])

        with patch(
            'app_uip.services.reserve_accumulation.reserve_parties_honest_sign'
        ) as mock_reserve:
            mock_reserve.return_value = self._cz_success()
            accumulate_short_shelf_life_reserve(pause_seconds=0, skip_cz=True)

        mock_reserve.assert_called()
        self.assertEqual(
            set(UIP.objects.filter(product_sku=reserve_45)
                .values_list('status', flat=True)),
            {PartyStatusChoices.RESERVED_LOCAL},
        )

    def test_shelf_life_46_excluded(self):
        too_long = self._make_product('B46', '04601751026031', shelf_life=46)

        with patch(
            'app_uip.services.reserve_accumulation.reserve_parties_honest_sign'
        ) as mock_reserve:
            mock_reserve.return_value = self._cz_success()
            accumulate_short_shelf_life_reserve(pause_seconds=0)

        self.assertEqual(UIP.objects.filter(product_sku=too_long).count(), 0)

    def test_should_reserve_in_cz_by_shelf_life(self):
        from app_uip.services.reserve_accumulation import should_reserve_in_cz

        short = self._make_product('R40', '04601751026060', shelf_life=40)
        band_41 = self._make_product('R41', '04601751026061', shelf_life=41)
        band_45 = self._make_product('R45', '04601751026062', shelf_life=45)

        # 41–45 резервируются всегда, даже на прошлые даты.
        self.assertTrue(should_reserve_in_cz(band_41, date(2026, 10, 1)))
        self.assertTrue(should_reserve_in_cz(band_45, date(2026, 10, 1)))
        self.assertTrue(should_reserve_in_cz(band_41))

        # ≤40 — только с 01.03.2027.
        self.assertFalse(should_reserve_in_cz(short, date(2027, 2, 28)))
        self.assertTrue(should_reserve_in_cz(short, date(2027, 3, 1)))
        self.assertFalse(should_reserve_in_cz(short))

    def test_short_shelf_life_reserved_from_cutoff(self):
        from app_uip.services import reserve_accumulation as ra

        sku = self._make_product('C40', '04601751026082', shelf_life=40)
        entry = {
            'sku': sku,
            'date': date(2027, 3, 1),
            'number': '04601751026082270301134250000000',
            'action': 'create',
        }
        with patch.object(
            ra, '_plan_reserve', return_value=[entry],
        ), patch(
            'app_uip.services.reserve_accumulation.reserve_parties_honest_sign'
        ) as mock_reserve:
            mock_reserve.return_value = self._cz_success()
            result = accumulate_short_shelf_life_reserve(pause_seconds=0)

        mock_reserve.assert_called()
        self.assertEqual(result['reserved'], 1)
        self.assertEqual(
            UIP.objects.get(product_sku=sku).status,
            PartyStatusChoices.RESERVED_LOCAL,
        )

    def test_short_shelf_life_draft_before_cutoff(self):
        from app_uip.services import reserve_accumulation as ra

        sku = self._make_product('C40b', '04601751026083', shelf_life=40)
        entry = {
            'sku': sku,
            'date': date(2027, 2, 28),
            'number': '04601751026083270228134250000000',
            'action': 'create',
        }
        with patch.object(
            ra, '_plan_reserve', return_value=[entry],
        ), patch(
            'app_uip.services.reserve_accumulation.reserve_parties_honest_sign'
        ) as mock_reserve:
            result = accumulate_short_shelf_life_reserve(pause_seconds=0)

        mock_reserve.assert_not_called()
        self.assertEqual(result['drafted'], 1)
        self.assertEqual(
            UIP.objects.get(product_sku=sku).status,
            PartyStatusChoices.DRAFT,
        )

    def test_short_shelf_life_force_reserves_before_cutoff(self):
        """Принудительный skip_cz=False резервирует и до 01.03.2027."""
        from app_uip.services import reserve_accumulation as ra

        sku = self._make_product('C40c', '04601751026084', shelf_life=40)
        entry = {
            'sku': sku,
            'date': date(2027, 2, 28),
            'number': '04601751026084270228134250000000',
            'action': 'create',
        }
        with patch.object(
            ra, '_plan_reserve', return_value=[entry],
        ), patch(
            'app_uip.services.reserve_accumulation.reserve_parties_honest_sign'
        ) as mock_reserve:
            mock_reserve.return_value = self._cz_success()
            result = accumulate_short_shelf_life_reserve(
                pause_seconds=0, skip_cz=False,
            )

        mock_reserve.assert_called()
        self.assertEqual(result['reserved'], 1)
        self.assertEqual(
            UIP.objects.get(product_sku=sku).status,
            PartyStatusChoices.RESERVED_LOCAL,
        )

    def test_reserved_elsewhere_is_recorded_locally(self):
        """Номер, уже зарезервированный в ЧЗ, фиксируется локально."""
        import json
        from unittest.mock import Mock

        sku = self._make_product('X45', '04601751026090', shelf_life=45)
        sku.reserve_days = 1
        sku.save(update_fields=['reserve_days'])

        state = {'first': True}

        def fake_post(service, url=None, headers=None, params=None, data=None, timeout=None):
            numbers = json.loads(data)['partyNumber']
            response = Mock()
            if state['first']:
                state['first'] = False
                response.status_code = 400
                response.json.return_value = {
                    'errorMessage': 'В списке партий содержатся дубликаты',
                    'errorResult': {'partyNumber': [numbers[0]]},
                }
                response.text = 'duplicates'
            else:
                response.status_code = 200
                response.json.return_value = {
                    'partyNumberInfo': [
                        {'partyNumber': n} for n in numbers
                    ],
                }
                response.text = 'ok'
            return response

        with patch(
            'app_cz.services.party_service.get_true_api_session_token',
            return_value={'uuid': 'u', 'token': 't'},
        ), patch(
            'app_cz.services.party_service.external_http.post',
            side_effect=fake_post,
        ):
            result = accumulate_short_shelf_life_reserve(pause_seconds=0)

        self.assertFalse(result['is_error'])
        uips = UIP.objects.filter(product_sku=sku)
        self.assertEqual(uips.count(), 2)
        self.assertEqual(
            set(uips.values_list('status', flat=True)),
            {PartyStatusChoices.RESERVED_LOCAL},
        )

    def test_create_uip_is_idempotent(self):
        from app_uip.services import reserve_accumulation as ra

        sku = self._make_product('ID45', '04601751026100', shelf_life=45)
        number = '04601751026100261010134250000000'
        UIP.objects.create(
            product_sku=sku,
            number=number,
            status=PartyStatusChoices.RESERVED_LOCAL,
        )
        entry = {
            'sku': sku,
            'date': date(2026, 10, 10),
            'number': number,
            'action': 'create',
        }

        # Номер уже есть (гонка) — IntegrityError быть не должно.
        ra._create_uip(entry, skip_cz=False)

        self.assertEqual(UIP.objects.filter(number=number).count(), 1)

    def test_existing_active_skipped_and_deleted_restored(self):
        active_date = self.today + timedelta(days=1)
        UIP.objects.create(
            product_sku=self.sku,
            number=self._number_for(active_date),
            status=PartyStatusChoices.RESERVED_LOCAL,
            production_date=active_date,
            reservation_date=self.today,
        )

        deleted_date = self.today + timedelta(days=2)
        burned = UIP.objects.create(
            product_sku=self.sku,
            number=self._number_for(deleted_date),
            status=PartyStatusChoices.DELETED,
            production_date=deleted_date,
            reservation_date=self.today - timedelta(days=30),
        )

        with patch(
            'app_uip.services.reserve_accumulation.reserve_parties_honest_sign'
        ) as mock_reserve:
            mock_reserve.return_value = self._cz_success()
            result = accumulate_short_shelf_life_reserve(
                pause_seconds=0, skip_cz=False
            )

        self.assertEqual(result['created'], 1)  # только сегодня
        self.assertEqual(result['skipped_existing'], 1)
        self.assertEqual(result['restored'], 1)
        burned.refresh_from_db()
        self.assertEqual(burned.status, PartyStatusChoices.RESERVED_LOCAL)
        self.assertEqual(burned.reservation_date, self.today)

    def test_draft_mode_does_not_restore_deleted(self):
        deleted_date = self.today + timedelta(days=2)
        burned = UIP.objects.create(
            product_sku=self.sku,
            number=self._number_for(deleted_date),
            status=PartyStatusChoices.DELETED,
            production_date=deleted_date,
            reservation_date=self.today - timedelta(days=30),
        )

        result = accumulate_short_shelf_life_reserve(pause_seconds=0)

        self.assertEqual(result['restored'], 0)
        burned.refresh_from_db()
        self.assertEqual(burned.status, PartyStatusChoices.DELETED)

    def test_skips_when_reserve_above_threshold_in_cz_mode(self):
        with patch(
            'app_uip.services.reserve_accumulation.get_reserve_stats'
        ) as mock_stats, patch(
            'app_uip.services.reserve_accumulation.reserve_parties_honest_sign'
        ) as mock_reserve:
            mock_stats.return_value = {'count': 9700, 'limit': 10000, 'percent': 97.0}
            result = accumulate_short_shelf_life_reserve(
                pause_seconds=0, skip_cz=False
            )

        self.assertTrue(result['skipped'])
        self.assertEqual(result['reason'], 'reserve_full')
        mock_reserve.assert_not_called()
        self.assertEqual(UIP.objects.count(), 0)

    def test_draft_mode_ignores_reserve_threshold(self):
        with patch(
            'app_uip.services.reserve_accumulation.get_reserve_stats'
        ) as mock_stats:
            mock_stats.return_value = {'count': 9500, 'limit': 10000, 'percent': 95.0}
            result = accumulate_short_shelf_life_reserve(pause_seconds=0)

        self.assertFalse(result['skipped'])
        self.assertEqual(result['created'], 3)

    def test_cz_numbers_are_reserved_in_batches(self):
        from app_uip.services import reserve_accumulation

        entries = [
            {'sku': self.sku, 'number': f'number-{i}', 'action': 'create'}
            for i in range(3)
        ]
        with patch.object(reserve_accumulation, 'CZ_BATCH_SIZE', 2), patch(
            'app_uip.services.reserve_accumulation.reserve_parties_honest_sign'
        ) as mock_reserve, patch(
            'app_uip.services.reserve_accumulation.time.sleep'
        ) as mock_sleep:
            mock_reserve.return_value = self._cz_success()
            reserved, errors, failed = reserve_accumulation._reserve_numbers(
                entries, pause_seconds=10
            )

        self.assertEqual(mock_reserve.call_count, 2)  # 2 + 1
        self.assertEqual(len(reserved), 3)
        self.assertEqual(errors, [])
        self.assertEqual(failed, [])
        # Пауза только между запросами (не перед первым).
        self.assertEqual(mock_sleep.call_count, 1)


# ==========================================
# Админка: массовое удаление черновиков.
# ==========================================

class ReserveRequiredDraftsTests(TestCase):
    """Черновики с датой производства от 01.03.2027 резервируются в ЧЗ."""

    CUTOFF = date(2027, 3, 1)

    def setUp(self):
        self.sku = create_product()

    @staticmethod
    def _cz_success():
        return {
            'is_error': False,
            'message_error': 'Ошибки отсутствуют',
            'lst_party_number_info': [],
        }

    def _draft(self, production_date):
        number = build_local_party_number(
            '04601751026019',
            production_date,
            article='50032',
            party='000',
            type_formation_uip=TypeFormationUIP.general.value,
        )
        return UIP.objects.create(
            product_sku=self.sku,
            number=number,
            status=PartyStatusChoices.DRAFT,
            production_date=production_date,
        )

    def test_reserves_only_drafts_from_cutoff(self):
        before = self._draft(self.CUTOFF - timedelta(days=1))
        first = self._draft(self.CUTOFF)
        second = self._draft(self.CUTOFF + timedelta(days=1))

        with patch(
            'app_uip.services.reserve_accumulation.reserve_parties_honest_sign',
            return_value=self._cz_success(),
        ) as reserve:
            result = reserve_drafts_from_date()

        self.assertFalse(result['is_error'])
        self.assertEqual(result['checked'], 2)
        self.assertEqual(result['reserved'], 2)
        for uip in (first, second):
            uip.refresh_from_db()
            self.assertEqual(uip.status, PartyStatusChoices.RESERVED_LOCAL)
            self.assertIsNotNone(uip.reservation_date)
        before.refresh_from_db()
        self.assertEqual(before.status, PartyStatusChoices.DRAFT)
        reserve.assert_called_once()
        self.assertEqual(
            set(reserve.call_args.kwargs['party_numbers']),
            {first.number, second.number},
        )

    def test_band_41_45_draft_is_always_reserved(self):
        self.sku.product.shelf_life_in_days = 45
        self.sku.product.save(update_fields=['shelf_life_in_days'])
        draft = self._draft(date(2026, 11, 1))

        with patch(
            'app_uip.services.reserve_accumulation.reserve_parties_honest_sign',
            return_value=self._cz_success(),
        ) as reserve:
            result = reserve_drafts_from_date()

        reserve.assert_called_once()
        self.assertEqual(result['checked'], 1)
        self.assertEqual(result['reserved'], 1)
        draft.refresh_from_db()
        self.assertEqual(draft.status, PartyStatusChoices.RESERVED_LOCAL)

    def test_dry_run_does_not_call_cz(self):
        draft = self._draft(self.CUTOFF)

        with patch(
            'app_uip.services.reserve_accumulation.reserve_parties_honest_sign'
        ) as reserve:
            result = reserve_drafts_from_date(dry_run=True)

        reserve.assert_not_called()
        draft.refresh_from_db()
        self.assertEqual(draft.status, PartyStatusChoices.DRAFT)
        self.assertEqual(result['checked'], 1)
        self.assertEqual(result['reserved'], 0)

    def test_skips_when_reserve_full(self):
        self._draft(self.CUTOFF)

        with patch(
            'app_uip.services.reserve_accumulation.get_reserve_stats',
            return_value={'percent': 96, 'count': 9600, 'limit': 10000},
        ), patch(
            'app_uip.services.reserve_accumulation.reserve_parties_honest_sign'
        ) as reserve:
            result = reserve_drafts_from_date()

        self.assertTrue(result['skipped_full'])
        reserve.assert_not_called()

    def test_cz_error_assumes_registered(self):
        draft = self._draft(self.CUTOFF)

        with patch(
            'app_uip.services.reserve_accumulation.reserve_parties_honest_sign',
            return_value={
                'is_error': True,
                'error_kind': 'cz',
                'message_error': 'HTTP 400: Ошибка при выполнении запроса',
                'http_status': 400,
            },
        ), patch(
            'app_uip.services.reserve_accumulation.get_reserve_stats',
            return_value={'percent': 50, 'count': 5000, 'limit': 10000},
        ):
            result = reserve_drafts_from_date()

        self.assertFalse(result['is_error'])
        self.assertEqual(result['failed'], 1)
        self.assertEqual(result['assumed_registered'], 1)
        self.assertEqual(len(result['failed_uips']), 1)
        self.assertEqual(result['failed_uips'][0]['number'], draft.number)
        draft.refresh_from_db()
        self.assertEqual(draft.status, PartyStatusChoices.REGISTERED)

    def test_token_error_keeps_draft_and_marks_error(self):
        draft = self._draft(self.CUTOFF)

        with patch(
            'app_uip.services.reserve_accumulation.reserve_parties_honest_sign',
            return_value={
                'is_error': True,
                'error_kind': 'token',
                'message_error': 'Не удалось получить токен СУЗ',
            },
        ), patch(
            'app_uip.services.reserve_accumulation.get_reserve_stats',
            return_value={'percent': 50, 'count': 5000, 'limit': 10000},
        ):
            result = reserve_drafts_from_date()

        self.assertTrue(result['is_error'])
        self.assertEqual(result['assumed_registered'], 0)
        draft.refresh_from_db()
        self.assertEqual(draft.status, PartyStatusChoices.DRAFT)

    def test_batch_error_isolates_bad_number(self):
        good = self._draft(self.CUTOFF)
        bad = self._draft(self.CUTOFF + timedelta(days=1))
        batch_error = {
            'is_error': True,
            'error_kind': 'cz',
            'message_error': 'HTTP 400: Ошибка при выполнении запроса',
        }
        single_error = {
            'is_error': True,
            'error_kind': 'cz',
            'message_error': 'HTTP 400: Некорректный номер',
        }
        success = {
            'is_error': False,
            'message_error': 'Ошибки отсутствуют',
            'lst_party_number_info': [],
        }

        with patch(
            'app_uip.services.reserve_accumulation.reserve_parties_honest_sign',
            side_effect=[batch_error, success, single_error],
        ) as reserve, patch(
            'app_uip.services.reserve_accumulation.get_reserve_stats',
            return_value={'percent': 50, 'count': 5000, 'limit': 10000},
        ):
            result = reserve_drafts_from_date()

        self.assertEqual(reserve.call_count, 3)
        self.assertFalse(result['is_error'])
        self.assertEqual(result['reserved'], 1)
        self.assertEqual(result['failed'], 1)
        self.assertEqual(result['assumed_registered'], 1)
        good.refresh_from_db()
        bad.refresh_from_db()
        self.assertEqual(good.status, PartyStatusChoices.RESERVED_LOCAL)
        self.assertEqual(bad.status, PartyStatusChoices.REGISTERED)

    def test_management_command_dry_run_and_reserve(self):
        from io import StringIO
        from django.core.management import call_command

        self._draft(self.CUTOFF)

        dry = StringIO()
        call_command('reserve_required_drafts', '--dry-run', stdout=dry)
        self.assertIn('Черновиков к резервированию: 1', dry.getvalue())

        with patch(
            'app_uip.services.reserve_accumulation.reserve_parties_honest_sign',
            return_value=self._cz_success(),
        ):
            out = StringIO()
            call_command('reserve_required_drafts', stdout=out)

        self.assertIn('зарезервировано 1', out.getvalue())
        self.assertEqual(
            UIP.objects.filter(
                status=PartyStatusChoices.RESERVED_LOCAL
            ).count(),
            1,
        )

    def test_task_does_not_raise_for_cz_failures(self):
        from app_scheduler.tasks import reserve_required_drafts_task

        summary = {
            'is_error': False,
            'message': 'не удалось 6, считаем зарегистрированными 6',
            'failed': 6,
        }
        with patch(
            'app_uip.services.reserve_accumulation.reserve_drafts_from_date',
            return_value=summary,
        ):
            self.assertEqual(reserve_required_drafts_task.func(), summary)

    def test_task_raises_for_systemic_errors(self):
        from app_scheduler.tasks import reserve_required_drafts_task

        with patch(
            'app_uip.services.reserve_accumulation.reserve_drafts_from_date',
            return_value={
                'is_error': True,
                'message': 'Не удалось получить токен СУЗ',
            },
        ):
            with self.assertRaises(RuntimeError):
                reserve_required_drafts_task.func()

    def test_command_prints_failure_details(self):
        from io import StringIO
        from django.core.management import call_command

        draft = self._draft(self.CUTOFF)

        with patch(
            'app_uip.services.reserve_accumulation.reserve_parties_honest_sign',
            return_value={
                'is_error': True,
                'error_kind': 'cz',
                'message_error': 'HTTP 400: Некорректный номер',
            },
        ), patch(
            'app_uip.services.reserve_accumulation.get_reserve_stats',
            return_value={'percent': 50, 'count': 5000, 'limit': 10000},
        ):
            out = StringIO()
            call_command('reserve_required_drafts', stdout=out)

        text = out.getvalue()
        self.assertIn(draft.number, text)
        self.assertIn('Некорректный номер', text)
        self.assertIn('Считаем зарегистрированными: 1', text)

    def test_missing_product_group_keeps_draft(self):
        draft = self._draft(self.CUTOFF)
        self.sku.product.group = ProductGroupChoices.NOT_SELECTED.value
        self.sku.product.save(update_fields=['group'])

        with patch(
            'app_uip.services.reserve_accumulation.get_reserve_stats',
            return_value={'percent': 50, 'count': 5000, 'limit': 10000},
        ):
            result = reserve_drafts_from_date()

        self.assertFalse(result['is_error'])
        self.assertEqual(result['assumed_registered'], 0)
        self.assertEqual(result['failed'], 1)
        self.assertIn('товарн', result['failed_uips'][0]['reason'])
        draft.refresh_from_db()
        self.assertEqual(draft.status, PartyStatusChoices.DRAFT)


class RestorePgFailedDraftsTests(TestCase):
    """Возврат в черновики УИП, ошибочно помеченных зарегистрированными."""

    def setUp(self):
        self.sku = create_product()

    def _registered(self, production_date, *, with_pg_note=True):
        number = build_local_party_number(
            '04601751026019',
            production_date,
            article='50032',
            party='000',
            type_formation_uip=TypeFormationUIP.general.value,
        )
        uip = UIP.objects.create(
            product_sku=self.sku,
            number=number,
            status=PartyStatusChoices.REGISTERED,
            production_date=production_date,
        )
        if with_pg_note:
            UIPStatusLog.objects.create(
                uip=uip,
                from_status=PartyStatusChoices.DRAFT,
                to_status=PartyStatusChoices.REGISTERED,
                source='service',
                note=(
                    'Резерв не удался (HTTP 400: Некорректный JSON. '
                    'Данные ошибки: Cannot invoke … because '
                    '"this.errorMessageService" is null.); считаем УИП '
                    'зарегистрированным'
                ),
            )
        return uip

    def test_dry_run_lists_only_pg_failed(self):
        bad = self._registered(date(2026, 11, 1))
        self._registered(date(2026, 11, 2), with_pg_note=False)

        result = restore_pg_failed_drafts()

        self.assertEqual(result['checked'], 1)
        self.assertEqual(result['numbers'], [bad.number])
        self.assertEqual(result['restored'], 0)
        bad.refresh_from_db()
        self.assertEqual(bad.status, PartyStatusChoices.REGISTERED)

    def test_apply_restores_drafts(self):
        bad = self._registered(date(2026, 11, 1))
        other = self._registered(date(2026, 11, 2), with_pg_note=False)
        bad.reservation_date = date(2026, 11, 1)
        bad.save(update_fields=['reservation_date'])

        result = restore_pg_failed_drafts(dry_run=False)

        self.assertFalse(result['is_error'])
        self.assertEqual(result['restored'], 1)
        bad.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(bad.status, PartyStatusChoices.DRAFT)
        self.assertIsNone(bad.reservation_date)
        self.assertEqual(other.status, PartyStatusChoices.REGISTERED)


class UIPAdminDeleteActionTests(TestCase):
    """UIPAdmin.delete_selected_uips — только черновики, с учётом каскадов."""

    def setUp(self):
        from django.contrib.admin.sites import AdminSite
        from app_uip.admin import UIPAdmin

        self.site = AdminSite()
        self.admin = UIPAdmin(UIP, self.site)
        self.sku = create_product()
        self.user = User.objects.create_superuser(
            username='admin', password='pass', email='a@a.a'
        )

    def _request(self):
        from django.contrib.messages.storage.fallback import FallbackStorage
        from django.test import RequestFactory

        request = RequestFactory().post('/admin/app_uip/uip/')
        request.user = self.user
        request.session = {}
        request._messages = FallbackStorage(request)
        return request

    def test_deletes_draft_with_logs_and_parties(self):
        uip = UIP.objects.create(
            product_sku=self.sku,
            number='04601751026019260101500320000000',
            status=PartyStatusChoices.DRAFT,
        )
        UIPStatusLog.objects.create(
            uip=uip, from_status=None, to_status=PartyStatusChoices.DRAFT,
            source='admin',
        )
        ProductionParty.objects.create(
            uip=uip, production_party='1',
        )

        self.admin.delete_selected_uips(
            self._request(), UIP.objects.filter(id=uip.id),
        )

        self.assertFalse(UIP.objects.filter(id=uip.id).exists())
        self.assertFalse(UIPStatusLog.objects.filter(uip_id=uip.id).exists())
        self.assertFalse(ProductionParty.objects.filter(uip_id=uip.id).exists())

    def test_skips_non_draft(self):
        uip = UIP.objects.create(
            product_sku=self.sku,
            number='04601751026019260101500320000001',
            status=PartyStatusChoices.RESERVED_LOCAL,
        )
        self.admin.delete_selected_uips(
            self._request(), UIP.objects.filter(id=uip.id),
        )
        self.assertTrue(UIP.objects.filter(id=uip.id).exists())

    def test_skips_uip_with_codes(self):
        uip = UIP.objects.create(
            product_sku=self.sku,
            number='04601751026019260101500320000002',
            status=PartyStatusChoices.DRAFT,
        )
        party = ProductionParty.objects.create(uip=uip, production_party='2')
        packaging = self.sku.product.packagings.first()
        CISCode.objects.create(
            production_party=party,
            product_packaging=packaging,
            code='010460175102601921DRAFTCODE01',
            level=PackagingLevelChoices.UNIT,
        )

        self.admin.delete_selected_uips(
            self._request(), UIP.objects.filter(id=uip.id),
        )
        self.assertTrue(UIP.objects.filter(id=uip.id).exists())


class ProductionPartyStrTests(TestCase):
    """__str__ партии не падает, когда УИП ещё не привязан."""

    def test_str_without_uip(self):
        party = ProductionParty.objects.create(production_party='7')

        self.assertEqual(str(party), '— | Партия 7')

    def test_str_with_uip(self):
        sku = create_product()
        uip = UIP.objects.create(
            product_sku=sku,
            number='04601751026019260101500320000000',
            status=PartyStatusChoices.RESERVED_LOCAL,
        )
        party = ProductionParty.objects.create(
            uip=uip, production_party='8',
        )

        self.assertEqual(str(party), f'{uip.number} | Партия 8')

