# app_uip/views.py

from datetime import timedelta

from django.core.paginator import Paginator
from django.utils import timezone
from django.db.models import Q
from drf_spectacular.utils import extend_schema, OpenApiParameter, OpenApiTypes

from rest_framework import viewsets, status
from rest_framework.decorators import action, api_view, permission_classes
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated

from app_cz.models import CISCode, CISCodeArchive

from app_helper.search_helper import (
    detect_search_type,
    filter_codes_by_query,
    filter_uips_by_query,
)
from app_helper.access import IsAppAdmin

from app_uip.models import UIP, PartyStatusChoices
from app_uip.serializers import (
    UIPStatusSerializer,
    UIPStatusV2Serializer,
    UIPBatchStatusSerializer,
    UIPBatchStatusV2Serializer,
    UIPActiveListSerializer,
    UIPActiveListV2Serializer,
    UIPBatchResultSerializer,
    UIPBatchResultV2Serializer,
    UIPReserveRequestSerializer,
    CISCodeSearchResultSerializer,
    CISCodeArchiveSearchResultSerializer,
)
from app_uip.services.uip_reserve import reserve_uips
from app_cz.services.party_service import (
    find_sku_by_gtin,
    check_registered_party_numbers,
    get_reserved_party_numbers,
)


def _is_true_param(value) -> bool:
    """Разбор query-флага: true/1/yes/on."""
    return str(value or '').strip().lower() in ('1', 'true', 'yes', 'on')


def _build_status_flags(uips, *, check_cz: bool, check_reserved: bool) -> dict:
    """
    Флаги is_registered/is_reserved для сериализаторов v2.

    is_registered: registered/closed/archived — true без запроса в ЧЗ;
    для остальных — результат проверки в ЧЗ, при недоступности — локальный
    статус. is_reserved: список резерва ЧЗ, если запрошен; иначе локальный
    статус (reserved_cz/reserved_local).
    """
    uips = list(uips)
    numbers = [uip.number for uip in uips]

    # registered/closed/archived уже зарегистрированы по state machine,
    # поэтому в ЧЗ по ним не ходим: это экономит внешние запросы.
    numbers_to_check = [
        uip.number for uip in uips if not uip.is_registered
    ]

    registered = {}
    if check_cz and numbers_to_check:
        result = check_registered_party_numbers(numbers_to_check)
        registered = result.get('registered') or {}

    reserved_numbers = None
    if check_reserved and numbers:
        reserved_numbers = get_reserved_party_numbers()

    flags = {}
    for uip in uips:
        # CLOSED возможен только после REGISTERED, ARCHIVED — только после
        # CLOSED. Поэтому все три статуса означают, что УИП был зарегистрирован,
        # и is_registered для них всегда true.
        is_registered = (
            uip.is_registered
            or bool(registered.get(uip.number))
        )
        if reserved_numbers is None:
            is_reserved = uip.is_reserved
        else:
            is_reserved = uip.number in reserved_numbers
        flags[uip.number] = {
            'is_registered': is_registered,
            'is_reserved': is_reserved,
        }
    return flags


