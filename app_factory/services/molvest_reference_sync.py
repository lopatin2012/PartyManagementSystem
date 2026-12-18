# app_factory/services/molvest_reference_sync.py

import logging
from datetime import timedelta

import requests

from app_helper import external_http
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.utils import timezone

from app_factory.gtin import normalize_gtin_strict
from app_factory.models import (
    CardStateChoices,
    Factory,
    Line,
    PackagingLevelChoices,
    Product,
    ProductGroupChoices,
    ProductPackaging,
    ProductProductionLocation,
    ProductSKU,
    StateConditionChoices,
    Workshop,
)

logger = logging.getLogger(__name__)

REQUEST_TIMEOUT = 30

# Формат URL: {url}/workshop/api/v1/{endpoint}/
WORKSHOP_LIST_PATH = 'workshop/api/v1/workshop-list/'
LINE_LIST_PATH = 'workshop/api/v1/line-list/'
PRODUCT_LIST_PATH = 'workshop/api/v1/product-list/'
WORKSHOP_SET_UUID_PATH = 'workshop/api/v1/workshop-set-uuid/'
LINE_SET_UUID_PATH = 'workshop/api/v1/line-set-uuid/'
PRODUCT_SET_UUID_PATH = 'workshop/api/v1/product-set-uuid/'
PRODUCT_SET_UIP_TYPE_PATH = 'workshop/api/v1/product-set-uip-type/'


# ==========================================
# HTTP-помощники.
# ==========================================

