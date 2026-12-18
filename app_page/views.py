# app_page/views.py

from datetime import datetime, timedelta

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import Count, Exists, OuterRef, Q
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views import View
from django.views.generic import TemplateView

from app_cz.models import CISCode, CISCodeArchive
from app_cz.services.order_service import (
    ORDER_STATUS_LABELS,
    close_suz_orders,
    get_suz_order_codes,
    get_suz_orders,
    get_suz_providers,
    order_status_label,
)
from app_cz.services.party_service import get_available_products

from app_factory.models import (
    Factory,
    PackagingLevelChoices,
    Product,
    ProductGroupChoices,
    ProductPackaging,
    ProductProductionLocation,
    ProductSKU,
    TypeFormationUIP,
)
from app_factory.selectors import prefer_linked_skus
from app_factory.services.nk_sync_service import (
    get_effective_shelf_life_days,
    get_product_set_items,
)

from app_uip.models import UIP, ProductionParty, PartyStatusChoices

from app_helper.access import (
    AdminRequiredMixin,
    UipPageAccessMixin,
    filter_uips_for_user,
    generate_uip_required_json,
    get_user_factory,
    user_can_access_sku,
)
from app_helper.search_helper import (
    detect_search_type,
    filter_codes_by_query,
    filter_uips_by_query,
)


class MainPageView(TemplateView):
    """Главная страница."""
    template_name = 'main/main.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        context.update(
            {
                'title_name': 'Система управления партиями',
                'page_name': 'Главная страница',
            }
        )

        return context


class SearchView(View):
    """Универсальный поиск с автоматическим определением типа."""

    template_name = 'search/main.html'

    def get(self, request):
        query = request.GET.get('q', '').strip()

        # Определяем тип поиска автоматически.
        search_type = detect_search_type(query) if query else 'code'

        context = {
            'search_type': search_type,
            'query': query,
            'results': [],
            'total_count': 0,
        }

        if not query:
            return render(request, self.template_name, context)

        # Выполняем поиск в зависимости от определённого типа.
        in_archive = False
        if search_type == 'code':
            results = self._search_codes(query)
            if not results.exists():
                # Fallback: код не найден в рабочей таблице — ищем в архиве.
                results = self._search_archived_codes(query)
                in_archive = results.exists()
        elif search_type == 'uip':
            results = self._search_uip(query)
        else:
            results = []

        # Пагинация
        paginator = Paginator(results, 25)
        page_number = request.GET.get('page', 1)
        page_obj = paginator.get_page(page_number)

        context.update({
            'results': page_obj,
            'total_count': paginator.count,
            'page_obj': page_obj,
            'in_archive': in_archive,
        })

        return render(request, self.template_name, context)

    def _search_codes(self, query):
        """Поиск по кодам маркировки (сначала точное совпадение по индексу)."""

        return filter_codes_by_query(
            CISCode.objects.all(), query
        ).select_related(
            'production_party__uip',
            'production_party__line__workshop__factory',
            'product_packaging__product'
        ).prefetch_related(
            'product_packaging__product__skus'
        ).order_by('-created_at')

    def _search_archived_codes(self, query):
        """Поиск по кодам в архиве (денормализованная таблица)."""
        return filter_codes_by_query(
            CISCodeArchive.objects.using('archive').all(), query
        ).order_by('-created_at')

    def _search_uip(self, query):
        """Поиск по УИП (сначала точное совпадение по индексу)."""
        return filter_uips_by_query(
            UIP.objects.all(), query
        ).select_related(
            'product_sku__product'
        ).prefetch_related(
            'production_parties__line__workshop__factory'
        ).order_by('-created_at')