class UIPStatusViewSet(viewsets.ViewSet):
    """
    API для проверки статусов УИП.

    GET /api/v1/status_parties/{number}/ — проверка одного УИП
    POST /api/v1/status_parties/batch/ — проверка списка УИП
    GET /api/v1/status_parties/active/ — список действующих УИП
    """

    # permission_classes = [IsAuthenticated]

    lookup_field = 'number'
    queryset = UIP.objects.all()

    @extend_schema(
        tags=['УИП'],
        operation_id='status_parties_retrieve',
        responses={
            200: UIPStatusSerializer,
            404: UIPStatusSerializer,
        },
    )
    def retrieve(self, request, number=None):
        """
        GET /api/v1/status_parties/{number}/
        Проверка статуса одного УИП.
        """
        try:
            uip = UIP.objects.get(number=number)
        except UIP.DoesNotExist:
            return Response({
                'number': number,
                'is_active': False,
                'detail': 'УИП не найден в системе'
            }, status=status.HTTP_404_NOT_FOUND)

        serializer = UIPStatusSerializer(uip)
        data = serializer.data

        # Если УИП недействующий, возвращаем 404.
        if not data['is_active']:
            return Response(data, status=status.HTTP_404_NOT_FOUND)

        # Если действующий — 200.
        return Response(data, status=status.HTTP_200_OK)

    @extend_schema(
        tags=['УИП'],
        operation_id='status_parties_batch',
        summary='Пакетная проверка статусов УИП',
        request=UIPBatchStatusSerializer,
        responses={
            200: UIPBatchResultSerializer,
            404: UIPBatchResultSerializer,
        },
    )
    @action(detail=False, methods=['post'], url_path='batch')
    def batch_check(self, request):
        """
        POST /api/v1/status_parties/batch/
        Проверка списка УИП.

        Тело запроса:
        {
            "numbers": ["04601751016843160622680816000000", "04601751016843160622680816000001"]
        }
        """
        serializer = UIPBatchStatusSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        numbers = serializer.validated_data['numbers']

        # Находим все существующие УИП.
        found_uips = UIP.objects.filter(number__in=numbers)
        found_numbers = set(found_uips.values_list('number', flat=True))
        not_found_numbers = [n for n in numbers if n not in found_numbers]

        # Сериализуем найденные УИП.
        details = UIPStatusSerializer(found_uips, many=True).data

        # Определяем, все ли действующие.
        all_active = all(uip.status in UIP.ACTIVE_STATUSES for uip in found_uips)

        response_data = {
            'total': len(numbers),
            'found': len(found_uips),
            'not_found': not_found_numbers,
            'details': details
        }

        # Если есть не найденные или не все действующие — 404.
        if not_found_numbers or not all_active:
            return Response(response_data, status=status.HTTP_404_NOT_FOUND)

        # Все найдены и действующие — 200.
        return Response(response_data, status=status.HTTP_200_OK)

    @extend_schema(
        tags=['УИП'],
        operation_id='status_parties_active',
        summary='Список действующих УИП',
        parameters=[
            OpenApiParameter(
                name='include_all_statuses',
                type=OpenApiTypes.BOOL,
                location=OpenApiParameter.QUERY,
                description='Если true — вернуть ВСЕ УИПы, '
                            'без фильтра по действующим статусам'
            ),
            OpenApiParameter(name='product_id', type=OpenApiTypes.UUID, location=OpenApiParameter.QUERY),
            OpenApiParameter(name='product_article', type=OpenApiTypes.STR, location=OpenApiParameter.QUERY),
            OpenApiParameter(name='gtin', type=OpenApiTypes.STR, location=OpenApiParameter.QUERY),
            OpenApiParameter(name='search', type=OpenApiTypes.STR, location=OpenApiParameter.QUERY),
            OpenApiParameter(name='production_date_from', type=OpenApiTypes.DATE, location=OpenApiParameter.QUERY),
            OpenApiParameter(name='production_date_to', type=OpenApiTypes.DATE, location=OpenApiParameter.QUERY),
            OpenApiParameter(name='reservation_date_from', type=OpenApiTypes.DATE, location=OpenApiParameter.QUERY),
            OpenApiParameter(name='reservation_date_to', type=OpenApiTypes.DATE, location=OpenApiParameter.QUERY),
            OpenApiParameter(name='page', type=OpenApiTypes.INT, location=OpenApiParameter.QUERY),
            OpenApiParameter(name='page_size', type=OpenApiTypes.INT, location=OpenApiParameter.QUERY),
        ],
        responses={200: UIPActiveListSerializer(many=True)},
    )
    @action(detail=False, methods=['get'], url_path='active')
    def active_list(self, request):
        """
        GET /api/v1/status_parties/active/
        Список всех действующих УИП.

        По умолчанию: зарезервированные УИП + зарегистрированные за последние 7 дней.
        """
        include_all = str(request.query_params.get(
            'include_all_statuses', 'false'
        )).lower() == 'true'

        # Базовый queryset: либо все, либо только действующие.
        # select_related('product_sku__product') — сериализатор читает
        # product_sku.product.name, без этого N+1 на каждый УИП.
        if include_all:
            queryset = UIP.objects.select_related(
                'product_sku__product'
            ).order_by('-created_at')
        else:
            queryset = UIP.objects.filter(
                status__in=UIP.ACTIVE_STATUSES
            ).select_related('product_sku__product').order_by('-created_at')

        # Фильтры по продукту.
        product_id = request.query_params.get('product_id')
        if product_id:
            queryset = queryset.filter(product_sku__product_id=product_id)

        product_article = request.query_params.get('product_article')
        if product_article:
            queryset = queryset.filter(product_sku__article__icontains=product_article)

        gtin = request.query_params.get('gtin')
        if gtin:
            queryset = queryset.filter(number__startswith=gtin)

        search = request.query_params.get('search')
        if search:
            queryset = queryset.filter(number__icontains=search)

        # Фильтры по датам
        production_date_from = request.query_params.get('production_date_from')
        production_date_to = request.query_params.get('production_date_to')
        reservation_date_from = request.query_params.get('reservation_date_from')
        reservation_date_to = request.query_params.get('reservation_date_to')

        # Применяем фильтры по датам, если указаны
        if production_date_from:
            queryset = queryset.filter(production_date__gte=production_date_from)
        if production_date_to:
            queryset = queryset.filter(production_date__lte=production_date_to)
        if reservation_date_from:
            queryset = queryset.filter(reservation_date__gte=reservation_date_from)
        if reservation_date_to:
            queryset = queryset.filter(reservation_date__lte=reservation_date_to)

        # Дефолтная логика "7 дней" применяется ТОЛЬКО если:
        #  - не запрошены все статусы, И
        #  - не указаны фильтры по датам.
        if (
                not include_all
                and not (
                        production_date_from
                        or production_date_to
                        or reservation_date_from
                        or reservation_date_to
                )
        ):
            seven_days_ago = timezone.now().date() - timedelta(days=7)
            queryset = queryset.filter(
                Q(status__in=[
                    PartyStatusChoices.RESERVED_CZ,
                    PartyStatusChoices.RESERVED_LOCAL
                ]) |
                Q(
                    status=PartyStatusChoices.REGISTERED,
                    production_date__gte=seven_days_ago
                )
            )

        # Пагинация: без неё с page_size=1000 по диапазону дат ответ огромный и
        # медленный, клиент отваливается по таймауту (CancelledError в uvicorn).
        try:
            page_size = int(request.query_params.get('page_size') or 1000)
        except (TypeError, ValueError):
            page_size = 1000
        page_size = max(1, min(page_size, 1000))

        paginator = Paginator(queryset, page_size)
        page_obj = paginator.get_page(request.query_params.get('page') or 1)
        serializer = UIPActiveListSerializer(page_obj.object_list, many=True)
        return Response({
            'count': paginator.count,
            'page': page_obj.number,
            'page_size': page_size,
            'result': serializer.data
        })


