# app_uip/urls.py

from django.urls import path, include
from rest_framework.routers import DefaultRouter

from app_uip import views

router = DefaultRouter()
router.register('api/v1/status_parties', views.UIPStatusViewSet, basename='api-v1-status-parties')
router.register('api/v2/status_parties', views.UIPStatusV2ViewSet, basename='api-v2-status-parties')

urlpatterns = [
    path('', include(router.urls)),
    path(
        'api/v1/reserve-uips/',
        views.api_reserve_uips,
        name='api-reserve-uips'
    ),
    path(
        'api/v1/search/',
        views.api_search,
        name='api-search'
    ),
    path(
        'api/v1/product-by-gtin/',
        views.api_product_by_gtin,
        name='api-product-by-gtin'
    ),
]