class UIPListView(UipPageAccessMixin, TemplateView):
    """Страница со списком УИП с фильтрацией и пагинацией."""
    template_name = 'uip/main.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        get = self.request.GET

        # === Читаем все фильтры из query-параметров ===
        status_filter = get.get('status', '')
        number_filter = get.get('number', '').strip()
        article_filter = get.get('article', '').strip()
        prod_from = get.get('prod_from', '')
        prod_to = get.get('prod_to', '')
        res_from = get.get('res_from', '')
        res_to = get.get('res_to', '')
        # Фильтр по заводу (id). Привязанному пользователю доступен только его завод.
        factory_filter = get.get('factory', '').strip()
        # Показать только УИП в рассинхроне (is_desync=True).
        desync_only = get.get('desync') == '1'
        # Период отображения: по умолчанию — последний месяц (30 дней),
        # period=all — без ограничения по дате создания.
        period = get.get('period', 'month')
        if period not in ('month', 'all'):
            period = 'month'
        month_start = timezone.now() - timedelta(days=30)

        # === Базовый queryset ===
        # has_task — есть ли у УИП привязанное задание (для кнопки отчёта).
        # Привязанный к заводу пользователь видит только свои УИП (админы — все).
        queryset = filter_uips_for_user(
            self.request.user,
            UIP.objects.select_related(
                'product_sku__product'
            ).annotate(
                has_task=Exists(
                    ProductionParty.objects.filter(uip=OuterRef('pk'))
                )
            ).order_by('-created_at'),
        )

        # === Заводы для фильтра ===
        user_factory = get_user_factory(self.request.user)
        factories = Factory.objects.all()
        if user_factory is not None:
            factories = factories.filter(id=user_factory.id)
        factories = factories.order_by('-is_active', 'name')

        selected_factory = None
        if factory_filter:
            try:
                selected_factory = factories.filter(id=factory_filter).first()
            except (ValidationError, ValueError):
                selected_factory = None
        if selected_factory is None:
            factory_filter = ''

        # === Применяем фильтры ===
        if selected_factory is not None:
            queryset = queryset.filter(
                Exists(
                    ProductProductionLocation.objects.filter(
                        product_sku_id=OuterRef('product_sku_id'),
                        line__workshop__factory=selected_factory,
                    )
                )
                | Exists(
                    ProductionParty.objects.filter(
                        uip_id=OuterRef('pk'),
                        line__workshop__factory=selected_factory,
                    )
                )
            )
        if desync_only:
            queryset = queryset.filter(is_desync=True)
        if period != 'all':
            queryset = queryset.filter(created_at__gte=month_start)
        if number_filter:
            queryset = queryset.filter(number__icontains=number_filter)
        if article_filter:
            queryset = queryset.filter(product_sku__article__icontains=article_filter)
        if prod_from:
            queryset = queryset.filter(production_date__gte=prod_from)
        if prod_to:
            queryset = queryset.filter(production_date__lte=prod_to)
        if res_from:
            queryset = queryset.filter(reservation_date__gte=res_from)
        if res_to:
            queryset = queryset.filter(reservation_date__lte=res_to)

        # === Сводка по всем статусам (до фильтра по статусу) ===
        counts_by_status = {
            row['status']: row['count']
            for row in queryset.order_by().values('status').annotate(
                count=Count('id')
            )
        }
        all_count = sum(counts_by_status.values())
        status_counts = [
            {
                'value': value,
                'label': label,
                'count': counts_by_status.get(value, 0),
            }
            for value, label in PartyStatusChoices.choices
        ]

        # Ссылки на фильтр по статусу с сохранением остальных фильтров.
        status_params = get.copy()
        status_params.pop('page', None)
        status_params.pop('status', None)
        for item in status_counts:
            params = status_params.copy()
            if item['value']:
                params['status'] = item['value']
            item['url'] = '?' + params.urlencode()
        all_status_params = status_params.copy()
        all_status_url = '?' + all_status_params.urlencode()

        # Фильтр по статусу применяем последним.
        if status_filter and status_filter != 'all':
            queryset = queryset.filter(status=status_filter)

        # === Количество зарезервированных УИП (без пагинации, по текущему фильтру) ===
        reserved_count = queryset.filter(
            status__in=[
                PartyStatusChoices.RESERVED_CZ,
                PartyStatusChoices.RESERVED_LOCAL,
            ]
        ).count()

        # === Пагинация: 100 записей на страницу ===
        paginator = Paginator(queryset, 100)
        page_number = get.get('page', 1)
        page_obj = paginator.get_page(page_number)

        # Диапазон страниц для пагинатора.
        current_page = page_obj.number
        total_pages = paginator.num_pages
        page_range = [1]
        start = max(2, current_page - 2)
        end = min(total_pages - 1, current_page + 2)
        if start > 2:
            page_range.append('...')
        page_range.extend(range(start, end + 1))
        if end < total_pages - 1:
            page_range.append('...')
        if total_pages > 1:
            page_range.append(total_pages)

        # Query string без page — для сохранения фильтров при переходе по страницам.
        params = get.copy()
        params.pop('page', None)
        query_string = params.urlencode()

        # Ссылка переключения периода (за месяц / за всё время) с сохранением
        # остальных фильтров.
        period_params = get.copy()
        period_params.pop('page', None)
        if period == 'all':
            period_params.pop('period', None)
            period_url = '?' + period_params.urlencode() if period_params else '?'
            period_label = 'за всё время'
        else:
            period_params['period'] = 'all'
            period_url = '?' + period_params.urlencode()
            period_label = 'за последний месяц'

        # Границы отображаемых записей.
        start_item = (page_obj.number - 1) * paginator.per_page + 1
        end_item = start_item + len(page_obj) - 1
        if paginator.count == 0:
            start_item = 0
            end_item = 0

        # Есть ли активные фильтры (для кнопки сброса и подсветки заголовков).
        has_active_filters = bool(
            desync_only
            or period == 'all'
            or (status_filter and status_filter != 'all')
            or number_filter or article_filter
            or prod_from or prod_to or res_from or res_to
            or factory_filter
        )

        context.update({
            'title_name': 'Список УИП',
            'page_name': 'Список УИП',
            'page_obj': page_obj,
            'paginator': paginator,
            'page_range': page_range,
            'total_count': paginator.count,
            'reserved_count': reserved_count,
            'all_count': all_count,
            'status_counts': status_counts,
            'all_status_url': all_status_url,
            'query_string': query_string,
            'start_item': start_item,
            'end_item': end_item,

            # Текущие значения фильтров (для сохранения в шаблоне).
            'current_status': status_filter,
            'current_number': number_filter,
            'current_article': article_filter,
            'current_prod_from': prod_from,
            'current_prod_to': prod_to,
            'current_res_from': res_from,
            'current_res_to': res_to,
            'current_factory': str(selected_factory.id) if selected_factory else '',
            'factories': factories,
            'desync_only': desync_only,
            'current_period': period,
            'period_label': period_label,
            'period_url': period_url,
            'has_active_filters': has_active_filters,

            # Список статусов для выпадающего списка.
            'status_choices': PartyStatusChoices.choices,
        })

        return context