class UIPStatusV2ViewSet(viewsets.ViewSet):
    """
    API v2 для проверки статусов УИП.

    Дополнительно возвращает:
    * is_registered — партия выпущена (проверка в ЧЗ, локальный fallback);
    * is_reserved — номер находится в резерве (локальный статус или
      список резерва ЧЗ при is_reserved=true).

    Недействующий УИП (draft/deleted) и отсутствующий номер — HTTP 404.

    GET  /api/v2/status_parties/{number}/ — проверка одного УИП
    POST /api/v2/status_parties/batch/ — проверка списка УИП
    GET  /api/v2/status_parties/active/ — список действующих УИП
    """

    lookup_field = 'number'
    queryset = UIP.objects.all()

    @extend_schema(
        tags=['УИП'],
        operation_id='status_parties_v2_retrieve',
        summary='Статус одного УИП (v2)',
        parameters=[
            OpenApiParameter(
                name='is_reserved',
                type=OpenApiTypes.BOOL,
                location=OpenApiParameter.QUERY,
                description='Проверить номер в списке резерва ЧЗ '
                            '(иначе is_reserved берётся из локального статуса)',
            ),
        ],
        responses={
            200: UIPStatusV2Serializer,
            404: UIPStatusV2Serializer,
        },
    )
    def retrieve(self, request, number=None):
        """GET /api/v2/status_parties/{number}/ — статус одного УИП."""
        try:
            uip = UIP.objects.select_related('product_sku__product').get(
                number=number
            )
        except UIP.DoesNotExist:
            return Response({
                'number': number,
                'status': None,
                'status_display': None,
                'is_active': False,
                'is_registered': False,
                'is_reserved': False,
                'detail': 'УИП не найден в системе',
            }, status=status.HTTP_404_NOT_FOUND)

        flags = _build_status_flags(
            [uip],
            check_cz=True,
            check_reserved=_is_true_param(
                request.query_params.get('is_reserved')
            ),
        )
        serializer = UIPStatusV2Serializer(
            uip, context={'status_flags': flags}
        )
        data = serializer.data
        # Недействующий УИП (draft/deleted) — тоже 404, как в v1.
        if not data['is_active']:
            return Response(data, status=status.HTTP_404_NOT_FOUND)
        return Response(data, status=status.HTTP_200_OK)

    @extend_schema(
        tags=['УИП'],
        operation_id='status_parties_v2_batch',
        summary='Пакетная проверка статусов УИП (v2)',
        parameters=[
            OpenApiParameter(
                name='is_reserved',
                type=OpenApiTypes.BOOL,
                location=OpenApiParameter.QUERY,
                description='Проверить номера в списке резерва ЧЗ '
                            '(можно передать и в теле запроса)',
            ),
        ],
        request=UIPBatchStatusV2Serializer,
        responses={
            200: UIPBatchResultV2Serializer,
            404: UIPBatchResultV2Serializer,
        },
    )
    @action(detail=False, methods=['post'], url_path='batch')
    def batch_check(self, request):
        """
        POST /api/v2/status_parties/batch/

        Тело запроса:
        {
            "numbers": ["...", "..."],
            "is_reserved": false
        }
        """
        serializer = UIPBatchStatusV2Serializer(data=request.data)
        if not serializer.is_valid():
            return Response(
                serializer.errors, status=status.HTTP_400_BAD_REQUEST
            )

        numbers = serializer.validated_data['numbers']
        check_reserved = (
            _is_true_param(request.query_params.get('is_reserved'))
            or serializer.validated_data.get('is_reserved', False)
        )

        found_uips = list(
            UIP.objects.filter(number__in=numbers).select_related(
                'product_sku__product'
            )
        )
        found_numbers = {uip.number for uip in found_uips}
        not_found_numbers = [n for n in numbers if n not in found_numbers]

        flags = _build_status_flags(
            found_uips,
            check_cz=True,
            check_reserved=check_reserved,
        )
        details = UIPStatusV2Serializer(
            found_uips, many=True, context={'status_flags': flags}
        ).data

        all_active = all(
            uip.status in UIP.ACTIVE_STATUSES for uip in found_uips
        )
        response_data = {
            'total': len(numbers),
            'found': len(found_uips),
            'not_found': not_found_numbers,
            'details': details,
        }

        # 404 — если хотя бы один номер отсутствует или недействующий.
        if not_found_numbers or not all_active:
            return Response(
                response_data, status=status.HTTP_404_NOT_FOUND
            )
        return Response(response_data, status=status.HTTP_200_OK)

    @extend_schema(
        tags=['УИП'],
        operation_id='status_parties_v2_active',
        summary='Список действующих УИП (v2)',
        parameters=[
            OpenApiParameter(
                name='include_all_statuses',
                type=OpenApiTypes.BOOL,
                location=OpenApiParameter.QUERY,
                description='Если true — вернуть ВСЕ УИПы, '
                            'без фильтра по действующим статусам'
            ),
            OpenApiParameter(name='product_id', type=OpenApiTypes.UUID, location=OpenApiParameter.QUERY),
            OpenApiParameter(name='product_article', type=OpenApiTypes.STR, location=OpenApiParameter.QUERY),
            OpenApiParameter(name='gtin', type=OpenApiTypes.STR, location=OpenApiParameter.QUERY),
            OpenApiParameter(name='search', type=OpenApiTypes.STR, location=OpenApiParameter.QUERY),
            OpenApiParameter(name='production_date_from', type=OpenApiTypes.DATE, location=OpenApiParameter.QUERY),
            OpenApiParameter(name='production_date_to', type=OpenApiTypes.DATE, location=OpenApiParameter.QUERY),
            OpenApiParameter(name='reservation_date_from', type=OpenApiTypes.DATE, location=OpenApiParameter.QUERY),
            OpenApiParameter(name='reservation_date_to', type=OpenApiTypes.DATE, location=OpenApiParameter.QUERY),
            OpenApiParameter(
                name='is_reserved',
                type=OpenApiTypes.BOOL,
                location=OpenApiParameter.QUERY,
                description='Проверить номера в списке резерва ЧЗ '
                            '(иначе is_reserved берётся из локального статуса)',
            ),
            OpenApiParameter(name='page', type=OpenApiTypes.INT, location=OpenApiParameter.QUERY),
            OpenApiParameter(name='page_size', type=OpenApiTypes.INT, location=OpenApiParameter.QUERY),
        ],
        responses={200: UIPActiveListV2Serializer(many=True)},
    )
    @action(detail=False, methods=['get'], url_path='active')
    def active_list(self, request):
        """
        GET /api/v2/status_parties/active/

        По умолчанию: зарезервированные УИП + зарегистрированные за
        последние 7 дней. is_registered в списке считается по локальному
        статусу, чтобы не делать запросы в ЧЗ на каждую страницу.
        """
        include_all = _is_true_param(
            request.query_params.get('include_all_statuses')
        )

        if include_all:
            queryset = UIP.objects.select_related(
                'product_sku__product'
            ).order_by('-created_at')
        else:
            queryset = UIP.objects.filter(
                status__in=UIP.ACTIVE_STATUSES
            ).select_related('product_sku__product').order_by('-created_at')

        product_id = request.query_params.get('product_id')
        if product_id:
            queryset = queryset.filter(product_sku__product_id=product_id)

        product_article = request.query_params.get('product_article')
        if product_article:
            queryset = queryset.filter(
                product_sku__article__icontains=product_article
            )

        gtin = request.query_params.get('gtin')
        if gtin:
            queryset = queryset.filter(number__startswith=gtin)

        search = request.query_params.get('search')
        if search:
            queryset = queryset.filter(number__icontains=search)

        production_date_from = request.query_params.get('production_date_from')
        production_date_to = request.query_params.get('production_date_to')
        reservation_date_from = request.query_params.get(
            'reservation_date_from'
        )
        reservation_date_to = request.query_params.get('reservation_date_to')

        if production_date_from:
            queryset = queryset.filter(
                production_date__gte=production_date_from
            )
        if production_date_to:
            queryset = queryset.filter(
                production_date__lte=production_date_to
            )
        if reservation_date_from:
            queryset = queryset.filter(
                reservation_date__gte=reservation_date_from
            )
        if reservation_date_to:
            queryset = queryset.filter(
                reservation_date__lte=reservation_date_to
            )

        if (
                not include_all
                and not (
                        production_date_from
                        or production_date_to
                        or reservation_date_from
                        or reservation_date_to
                )
        ):
            seven_days_ago = timezone.now().date() - timedelta(days=7)
            queryset = queryset.filter(
                Q(status__in=[
                    PartyStatusChoices.RESERVED_CZ,
                    PartyStatusChoices.RESERVED_LOCAL
                ]) |
                Q(
                    status=PartyStatusChoices.REGISTERED,
                    production_date__gte=seven_days_ago
                )
            )

        try:
            page_size = int(request.query_params.get('page_size') or 1000)
        except (TypeError, ValueError):
            page_size = 1000
        page_size = max(1, min(page_size, 1000))

        paginator = Paginator(queryset, page_size)
        page_obj = paginator.get_page(request.query_params.get('page') or 1)

        flags = _build_status_flags(
            page_obj.object_list,
            check_cz=False,
            check_reserved=_is_true_param(
                request.query_params.get('is_reserved')
            ),
        )
        serializer = UIPActiveListV2Serializer(
            page_obj.object_list,
            many=True,
            context={'status_flags': flags},
        )
        return Response({
            'count': paginator.count,
            'page': page_obj.number,
            'page_size': page_size,
            'result': serializer.data
        })