def _http_get(url: str, path: str):
    """GET с обработкой ошибок. Возвращает список или None."""
    try:
        response = external_http.get(
            'factory',
            f'{url.rstrip("/")}/{path}',
            headers={'Accept': 'application/json'},
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        data = response.json()
    except requests.exceptions.RequestException as e:
        logger.error(f'Ошибка запроса {path}: {e}')
        return None

    if isinstance(data, dict) and data.get('is_error'):
        logger.error(f'Внешний сервис вернул ошибку ({path}): {data.get("message")}')
        return None
    if not isinstance(data, list):
        logger.error(f'Неожиданный формат ответа ({path}): {type(data).__name__}')
        return None
    return data


def _push_uuid(url: str, path: str, payload: dict) -> bool:
    """Отправляет uuid СУП во внешний сервис. Возвращает True при успехе."""
    try:
        response = external_http.post(
            'factory',
            f'{url.rstrip("/")}/{path}',
            json=payload,
            headers={'Accept': 'application/json'},
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        data = response.json()
        if isinstance(data, dict) and data.get('is_error'):
            logger.error(f'Внешний сервис не принял uuid ({path}): {data.get("message")}')
            return False
        return True
    except requests.exceptions.RequestException as e:
        logger.error(f'Ошибка записи uuid ({path}): {e}')
        return False


# ==========================================
# Вспомогательные функции.
# ==========================================

def _as_int(value, default=None):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# ==========================================
# Синхронизация цехов.
# ==========================================

def _normalize_name(value) -> str:
    """Нормализует название для сопоставления (регистр, пробелы, ё)."""
    text = str(value or '').replace('\xa0', ' ')
    text = ' '.join(text.split())
    return text.casefold().replace('ё', 'е')


def _sync_workshops(url: str, factory: Factory, dry_run: bool) -> dict:
    summary = {'fetched': 0, 'created': 0, 'updated': 0, 'uuids_pushed': 0, 'errors': 0}

    data = _http_get(url, WORKSHOP_LIST_PATH)
    if data is None:
        summary['errors'] += 1
        return summary
    summary['fetched'] = len(data)

    for item in data:
        name = (item.get('name') or '').strip()
        if not name:
            continue
        # uuid_str в Molvest хранит uuid объекта СУП (совпадает с id СУП).
        sup_uuid = (item.get('uuid_str') or '').strip() or None

        existing = None
        if sup_uuid:
            try:
                existing = Workshop.objects.filter(id=sup_uuid).first()
            except (ValidationError, ValueError, TypeError):
                existing = None
        if existing is None:
            existing = Workshop.objects.filter(factory=factory, name=name).first()

        if existing:
            # Переименование в Molvest: обновляем локальное название, иначе
            # задания не находят цех/линию по имени.
            if existing.name != name:
                conflict = (
                    Workshop.objects
                    .filter(factory_id=existing.factory_id, name=name)
                    .exclude(pk=existing.pk)
                    .exists()
                )
                if conflict:
                    logger.warning(
                        f'Цех «{name}» уже существует на заводе '
                        f'«{factory.name}» — переименование пропущено.'
                    )
                else:
                    summary['updated'] += 1
                    if not dry_run:
                        existing.name = name
                        existing.save(update_fields=['name'])
            # Возвращаем наш uuid, если во внешнем сервисе его ещё нет.
            if sup_uuid != str(existing.id):
                if not dry_run and _push_uuid(url, WORKSHOP_SET_UUID_PATH, {
                    'name': name,
                    'uuid_str': sup_uuid,
                    'sup_uuid': str(existing.id),
                }):
                    summary['uuids_pushed'] += 1
            continue

        summary['created'] += 1
        if dry_run:
            continue
        new_workshop = Workshop.objects.create(factory=factory, name=name)
        if _push_uuid(url, WORKSHOP_SET_UUID_PATH, {
            'name': name,
            'uuid_str': sup_uuid,
            'sup_uuid': str(new_workshop.id),
        }):
            summary['uuids_pushed'] += 1

    return summary


# ==========================================
# Синхронизация линий.
# ==========================================

def _collect_product_line_refs(products) -> list:
    """
    Собирает ссылки на линии из product-list.

    `line-list/` может отдавать не все линии (например, только линии с
    терминальным аккаунтом), тогда как `product-list/` содержит полный
    список линий продукта в поле `lines`.
    """
    if not products:
        return []
    refs = []
    seen = set()
    for product in products:
        if not isinstance(product, dict):
            continue
        for line_ref in product.get('lines') or []:
            if not isinstance(line_ref, dict):
                continue
            name = (line_ref.get('name') or '').strip()
            if not name:
                continue
            workshop_ref = (
                line_ref.get('workshop')
                or line_ref.get('workshop_name')
                or ''
            )
            if isinstance(workshop_ref, dict):
                workshop_name = (workshop_ref.get('name') or '').strip()
            else:
                workshop_name = str(workshop_ref or '').strip()
            uuid_str = (line_ref.get('uuid_str') or '').strip() or None
            key = (_normalize_name(workshop_name), _normalize_name(name))
            if key in seen:
                continue
            seen.add(key)
            refs.append({
                'name': name,
                'workshop_name': workshop_name,
                'uuid_str': uuid_str,
            })
    return refs


def _sync_lines(
        url: str, factory: Factory, dry_run: bool, extra_refs=None,
) -> dict:
    summary = {'fetched': 0, 'created': 0, 'updated': 0, 'uuids_pushed': 0, 'skipped': 0, 'errors': 0}

    data = _http_get(url, LINE_LIST_PATH)
    if data is None:
        summary['errors'] += 1
        data = []
    if not isinstance(data, list):
        summary['errors'] += 1
        data = []

    # Объединяем line-list и линии из product-list, убирая дубли по цеху/имени.
    refs = []
    seen = set()
    for item in list(data) + list(extra_refs or []):
        if not isinstance(item, dict):
            continue
        name = (item.get('name') or '').strip()
        if not name:
            continue
        workshop_name = (item.get('workshop_name') or '').strip()
        if not workshop_name:
            workshop_ref = item.get('workshop') or ''
            if isinstance(workshop_ref, dict):
                workshop_name = (workshop_ref.get('name') or '').strip()
            else:
                workshop_name = str(workshop_ref or '').strip()
        uuid_raw = item.get('uuid_str') or item.get('sup_uuid') or ''
        sup_uuid = str(uuid_raw).strip() or None
        key = (_normalize_name(workshop_name), _normalize_name(name))
        if key in seen:
            continue
        seen.add(key)
        refs.append((name, workshop_name, sup_uuid))
    summary['fetched'] = len(refs)

    workshops = list(Workshop.objects.filter(factory=factory))
    workshops_by_name = {w.name: w for w in workshops}
    workshops_by_norm = {}
    for w in workshops:
        workshops_by_norm.setdefault(_normalize_name(w.name), w)

    for name, workshop_name, sup_uuid in refs:
        workshop = None
        if workshop_name:
            workshop = workshops_by_name.get(workshop_name)
            if workshop is None:
                workshop = workshops_by_norm.get(_normalize_name(workshop_name))

        existing = None
        if sup_uuid:
            try:
                existing = (
                    Line.objects
                    .select_related('workshop')
                    .filter(id=sup_uuid)
                    .first()
                )
            except (ValidationError, ValueError, TypeError):
                existing = None
        if existing is None and workshop is not None:
            existing = Line.objects.filter(workshop=workshop, name=name).first()

        if existing:
            target_workshop = workshop or existing.workshop
            if (
                    existing.name != name
                    or str(existing.workshop_id) != str(target_workshop.id)
            ):
                conflict = (
                    Line.objects
                    .filter(workshop=target_workshop, name=name)
                    .exclude(pk=existing.pk)
                    .exists()
                )
                if conflict:
                    logger.warning(
                        f'Линия «{name}» уже существует в цехе '
                        f'«{target_workshop.name}» — переименование пропущено.'
                    )
                    summary['skipped'] += 1
                else:
                    summary['updated'] += 1
                    if not dry_run:
                        existing.name = name
                        existing.workshop = target_workshop
                        existing.save(update_fields=['name', 'workshop'])
            if sup_uuid != str(existing.id):
                if not dry_run and _push_uuid(url, LINE_SET_UUID_PATH, {
                    'name': name,
                    'uuid_str': sup_uuid,
                    'sup_uuid': str(existing.id),
                }):
                    summary['uuids_pushed'] += 1
            continue

        if workshop is None:
            logger.warning(f'Линия «{name}»: не найден цех «{workshop_name}». Пропуск.')
            summary['skipped'] += 1
            continue

        summary['created'] += 1
        if dry_run:
            continue
        new_line = Line.objects.create(workshop=workshop, name=name)
        if _push_uuid(url, LINE_SET_UUID_PATH, {
            'name': name,
            'uuid_str': sup_uuid,
            'sup_uuid': str(new_line.id),
        }):
            summary['uuids_pushed'] += 1

    return summary


# ==========================================
# Синхронизация продуктов.
# ==========================================

def fetch_factory_products(url: str):
    """
    Запрашивает список продуктов завода: {url}/workshop/api/v1/product-list/.

    :return: список словарей продукта (code/name/gtin/active/lines...) или None
             при ошибке запроса.
    """
    return _http_get(url, PRODUCT_LIST_PATH)


def push_product_uip_type(url: str, article: str, type_formation_uip: int) -> bool:
    """
    Передаёт тип формирования УИП продукта во внешний сервис.

    Внешний сервис находит продукт по артикулу (`code`) и сохраняет
    `type_formation_uip`. Возвращает True при успехе.
    """
    return _push_uuid(url, PRODUCT_SET_UIP_TYPE_PATH, {
        'code': article,
        'type_formation_uip': int(type_formation_uip),
    })


_UNSET = object()


def _sync_products(url: str, factory: Factory, dry_run: bool, data=_UNSET) -> dict:
    summary = {
        'fetched': 0, 'created': 0, 'updated': 0,
        'skus_created': 0, 'packagings_created': 0, 'locations_created': 0,
        'uuids_pushed': 0, 'skipped': 0, 'errors': 0, 'warnings': [],
    }

    if data is _UNSET:
        data = _http_get(url, PRODUCT_LIST_PATH)
    if data is None:
        summary['errors'] += 1
        return summary
    summary['fetched'] = len(data)

    lines = {
        **{str(l.id): l for l in Line.objects.filter(workshop__factory=factory)},
        **{l.name: l for l in Line.objects.filter(workshop__factory=factory)},
    }

    for item in data:
        code = (item.get('code') or '').strip()
        name = (item.get('name') or '').strip()
        raw_gtin = str(item.get('gtin') or '').strip()
        gtin = normalize_gtin_strict(raw_gtin)
        if not code or not name:
            summary['skipped'] += 1
            continue
        if not gtin:
            reason = (
                'GTIN не указан'
                if not raw_gtin
                else f'некорректный GTIN «{raw_gtin}»'
            )
            warning = (
                f'Завод «{factory.name}», продукт «{name}» '
                f'(артикул {code}): {reason} — упаковка пропущена.'
            )
            summary['warnings'].append(warning)
            summary['skipped'] += 1
            logger.warning(warning)
        # uuid_str в Molvest хранит uuid объекта СУП (совпадает с id СУП).
        sup_uuid = (item.get('uuid_str') or '').strip() or None
        active = bool(item.get('active', True))

        # === Находим/создаём Product ===
        existing = None
        if sup_uuid:
            existing = Product.objects.filter(id=sup_uuid).first()
        if existing is None:
            existing = Product.objects.filter(name=name).first()
        if existing is None and gtin:
            existing = Product.objects.filter(
                Q(
                    packagings__gtin=gtin,
                    packagings__level=PackagingLevelChoices.UNIT,
                )
                | Q(national_product__gtin=gtin)
            ).first()

        if existing:
            product = existing
            if not dry_run:
                _sync_product_details(
                    product, item, code, gtin, active, summary, lines,
                )
        else:
            summary['created'] += 1
            if dry_run:
                continue
            shelf_life = _as_int(item.get('date_expiration'), 0) or 0
            product = Product.objects.create(
                group=ProductGroupChoices.NOT_SELECTED,
                name=name,
                shelf_life_in_days=shelf_life,
                item_condition=StateConditionChoices.NOT_READY_ORDER_KM,
                card_status=CardStateChoices.DRAFT,
                is_active=active,
            )
            _sync_product_details(
                product, item, code, gtin, active, summary, lines,
            )

        # === Возвращаем наш uuid в Molvest ===
        if sup_uuid != str(product.id):
            if not dry_run and _push_uuid(url, PRODUCT_SET_UUID_PATH, {
                'code': code,
                'name': name,
                'uuid_str': sup_uuid,
                'sup_uuid': str(product.id),
            }):
                summary['uuids_pushed'] += 1

    return summary


def _sync_product_details(
        product: Product,
        item: dict,
        code: str,
        gtin: str | None,
        active: bool,
        summary: dict,
        lines: dict,
) -> None:
    """Создаёт/обновляет SKU, упаковку и места производства продукта."""
    # === SKU (артикул = код в учётной системе Molvest) ===
    sku = ProductSKU.objects.filter(article=code).first()
    if sku is None:
        sku = ProductSKU.objects.create(
            product=product,
            article=code,
            is_active=active,
        )
        summary['skus_created'] += 1
    elif sku.product_id != product.id:
        logger.warning(f'Артикул «{code}» уже занят другим продуктом. SKU не создан.')
        summary['skipped'] += 1
        sku = None

    if sku is None:
        return

    # === Упаковка (потребительская, уровень 1) ===
    # GTIN уникален глобально: несколько артикулов одного продукта делят одну
    # упаковку. Активность упаковки НЕ зависит от активности отдельного
    # артикула — иначе архивный артикул гасит общую UNIT-упаковку.
    if gtin:
        storage_days = _as_int(item.get('date_expiration_code'), 60) or 60
        code_tnved = (item.get('tn_ved') or '').strip() or None
        try:
            packaging, packaging_created = ProductPackaging.objects.update_or_create(
                gtin=gtin,
                defaults={
                    'product': product,
                    'level': PackagingLevelChoices.UNIT,
                    'quantity_inside': 1,
                    'code_storage_period_in_days': storage_days,
                    'code_tnved': code_tnved,
                    'is_active': True,
                },
            )
            if packaging_created:
                summary['packagings_created'] += 1
        except Exception as e:
            warning = f'Упаковка {gtin}: не создана ({e}).'
            logger.warning(warning)
            summary['warnings'].append(warning)
            summary['skipped'] += 1

    # === Места производства (привязка к линиям) ===
    for line_ref in item.get('lines') or []:
        line_uuid = (line_ref.get('uuid_str') or '').strip() or None
        line_name = (line_ref.get('name') or '').strip()
        line = None
        if line_uuid:
            line = Line.objects.filter(id=line_uuid).first()
        if line is None and line_name:
            line = lines.get(line_name)
        if line is None:
            summary['skipped'] += 1
            continue
        ProductProductionLocation.objects.update_or_create(
            product_sku=sku,
            line=line,
            defaults={'is_active': True},
        )
        summary['locations_created'] += 1


# ==========================================
# Основная точка входа.
# ==========================================

def sync_molvest_reference(user=None, factory_ids: list = None, dry_run: bool = False) -> dict:
    """
    Синхронизация справочников цехов/линий/продуктов из Molvest.Маркировка в СУП.

    Для каждого действующего завода с заданным ip/port:
      1. Цеха — добавляем недостающие в СУП;
      2. Линии — по цехам, добавляем недостающие;
      3. Продукты — по линиям, раскладываем по Product / ProductSKU /
         ProductPackaging / ProductProductionLocation;
      4. После создания в СУП — возвращаем uuid объектов обратно в Molvest
         (заполняется uuid_str в Molvest).
    """
    summary = {
        'is_error': False,
        'factories': 0,
        'workshops': {},
        'lines': {},
        'products': {},
        'warnings': [],
        'message': '',
    }

    factories = Factory.objects.filter(is_active=True)
    factories = factories.exclude(ip_address__isnull=True).exclude(port_address__isnull=True)
    if factory_ids:
        factories = factories.filter(id__in=factory_ids)

    if not factories.exists():
        summary['message'] = 'Нет действующих заводов с заданным ip-адресом/портом.'
        logger.warning(summary['message'])
        return summary

    for factory in factories:
        url = f'http://{factory.ip_address}:{factory.port_address}'
        logger.info(f'Синхронизация справочников завода «{factory.name}» ({url})')

        ws = _sync_workshops(url, factory, dry_run)
        products_data = _http_get(url, PRODUCT_LIST_PATH)
        ln = _sync_lines(
            url, factory, dry_run,
            extra_refs=_collect_product_line_refs(products_data),
        )
        pr = _sync_products(url, factory, dry_run, data=products_data)

        summary['factories'] += 1
        summary['workshops'][str(factory.id)] = ws
        summary['lines'][str(factory.id)] = ln
        summary['products'][str(factory.id)] = pr
        summary['warnings'].extend(pr.get('warnings') or [])

        total_errors = ws['errors'] + ln['errors'] + pr['errors']
        if total_errors:
            summary['is_error'] = True

    mode = 'СУХОЙ ПРОГОН' if dry_run else 'Синхронизация'
    summary['message'] = (
        f'{mode} справочников завершена. Заводов: {summary["factories"]}. '
        f'Подробности по заводам в сводке.'
    )
    if summary['warnings']:
        summary['message'] += f' Предупреждений: {len(summary["warnings"])}.'
    logger.info(summary['message'])
    return summary