@generate_uip_required_json
def uip_available_products(request):
    """Продукты для модалки генерации УИП (грузятся отдельно от страницы)."""
    products = get_available_products(factory=get_user_factory(request.user))
    return JsonResponse({'is_error': False, 'products': products})


# ==========================================
# Контроль продукции.
# ==========================================
def _products_for_user(user):
    """
    Продукты, доступные пользователю для контроля.

    Если у учётной записи есть привязка к заводу — только продукция этого
    завода (по местам производства SKU → линия → цех → завод), иначе — все
    продукты всех заводов.
    """
    qs = Product.objects.all()
    factory = get_user_factory(user)
    if factory:
        qs = qs.filter(
            skus__product_production_locations__line__workshop__factory=factory
        ).distinct()
    return qs


def _to_bool(value) -> bool:
    """HTML-чекбокс/строка → bool."""
    return str(value).lower() in ('1', 'true', 'on', 'yes')


class ProductControlView(LoginRequiredMixin, TemplateView):
    """Страница контроля продукции: поиск продукта и его связей."""
    template_name = 'products/main.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        get = self.request.GET

        query = get.get('q', '').strip()
        group = get.get('group', '')
        active = get.get('active', '')
        factory_id = get.get('factory', '')
        scoped_factory = get_user_factory(self.request.user)

        queryset = _products_for_user(self.request.user)

        if query:
            queryset = queryset.filter(
                Q(name__icontains=query)
                | Q(skus__article__icontains=query)
                | Q(packagings__gtin__icontains=query)
                | Q(national_product__gtin__icontains=query)
            ).distinct()
        if group:
            queryset = queryset.filter(group=group)
        if active in ('1', '0'):
            queryset = queryset.filter(is_active=(active == '1'))
        if factory_id:
            queryset = queryset.filter(
                skus__product_production_locations__line__workshop__factory_id=factory_id
            ).distinct()

        queryset = (
            queryset
            .select_related('national_product')
            .prefetch_related('skus', 'packagings')
            .order_by('name')
        )

        paginator = Paginator(queryset, 50)
        page_obj = paginator.get_page(get.get('page', 1))

        params = get.copy()
        params.pop('page', None)

        context.update({
            'title_name': 'Контроль продукции',
            'page_name': 'Контроль продукции',
            'page_obj': page_obj,
            'total_count': paginator.count,
            'query_string': params.urlencode(),
            'query': query,
            'current_group': group,
            'current_active': active,
            'current_factory': factory_id,
            'group_choices': ProductGroupChoices.choices,
            'scoped_factory': scoped_factory,
            'factories': (
                [] if scoped_factory
                else Factory.objects.order_by('name')
            ),
        })
        return context


