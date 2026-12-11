# app_factory/services/nk_sync_service.py

"""
Автоматическая синхронизация Product и ProductPackaging из данных
Национального каталога (NationalCatalogProduct).

Вызывается после sync_products() для обновления локальных справочников
продукции на основе данных из НК.
"""

import logging
import math
from typing import Dict, List, Optional

from app_factory.models import (
    CardStateChoices,
    NationalCatalogProduct,
    PackagingLevelChoices,
    Product,
    ProductPackaging,
    ProductSKU,
    StateConditionChoices,
)

logger = logging.getLogger(__name__)

# Имя атрибута в карточке НК (good_attrs), содержащего код товара в учётной
# системе поставщика (источник для «Кода внутри организации» / SKU.article).
SUPPLIER_CODE_ATTR = 'Код товара в учетной системе поставщика'

# Имя атрибута НК со сроком годности. Единица измерения приходит отдельно
# в `attr_value_type`: «сут.», «ч.», «мин.» и т.п.
SHELF_LIFE_ATTR = 'Срок годности'

# Дефолтный срок годности (дней), если в НК атрибут отсутствует/не распознан.
DEFAULT_SHELF_LIFE_DAYS = 100


def _shelf_life_to_days(value: int, unit: str) -> int:
    """
    Переводит срок годности в дни по единице измерения НК.

    В НК единица приходит в `attr_value_type`: «сут.», «ч.», «мин.».
    Если единица не распознана, считаем значение днями (старое поведение).
    Дробные дни округляем вверх: 72 часа = 3 дня, 30 минут = 1 день.
    """
    unit = (unit or '').strip().lower().replace('.', '')
    if unit.startswith(('ч', 'час')):
        return max(1, math.ceil(value / 24))
    if unit.startswith(('мин', 'min')):
        return max(1, math.ceil(value / (24 * 60)))
    if unit.startswith(('мес', 'month')):
        return max(1, value * 30)
    return max(1, value)


def _extract_shelf_life_days(raw_data: Dict) -> Optional[int]:
    """
    Срок годности из атрибутов карточки НК, приведённый к дням.

    Значение может содержать посторонние символы — берём ведущее число.
    Единица измерения (`attr_value_type`) учитывается: «72 ч.» → 3 дня.
    Возвращает None, если атрибут отсутствует или не распознан.
    """
    import re

    for attr in raw_data.get('good_attrs') or raw_data.get('attrs') or []:
        if attr.get('attr_name') != SHELF_LIFE_ATTR:
            continue
        value = str(attr.get('attr_value', '') or '').strip()
        unit = str(attr.get('attr_value_type', '') or '').strip()
        if not unit:
            lower = value.lower()
            if 'час' in lower or lower.endswith('ч') or lower.endswith('ч.'):
                unit = 'ч'
            elif 'мин' in lower:
                unit = 'мин'
            elif 'сут' in lower or 'дн' in lower:
                unit = 'сут'
        match = re.search(r'\d+', value)
        if match:
            number = int(match.group())
            if number <= 0:
                continue
            return _shelf_life_to_days(number, unit)
    return None


def _extract_supplier_codes(raw_data: Dict) -> List[str]:
    """Все коды товара в учётной системе поставщика из атрибутов НК.

    ВАЖНО: атрибуты карточки приходят в поле good_attrs (не attrs) —
    это подтверждено реальными данными НК (good_attrs с attr_name=
    «Код товара в учетной системе поставщика»). Атрибут может встречаться
    в карточке несколько раз; значения приходят как один атрибут с
    запятыми («60379, 65942, 60378, 60397») — разворачиваем в список.
    """
    codes = []
    for attr in raw_data.get('good_attrs') or raw_data.get('attrs') or []:
        if attr.get('attr_name') != SUPPLIER_CODE_ATTR:
            continue
        value = str(attr.get('attr_value', '') or '').strip()
        for part in value.replace(';', ',').split(','):
            part = part.strip()
            if part and part not in codes:
                codes.append(part)
    return codes