@extend_schema(
    tags=['УИП'],
    operation_id='uip_reserve',
    summary='Резервирование УИП в Честном Знаке (одного или множества)',
    description=(
        'Принимает один объект или список объектов. Каждый объект — либо '
        'генерация нового УИП (article/gtin + production_date + mode [+ count]), '
        'либо резервирование своих номеров (product_group + party_numbers). '
        'При генерации все резервирования проходят через внутренний generate_uip.'
    ),
    request=UIPReserveRequestSerializer,
    responses={200: OpenApiTypes.OBJECT, 400: OpenApiTypes.OBJECT},
)
@api_view(['POST'])
@permission_classes([IsAppAdmin])
def api_reserve_uips(request):
    """Внешний API для резервирования УИП в Честном Знаке (один или множество)."""
    serializer = UIPReserveRequestSerializer(data=request.data)
    if not serializer.is_valid():
        return Response(
            {
                'is_error': True,
                'message': 'Некорректные данные запроса',
                'errors': serializer.errors,
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    result = reserve_uips(
        serializer.validated_data,
        is_external_service=True,
    )

    response_status = (
        status.HTTP_200_OK
        if not result.get('is_error')
        else status.HTTP_400_BAD_REQUEST
    )
    return Response(result, status=response_status)


@extend_schema(
    tags=['УИП'],
    operation_id='search',
    summary='Единый поиск по УИП или коду маркировки',
    description=(
        'Автоматически определяет тип запроса (номер УИП или код маркировки '
        'DataMatrix) и возвращает совпадения. Тип можно задать принудительно '
        'через параметр `type`.'
    ),
    parameters=[
        OpenApiParameter(
            name='q',
            type=OpenApiTypes.STR,
            location=OpenApiParameter.QUERY,
            required=True,
            description='Поисковый запрос: номер УИП или код маркировки (DataMatrix)',
        ),
        OpenApiParameter(
            name='type',
            type=OpenApiTypes.STR,
            location=OpenApiParameter.QUERY,
            required=False,
            enum=['code', 'uip'],
            description='Принудительно задать тип поиска (по умолчанию определяется автоматически)',
        ),
        OpenApiParameter(
            name='page',
            type=OpenApiTypes.INT,
            location=OpenApiParameter.QUERY,
            required=False,
            description='Номер страницы (по умолчанию 1)',
        ),
        OpenApiParameter(
            name='page_size',
            type=OpenApiTypes.INT,
            location=OpenApiParameter.QUERY,
            required=False,
            description='Размер страницы (по умолчанию 25, максимум 100)',
        ),
    ],
    responses={200: OpenApiTypes.OBJECT, 400: OpenApiTypes.OBJECT},
)
@api_view(['GET'])
def api_search(request):
    """
    GET /uip/api/v1/search/?q=<запрос>

    Единый поиск, повторяющий страницу /search/: по номеру УИП или коду
    маркировки. Тип определяется автоматически (app_helper.search_helper).
    """
    query = (
        request.query_params.get('q')
        or request.query_params.get('query')
        or ''
    ).strip()

    if not query:
        return Response(
            {
                'is_error': True,
                'message': 'Укажите поисковый запрос в параметре q.',
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    forced_type = request.query_params.get('type')
    if forced_type in ('code', 'uip'):
        search_type = forced_type
    else:
        search_type = detect_search_type(query)

    in_archive = False
    if search_type == 'uip':
        queryset = filter_uips_by_query(
            UIP.objects.all(), query
        ).select_related(
            'product_sku__product'
        ).order_by('-created_at')
        serializer_class = UIPActiveListSerializer
    else:
        queryset = filter_codes_by_query(
            CISCode.objects.all(), query
        ).select_related(
            'production_party__uip',
            'product_packaging__product',
        ).order_by('-created_at')
        serializer_class = CISCodeSearchResultSerializer

        # Fallback: если в рабочей таблице код не найден — ищем в архиве.
        if not queryset.exists():
            archive_qs = filter_codes_by_query(
                CISCodeArchive.objects.using('archive').all(), query
            ).order_by('-created_at')
            if archive_qs.exists():
                queryset = archive_qs
                serializer_class = CISCodeArchiveSearchResultSerializer
                in_archive = True

    try:
        page_size = int(request.query_params.get('page_size', 25))
    except (TypeError, ValueError):
        page_size = 25
    page_size = max(1, min(page_size, 100))

    paginator = Paginator(queryset, page_size)
    page_obj = paginator.get_page(request.query_params.get('page', 1))

    serializer = serializer_class(page_obj.object_list, many=True)
    return Response({
        'query': query,
        'search_type': search_type,
        'count': paginator.count,
        'page': page_obj.number,
        'page_size': page_size,
        'in_archive': in_archive,
        'results': serializer.data,
    })


@extend_schema(
    tags=['УИП'],
    operation_id='product_by_gtin',
    summary='Получение названия продукта по GTIN',
    description=(
        'Возвращает название продукта (и артикул активного SKU) по GTIN '
        'потребительской упаковки. Для внешних сервисов.'
    ),
    parameters=[
        OpenApiParameter(
            name='gtin',
            type=OpenApiTypes.STR,
            location=OpenApiParameter.QUERY,
            required=True,
            description='14-значный GTIN потребительской упаковки',
        ),
    ],
    responses={200: OpenApiTypes.OBJECT, 400: OpenApiTypes.OBJECT, 404: OpenApiTypes.OBJECT},
)
@api_view(['GET'])
def api_product_by_gtin(request):
    """
    GET /uip/api/v1/product-by-gtin/?gtin=<GTIN>

    Возвращает название продукта по GTIN потребительской упаковки.
    Использует find_sku_by_gtin (активный SKU активного продукта).
    """
    gtin = (request.query_params.get('gtin') or '').strip()
    if not gtin:
        return Response(
            {'is_error': True, 'message': 'Укажите gtin.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    sku = find_sku_by_gtin(gtin)
    if not sku:
        return Response(
            {'is_error': True, 'message': 'Товар не найден.'},
            status=status.HTTP_404_NOT_FOUND,
        )

    return Response({
        'is_error': False,
        'gtin': gtin,
        'name': sku.product.name,
        'article': sku.article,
        'product_id': str(sku.product_id),
    })