class ProductControlDetailView(LoginRequiredMixin, View):
    """Карточка продукта: все связанные данные и их корректировка."""
    template_name = 'products/detail.html'

    def _get_product(self, request, pk):
        return get_object_or_404(_products_for_user(request.user), pk=pk)

    def get(self, request, pk):
        product = self._get_product(request, pk)
        return render(
            request, self.template_name, self._context(product, request.user)
        )

    def post(self, request, pk):
        product = self._get_product(request, pk)
        try:
            self._apply(request, product)
            messages.success(request, 'Изменения сохранены.')
        except Http404:
            # Объект вне продукта/вне зоны видимости — отдаём 404 как есть.
            raise
        except Exception as exc:  # noqa: BLE001 — показываем причину пользователю
            messages.error(request, f'Не удалось сохранить: {exc}')
        return redirect('product_control_detail', pk=product.pk)

    def _apply(self, request, product):
        target = request.POST.get('target')
        target_id = request.POST.get('target_id')

        if target == 'product':
            # Состояние товара/карточки задаётся синхронизацией с НК/ЧЗ —
            # вручную не редактируется, меняем только активность.
            product.is_active = _to_bool(request.POST.get('is_active'))
            product.save()

        elif target == 'sku':
            sku = get_object_or_404(ProductSKU, pk=target_id, product=product)
            if not user_can_access_sku(request.user, sku):
                raise Http404
            sku.is_active = _to_bool(request.POST.get('is_active'))
            type_formation = request.POST.get('type_formation_uip')
            if type_formation:
                sku.type_formation_uip = int(type_formation)
            reserve_days = request.POST.get('reserve_days')
            if reserve_days not in (None, ''):
                sku.reserve_days = max(0, int(reserve_days))
            sku.save()

        elif target == 'sku_new':
            if product.is_set and product.skus.exists():
                raise ValueError(
                    'У набора уже есть номенклатура. Используйте существующую.'
                )
            article = (request.POST.get('article') or '').strip()
            if not article:
                raise ValueError('Укажите артикул из 1С.')
            if ProductSKU.objects.filter(article=article).exists():
                raise ValueError(f'Артикул {article} уже используется.')
            type_formation = (
                request.POST.get('type_formation_uip')
                or TypeFormationUIP.general.value
            )
            try:
                type_formation = int(type_formation)
            except (TypeError, ValueError):
                type_formation = TypeFormationUIP.general.value
            if type_formation not in TypeFormationUIP.values:
                type_formation = TypeFormationUIP.general.value
            reserve_days = request.POST.get('reserve_days')
            try:
                reserve_days = max(0, int(reserve_days))
            except (TypeError, ValueError):
                reserve_days = 5
            ProductSKU.objects.create(
                product=product,
                article=article,
                type_formation_uip=type_formation,
                reserve_days=reserve_days,
            )

        elif target == 'packaging':
            if product.is_set:
                raise ValueError('У набора нет упаковок: GTIN набора берётся из НК.')
            packaging = get_object_or_404(
                ProductPackaging, pk=target_id, product=product,
            )
            packaging.is_active = _to_bool(request.POST.get('is_active'))
            for field in ('quantity_inside', 'code_storage_period_in_days'):
                value = request.POST.get(field)
                if value not in (None, ''):
                    setattr(packaging, field, int(value))
            if 'code_tnved' in request.POST:
                packaging.code_tnved = (
                    request.POST.get('code_tnved') or ''
                ).strip() or None
            packaging.save()

        elif target == 'location':
            location = get_object_or_404(
                ProductProductionLocation,
                pk=target_id,
                product_sku__product=product,
            )
            factory = get_user_factory(request.user)
            if factory and location.line.workshop.factory_id != factory.id:
                raise Http404
            location.is_active = _to_bool(request.POST.get('is_active'))
            location.save()

        else:
            raise ValueError('Неизвестный объект редактирования.')

    def _context(self, product, user):
        factory = get_user_factory(user)
        skus_qs = product.skus.all()
        locations_qs = ProductProductionLocation.objects.filter(
            product_sku__in=skus_qs
        )
        if factory:
            skus_qs = skus_qs.filter(
                product_production_locations__line__workshop__factory=factory
            ).distinct()
            locations_qs = locations_qs.filter(line__workshop__factory=factory)

        skus = prefer_linked_skus(skus_qs)
        locations = (
            locations_qs
            .select_related('line__workshop__factory')
            .order_by('line__name')
        )
        locations_by_sku = {}
        for location in locations:
            locations_by_sku.setdefault(location.product_sku_id, []).append(location)

        sku_rows = [
            {'sku': sku, 'locations': locations_by_sku.get(sku.id, [])}
            for sku in skus
        ]

        return {
            'title_name': product.name,
            'page_name': 'Контроль продукции',
            'product': product,
            'is_set': product.is_set,
            'set_items': get_product_set_items(product),
            'shelf_life_days': get_effective_shelf_life_days(product),
            'sku_rows': sku_rows,
            'packagings': (
                [] if product.is_set else list(product.packagings.all())
            ),
            'type_choices': TypeFormationUIP.choices,
            'level_choices': PackagingLevelChoices.choices,
        }