def _sync_product_sku(product: Product, nk: NationalCatalogProduct) -> bool:
    """Создаёт/обновляет ProductSKU из кодов учётной системы поставщика.

    - Первый код → article («Код внутри организации»).
    - Остальные/все коды → other_codes («Другие коды внутри организации»).
    - SKU создаётся только если у продукта ещё нет ни одной номенклатуры.
    - При синхронизации article не обновляется (только other_codes).

    Возвращает True, если SKU был создан.
    """
    codes = _extract_supplier_codes(nk.raw_data or {})
    if not codes:
        return False

    # Нет поля created_at у ProductSKU — берём первый по id (порядок создания).
    sku = product.skus.order_by('id').first()
    if sku is None:
        try:
            ProductSKU.objects.create(
                product=product,
                article=codes[0],
                other_codes=codes,
            )
        except Exception as e:
            logger.warning(
                f'НК: не удалось создать ProductSKU для продукта {product.name} '
                f'(код {codes[0]}): {e}'
            )
            return False
        return True

    # Существующий SKU: обновляем только «другие коды», article не трогаем.
    if list(sku.other_codes or []) != codes:
        sku.other_codes = codes
        sku.save(update_fields=['other_codes'])
    return False


def _normalize_gtin(value: str) -> str:
    """Приводит GTIN к 14-значному формату GTIN-14."""
    value = str(value or '').strip()
    if value.isdigit() and len(value) < 14:
        return value.zfill(14)
    return value


def _parse_nc_packagings(raw_data: Dict) -> List[Dict]:
    """Извлекает информацию об упаковках из identified_by в raw_data НК.

    Использует поле level из ответа НК:
      trade-unit — потребительская упаковка (уровень 1);
      inner-pack — групповая упаковка (уровень 2);
      box / layer / pallet — транспортная упаковка (уровень 3).

    Количество вложенных потребительских кодов берётся из поля multiplier
    ответа НК (для trade-unit всегда 1; для коробки — сколько штук в ней).

    Возвращает список словарей:
        [{'level': 1, 'gtin': '...', 'quantity_inside': 1}, ...]
    """
    packagings = []
    seen_gtins = set()

    for identified in raw_data.get('identified_by') or []:
        if identified.get('type') != 'gtin':
            continue
        gtin = _normalize_gtin(identified.get('value', ''))
        level_name = identified.get('level', '') or ''
        multiplier = int(identified.get('multiplier') or 1) or 1

        if not gtin or gtin in seen_gtins:
            continue

        # Определяем уровень упаковки по уровню из НК.
        if level_name == 'trade-unit':
            level = PackagingLevelChoices.UNIT
        elif level_name in ('inner-pack', 'box'):
            level = PackagingLevelChoices.GROUP
        elif level_name in ('layer', 'pallet'):
            level = PackagingLevelChoices.TRANSPORT
        else:
            level = PackagingLevelChoices.UNIT

        packagings.append({
            'level': level,
            'gtin': gtin,
            'quantity_inside': multiplier,
        })
        seen_gtins.add(gtin)

    return packagings


def get_product_set_items(product: Product) -> List[Dict]:
    """
    Состав набора/комплекта из карточки НК.

    НК хранит вложенные товары в `set_gtins`: [{'gtin': ..., 'quantity': ...}].
    GTIN может быть 13-значным — нормализуем до 14. Возвращаем товары в
    порядке карточки; если дочерний товар ещё не синхронизирован, product=None.
    """
    nk = product.national_product
    if nk is None:
        return []

    raw_data = nk.raw_data or {}
    if not (raw_data.get('is_set') or raw_data.get('is_kit')):
        return []

    items = []
    seen = {}
    for raw_item in raw_data.get('set_gtins') or []:
        if not isinstance(raw_item, dict):
            continue
        gtin = _normalize_gtin(raw_item.get('gtin', ''))
        if not gtin:
            continue
        try:
            quantity = int(raw_item.get('quantity') or 1)
        except (TypeError, ValueError):
            quantity = 1
        if gtin in seen:
            seen[gtin]['quantity'] += quantity
            continue
        item = {'gtin': gtin, 'quantity': quantity, 'product': None}
        seen[gtin] = item
        items.append(item)

    if not items:
        return []

    packagings = (
        ProductPackaging.objects
        .filter(gtin__in=[item['gtin'] for item in items])
        .select_related('product')
    )
    products_by_gtin = {
        packaging.gtin: packaging.product for packaging in packagings
    }
    # Вложенный набор может не иметь потребительской упаковки — его GTIN
    # хранится в карточке НК. Добавляем такие товары как fallback.
    lookup_gtins = set()
    for item in items:
        lookup_gtins.add(item['gtin'])
        if item['gtin'].startswith('0'):
            lookup_gtins.add(item['gtin'].lstrip('0'))
    for child in (
        Product.objects
        .filter(national_product__gtin__in=lookup_gtins)
        .select_related('national_product')
    ):
        gtin = _normalize_gtin(child.national_product.gtin)
        if gtin:
            products_by_gtin.setdefault(gtin, child)
    for item in items:
        item['product'] = products_by_gtin.get(item['gtin'])

    return items


