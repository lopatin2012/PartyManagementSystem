# app_page/tests.py

"""Страница контроля продукции и привязка учётной записи к заводу."""

from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import Group, Permission, User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from app_cz.models import SUZAccount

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

STATIC_OVERRIDE = override_settings(STORAGES={
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
})


def create_product(factory, name, article, gtin):
    """Продукт с SKU, упаковкой и местом производства на заводе."""
    workshop = Workshop.objects.create(factory=factory, name=f'Цех {name}')
    line = Line.objects.create(workshop=workshop, name=f'Линия {name}')
    product = Product.objects.create(
        group=ProductGroupChoices.MILK,
        name=name,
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
    return product, sku


@STATIC_OVERRIDE
class ProductControlViewTests(TestCase):
    """Доступ, поиск и редактирование на странице контроля продукции."""

    def setUp(self):
        # Заглушаем виджет статусов, чтобы не ходить в сеть.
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

        self.factory_a = Factory.objects.create(name='Завод A')
        self.factory_b = Factory.objects.create(name='Завод B')
        self.product_a, self.sku_a = create_product(
            self.factory_a, 'Продукт A', 'A-1', '04601751026011',
        )
        self.product_b, self.sku_b = create_product(
            self.factory_b, 'Продукт B', 'B-1', '04601751026012',
        )

        self.user_all = User.objects.create_user(
            username='all', password='pass',
        )
        self.user_a = User.objects.create_user(
            username='factory-a', password='pass',
        )
        UserFactory.objects.create(user=self.user_a, factory=self.factory_a)

    def test_login_required(self):
        response = self.client.get(reverse('product_control'))

        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login/', response.url)

    def test_unbound_user_sees_all_products(self):
        self.client.force_login(self.user_all)

        response = self.client.get(reverse('product_control'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Продукт A')
        self.assertContains(response, 'Продукт B')

    def test_bound_user_sees_only_own_factory(self):
        self.client.force_login(self.user_a)

        response = self.client.get(reverse('product_control'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Продукт A')
        self.assertNotContains(response, 'Продукт B')

    def test_bound_user_cannot_open_other_factory_product(self):
        self.client.force_login(self.user_a)

        response = self.client.get(
            reverse('product_control_detail', args=[self.product_b.id]),
        )

        self.assertEqual(response.status_code, 404)

    def test_detail_renders_related_data(self):
        self.client.force_login(self.user_all)

        response = self.client.get(
            reverse('product_control_detail', args=[self.product_a.id]),
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'A-1')
        self.assertContains(response, '04601751026011')
        self.assertContains(response, 'Линия Продукт A')

    def test_search_by_article(self):
        self.client.force_login(self.user_all)

        response = self.client.get(reverse('product_control'), {'q': 'B-1'})

        self.assertContains(response, 'Продукт B')
        self.assertNotContains(response, 'Продукт A')

    def test_search_by_gtin(self):
        self.client.force_login(self.user_all)

        response = self.client.get(
            reverse('product_control'), {'q': '04601751026012'},
        )

        self.assertContains(response, 'Продукт B')
        self.assertNotContains(response, 'Продукт A')

    def test_update_sku_fields(self):
        self.client.force_login(self.user_all)

        response = self.client.post(
            reverse('product_control_detail', args=[self.product_a.id]),
            {
                'target': 'sku',
                'target_id': str(self.sku_a.id),
                'type_formation_uip': TypeFormationUIP.party_end.value,
                'reserve_days': 9,
                'is_active': '1',
            },
        )

        self.assertEqual(response.status_code, 302)
        self.sku_a.refresh_from_db()
        self.assertEqual(self.sku_a.type_formation_uip, TypeFormationUIP.party_end)
        self.assertEqual(self.sku_a.reserve_days, 9)
        self.assertTrue(self.sku_a.is_active)

    def test_update_product_active_flag(self):
        self.client.force_login(self.user_all)

        response = self.client.post(
            reverse('product_control_detail', args=[self.product_a.id]),
            {'target': 'product'},
        )

        self.assertEqual(response.status_code, 302)
        self.product_a.refresh_from_db()
        self.assertFalse(self.product_a.is_active)

    def test_card_states_are_readonly(self):
        self.client.force_login(self.user_all)

        response = self.client.get(
            reverse('product_control_detail', args=[self.product_a.id]),
        )

        self.assertContains(response, 'Состояние товара')
        self.assertNotContains(response, 'name="item_condition"')
        self.assertNotContains(response, 'name="card_status"')

    def test_product_states_not_changed_by_post(self):
        self.client.force_login(self.user_all)

        self.client.post(
            reverse('product_control_detail', args=[self.product_a.id]),
            {
                'target': 'product',
                'is_active': '1',
                'item_condition': StateConditionChoices.NOT_READY_ORDER_KM,
                'card_status': CardStateChoices.DRAFT,
            },
        )

        self.product_a.refresh_from_db()
        self.assertEqual(
            self.product_a.item_condition, StateConditionChoices.READY_ORDER_KM,
        )
        self.assertEqual(
            self.product_a.card_status, CardStateChoices.PUBLISHED,
        )

    def test_update_rejects_foreign_sku(self):
        self.client.force_login(self.user_a)

        response = self.client.post(
            reverse('product_control_detail', args=[self.product_a.id]),
            {
                'target': 'sku',
                'target_id': str(self.sku_b.id),
                'type_formation_uip': TypeFormationUIP.natura.value,
            },
        )

        self.assertEqual(response.status_code, 404)



@STATIC_OVERRIDE
class ProductSetDisplayTests(TestCase):
    """Набор из НК показывает вложенные товары, а не только свой GTIN."""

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

        self.user = User.objects.create_user(username='set-user', password='pass')
        self.nk_set = NationalCatalogProduct.objects.create(
            good_id=1205805948,
            gtin='04601751030566',
            name='Набор ассорти сыров',
            raw_data={
                'is_set': True,
                'set_gtins': [
                    {'gtin': '4601751029270', 'quantity': 1},
                    {'gtin': '4601751029256', 'quantity': 2},
                ],
            },
        )
        self.set_product = Product.objects.create(
            group=ProductGroupChoices.MILK,
            name='Набор ассорти сыров',
            shelf_life_in_days=100,
            item_condition=StateConditionChoices.READY_ORDER_KM,
            card_status=CardStateChoices.PUBLISHED,
            national_product=self.nk_set,
        )
        ProductPackaging.objects.create(
            product=self.set_product,
            level=PackagingLevelChoices.UNIT,
            gtin='04601751030566',
            quantity_inside=1,
        )

        self.child_1 = Product.objects.create(
            group=ProductGroupChoices.MILK,
            name='Сыр Балтийский кокос',
            shelf_life_in_days=45,
            item_condition=StateConditionChoices.READY_ORDER_KM,
            card_status=CardStateChoices.PUBLISHED,
        )
        ProductPackaging.objects.create(
            product=self.child_1,
            level=PackagingLevelChoices.UNIT,
            gtin='04601751029270',
            quantity_inside=1,
        )
        self.child_2 = Product.objects.create(
            group=ProductGroupChoices.MILK,
            name='Сыр Мадагаскарская ваниль',
            shelf_life_in_days=30,
            item_condition=StateConditionChoices.READY_ORDER_KM,
            card_status=CardStateChoices.PUBLISHED,
        )
        ProductPackaging.objects.create(
            product=self.child_2,
            level=PackagingLevelChoices.UNIT,
            gtin='04601751029256',
            quantity_inside=1,
        )

    def test_detail_shows_nested_products(self):
        self.client.force_login(self.user)

        response = self.client.get(
            reverse('product_control_detail', args=[self.set_product.id]),
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Вложенные товары (состав набора)')
        self.assertContains(response, 'Сыр Балтийский кокос')
        self.assertContains(response, 'Сыр Мадагаскарская ваниль')
        self.assertContains(response, '04601751029270')
        self.assertContains(response, '04601751029256')
        self.assertContains(response, '2')
        # У набора нет своего срока годности — показываем минимум по составу.
        self.assertContains(response, 'срок годности 30 дн.')

    def test_detail_hides_packaging_and_shows_set_gtin(self):
        self.client.force_login(self.user)

        response = self.client.get(
            reverse('product_control_detail', args=[self.set_product.id]),
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'Упаковки (GTIN)')
        self.assertContains(response, 'GTIN набора')
        self.assertContains(response, '04601751030566')

    def test_add_set_sku_from_product_card(self):
        self.client.force_login(self.user)

        response = self.client.get(
            reverse('product_control_detail', args=[self.set_product.id]),
        )
        self.assertContains(response, 'Добавить номенклатуру (SKU)')

        response = self.client.post(
            reverse('product_control_detail', args=[self.set_product.id]),
            {
                'target': 'sku_new',
                'article': 'SET-1',
                'type_formation_uip': TypeFormationUIP.natura_auto.value,
                'reserve_days': 5,
            },
        )

        self.assertEqual(response.status_code, 302)
        sku = ProductSKU.objects.get(article='SET-1', product=self.set_product)
        self.assertEqual(
            sku.type_formation_uip, TypeFormationUIP.natura_auto.value,
        )

        response = self.client.get(
            reverse('product_control_detail', args=[self.set_product.id]),
        )
        self.assertContains(response, 'SET-1')
        self.assertNotContains(response, 'Добавить номенклатуру (SKU)')

    def test_cannot_add_second_set_sku(self):
        self.client.force_login(self.user)
        ProductSKU.objects.create(product=self.set_product, article='SET-1')

        response = self.client.post(
            reverse('product_control_detail', args=[self.set_product.id]),
            {
                'target': 'sku_new',
                'article': 'SET-2',
                'type_formation_uip': TypeFormationUIP.general.value,
                'reserve_days': 5,
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertFalse(
            ProductSKU.objects.filter(
                product=self.set_product, article='SET-2',
            ).exists()
        )
        self.assertEqual(
            ProductSKU.objects.filter(product=self.set_product).count(), 1,
        )

    def test_list_marks_product_as_set(self):
        self.client.force_login(self.user)

        response = self.client.get(reverse('product_control'))

        self.assertContains(response, 'Набор')
        self.assertContains(response, '04601751030566')

    def test_search_by_set_gtin(self):
        self.client.force_login(self.user)

        response = self.client.get(
            reverse('product_control'), {'q': '04601751030566'},
        )

        self.assertContains(response, 'Набор ассорти сыров')
        self.assertNotContains(response, 'Сыр Балтийский кокос')
        self.assertNotContains(response, 'Сыр Мадагаскарская ваниль')


@STATIC_OVERRIDE
class UipListViewDesyncFilterTests(TestCase):
    """Фильтр «В рассинхроне» на странице /uip/."""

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

        self.admin = User.objects.create_superuser(
            username='admin-uip', password='pass', email='a@a.a',
        )
        self.client.force_login(self.admin)

    def _uip(self, number, is_desync):
        from app_factory.models import ProductSKU
        from app_uip.models import UIP, PartyStatusChoices

        product = Product.objects.create(
            group=ProductGroupChoices.MILK,
            name=f'P {number}',
            shelf_life_in_days=14,
            item_condition=StateConditionChoices.READY_ORDER_KM,
            card_status=CardStateChoices.PUBLISHED,
        )
        ProductPackaging.objects.create(
            product=product,
            level=PackagingLevelChoices.UNIT,
            gtin=f'0460175102{number}',
            quantity_inside=1,
        )
        sku = ProductSKU.objects.create(product=product, article=number)
        return UIP.objects.create(
            product_sku=sku,
            number=f'0460175102{number}00101500320000000',
            status=PartyStatusChoices.RESERVED_LOCAL,
            is_desync=is_desync,
        )

    def test_desync_filter_shows_only_desync(self):
        self._uip('11', True)
        self._uip('12', False)

        response = self.client.get(reverse('uip_list') + '?desync=1')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['total_count'], 1)
        self.assertTrue(response.context['desync_only'])

    def test_without_filter_shows_all(self):
        self._uip('13', True)
        self._uip('14', False)

        response = self.client.get(reverse('uip_list'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['total_count'], 2)
        self.assertFalse(response.context['desync_only'])

    def test_default_period_shows_only_last_month(self):
        from app_uip.models import UIP

        fresh = self._uip('31', False)
        old = self._uip('32', False)
        UIP.objects.filter(pk=old.pk).update(
            created_at=timezone.now() - timedelta(days=40),
        )

        response = self.client.get(reverse('uip_list'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['total_count'], 1)
        self.assertEqual(response.context['current_period'], 'month')
        self.assertContains(response, fresh.number)
        self.assertNotContains(response, old.number)

    def test_period_all_shows_old_uips(self):
        from app_uip.models import UIP

        old = self._uip('33', False)
        UIP.objects.filter(pk=old.pk).update(
            created_at=timezone.now() - timedelta(days=40),
        )

        response = self.client.get(
            reverse('uip_list'), {'period': 'all'},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['total_count'], 1)
        self.assertEqual(response.context['current_period'], 'all')
        self.assertContains(response, old.number)

    def test_period_toggle_preserves_other_filters(self):
        self._uip('34', True)

        response = self.client.get(
            reverse('uip_list'), {'desync': '1'},
        )

        self.assertEqual(
            response.context['period_url'], '?desync=1&period=all',
        )

    def test_status_summary_counts_all_statuses(self):
        from app_uip.models import PartyStatusChoices

        self._uip('21', False)
        registered = self._uip('22', False)
        registered.status = PartyStatusChoices.REGISTERED
        registered.save(update_fields=['status'])
        deleted = self._uip('23', False)
        deleted.status = PartyStatusChoices.DELETED
        deleted.save(update_fields=['status'])

        response = self.client.get(reverse('uip_list'))

        counts = {
            item['value']: item['count']
            for item in response.context['status_counts']
        }
        self.assertEqual(counts[PartyStatusChoices.RESERVED_LOCAL], 1)
        self.assertEqual(counts[PartyStatusChoices.REGISTERED], 1)
        self.assertEqual(counts[PartyStatusChoices.DELETED], 1)
        self.assertEqual(response.context['all_count'], 3)
        self.assertEqual(response.context['total_count'], 3)

    def test_status_filter_keeps_full_summary(self):
        from app_uip.models import PartyStatusChoices

        self._uip('24', False)
        registered = self._uip('25', False)
        registered.status = PartyStatusChoices.REGISTERED
        registered.save(update_fields=['status'])

        response = self.client.get(
            reverse('uip_list'), {'status': PartyStatusChoices.REGISTERED},
        )

        self.assertEqual(response.context['total_count'], 1)
        counts = {
            item['value']: item['count']
            for item in response.context['status_counts']
        }
        self.assertEqual(counts[PartyStatusChoices.RESERVED_LOCAL], 1)
        self.assertEqual(counts[PartyStatusChoices.REGISTERED], 1)

    def test_action_buttons_do_not_submit_filter_form(self):
        """Кнопки действий внутри формы фильтров не должны её отправлять.

        Без type="button" браузер считает их submit: отмена confirm всё
        равно перезагружает страницу и теряет query-фильтры (в т.ч. desync).
        """
        from app_uip.models import PartyStatusChoices, ProductionParty

        desync = self._uip('15', True)
        ProductionParty.objects.create(
            uip=desync,
            production_party='1',
            external_number_task='task-1',
        )
        draft = self._uip('16', False)
        draft.change_status(
            PartyStatusChoices.DRAFT, source='test', force=True,
        )

        html = self.client.get(reverse('uip_list')).content.decode()

        for css_class in ('btn-check-cz', 'btn-report', 'btn-reserve'):
            self.assertRegex(
                html,
                rf'<button\s+type="button"\s+class="[^"]*{css_class}',
            )


@STATIC_OVERRIDE
class NavigationUipLinkTests(TestCase):
    """Ссылка «УИП» в навигации видна только тем, кому доступна страница."""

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

    def test_anonymous_has_no_uip_link(self):
        response = self.client.get(reverse('home'))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'href="/uip/"')
        self.assertNotContains(response, 'services-status-panel')

    def test_admin_has_uip_link(self):
        self.client.force_login(
            User.objects.create_superuser(
                username='admin-nav', password='pass', email='a@a.a',
            )
        )

        response = self.client.get(reverse('home'))

        self.assertContains(response, 'href="/uip/"')

    def test_authenticated_without_access_has_no_uip_link(self):
        self.client.force_login(
            User.objects.create_user(username='plain-nav', password='pass')
        )

        response = self.client.get(reverse('home'))

        self.assertNotContains(response, 'href="/uip/"')

    def test_home_has_cz_check_button(self):
        response = self.client.get(reverse('home'))

        self.assertContains(response, 'Проверить в ЧЗ')
        self.assertContains(response, reverse('api-check-uip-number'))
        self.assertContains(response, 'mainSearchInput')


@STATIC_OVERRIDE
class FactoryScopedUipVisibilityTests(TestCase):
    """УИП видны только в пределах завода пользователя (админы — все)."""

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

        from app_uip.models import UIP, PartyStatusChoices

        self.factory_a = Factory.objects.create(name='Завод A')
        self.factory_b = Factory.objects.create(name='Завод B')
        self.product_a, self.sku_a = create_product(
            self.factory_a, 'Продукт A', 'A-1', '04601751026011',
        )
        self.product_b, self.sku_b = create_product(
            self.factory_b, 'Продукт B', 'B-1', '04601751026012',
        )

        self.uip_a = UIP.objects.create(
            product_sku=self.sku_a,
            number='04601751026011001015003200000001',
            status=PartyStatusChoices.RESERVED_LOCAL,
        )
        self.uip_b = UIP.objects.create(
            product_sku=self.sku_b,
            number='04601751026012001015003200000002',
            status=PartyStatusChoices.RESERVED_LOCAL,
        )

        self.view_group = Group.objects.get_or_create(name='Просмотр')[0]
        self.user_a = User.objects.create_user(username='fa', password='pass')
        self.user_a.groups.add(self.view_group)
        UserFactory.objects.create(user=self.user_a, factory=self.factory_a)

        self.admin = User.objects.create_superuser(
            username='adm', password='pass', email='a@a.a',
        )
        UserFactory.objects.create(user=self.admin, factory=self.factory_a)

    def test_bound_user_sees_only_own_uips(self):
        self.client.force_login(self.user_a)

        response = self.client.get(reverse('uip_list'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['total_count'], 1)
        self.assertContains(response, self.uip_a.number)
        self.assertNotContains(response, self.uip_b.number)

    def test_admin_filters_by_factory(self):
        self.client.force_login(self.admin)

        response = self.client.get(
            reverse('uip_list'), {'factory': str(self.factory_a.id)},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['total_count'], 1)
        self.assertEqual(
            response.context['current_factory'], str(self.factory_a.id),
        )
        self.assertContains(response, self.uip_a.number)
        self.assertNotContains(response, self.uip_b.number)

    def test_bound_user_cannot_filter_other_factory(self):
        self.client.force_login(self.user_a)

        response = self.client.get(
            reverse('uip_list'), {'factory': str(self.factory_b.id)},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['total_count'], 1)
        self.assertContains(response, self.uip_a.number)

    def test_invalid_factory_is_ignored(self):
        self.client.force_login(self.admin)

        response = self.client.get(
            reverse('uip_list'), {'factory': 'not-a-uuid'},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['total_count'], 2)

    def test_generation_dropdown_scoped_to_factory(self):
        self.user_a.user_permissions.add(
            Permission.objects.get(codename='add_uip'),
        )
        self.client.force_login(self.user_a)

        response = self.client.get(reverse('uip_available_products'))

        self.assertEqual(response.status_code, 200)
        articles = {p['article'] for p in response.json()['products']}
        self.assertEqual(articles, {'A-1'})

    def test_available_products_requires_generation_permission(self):
        self.client.force_login(self.user_a)

        response = self.client.get(reverse('uip_available_products'))

        self.assertEqual(response.status_code, 403)

    def test_generation_modal_exposes_full_product_info(self):
        self.client.force_login(self.admin)

        response = self.client.get(reverse('uip_available_products'))

        self.assertEqual(response.status_code, 200)
        product = response.json()['products'][0]
        self.assertIn('packagings', product)
        self.assertIn('group_label', product)
        self.assertIn('factories', product)
        self.assertIn('shelf_life_in_days', product)

        # Страница не встраивает 400+ продуктов в HTML — они грузятся отдельно.
        page = self.client.get(reverse('uip_list'))
        self.assertNotContains(page, 'available-products-data')

    def test_unbound_viewer_sees_all_uips(self):
        viewer = User.objects.create_user(username='viewer', password='pass')
        viewer.groups.add(self.view_group)
        self.client.force_login(viewer)

        response = self.client.get(reverse('uip_list'))

        self.assertEqual(response.context['total_count'], 2)

    def test_bound_admin_sees_all_uips(self):
        self.client.force_login(self.admin)

        response = self.client.get(reverse('uip_list'))

        self.assertEqual(response.context['total_count'], 2)


@STATIC_OVERRIDE
class ProductDetailFactoryScopeTests(TestCase):
    """Карточка продукта: видны и редактируются только данные своего завода."""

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

        self.factory_a = Factory.objects.create(name='Завод A')
        self.factory_b = Factory.objects.create(name='Завод B')
        self.product_a, self.sku_a = create_product(
            self.factory_a, 'Продукт A', 'A-1', '04601751026011',
        )

        # Тот же продукт производится и на заводе B (чужая линия + чужой SKU).
        workshop_b = Workshop.objects.create(factory=self.factory_b, name='Цех B')
        line_b = Line.objects.create(workshop=workshop_b, name='Линия B')
        self.location_b = ProductProductionLocation.objects.create(
            product_sku=self.sku_a, line=line_b,
        )
        self.sku_a2 = ProductSKU.objects.create(
            product=self.product_a, article='A-2',
        )
        ProductProductionLocation.objects.create(
            product_sku=self.sku_a2, line=line_b,
        )

        self.user_a = User.objects.create_user(username='fa', password='pass')
        UserFactory.objects.create(user=self.user_a, factory=self.factory_a)
        self.client.force_login(self.user_a)

    def test_detail_hides_other_factory_data(self):
        response = self.client.get(
            reverse('product_control_detail', args=[self.product_a.id]),
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'A-1')
        self.assertNotContains(response, 'A-2')
        self.assertNotContains(response, 'Линия B')

    def test_cannot_edit_foreign_location(self):
        response = self.client.post(
            reverse('product_control_detail', args=[self.product_a.id]),
            {'target': 'location', 'target_id': str(self.location_b.id)},
        )

        self.assertEqual(response.status_code, 404)

    def test_cannot_edit_foreign_sku(self):
        response = self.client.post(
            reverse('product_control_detail', args=[self.product_a.id]),
            {'target': 'sku', 'target_id': str(self.sku_a2.id)},
        )

        self.assertEqual(response.status_code, 404)

    def test_can_edit_own_location(self):
        own_location = ProductProductionLocation.objects.get(
            product_sku=self.sku_a, line__workshop__factory=self.factory_a,
        )

        response = self.client.post(
            reverse('product_control_detail', args=[self.product_a.id]),
            {'target': 'location', 'target_id': str(own_location.id)},
        )

        self.assertEqual(response.status_code, 302)

    def test_bound_admin_sees_all_factory_data(self):
        admin = User.objects.create_superuser(
            username='adm-detail', password='pass', email='a@a.a',
        )
        # Привязан к заводу A, но должен видеть и чужие данные.
        UserFactory.objects.create(user=admin, factory=self.factory_a)
        self.client.force_login(admin)

        response = self.client.get(
            reverse('product_control_detail', args=[self.product_a.id]),
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'A-2')
        self.assertContains(response, 'Линия B')


@STATIC_OVERRIDE
class StatusPanelLoadMessageTests(TestCase):
    """Панель «Сервис» показывает читаемую причину высокой нагрузки."""

    def _get_home(self):
        self.client.force_login(
            User.objects.create_superuser(
                username='panel-admin', password='pass', email='a@a.a',
            )
        )
        with patch(
            'config.context_processors.check_factories',
            return_value={'is_ok': True, 'factories': []},
        ), patch(
            'app_helper.service_helper.diagnose_service',
            return_value={
                'is_available': False,
                'checks': {
                    'load': {
                        'name': 'Нагрузка',
                        'ok': False,
                        'message': (
                            'Высокая нагрузка: 20000 запросов/час '
                            '(порог 10000), за минуту 300'
                        ),
                    },
                    'summary': {'name': 'Общая сводка', 'ok': False},
                },
            },
        ):
            return self.client.get(reverse('monitoring'))

    def test_load_failure_message_rendered(self):
        response = self._get_home()

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Нагрузка')
        self.assertContains(response, 'Высокая нагрузка')
        self.assertContains(response, '20000')

    def test_footer_shows_rolling_hour_and_peak(self):
        response = self._get_home()

        self.assertContains(response, 'Запросов за 60 мин')
        self.assertContains(response, 'Пик, запросов/мин')


@STATIC_OVERRIDE
class StatusPanelSnapshotTests(TestCase):
    """Панель статусов читает снимок HealthCheck, не дергая сервисы на рендере."""

    def test_panel_uses_snapshot_without_live_checks(self):
        from app_event.models import HealthCheck

        HealthCheck.objects.create(
            service='factories',
            name='Заводы (Молвест.Маркировка)',
            is_ok=True,
            details={
                'items': [
                    {
                        'id': '1', 'name': 'Калач',
                        'is_ok': True, 'message': 'HTTP 200',
                    },
                ],
            },
        )
        HealthCheck.objects.create(
            service='summary', name='Общая сводка', is_ok=True,
            message='Все проверки пройдены',
        )
        admin = User.objects.create_superuser(
            username='snapshot-admin', password='pass', email='a@a.a',
        )
        self.client.force_login(admin)

        with patch(
            'config.context_processors.check_factories',
        ) as factories, patch(
            'app_helper.service_helper.diagnose_service',
        ) as diagnose:
            response = self.client.get(reverse('monitoring'))

        self.assertEqual(response.status_code, 200)
        factories.assert_not_called()
        diagnose.assert_not_called()
        self.assertContains(response, 'Калач')

    def test_stale_snapshot_falls_back_to_live_checks(self):
        from datetime import timedelta

        from django.utils import timezone

        from app_event.models import HealthCheck

        row = HealthCheck.objects.create(
            service='factories', name='Заводы', is_ok=True,
            details={'items': []},
        )
        HealthCheck.objects.filter(pk=row.pk).update(
            checked_at=timezone.now() - timedelta(hours=2),
        )
        admin = User.objects.create_superuser(
            username='stale-admin', password='pass', email='a@a.a',
        )
        self.client.force_login(admin)

        with patch(
            'config.context_processors.check_factories',
            return_value={'is_ok': True, 'factories': []},
        ) as factories, patch(
            'app_helper.service_helper.diagnose_service',
            return_value={
                'is_available': True,
                'checks': {
                    'summary': {'name': 'Сводка', 'ok': True},
                },
            },
        ) as diagnose:
            response = self.client.get(reverse('monitoring'))

        self.assertEqual(response.status_code, 200)
        factories.assert_called_once()
        diagnose.assert_called_once()


@STATIC_OVERRIDE
class SuzManageButtonsTests(TestCase):
    """Кнопки управления СУЗ видны только суперпользователю."""

    def setUp(self):
        self.account = SUZAccount.objects.create(
            is_active=True,
            certificate_name='Сертификат',
            serial_number='SN-SUZ-1',
            inn='1234567890',
            oms_id='oms-1',
            device_name='device',
            connection_identifier='conn',
            dynamic_token='token-123',
            token_expires_at=timezone.now() + timedelta(hours=2),
        )
        self.staff = User.objects.create_user(
            username='suz-staff', password='pass', is_staff=True,
        )
        self.superuser = User.objects.create_superuser(
            username='suz-root', password='pass', email='root@test.local',
        )

    def _home(self, user):
        self.client.force_login(user)
        with patch(
            'config.context_processors.check_factories',
            return_value={'is_ok': True, 'factories': []},
        ), patch(
            'app_helper.service_helper.diagnose_service',
            return_value={
                'is_available': True,
                'checks': {'summary': {'name': 'Сводка', 'ok': True}},
            },
        ):
            return self.client.get(reverse('monitoring'))

    def test_staff_admin_does_not_see_suz_buttons(self):
        response = self._home(self.staff)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Токен действителен')
        self.assertNotContains(response, 'refreshSuzToken')
        self.assertNotContains(response, 'resetSuzData')

    def test_superuser_sees_suz_buttons(self):
        response = self._home(self.superuser)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'refreshSuzToken')
        self.assertContains(response, 'resetSuzData')


@STATIC_OVERRIDE
class SuzOrdersPageTests(TestCase):
    """Страница «Заказы кодов в СУЗ» (/suz/)."""

    def setUp(self):
        for patcher in (
            patch(
                'config.context_processors.check_factories',
                return_value={'is_ok': True, 'factories': []},
            ),
            patch(
                'app_helper.service_helper.diagnose_service',
                return_value={
                    'is_available': True,
                    'checks': {'summary': {'ok': True}},
                },
            ),
            patch('app_page.views.get_suz_providers', return_value={}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

        self.admin = User.objects.create_superuser(
            username='admin', password='pass', email='a@a.a',
        )
        self.user = User.objects.create_user(username='user', password='pass')

    def test_login_required(self):
        response = self.client.get(reverse('suz_orders'))

        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login/', response.url)

    def test_non_admin_forbidden(self):
        self.client.force_login(self.user)

        response = self.client.get(reverse('suz_orders'))

        self.assertEqual(response.status_code, 403)

    def test_nav_link_visible_for_admin_only(self):
        self.client.force_login(self.admin)
        self.assertContains(
            self.client.get(reverse('home')), reverse('suz_orders'),
        )

        self.client.force_login(self.user)
        self.assertNotContains(
            self.client.get(reverse('home')), reverse('suz_orders'),
        )

    def test_admin_sees_orders(self):
        self.client.force_login(self.admin)
        with patch('app_page.views.get_suz_orders', return_value={
            'is_error': False,
            'message': '',
            'total_count': 1,
            'orders': [{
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
            'page': 1,
            'limit': 50,
        }):
            response = self.client.get(reverse('suz_orders'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'order-1')
        self.assertContains(response, 'Доступен')
        self.assertContains(response, '100')
        self.assertContains(response, 'Только активные')

    def test_admin_sees_cz_error(self):
        self.client.force_login(self.admin)
        with patch('app_page.views.get_suz_orders', return_value={
            'is_error': True,
            'message': 'Токен СУЗ истёк',
            'total_count': 0,
            'orders': [],
            'page': 1,
            'limit': 50,
        }):
            response = self.client.get(reverse('suz_orders'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Токен СУЗ истёк')

    def test_admin_closes_order(self):
        self.client.force_login(self.admin)
        with patch('app_page.views.close_suz_orders', return_value={
            'is_error': False,
            'message': '',
            'closed': ['order-1'],
            'failed': [],
        }) as close, patch('app_page.views.get_suz_orders', return_value={
            'is_error': False,
            'message': '',
            'total_count': 0,
            'orders': [],
            'page': 1,
            'limit': 50,
        }):
            response = self.client.post(
                reverse('suz_order_close'),
                {'order_id': 'order-1', 'next': '/suz/'},
                follow=True,
            )

        self.assertEqual(response.status_code, 200)
        close.assert_called_once_with(['order-1'])
        self.assertContains(response, 'Закрыто заказов: 1.')

    def test_admin_closes_several_orders(self):
        self.client.force_login(self.admin)
        with patch('app_page.views.close_suz_orders', return_value={
            'is_error': False,
            'message': '',
            'closed': ['order-1', 'order-2'],
            'failed': [],
        }) as close, patch('app_page.views.get_suz_orders', return_value={
            'is_error': False,
            'message': '',
            'total_count': 0,
            'orders': [],
            'page': 1,
            'limit': 50,
        }):
            response = self.client.post(
                reverse('suz_order_close'),
                {'order_id': ['order-1', 'order-2'], 'next': '/suz/'},
                follow=True,
            )

        self.assertEqual(response.status_code, 200)
        close.assert_called_once_with(['order-1', 'order-2'])
        self.assertContains(response, 'Закрыто заказов: 2.')

    def test_bulk_close_reports_partial_failure(self):
        self.client.force_login(self.admin)
        with patch('app_page.views.close_suz_orders', return_value={
            'is_error': False,
            'message': '',
            'closed': ['order-1'],
            'failed': [{'order_id': 'order-2', 'message': 'Нельзя закрыть'}],
        }), patch('app_page.views.get_suz_orders', return_value={
            'is_error': False,
            'message': '',
            'total_count': 0,
            'orders': [],
            'page': 1,
            'limit': 50,
        }):
            response = self.client.post(
                reverse('suz_order_close'),
                {'order_id': ['order-1', 'order-2'], 'next': '/suz/'},
                follow=True,
            )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'не удалось: 1')
        self.assertContains(response, 'Нельзя закрыть')

    def test_non_admin_cannot_close_order(self):
        self.client.force_login(self.user)

        response = self.client.post(
            reverse('suz_order_close'), {'order_id': 'order-1'},
        )

        self.assertEqual(response.status_code, 403)

    def test_close_redirects_back_to_filters(self):
        self.client.force_login(self.admin)
        with patch('app_page.views.close_suz_orders', return_value={
            'is_error': False,
            'message': '',
            'closed': ['order-1'],
            'failed': [],
        }):
            response = self.client.post(
                reverse('suz_order_close'),
                {'order_id': 'order-1', 'next': '/suz/?status=READY'},
            )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, '/suz/?status=READY')

    def test_page_size_is_ten(self):
        self.client.force_login(self.admin)
        with patch('app_page.views.get_suz_orders', return_value={
            'is_error': False,
            'message': '',
            'total_count': 0,
            'orders': [],
            'page': 1,
            'limit': 10,
        }) as mock_orders:
            self.client.get(reverse('suz_orders'))

        mock_orders.assert_called_once_with(
            page=1, limit=10, status=None, order_id=None,
        )

    def test_service_provider_name_resolved(self):
        self.client.force_login(self.admin)
        with patch('app_page.views.get_suz_orders', return_value={
            'is_error': False,
            'message': '',
            'total_count': 1,
            'orders': [{
                'orderId': 'order-1',
                'orderStatus': 'READY',
                'serviceProviderId': 'SRV1',
                'createdTimestamp': 1737000000000,
                'buffers': [],
            }],
            'page': 1,
            'limit': 10,
        }), patch('app_page.views.get_suz_providers', return_value={
            'SRV1': 'ООО "ПК ФЛЕКСО" / 4725008621',
        }):
            response = self.client.get(reverse('suz_orders'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'ПК ФЛЕКСО')
        self.assertContains(response, '4725008621')
        self.assertNotContains(response, 'SRV1')

    def test_service_provider_order_cannot_be_closed(self):
        self.client.force_login(self.admin)
        with patch('app_page.views.get_suz_orders', return_value={
            'is_error': False,
            'message': '',
            'total_count': 2,
            'orders': [
                {
                    'orderId': 'provider-order',
                    'orderStatus': 'READY',
                    'serviceProviderId': 'SRV1',
                    'createdTimestamp': 1737000000000,
                    'buffers': [{
                        'gtin': '04601751026019',
                        'totalCodes': 10,
                        'availableCodes': 10,
                        'bufferStatus': 'ACTIVE',
                    }],
                },
                {
                    'orderId': 'own-order',
                    'orderStatus': 'READY',
                    'serviceProviderId': '',
                    'createdTimestamp': 1737000000000,
                    'buffers': [{
                        'gtin': '04601751026019',
                        'totalCodes': 10,
                        'availableCodes': 10,
                        'bufferStatus': 'ACTIVE',
                    }],
                },
            ],
            'page': 1,
            'limit': 10,
        }):
            response = self.client.get(reverse('suz_orders'))

        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        # Кнопка провайдерского заказа видна, но отключена.
        self.assertIn(
            'title="Заказ создан через сервис-провайдера — закрытие недоступно"',
            html,
        )
        self.assertIn('class="suz-close-btn" disabled', html)
        # Чекбокс/форма массового закрытия — только у своего заказа.
        self.assertIn('value="own-order"', html)
        self.assertNotIn('value="provider-order"', html)
        # Скачивание кодов — тоже только у своего заказа.
        self.assertIn(
            reverse('suz_order_codes', args=['own-order']), html,
        )
        self.assertNotIn(
            reverse('suz_order_codes', args=['provider-order']), html,
        )

    def test_bulk_controls_rendered(self):
        self.client.force_login(self.admin)
        with patch('app_page.views.get_suz_orders', return_value={
            'is_error': False,
            'message': '',
            'total_count': 1,
            'orders': [{
                'orderId': 'order-1',
                'orderStatus': 'READY',
                'createdTimestamp': 1737000000000,
                'serviceProviderId': 'SRV1',
                'productGroup': 'milk',
                'buffers': [],
            }],
            'page': 1,
            'limit': 50,
        }):
            response = self.client.get(reverse('suz_orders'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="suzSelectAll"')
        self.assertContains(response, 'form="bulkCloseForm"')
        self.assertContains(response, 'Закрыть выбранные')

    def test_contact_person_rendered_when_present(self):
        self.client.force_login(self.admin)
        with patch('app_page.views.get_suz_orders', return_value={
            'is_error': False,
            'message': '',
            'total_count': 1,
            'orders': [{
                'orderId': 'order-1',
                'orderStatus': 'READY',
                'createdTimestamp': 1737000000000,
                'serviceProviderId': 'SRV1',
                'productGroup': 'milk',
                'attributes': {'contactPerson': 'Иванов П.А.'},
                'buffers': [],
            }],
            'page': 1,
            'limit': 50,
        }):
            response = self.client.get(reverse('suz_orders'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Контактное лицо')
        self.assertContains(response, 'Иванов П.А.')

    def test_download_requires_login(self):
        response = self.client.post(
            reverse('suz_order_codes', args=['order-1']),
        )

        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login/', response.url)

    def test_non_admin_cannot_download(self):
        self.client.force_login(self.user)

        response = self.client.post(
            reverse('suz_order_codes', args=['order-1']),
        )

        self.assertEqual(response.status_code, 403)

    def test_admin_downloads_order_codes(self):
        self.client.force_login(self.admin)
        with patch('app_page.views.get_suz_order_codes', return_value={
            'is_error': False,
            'message': 'Скачано кодов: 2.',
            'filename': 'codes.txt',
            'content': 'code1\r\ncode2\r\n',
            'count': 2,
        }) as download:
            response = self.client.post(
                reverse('suz_order_codes', args=['order-1']),
                {'next': '/suz/?status=READY'},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response['Content-Type'], 'text/plain; charset=utf-8',
        )
        self.assertEqual(
            response['Content-Disposition'],
            'attachment; filename="codes.txt"',
        )
        self.assertEqual(
            response.content.decode('utf-8'), 'code1\r\ncode2\r\n',
        )
        download.assert_called_once_with('order-1')

    def test_download_error_redirects_with_message(self):
        self.client.force_login(self.admin)
        with patch('app_page.views.get_suz_order_codes', return_value={
            'is_error': True,
            'message': 'Нет доступных кодов',
        }):
            response = self.client.post(
                reverse('suz_order_codes', args=['order-1']),
                {'next': '/suz/?status=READY'},
                follow=True,
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.redirect_chain[0][0], '/suz/?status=READY')
        self.assertContains(response, 'Нет доступных кодов')

    def test_download_button_shown_for_available_codes(self):
        self.client.force_login(self.admin)
        with patch('app_page.views.get_suz_orders', return_value={
            'is_error': False,
            'message': '',
            'total_count': 1,
            'orders': [{
                'orderId': 'order-1',
                'orderStatus': 'READY',
                'createdTimestamp': 1737000000000,
                'buffers': [{
                    'gtin': '04601751026019',
                    'totalCodes': 10,
                    'availableCodes': 10,
                }],
            }],
            'page': 1,
            'limit': 50,
        }):
            response = self.client.get(reverse('suz_orders'))

        self.assertContains(
            response, reverse('suz_order_codes', args=['order-1']),
        )
        self.assertContains(
            response, 'Скачать доступные коды заказа в TXT',
        )

    def test_download_button_hidden_without_available_codes(self):
        self.client.force_login(self.admin)
        with patch('app_page.views.get_suz_orders', return_value={
            'is_error': False,
            'message': '',
            'total_count': 1,
            'orders': [{
                'orderId': 'order-1',
                'orderStatus': 'READY',
                'createdTimestamp': 1737000000000,
                'buffers': [{
                    'gtin': '04601751026019',
                    'totalCodes': 10,
                    'availableCodes': 0,
                }],
            }],
            'page': 1,
            'limit': 50,
        }):
            response = self.client.get(reverse('suz_orders'))

        self.assertNotContains(
            response, reverse('suz_order_codes', args=['order-1']),
        )

    def test_download_button_hidden_for_closed_order(self):
        self.client.force_login(self.admin)
        with patch('app_page.views.get_suz_orders', return_value={
            'is_error': False,
            'message': '',
            'total_count': 1,
            'orders': [{
                'orderId': 'order-1',
                'orderStatus': 'CLOSED',
                'createdTimestamp': 1737000000000,
                'buffers': [{
                    'gtin': '04601751026019',
                    'totalCodes': 10,
                    'availableCodes': 10,
                }],
            }],
            'page': 1,
            'limit': 50,
        }):
            response = self.client.get(reverse('suz_orders'))

        self.assertNotContains(
            response, reverse('suz_order_codes', args=['order-1']),
        )