# ==========================================
# Заказы кодов маркировки в СУЗ.
# ==========================================

def _to_int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _from_ms(value):
    """Unix-время в миллисекундах → timezone-aware datetime (или None)."""
    ms = _to_int(value, 0)
    if not ms:
        return None
    return datetime.fromtimestamp(ms / 1000, tz=timezone.get_current_timezone())


class SuzOrdersView(AdminRequiredMixin, TemplateView):
    """Текущие заказы кодов маркировки в СУЗ."""

    template_name = 'suz/main.html'
    page_size = 10

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        get = self.request.GET

        page = max(1, _to_int(get.get('page'), 1))
        status = (get.get('status') or '').strip()
        order_id = (get.get('order_id') or '').strip()

        result = get_suz_orders(
            page=page,
            limit=self.page_size,
            status=status or None,
            order_id=order_id or None,
        )

        orders = result.get('orders') or []
        provider_labels = get_suz_providers()
        for order in orders:
            buffers = order.get('buffers') or []
            gtins = [b.get('gtin') for b in buffers if b.get('gtin')]
            order['created_at'] = _from_ms(order.get('createdTimestamp'))
            order['gtins'] = gtins
            order['product_count'] = len(gtins) or len(buffers)
            order['total_codes'] = sum(
                _to_int(b.get('totalCodes'), 0) for b in buffers
            )
            order['available_codes'] = sum(
                _to_int(b.get('availableCodes'), 0)
                for b in buffers
                if (
                    not b.get('bufferStatus')
                    or str(b.get('bufferStatus')).upper() == 'ACTIVE'
                )
            )
            attributes = order.get('attributes') or {}
            order['contact_person'] = (
                order.get('contactPerson')
                or attributes.get('contactPerson')
                or ''
            )
            order['status_label'] = order_status_label(order.get('orderStatus'))
            provider_id = str(order.get('serviceProviderId') or '').strip()
            order['has_service_provider'] = bool(provider_id)
            order['provider_label'] = provider_labels.get(
                provider_id, provider_id,
            )
            order['can_close'] = (
                not order['has_service_provider']
                and order.get('orderStatus') not in ('CLOSED', 'DECLINED')
            )
            order['can_download_codes'] = (
                order['can_close'] and order['available_codes'] > 0
            )

        has_contact_person = any(
            order.get('contact_person') for order in orders
        )

        total_count = _to_int(result.get('total_count'), 0)
        page_size = _to_int(result.get('limit'), self.page_size) or self.page_size
        total_pages = max(1, (total_count + page_size - 1) // page_size)

        params = get.copy()
        params.pop('page', None)
        query_string = params.urlencode()

        context.update({
            'title_name': 'Заказы кодов в СУЗ',
            'page_name': 'Заказы кодов в СУЗ',
            'orders': orders,
            'total_count': total_count,
            'page': page,
            'total_pages': total_pages,
            'has_previous': page > 1,
            'has_next': page < total_pages,
            'query_string': query_string,
            'current_status': status,
            'current_order_id': order_id,
            'status_choices': list(ORDER_STATUS_LABELS.items()),
            'has_contact_person': has_contact_person,
            'is_error': result.get('is_error', False),
            'message': result.get('message', ''),
        })
        return context


class SuzOrderCodesDownloadView(AdminRequiredMixin, View):
    """Скачивание доступных кодов заказа из СУЗ в TXT (POST)."""

    def post(self, request, order_id):
        result = get_suz_order_codes(order_id)

        if result.get('is_error'):
            messages.error(
                request,
                result.get('message') or 'Не удалось скачать коды заказа.',
            )
            next_url = (request.POST.get('next') or '').strip()
            if next_url.startswith('/suz/'):
                return redirect(next_url)
            return redirect('suz_orders')

        response = HttpResponse(
            result['content'],
            content_type='text/plain; charset=utf-8',
        )
        response['Content-Disposition'] = (
            f'attachment; filename="{result["filename"]}"'
        )
        return response


class SuzOrderCloseView(AdminRequiredMixin, View):
    """Закрытие одного или нескольких заказов кодов маркировки в СУЗ (POST)."""

    def post(self, request):
        result = close_suz_orders(request.POST.getlist('order_id'))
        closed = result.get('closed') or []
        failed = result.get('failed') or []

        if result.get('is_error') and not closed:
            messages.error(
                request,
                result.get('message') or 'Не удалось закрыть заказы в СУЗ.',
            )
        elif failed:
            details = '; '.join(
                f'{item["order_id"]}: {item["message"]}' for item in failed[:5]
            )
            messages.warning(
                request,
                f'Закрыто: {len(closed)}, не удалось: {len(failed)}. {details}',
            )
        else:
            messages.success(request, f'Закрыто заказов: {len(closed)}.')

        next_url = (request.POST.get('next') or '').strip()
        if not next_url.startswith('/suz/'):
            return redirect('suz_orders')
        return redirect(next_url)