def get_set_shelf_life_days(product: Product) -> Optional[int]:
    """
    Срок годности набора = минимум по вложенным товарам.

    У карточки набора в НК нет собственного срока годности, поэтому
    используем минимальный срок среди дочерних продуктов, которые уже
    синхронизированы локально.
    """
    values = []
    for item in get_product_set_items(product):
        child = item.get('product')
        if child is None:
            continue
        days = child.shelf_life_in_days
        if not days and child.shelf_life_in_minutes:
            days = math.ceil(child.shelf_life_in_minutes / (24 * 60))
        if days:
            values.append(days)
    return min(values) if values else None


def get_effective_shelf_life_days(product: Product) -> int:
    """Срок годности для отображения: у набора — минимум по вложенным."""
    if product.is_set:
        calculated = get_set_shelf_life_days(product)
        if calculated is not None:
            return calculated
    return product.shelf_life_in_days


def _map_product_group(nk_product_group: str) -> str:
    """Маппинг кода товарной группы НК → ProductGroupChoices."""
    mapping = {
        'milk': 'milk',
        'bio': 'bio',
    }
    return mapping.get(nk_product_group, 'null')


def sync_nk_to_products(
    user=None,
    progress: Optional[Dict] = None,
) -> Dict[str, int]:
    """Синхронизирует Product и ProductPackaging из NationalCatalogProduct.

    Логика:
    - Берём все товары из НК, готовые к производству (is_ready_for_production).
    - Если Product с таким GTIN (consumer packaging) уже существует — обновляем
      name, card_status, item_condition из НК.
    - Если Product с привязкой к данному NationalCatalogProduct уже существует —
      обновляем данные.
    - Если ничего нет — создаём Product + ProductPackaging из данных НК.

    Возвращает статистику:
    {'products_created', 'products_updated', 'packagings_created', 'skus_created'}.
    """
    nk_products = NationalCatalogProduct.objects.filter(
        card_state=CardStateChoices.PUBLISHED,
        state_condition__in=(
            StateConditionChoices.READY_ORDER_KM,
            StateConditionChoices.READY_COMMERCIALIZATION,
        ),
    ).order_by('good_id')

    if progress is not None:
        progress['total'] = nk_products.count()
        progress['done'] = 0
        progress['products_created'] = 0
        progress['products_updated'] = 0
        progress['packagings_created'] = 0
        progress['skus_created'] = 0

    products_created = 0
    products_updated = 0
    packagings_created = 0
    skus_created = 0
    done = 0
    set_products = []

    for nk in nk_products:
        raw_data = nk.raw_data or {}
        is_set = bool(raw_data.get('is_set') or raw_data.get('is_kit'))
        raw_set_gtin = (nk.gtin or '').strip()
        set_gtin = _normalize_gtin(nk.gtin)
        packagings_data = _parse_nc_packagings(raw_data)
        if (
            is_set
            and set_gtin
            and not any(p['gtin'] == set_gtin for p in packagings_data)
        ):
            # Техническая запись для кодов набора: CISCode ссылается на
            # ProductPackaging. В интерфейсе упаковки набора не показываем.
            packagings_data.append({
                'level': PackagingLevelChoices.UNIT,
                'gtin': set_gtin,
                'quantity_inside': 1,
            })
        gtin_values = [p['gtin'] for p in packagings_data if p['gtin']]

        # Ищем существующий Product: по national_product FK или по GTIN.
        product = None
        if nk.local_products.exists():
            product = nk.local_products.first()
        elif raw_set_gtin:
            product = Product.objects.filter(
                national_product__gtin__in={raw_set_gtin, set_gtin} - {''},
            ).first()
        if product is None and gtin_values:
            product = Product.objects.filter(
                packagings__gtin__in=gtin_values,
                is_active=True,
            ).first()

        product_group = _map_product_group(nk.product_group)
        # Срок годности из НК; если атрибут отсутствует/не распознан — дефолт.
        shelf_life = _extract_shelf_life_days(nk.raw_data or {})
        if shelf_life is None:
            shelf_life = DEFAULT_SHELF_LIFE_DAYS

        if product:
            # Обновляем существующий продукт данными из НК.
            changed = False
            if product.name != nk.name:
                product.name = nk.name
                changed = True
            if product.card_status != nk.card_state:
                product.card_status = nk.card_state
                changed = True
            if product.item_condition != nk.state_condition:
                product.item_condition = nk.state_condition
                changed = True
            if product.group != product_group:
                product.group = product_group
                changed = True
            if product.national_product_id != nk.id:
                product.national_product = nk
                changed = True
            # У набора нет собственного срока годности — считаем минимум
            # по вложенным товарам после обработки всего списка.
            if not is_set and product.shelf_life_in_days != shelf_life:
                product.shelf_life_in_days = shelf_life
                changed = True
            if changed:
                product.save()
                products_updated += 1
        else:
            # Создаём новый продукт из данных НК.
            product = Product.objects.create(
                group=product_group,
                name=nk.name or f'Товар НК #{nk.good_id}',
                shelf_life_in_days=shelf_life,
                item_condition=nk.state_condition or StateConditionChoices.NOT_READY_ORDER_KM,
                card_status=nk.card_state or CardStateChoices.DRAFT,
                national_product=nk,
            )
            products_created += 1

        if is_set:
            set_products.append(product)

        # Создаём/обновляем ProductSKU из кодов учётной системы поставщика
        # (только при отсутствии номенклатуры; article при синхронизации не меняется).
        if _sync_product_sku(product, nk):
            skus_created += 1

        # Создаём/обновляем упаковки.
        # GTIN уникален глобально, поэтому обновляем упаковку ПО GTIN, а не по
        # (product, level): так несколько артикулов делят одну упаковку и не
        # создаётся дубль/ошибка уникальности. Упаковку не гасим — is_active=True.
        for pkg_data in packagings_data:
            gtin = pkg_data['gtin']
            if not gtin:
                continue
            packaging = ProductPackaging.objects.filter(gtin=gtin).first()
            if packaging:
                packaging.product = product
                packaging.level = pkg_data['level']
                packaging.quantity_inside = pkg_data.get('quantity_inside', 1)
                packaging.is_active = True
                packaging.save(update_fields=[
                    'product', 'level', 'quantity_inside', 'is_active',
                ])
            else:
                ProductPackaging.objects.create(
                    product=product,
                    gtin=gtin,
                    level=pkg_data['level'],
                    quantity_inside=pkg_data.get('quantity_inside', 1),
                    code_storage_period_in_days=30,
                )
                packagings_created += 1

        done += 1
        if progress is not None:
            progress['done'] = done
            progress['products_created'] = products_created
            progress['products_updated'] = products_updated
            progress['packagings_created'] = packagings_created
            progress['skus_created'] = skus_created

    # Наборы обрабатываем после всех товаров: дочерние продукты могли быть
    # созданы позже самой карточки набора.
    for product in set_products:
        calculated = get_set_shelf_life_days(product)
        if calculated is not None and product.shelf_life_in_days != calculated:
            product.shelf_life_in_days = calculated
            product.save(update_fields=['shelf_life_in_days'])
            products_updated += 1

    if progress is not None:
        progress['products_updated'] = products_updated

    logger.info(
        f'Синхронизация Product из НК: создано {products_created}, '
        f'обновлено {products_updated}, упаковок создано {packagings_created}, '
        f'SKU создано {skus_created}'
    )
    return {
        'products_created': products_created,
        'products_updated': products_updated,
        'packagings_created': packagings_created,
        'skus_created': skus_created,
    }
