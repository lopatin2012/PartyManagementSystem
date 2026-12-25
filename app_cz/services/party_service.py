# app_cz/services/party_service.py
import json
import hashlib
import logging
import re
from datetime import datetime, date, timedelta

import requests

from app_helper import external_http
from uuid_utils import uuid7
from django.conf import settings
from django.utils import timezone
from django.db.models import ObjectDoesNotExist, Prefetch, Q
from django.db import transaction
from django.utils.dateparse import parse_datetime, parse_date

from app_cz.models import CISCode, SUZAccount, ProductionCodeStatusChoices
from app_cz.suz_config import SUZ
from app_cz.enums import TypeProduct, SHORT_SHELF_LIFE_RESERVE_FROM
from app_cz.services.suz_client import get_true_api_session_token
from app_cz.services.code_client import send_application_report
from app_cz.services.rate_limit import wait_suz_request

from app_factory.gtin import normalize_gtin
from app_factory.models import (
    ProductSKU, Product, PackagingLevelChoices, TypeFormationUIP,
    ProductPackaging, ProductProductionLocation, ProductGroupChoices,
)
from app_factory.services.nk_sync_service import get_effective_shelf_life_days

# Валидные товарные группы для резервирования в ЧЗ (без «не выбрана»).
VALID_PRODUCT_GROUPS = {
    value for value, _label in ProductGroupChoices.choices
    if value != ProductGroupChoices.NOT_SELECTED.value
}
from app_factory.selectors import prefer_linked_skus

from app_uip.models import UIP, PartyStatusChoices, UIPStatusLog

logger = logging.getLogger(__name__)

# Максимальное количество записей в одном запросе.
MAX_BATCH_SIZE = 50


def _reserved_target_status(target_status=None) -> str:
    """
    Приводит целевой статус резервирования к reserved_cz/reserved_local.

    Через API нельзя вернуть УИП сразу в registered/closed/archived:
    такие статусы достигаются только переходами state machine.
    """
    if target_status in (
            PartyStatusChoices.RESERVED_CZ,
            PartyStatusChoices.RESERVED_LOCAL,
    ):
        return target_status
    return PartyStatusChoices.RESERVED_LOCAL


def uip_draft_mode() -> bool:
    """
    Глобальный режим черновиков УИП (настройка UIP_DRAFT_MODE).

    True — создавать черновики без обращения к ЧЗ; False — резервировать
    в ЧЗ. Используется как значение по умолчанию для `skip_cz`, когда
    вызывающий код не передал его явно.
    """
    return bool(getattr(settings, 'UIP_DRAFT_MODE', True))


def uip_draft_shelf_life_days() -> int:
    """Срок годности (дней, включительно), до которого УИП — черновик."""
    return int(getattr(settings, 'UIP_DRAFT_SHELF_LIFE_DAYS', 40) or 40)


def should_reserve_in_cz(product_sku, production_date=None) -> bool:
    """
    Резервировать ли УИП в ЧЗ по сроку годности и дате производства.

    * срок годности больше `UIP_DRAFT_SHELF_LIFE_DAYS` (по умолчанию 40,
      т.е. 41–45 в накоплении) — резервируем всегда;
    * срок годности 40 и менее — только с даты
      `SHORT_SHELF_LIFE_RESERVE_FROM` (01.03.2027);
    * без даты для короткого срока — черновик (False).

    Принудительный резерв (`skip_cz=False`, в т.ч. задание
    «Молвест.Маркировка») решается вызывающим кодом и важнее этого правила.
    """
    if get_effective_shelf_life_days(product_sku.product) > uip_draft_shelf_life_days():
        return True
    if production_date is None:
        return False
    return production_date >= SHORT_SHELF_LIFE_RESERVE_FROM


def validate_party_number(party_number: str) -> bool:
    """
    Валидация номера партии (УИП) согласно правилам Честного Знака.
    Формат: 14 цифр (GTIN) + 6 цифр (ГГММДД) + 1-12 символов (a-zA-Z0-9/.,-)
    """
    if not (21 <= len(party_number) <= 32):
        return False

    # Строгая проверка по регулярному выражению
    pattern = r'^\d{14}\d{6}[A-Za-z0-9/.,\-]{1,12}$'
    return bool(re.match(pattern, party_number))


def parse_cz_datetime(value: str):
    """
    Парсит дату-время из ЧЗ (ISO 8601).
    Пример: '2026-07-30T22:00:00.000Z' -> datetime.
    """
    if not value:
        return None
    # Заменяем Z на +00:00 для гарантированной совместимости.
    return parse_datetime(value.replace('Z', '+00:00'))


def parse_cz_date(value: str):
    """
    Парсит дату из ЧЗ (YYYY-MM-DD).
    Пример: '2026-07-30' -> date.
    """
    if not value:
        return None
    return parse_date(value)


def build_local_party_number(
        gtin: str,
        production_date: date,
        article: str,
        party: str,
        type_formation_uip: int
) -> str:
    """
    Формирует локальный номер УИП:
    GTIN(14) + дата ГГММДД(6) + артикул(5) + добивка нулями до 32.
    Пример: 04601751029980260724143620000000
    """
    uip = '' # Начальный УИП.
    date_str = production_date.strftime('%y%m%d')
    article_part = article[:5]

    if type_formation_uip == TypeFormationUIP.natura_auto.value:
        # GTIN(14) + дата ГГММДД(6) + «0000-» + партия (7), где партия
        # формируется автоматически из даты производства: ГГ + ISO-неделя(2)
        # + день недели(1) + «00» (партия за день не передаётся).
        # ГГ — календарный год даты производства (как в ГГММДД), а номер
        # недели и день недели берутся из ISO-календаря. На стыке года
        # неделя может относиться к соседнему году, но год остаётся
        # календарным: 03.01.2027 — это 27 + 53-я неделя + 7 + 00.
        # Пример: 046017510299802607240000-2630500.
        base = f'{gtin}{date_str}'.ljust(24, '0')  # GTIN + дата + «0000».
        iso = production_date.isocalendar()
        return (
            f'{base}-{production_date.year % 100:02d}'
            f'{iso.week:02d}{iso.weekday}00'
        )

    # Остальные типы используют номер партии.
    if party is None:
        return uip

    # «НатураПРО (01)/(02)»: от 5 до 8 цифр партии + фиксированный суффикс.
    # Формат УИП прежний: GTIN(14) + дата(6) + «0000-» + 5 цифр партии +
    # «01»/«02». Если цифр больше 5, в УИП идут только первые 5 (обрезаем
    # с конца), а буква-маркер g в конце отбрасывается. Полная строка партии
    # при этом остаётся во внешней системе для печати.
    if type_formation_uip in (
            TypeFormationUIP.natura_01.value,
            TypeFormationUIP.natura_02.value,
    ):
        if len(gtin or '') != 14:
            return ''
        base = f'{gtin}{date_str}'.ljust(24, '0')
        match = re.match(r'\d+', party.strip())
        party_part = match.group(0) if match else ''
        if not (5 <= len(party_part) <= 8):
            return ''
        party_part = party_part[:5]
        suffix = (
            '01'
            if type_formation_uip == TypeFormationUIP.natura_01.value
            else '02'
        )
        number = f'{base}-{party_part}{suffix}'
        return number if len(number) == 32 else ''

    match type_formation_uip:
        case TypeFormationUIP.general.value:
            base = f'{gtin}{date_str}{article_part}'  # 25 символов
            return base.ljust(32, '0')[:32] # добивка до 32.

        case TypeFormationUIP.party_beginning.value:
            base = f'{gtin}{date_str}{article_part}{party}'
            return base.ljust(32, '0')[:32] # добивка до 32.

        case TypeFormationUIP.party_end.value:
            base = f'{gtin}{date_str}{article_part}'
            base_l_just = base.ljust(29, '0') # добивка до 29.
            prepared_party = party.rjust(3, '0') # добивка до 3.
            return base_l_just + prepared_party # Добивка до 32.

        case TypeFormationUIP.natura.value:
            # GTIN(14) + дата ГГММДД(6) + «0000-» + внутренний номер партии (7).
            # Номер вводится вручную в графе «Партия» и может содержать
            # символ-маркер линии в конце (например, «2635798g») — в УИП он
            # не передаётся, берём только цифровую часть.
            # Внутренний номер обязан быть ровно 7 цифр, иначе УИП не равен
            # 32 символам — такой УИП формировать нельзя.
            # Пример: 046017510248312609290000-2635798.
            base = f'{gtin}{date_str}'.ljust(24, '0')  # GTIN + дата + «0000».
            match = re.match(r'\d+', party.strip())
            party_part = match.group(0) if match else ''
            if len(party_part) != 7:
                return ''
            return f'{base}-{party_part}'

        case _:
            return uip


def article_prefix_from_local_number(number: str) -> str:
    """
    Первые 5 символов артикула из локального номера УИП.

    Для всех локальных типов, кроме семейства «НатураПРО», позиции 20:25 —
    артикул (см. `build_local_party_number`). Для «НатураПРО»,
    «НатураПРО (авто)», «НатураПРО (01)» и «НатураПРО (02)»
    (GTIN + дата + `0000-` + партия) артикула в номере нет — возвращается
    пустая строка.
    """
    number = number or ''
    if len(number) < 25:
        return ''
    if number[24] == '-':  # «НатураПРО»/«НатураПРО (авто)»: «0000-» после даты.
        return ''
    prefix = number[20:25]
    return prefix if prefix.strip('0') else ''


def split_local_party_number(number: str) -> tuple[list[dict], str]:
    """
    Разбирает номер УИП на информационные части для подсветки:

        GTIN(14) + дата ГГММДД(6) + партия(12).

    Локальное правило: 12 знаков после даты — это «партия», внутри которой
    указывается артикул (см. build_local_party_number()).

    :return: (parts, legend), где parts — список словарей
        {'cls': 'gtin'|'date'|'party', 'text': str}.
    """
    number = number or ''
    parts = [
        {'cls': 'gtin', 'text': number[:14]},
        {'cls': 'date', 'text': number[14:20]},
        {'cls': 'party', 'text': number[20:32]},
    ]
    legend = 'GTIN(14) + дата ГГММДД(6) + партия(12)'
    return parts, legend


def _products_by_gtin(gtin: str):
    """
    Продукты, у которых GTIN совпадает с потребительской упаковкой или
    собственным GTIN набора из НК.
    """
    raw = str(gtin or '').strip()
    gtins = {raw, normalize_gtin(raw)} - {''}
    if not gtins:
        return Product.objects.none()
    return (
        Product.objects
        .filter(
            Q(
                packagings__gtin__in=gtins,
                packagings__level=PackagingLevelChoices.UNIT,
            )
            | Q(national_product__gtin__in=gtins)
        )
        .distinct()
        .select_related('national_product')
        .prefetch_related('skus')
    )


def find_sku_by_gtin(gtin: str):
    """Ищет активный SKU по GTIN упаковки или по GTIN набора."""
    for product in _products_by_gtin(gtin):
        if not product.is_active:
            continue
        skus = [
            sku for sku in product.skus.all()
            if sku.is_active
        ]
        skus = prefer_linked_skus(skus)
        if skus:
            return skus[0]
    return None


def find_any_sku_by_gtin(gtin: str):
    """Ищет SKU по GTIN без фильтра активности (для внешних заданий)."""
    for product in _products_by_gtin(gtin):
        skus = prefer_linked_skus(list(product.skus.all()))
        if skus:
            return skus[0]
    return None


def _create_set_sku(gtin: str, article: str, type_formation_uip=None):
    """
    Создаёт SKU набора по GTIN набора и артикулу из 1С.

    Наборы не приходят в product-list Молвеста как обычные продукты, поэтому
    внешний запрос УИП для набора — единственный источник его артикула.
    Создаём SKU только для карточки с признаком набора/комплекта.
    """
    article = (article or '').strip()
    raw_gtin = str(gtin or '').strip()
    gtin = normalize_gtin(raw_gtin)
    if not article or not gtin:
        return None

    product = (
        Product.objects
        .filter(national_product__gtin__in={raw_gtin, gtin} - {''})
        .select_related('national_product')
        .first()
    )
    if product is None or not product.is_set:
        return None

    existing = ProductSKU.objects.filter(article=article).first()
    if existing is not None:
        return existing

    try:
        type_value = int(type_formation_uip or TypeFormationUIP.general.value)
    except (TypeError, ValueError):
        type_value = TypeFormationUIP.general.value
    if type_value not in TypeFormationUIP.values:
        type_value = TypeFormationUIP.general.value

    try:
        sku = ProductSKU.objects.create(
            product=product,
            article=article,
            type_formation_uip=type_value,
        )
    except Exception as e:  # IntegrityError/гонка при параллельном запросе
        logger.warning(
            f'Не удалось создать SKU набора {article} (GTIN {gtin}): {e}'
        )
        return ProductSKU.objects.filter(article=article).first()

    logger.info(
        f'Создан SKU набора {article} для продукта «{product.name}» '
        f'(GTIN {gtin}) по внешнему запросу УИП.'
    )
    return sku


def find_or_activate_sku_for_task(
        article: str = None,
        gtin: str = None,
        type_formation_uip=None,
):
    """
    Находит SKU для внешнего задания (даже неактивный) и активирует его
    вместе с продуктом.

    Задание «Молвест.Маркировка» может потребовать продукт, который у нас
    помечен неактивным (например, снят по данным Молвеста, но задание на него
    ещё пришло). В этом случае продукт/SKU включаются обратно, чтобы УИП
    можно было сгенерировать и зарезервировать.

    Если артикул ещё не заведён, но GTIN принадлежит набору из НК, SKU
    создаётся автоматически: у наборов артикул приходит из 1С только вместе
    с заданием/запросом УИП.

    :return: (product_sku, activated) или (None, False).
    """
    sku = None
    if article:
        sku = (
            ProductSKU.objects.filter(article=article, is_active=True)
            .select_related('product').first()
            or ProductSKU.objects.filter(article=article)
            .select_related('product').first()
        )
        if sku is None and gtin:
            by_gtin = find_sku_by_gtin(gtin) or find_any_sku_by_gtin(gtin)
            if by_gtin is None:
                sku = _create_set_sku(
                    gtin, article, type_formation_uip=type_formation_uip,
                )
            elif by_gtin.article == article:
                sku = by_gtin
            else:
                # У набора может быть несколько артикулов на один GTIN:
                # если 1С прислала новый, заводим отдельный SKU.
                sku = _create_set_sku(
                    gtin, article, type_formation_uip=type_formation_uip,
                ) or by_gtin
    elif gtin:
        sku = find_sku_by_gtin(gtin) or find_any_sku_by_gtin(gtin)

    if sku is None:
        return None, False

    activated = False
    if not sku.is_active:
        sku.is_active = True
        sku.save(update_fields=['is_active'])
        activated = True
    if sku.product_id and not sku.product.is_active:
        sku.product.is_active = True
        sku.product.save(update_fields=['is_active'])
        activated = True

    if activated:
        logger.warning(
            f'Продукт/SKU {sku.article} были неактивны, но запрошены внешним '
            f'заданием — активированы для резервирования УИП.'
        )

    return sku, activated


def get_available_products(factory=None) -> list[dict]:
    """
    Список продуктов, доступных для генерации УИП (с GTIN и артикулом).

    Для карточки/подсказки отдаём полную информацию: полное название,
    товарную группу, срок годности, тип формирования, все упаковки (GTIN)
    и заводы, где продукт производится.

    Все связанные данные подгружаются prefetch'ем — без N+1 на 400+ SKU.

    :param factory: если задан — только SKU, производимые на этом заводе.
    """
    products = []
    skus = (
        ProductSKU.objects.filter(is_active=True)
        .select_related('product', 'product__national_product')
        .prefetch_related(
            Prefetch(
                'product__packagings',
                queryset=ProductPackaging.objects.order_by('level', 'gtin'),
            ),
            Prefetch(
                'product_production_locations',
                queryset=(
                    ProductProductionLocation.objects
                    .select_related('line__workshop__factory')
                    .order_by('line__name')
                ),
            ),
        )
    )
    if factory is not None:
        skus = skus.filter(
            product_production_locations__line__workshop__factory=factory
        ).distinct()
    skus = skus.order_by('product__name', 'article')

    for sku in skus:
        product = sku.product
        gtin = product.consumer_gtin
        if not gtin:
            # Пропускаем продукты без GTIN (и наборы без GTIN в НК).
            continue

        packagings = list(product.packagings.all())

        factories = []
        for location in sku.product_production_locations.all():
            if not location.is_active:
                continue
            factory_obj = location.line.workshop.factory
            if factory_obj and factory_obj.name not in factories:
                factories.append(factory_obj.name)

        products.append({
            'sku_id': str(sku.id),
            'product_id': str(sku.product_id),
            'name': product.name,
            'article': sku.article,
            'gtin': gtin,
            'is_set': product.is_set,
            'group': product.group,
            'group_label': product.get_group_display(),
            'type_formation_uip': sku.type_formation_uip,
            'type_label': sku.get_type_formation_uip_display(),
            'shelf_life_in_days': get_effective_shelf_life_days(product),
            'packagings': (
                [] if product.is_set else [
                    {
                        'level': packing.level,
                        'level_label': packing.get_level_display(),
                        'gtin': packing.gtin,
                        'quantity_inside': packing.quantity_inside,
                        'is_active': packing.is_active,
                    }
                    for packing in packagings
                ]
            ),
            'factories': sorted(factories),
        })
    return products


def generate_party_numbers(
        party_info_list: list[dict],
        product_group: str = TypeProduct.MILK.value,
) -> dict:
    """
    Генерируем номера партий со стороны Честного Знака.

    :param party_info_list: Список словарей [{'gtin': '...', 'productionDate': '...', 'count': 1}, ...]
    :param product_group: Товарная группа (например, 'milk', 'bio', 'null')
    :return: Словарь с результатом операции
    """
    if not party_info_list:
        logger.warning("Попытка генерации партий с пустым списком.")
        return {
            'is_error': True,
            'message_error': 'Список параметров для генерации пуст.'
        }

    if len(party_info_list) > 50:
        logger.warning("Попытка сгенерировать более 50 партий за один запрос.")
        return {
            'is_error': True,
            'message_error': 'Максимальное количество генераций за один запрос — 50.'
        }

    group_error = _product_group_validation_error(product_group)
    if group_error:
        logger.warning(
            f'Генерация партий в ЧЗ отклонена локально: '
            f'{group_error["message_error"]}'
        )
        return group_error

    # token для работы с TrueAPI.
    result_true_api_session_token = get_true_api_session_token()
    token = result_true_api_session_token.get('token')
    if not token:
        logger.error(
            'Не удалось получить токен СУЗ: %s',
            result_true_api_session_token.get('message'),
        )
        return _token_error_result(result_true_api_session_token)

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Content-Type": "application/json"
    }

    params = {}

    data = {
        'pg': product_group,
        'partyNumberInfo': party_info_list
    }
    json_dumps_data = json.dumps(data, separators=(',', ':'), ensure_ascii=False)

    try:
        logger.info(f"Запрос генерации партий в ЧЗ (группа: {product_group})")

        response = external_http.post(
            'cz',
            SUZ.generation_party,
            headers=headers,
            params=params,
            data=json_dumps_data,
            timeout=15
        )

        # Проверка ответа.
        if response.status_code != 200:
            logger.error(
                f"Ошибка генерации партий {response.status_code}: "
                f"{response.text[:500]}"
            )
            try:
                body = response.json()
            except ValueError:
                body = {}
            _log_cz_error(
                'Генерация партий в ЧЗ',
                response,
                product_group=product_group,
                extra={'party_info': party_info_list[:50]},
            )
            return {
                'is_error': True,
                'message_error': _extract_cz_error(
                    body, response.status_code, response.text,
                ),
                'http_status': response.status_code,
            }

        response_data = response.json()
        lst_party_info = response_data.get('partyNumberInfo', [])

        if not lst_party_info:
            logger.error(f"Отсутствуют данные о генерации в ответе: {response.text}")
            return {
                'is_error': True,
                'message_error': 'ЧЗ вернул пустой список партий.'
            }

        logger.info("Генерация партий успешно завершена.")
        return {
            'is_error': False,
            'message_error': 'Ошибки отсутствуют',
            'lst_party_number_info': lst_party_info
        }

    except requests.exceptions.RequestException as e:
        logger.error(f"Сетевая ошибка при генерации партий: {e}")
        _log_cz_network_error(
            'Генерация партий в ЧЗ',
            e,
            product_group=product_group,
            extra={'party_info': party_info_list[:50]},
        )
        return {
            'is_error': True,
            'message_error': f'Ошибка соединения с ЧЗ: {str(e)}'
        }


def _extract_already_reserved(body: dict) -> list[str]:
    """
    Достаёт из ответа ЧЗ номера, которые уже зарезервированы (дубликаты).

    Формат: {"errorMessage": "...", "errorResult": {"partyNumber": [...]}}.
    """
    if not isinstance(body, dict):
        return []
    error_result = body.get('errorResult') or {}
    numbers = error_result.get('partyNumber') or []
    if isinstance(numbers, str):
        return [numbers]
    return [n for n in numbers if isinstance(n, str)]


def _stringify_cz_error(value) -> str:
    """Строка из поля ошибки ЧЗ (строка/список/словарь)."""
    if isinstance(value, (list, tuple)):
        parts = [
            _stringify_cz_error(item) for item in value if item
        ]
        return '; '.join(part for part in parts if part)
    if isinstance(value, dict):
        try:
            return json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError):
            return str(value)
    return str(value)


def _extract_cz_error(body, status_code: int, raw_text: str = '') -> str:
    """
    Человекочитаемая ошибка из ответа ЧЗ.

    TrueAPI на 400/500 часто отдаёт generic «Ошибка при выполнении запроса»;
    показываем HTTP-статус, все известные поля (errorMessage/error_message/
    message/description/errors/code) и, если полей нет, фрагмент тела ответа.
    """
    detail = ''
    if isinstance(body, dict):
        for key in (
            'errorMessage', 'error_message', 'message',
            'error_description', 'description', 'error', 'errors',
            'errorResult',
        ):
            value = body.get(key)
            if value:
                detail = _stringify_cz_error(value)
                break
        code = body.get('error_code') or body.get('code')
        if code:
            detail = (
                f'{detail} (код {code})' if detail else f'код {code}'
            )
    if not detail and raw_text:
        detail = raw_text.strip()[:300]
    return f'HTTP {status_code}: {detail}' if detail else f'HTTP {status_code}'


def _token_error_result(token_result: dict) -> dict:
    """Ошибка получения токена СУЗ с подсказкой, что проверить."""
    reason = str(token_result.get('message') or '').strip() or (
        'не удалось получить токен сессии TrueAPI'
    )
    hint = (
        'Проверьте активную учётную запись СУЗ, ИНН и идентификатор '
        'соединения.'
    )
    message = f'{reason} {hint}' if reason.endswith('.') else f'{reason}. {hint}'
    return {
        'is_error': True,
        'error_kind': 'token',
        'message_error': message,
    }


def _log_cz_error(action, response, *, product_group=None,
                  party_numbers=None, extra=None):
    """
    Пишет в журнал событий причину отказа ЧЗ и что отправляли.

    Нужно, чтобы в админке EventLog было видно не только «400/500», но и
    тело ответа и номера партий. Повторы одинакового ответа за 5 минут
    не дублируются.
    """
    from django.core.cache import cache
    from app_event.utils import log_event

    status = getattr(response, 'status_code', 0) or 0
    raw_text = getattr(response, 'text', '') or ''
    if not isinstance(raw_text, str):
        raw_text = str(raw_text)
    text = raw_text[:1000]
    try:
        body = response.json()
    except (ValueError, AttributeError):
        body = {}
    detail = _extract_cz_error(body, status, text)
    numbers = list(party_numbers or [])
    url = getattr(response, 'url', '')
    endpoint = url if isinstance(url, str) else ''

    cache_key = 'cz-http-error:' + hashlib.sha1(
        f'{action}:{status}:{text[:200]}'.encode('utf-8')
    ).hexdigest()
    if not cache.add(cache_key, True, 300):
        return

    metadata = {
        'action': action,
        'http_status': status,
        'endpoint': endpoint,
        'product_group': product_group,
        'party_count': len(numbers),
        'party_numbers': numbers[:50],
        'response': text,
    }
    if extra:
        metadata.update(extra)
    try:
        log_event(
            module='cz',
            level='error',
            message=f'{action}: {detail}'[:255],
            metadata=metadata,
        )
    except Exception:  # noqa: BLE001 — журнал не должен ломать резерв
        logger.exception('Не удалось записать событие об ошибке ЧЗ')


def _log_cz_network_error(action, error, *, product_group=None,
                          party_numbers=None, extra=None):
    """Журнал сетевого сбоя при обращении в ЧЗ."""
    from django.core.cache import cache
    from app_event.utils import log_event

    numbers = list(party_numbers or [])
    cache_key = 'cz-net-error:' + hashlib.sha1(
        f'{action}:{str(error)[:200]}'.encode('utf-8')
    ).hexdigest()
    if not cache.add(cache_key, True, 300):
        return

    metadata = {
        'action': action,
        'product_group': product_group,
        'party_count': len(numbers),
        'party_numbers': numbers[:50],
        'error': str(error)[:500],
    }
    if extra:
        metadata.update(extra)
    try:
        log_event(
            module='cz',
            level='error',
            message=f'{action}: {error}'[:255],
            metadata=metadata,
        )
    except Exception:  # noqa: BLE001 — журнал не должен ломать резерв
        logger.exception('Не удалось записать сетевое событие ЧЗ')


def _reservation_error_message(reserve_result: dict, action: str) -> str:
    """Понятное сообщение об ошибке резервирования (токен vs отказ ЧЗ)."""
    detail = reserve_result.get('message_error') or 'неизвестная ошибка'
    if reserve_result.get('error_kind') == 'token':
        return f'Не удалось получить токен СУЗ: {detail}'
    return f'{action}: {detail}'


def _product_group_validation_error(product_group) -> dict | None:
    """Ошибка, если товарная группа не заполнена (ЧЗ не примет pg)."""
    value = str(product_group or '').strip().lower()
    if value in VALID_PRODUCT_GROUPS:
        return None
    return {
        'is_error': True,
        'error_kind': 'validation',
        'message_error': (
            'У продукта не указана товарная группа — резерв в ЧЗ невозможен. '
            'Заполните «Товарную группу» в карточке продукции и повторите.'
        ),
    }


def reserve_parties_honest_sign(
        product_group: str,
        party_numbers: list[str]
) -> dict:
    """
    Резервируем свой список номеров партий в Честном Знаке.
    """
    if not party_numbers:
        return {
            'is_error': True,
            'error_kind': 'validation',
            'message_error': 'Список партий для резервирования пуст.'
        }

    group_error = _product_group_validation_error(product_group)
    if group_error:
        logger.warning(
            f'Резервирование в ЧЗ отклонено локально: {group_error["message_error"]}'
        )
        return group_error

    # 1. Валидация формата.
    invalid_parties = [p for p in party_numbers if not validate_party_number(p)]
    if invalid_parties:
        return {
            'is_error': True,
            'error_kind': 'validation',
            'message_error': f'Некорректный формат номеров партий: {", ".join(invalid_parties[:3])}...'
        }

    # 2. Проверка на дубликаты в локальной БД и дедуп внутри запроса.
    existing_parties = set(
        UIP.objects.filter(
            number__in=party_numbers,
            status__in=UIP.ACTIVE_STATUSES
        ).values_list('number', flat=True)
    )

    available_to_reserve = list(dict.fromkeys(
        p for p in party_numbers if p not in existing_parties
    ))

    if not available_to_reserve:
        logger.warning("Все указанные УИП уже зарезервированы или находятся в работе.")
        return {
            'is_error': True,
            'error_kind': 'already_reserved',
            'message_error': 'Указанные УИП уже находятся в резерве или в работе.'
        }

    # token для работы с TrueAPI.
    result_true_api_session_token = get_true_api_session_token()
    token = result_true_api_session_token.get('token')
    if not token:
        logger.error(
            'Не удалось получить токен СУЗ: %s',
            result_true_api_session_token.get('message'),
        )
        return _token_error_result(result_true_api_session_token)

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Content-Type": "application/json"
    }

    params = {}

    # ЧЗ отклоняет ВЕСЬ батч, если хотя бы один номер уже зарезервирован у него
    # («В списке партий содержатся дубликаты»). Такие номера считаем уже
    # зарезервированными, убираем из запроса и повторяем с остатком.
    to_reserve = available_to_reserve
    already_reserved = []
    while to_reserve:
        data = {
            'pg': product_group,
            'partyNumber': to_reserve
        }
        json_dumps_data = json.dumps(data, separators=(',', ':'), ensure_ascii=False)

        try:
            logger.info(f"Запрос резервирования {len(to_reserve)} партий в ЧЗ.")
            response = external_http.post(
                'cz',
                SUZ.reservation_party,
                headers=headers,
                params=params,
                data=json_dumps_data,
                timeout=15
            )
        except requests.exceptions.RequestException as e:
            logger.error(f"Сетевая ошибка при резервировании партий: {e}")
            _log_cz_network_error(
                'Резервирование партий в ЧЗ',
                e,
                product_group=product_group,
                party_numbers=to_reserve,
            )
            return {
                'is_error': True,
                'error_kind': 'network',
                'message_error': f'Ошибка соединения с ЧЗ: {str(e)}'
            }

        if response.status_code == 200:
            lst_party_info = response.json().get('partyNumberInfo', [])
            logger.info("Резервирование партий успешно завершено.")
            return {
                'is_error': False,
                'message_error': 'Ошибки отсутствуют',
                'lst_party_number_info': (
                    lst_party_info
                    + [{'partyNumber': n} for n in already_reserved]
                ),
                'already_reserved': already_reserved,
            }

        # Не 200: пробуем распознать уже зарезервированные номера (дубликаты).
        try:
            body = response.json()
        except ValueError:
            body = {}

        duplicates = set(_extract_already_reserved(body)) & set(to_reserve)
        if duplicates:
            logger.warning(
                f'Резервирование в ЧЗ: {len(duplicates)} номер(ов) уже '
                f'зарезервированы, повторяю с остальными.'
            )
            already_reserved.extend(sorted(duplicates))
            to_reserve = [n for n in to_reserve if n not in duplicates]
            continue

        logger.error(
            f"Ошибка резервирования {response.status_code}: "
            f"{response.text[:500]}"
        )
        detail = _extract_cz_error(
            body, response.status_code, response.text,
        )
        # Ошибка вида «Некорректный JSON … ReservationRequest["pg"]» —
        # это проблема данных (товарная группа), а не «номер уже занят».
        error_kind = 'cz'
        if 'Некорректный JSON' in detail and 'pg' in detail:
            error_kind = 'validation'
        _log_cz_error(
            'Резервирование партий в ЧЗ',
            response,
            product_group=product_group,
            party_numbers=to_reserve,
        )
        return {
            'is_error': True,
            'error_kind': error_kind,
            'message_error': detail,
            'http_status': response.status_code,
        }

    # Все номера оказались уже зарезервированы в ЧЗ.
    logger.info("Все номера уже зарезервированы в ЧЗ.")
    return {
        'is_error': False,
        'message_error': 'Ошибки отсутствуют',
        'lst_party_number_info': [{'partyNumber': n} for n in already_reserved],
        'already_reserved': already_reserved,
    }


def reserve_party_numbers_cz(
        product_group: str,
        party_numbers: list[str],
) -> dict:
    """
    Резервирует номера партий в ЧЗ БЕЗ проверки локальных дубликатов.

    Нужно для проверки УИП в рассинхроне: пробуем зарезервировать номер в ЧЗ
    напрямую. Успех — номер был свободен (резерв снят/не было), ошибка ЧЗ —
    номер уже зарегистрирован/занят.

    :return: {'is_error': bool, 'error_kind': str, 'message_error': str,
              'lst_party_number_info': list}
    """
    if not party_numbers:
        return {
            'is_error': True,
            'error_kind': 'validation',
            'message_error': 'Список партий пуст.',
        }

    group_error = _product_group_validation_error(product_group)
    if group_error:
        logger.warning(
            f'Проверка в ЧЗ отклонена локально: '
            f'{group_error["message_error"]}'
        )
        return group_error

    invalid = [p for p in party_numbers if not validate_party_number(p)]
    if invalid:
        return {
            'is_error': True,
            'error_kind': 'validation',
            'message_error': (
                f'Некорректный формат номеров партий: {", ".join(invalid[:3])}...'
            ),
        }

    token_result = get_true_api_session_token()
    token = token_result.get('token')
    if not token:
        return _token_error_result(token_result)

    headers = {
        'Authorization': f'Bearer {token}',
        'Accept': 'application/json',
        'Content-Type': 'application/json',
    }
    data = {'pg': product_group, 'partyNumber': party_numbers}
    json_dumps_data = json.dumps(data, separators=(',', ':'), ensure_ascii=False)

    try:
        wait_suz_request('/api/v3/true-api/party-numbers/reserve')
        response = external_http.post(
            'cz',
            SUZ.reservation_party,
            headers=headers,
            data=json_dumps_data,
            timeout=15,
        )
        if response.status_code != 200:
            logger.info(
                f'Проверка в ЧЗ: резерв отклонён {response.status_code}: '
                f'{response.text[:300]}'
            )
            try:
                body = response.json()
            except ValueError:
                body = {}
            detail = _extract_cz_error(
                body, response.status_code, response.text,
            )
            error_kind = 'cz'
            lower = detail.lower()
            if response.status_code == 401:
                error_kind = 'token'
            elif response.status_code == 403:
                error_kind = 'access'
            elif response.status_code in (429,) or response.status_code >= 500:
                error_kind = 'network'
            elif response.status_code == 400 and (
                'лимит' in lower
                or 'некоррект' in lower
                or 'не найден' in lower
                or 'недоступ' in lower
                or 'не соответств' in lower
                or 'товарн' in lower
            ):
                # Не «номер занят», а проблема запроса/лимита: вывод о
                # регистрации по такому отказу делать нельзя.
                error_kind = 'validation'
            return {
                'is_error': True,
                'error_kind': error_kind,
                'message_error': detail,
                'http_status': response.status_code,
            }

        return {
            'is_error': False,
            'message_error': 'Ошибки отсутствуют',
            'lst_party_number_info': response.json().get('partyNumberInfo', []),
        }
    except requests.exceptions.RequestException as e:
        logger.error(f'Сетевая ошибка при проверке номера в ЧЗ: {e}')
        return {
            'is_error': True,
            'error_kind': 'network',
            'message_error': f'Ошибка соединения с ЧЗ: {str(e)}',
        }


def _check_party_numbers_chunk(
        party_numbers: list[str],
        token: str,
) -> dict:
    """
    Один запрос к True API `/party-numbers/check` (не более 50 номеров).

    :return: {'is_error': bool, 'error_kind': str, 'message_error': str,
              'registered': {number: bool}, 'details': {number: dict}}
    """
    headers = {
        'Authorization': f'Bearer {token}',
        'Accept': 'application/json',
        'Content-Type': 'application/json',
    }
    data = json.dumps(
        {'partyNumbers': party_numbers},
        separators=(',', ':'),
        ensure_ascii=False,
    )

    try:
        wait_suz_request('/api/v3/true-api/party-numbers/check')
        response = external_http.post(
            'cz',
            SUZ.check_party_numbers,
            headers=headers,
            data=data,
            timeout=15,
        )
    except requests.exceptions.RequestException as e:
        logger.error(f'Сетевая ошибка при проверке партий в ЧЗ: {e}')
        return {
            'is_error': True,
            'error_kind': 'network',
            'message_error': f'Ошибка соединения с ЧЗ: {str(e)}',
            'registered': {},
            'details': {},
        }

    if response.status_code != 200:
        try:
            body = response.json()
        except ValueError:
            body = {}
        detail = _extract_cz_error(body, response.status_code, response.text)
        error_kind = 'cz'
        if response.status_code == 401:
            error_kind = 'token'
        elif response.status_code == 403:
            error_kind = 'access'
        elif response.status_code == 429 or response.status_code >= 500:
            error_kind = 'network'
        log_message = (
            f'Ошибка проверки партий в ЧЗ {response.status_code}: '
            f'{response.text[:500]}'
        )
        if response.status_code == 404:
            # Метод появился в API 648.0; до его включения работаем по
            # локальному статусу и не засоряем журнал ошибками.
            logger.info(log_message)
        else:
            logger.error(log_message)
        return {
            'is_error': True,
            'error_kind': error_kind,
            'message_error': detail,
            'http_status': response.status_code,
            'registered': {},
            'details': {},
        }

    try:
        body = response.json()
    except ValueError:
        return {
            'is_error': True,
            'error_kind': 'cz',
            'message_error': 'ЧЗ вернул некорректный JSON при проверке партий.',
            'registered': {},
            'details': {},
        }

    registered = {}
    details = {}
    for item in body.get('partyNumberInfo', []) or []:
        number = item.get('partyNumber')
        if not number:
            continue
        details[number] = item
        # Партия найдена среди выпущенных, если ЧЗ не вернул ошибку по номеру.
        error_code = item.get('errorCode')
        registered[number] = error_code in (None, '', 0, '0')

    return {
        'is_error': False,
        'error_kind': '',
        'message_error': 'Ошибки отсутствуют',
        'registered': registered,
        'details': details,
    }


def check_registered_party_numbers(party_numbers: list[str]) -> dict:
    """
    Проверяет, выпущены ли партии (есть ли сведения о нанесении кодов).

    Использует метод True API `/api/v3/true-api/party-numbers/check`
    (появился в версии API 648.0). Метод проверяет только выпущенные
    партии, поэтому найденная партия считается зарегистрированной.

    Номера проверяются пачками по 50; при ошибке одной пачки результаты
    остальных сохраняются, а номер без результата вызывающий код может
    проверить по локальному статусу.

    :return: {'is_error': bool, 'error_kind': str, 'message_error': str,
              'http_status': int | None, 'registered': {number: bool},
              'details': {number: dict}}
    """
    numbers = list(dict.fromkeys(
        str(number).strip()
        for number in party_numbers
        if str(number).strip()
    ))
    if not numbers:
        return {
            'is_error': True,
            'error_kind': 'validation',
            'message_error': 'Список партий пуст.',
            'registered': {},
            'details': {},
        }

    token_result = get_true_api_session_token()
    token = token_result.get('token')
    if not token:
        result = _token_error_result(token_result)
        result.update({'registered': {}, 'details': {}})
        return result

    registered = {}
    details = {}
    errors = []
    for start in range(0, len(numbers), MAX_BATCH_SIZE):
        chunk = numbers[start:start + MAX_BATCH_SIZE]
        result = _check_party_numbers_chunk(chunk, token)
        registered.update(result.get('registered') or {})
        details.update(result.get('details') or {})
        if result.get('is_error'):
            errors.append(result)
            # Без токена/доступа следующие пачки тоже не пройдут.
            if result.get('error_kind') in ('token', 'access'):
                break

    if errors:
        first = errors[0]
        return {
            'is_error': True,
            'error_kind': first.get('error_kind', ''),
            'message_error': first.get('message_error', ''),
            'http_status': first.get('http_status'),
            'registered': registered,
            'details': details,
        }

    return {
        'is_error': False,
        'error_kind': '',
        'message_error': 'Ошибки отсутствуют',
        'registered': registered,
        'details': details,
    }


def get_all_reserved_parties() -> dict:
    """
    Получает список всех зарезервированных партий со стороны ЧЗ.
    """
    # token для работы с TrueAPI.
    result_true_api_session_token = get_true_api_session_token()
    token = result_true_api_session_token.get('token')
    if not token:
        logger.error(
            'Не удалось получить токен СУЗ: %s',
            result_true_api_session_token.get('message'),
        )
        return _token_error_result(result_true_api_session_token)

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Content-Type": "application/json"
    }

    try:
        logger.info("Запрос списка зарезервированных партий из ЧЗ.")
        wait_suz_request('/api/v3/true-api/party-numbers/list')
        response = external_http.get(
            'cz',
            SUZ.get_all_reserved_party,
            headers=headers,
            timeout=15
        )

        if response.status_code != 200:
            logger.error(
                f"Ошибка получения списка {response.status_code}: "
                f"{response.text[:500]}"
            )
            try:
                body = response.json()
            except ValueError:
                body = {}
            return {
                'is_error': True,
                'message_error': _extract_cz_error(
                    body, response.status_code, response.text,
                ),
                'http_status': response.status_code,
            }

        response_data = response.json()
        lst_party_info = response_data.get('partyNumberInfo', [])

        return {
            'is_error': False,
            'message_error': 'Ошибки отсутствуют',
            'lst_party_number_info': lst_party_info
        }

    except requests.exceptions.RequestException as e:
        logger.error(f"Сетевая ошибка при получении списка партий: {e}")
        return {
            'is_error': True,
            'message_error': f'Ошибка соединения с ЧЗ: {str(e)}'
        }


def get_reserved_party_numbers() -> set:
    """
    Номера партий, зарезервированных в ЧЗ (одним запросом списка).

    Используется, чтобы отличить «номер уже зарезервирован» от «номер уже
    зарегистрирован»: если резерв не удался, а номера в списке нет — он занят
    (зарегистрирован/использован).

    :return: множество номеров или None, если список получить не удалось.
    """
    result = get_all_reserved_parties()
    if result.get('is_error'):
        return None
    return {
        p.get('partyNumber')
        for p in result.get('lst_party_number_info', [])
        if p.get('partyNumber')
    }


def close_party_reservation(
        cis: str,
        batch_number: str,
        is_marking_date: bool = False,
        marking_date: str = None,
        exp_date: str = None,
        exp_date_72: str = None,
) -> dict:
    """
    Снимает партию с резерва путем отправки отчета о нанесении.
    :param cis: Идентификатор продукта.
    :param batch_number: Номер закрываемой партии.
    :param is_marking_date: Флаг необходимости указания даты маркировки.
    :param marking_date: Дата маркировки.
    :param exp_date: Дата окончания срок годности.
    :param exp_date_72: Дата окончания срока годности (срок хранения продукта менее 72 часов).
    """
    # token для работы с TrueAPI.
    try:
        account = SUZAccount.objects.get(is_active=True)
        if not account.dynamic_token:
            raise ValueError("Динамический токен СУЗ отсутствует.")
    except ObjectDoesNotExist:
        return {
            'has_error': True,
            'status_close': False,
            'message': "Активная учётная запись СУЗ не найдена."
        }
    try:
        # 2. Отправляем отчёт о нанесении.
        report_result = send_application_report(
            sntins=[cis],
            batch_number=batch_number,
            is_marking_date=is_marking_date,
            marking_date=marking_date,
            exp_date=exp_date,
            exp_date_72=exp_date_72,
        )

        # 3. Обрабатываем результат.
        if report_result.get('has_error'):
            err_msg = report_result.get(
                'message',
                'Неизвестная ошибка отправки отчёта'
            )
            logger.error(f"Ошибка при закрытии партии {batch_number}: {err_msg}")
            return {
                'has_error': True,
                'status_close': False,
                'message': err_msg
            }

        # 4. Если отчёт отправлен успешно, подтверждаем, что номер ушёл из
        #    резерва ЧЗ, и только затем обновляем статус УИП.
        uip = UIP.objects.filter(number=batch_number).first()
        if uip:
            from app_cz.services.reserve_monitor import _confirm_reserve_release

            confirmed, reason = _confirm_reserve_release(uip)
            if not confirmed:
                logger.warning(
                    f"Партия {batch_number}: отчёт отправлен, но регистрация "
                    f"не подтверждена — {reason}"
                )
                return {
                    'has_error': True,
                    'status_close': False,
                    'message': reason,
                }
            if UIP.is_transition_allowed(
                    uip.status, PartyStatusChoices.REGISTERED):
                changed = uip.change_status(
                    PartyStatusChoices.REGISTERED,
                    source='service',
                    note='Отчёт о нанесении отправлен, партия снята с резерва',
                )
                if changed:
                    logger.info(
                        f"Партия {batch_number} переведена в статус REGISTERED."
                    )
                else:
                    logger.info(
                        f"Партия {batch_number} уже находилась в статусе "
                        f"REGISTERED."
                    )
            elif uip.status in (
                    PartyStatusChoices.REGISTERED,
                    PartyStatusChoices.CLOSED,
                    PartyStatusChoices.ARCHIVED,
            ):
                logger.info(
                    f"Партия {batch_number} уже зарегистрирована "
                    f"(статус {uip.status}), статус не меняется."
                )
            else:
                logger.warning(
                    f"Партия {batch_number}: отчёт отправлен, но переход "
                    f"{uip.status} -> REGISTERED недопустим."
                )
        else:
            logger.warning(f"УИП {batch_number} не найден в локальной БД, но отчёт в ЧЗ отправлен успешно.")

        return {
            'has_error': False,
            'status_close': True,
            'message': 'Зарезервированная партия успешно снята с резерва'
        }

    except ValueError as e:
        return {
            'has_error': True,
            'status_close': False,
            'message': str(e)
        }
    except Exception as e:
        logger.exception(f"Критическая ошибка при закрытии партии {batch_number}")
        return {
            'has_error': True,
            'status_close': False,
            'message': f'Внутренняя ошибка: {str(e)}'
        }


def _is_local_format_number(
        product_sku: ProductSKU,
        production_date: date,
        party_number: str,
) -> bool:
    """
    Совпадает ли номер из ЧЗ с нашим локальным форматом для этого SKU.

    Локальный номер строится `build_local_party_number` по GTIN, дате
    производства, артикулу и типу формирования УИП. Если он равен номеру
    из ЧЗ — УИП был зарезервирован вручную (RESERVED_LOCAL), а не
    сгенерирован Честным Знаком.

    Дата производства берётся из УИП/ЧЗ, а при её отсутствии — из сегмента
    даты самого номера (14:20).
    """
    if product_sku is None or not party_number:
        return False

    gtin = product_sku.product.consumer_gtin
    if not gtin:
        return False

    effective_date = production_date
    if effective_date is None and len(party_number) >= 20:
        try:
            effective_date = datetime.strptime(party_number[14:20], '%y%m%d').date()
        except ValueError:
            effective_date = None
    if effective_date is None:
        return False

    local_number = build_local_party_number(
        gtin,
        effective_date,
        article=product_sku.article,
        party='000',
        type_formation_uip=product_sku.type_formation_uip,
    )
    return bool(local_number) and local_number == party_number


def _clear_draft_deleted_desync() -> int:
    """
    Снимает застарелый рассинхрон у `draft`/`deleted`.

    Эти статусы не разбирает `resolve_desync_uips` (они в
    `SKIPPED_STATUSES`), поэтому флаг, поставленный ранее, сам бы не снялся.
    """
    return (
        UIP.objects
        .filter(
            status__in=[
                PartyStatusChoices.DRAFT,
                PartyStatusChoices.DELETED,
            ],
            is_desync=True,
        )
        .update(is_desync=False, updated_at=timezone.now())
    )


def sync_parties_from_cz() -> dict:
    """
    Синхронизирует список зарезервированных партий из ЧЗ с локальной базой.

    - Новый УИП → создаём RESERVED_CZ, ставим reservation_date (первое резервирование).
    - RESERVED_CZ / RESERVED_LOCAL → норма: актуализируем данные, статус не меняем.
    - Любой другой статус при наличии в резерве ЧЗ → РАССИНХРОН: ничего не меняем,
      помечаем is_desync и логируем.
    - Момент синхронизации фиксирует updated_at.
    """
    result = get_all_reserved_parties()

    if result.get('is_error'):
        return {
            'is_error': True,
            'message': result.get('message_error', 'Ошибка получения данных из ЧЗ'),
            'created': 0, 'updated': 0, 'desync': 0, 'skipped': 0, 'total': 0,
        }

    lst_party_info = result.get('lst_party_number_info', [])

    if not lst_party_info:
        # В ЧЗ нет зарезервированных партий → все локальные reserved_*
        # помечаем рассинхроном.
        desync_count = _mark_local_reserved_not_in_cz(set())
        cleared_skipped = _clear_draft_deleted_desync()
        if cleared_skipped:
            logger.info(
                f'Снят устаревший рассинхрон у черновиков/удалённых: '
                f'{cleared_skipped}.'
            )
        return {
            'is_error': False,
            'message': 'В ЧЗ нет зарезервированных партий',
            'created': 0, 'updated': 0, 'desync': desync_count, 'skipped': 0, 'total': 0,
        }

    # Статусы, нормальные для УИП, числящегося в резерве ЧЗ.
    NORMAL_STATUSES = [
        PartyStatusChoices.RESERVED_CZ,
        PartyStatusChoices.RESERVED_LOCAL,
    ]

    created_count = 0
    updated_count = 0
    desync_count = 0
    skipped_count = 0

    try:
        with transaction.atomic():
            for party_info in lst_party_info:
                party_number = party_info.get('partyNumber', '')

                if not party_number:
                    logger.warning(f'Пропущена запись без номера партии: {party_info}')
                    continue

                # === Дата резервирования ===
                created_dt = parse_cz_datetime(party_info.get('createdDateTime'))
                reservation_date = (
                    created_dt.date()
                    if created_dt
                    else None
                )
                if reservation_date is None:
                    logger.warning(
                        f'УИП {party_number}: отсутствует или некорректна дата резервирования '
                        f'(createdDateTime) в ответе ЧЗ.'
                    )

                # === Дата производства — предпочитаем явную из ЧЗ, иначе парсим из номера. ===
                production_date = parse_cz_date(party_info.get('productionDate'))
                if production_date is None and len(party_number) >= 20:
                    try:
                        date_str = party_number[14:20]
                        production_date = datetime.strptime(date_str, '%y%m%d').date()
                    except ValueError:
                        pass

                # === SKU ищем по GTIN (предпочитаем явный из ответа ЧЗ). ===
                gtin = party_info.get('gtin') or (
                    party_number[:14] if len(party_number) >= 14 else None
                )
                product_sku = None
                if gtin:
                    product_sku = find_sku_by_gtin(gtin)
                    if product_sku is None:
                        # Резервный поиск по любой упаковке (не только потребительской).
                        product_sku = ProductSKU.objects.filter(
                            product__packagings__gtin=gtin,
                            is_active=True
                        ).first()

                existing_uip = UIP.objects.filter(number=party_number).first()

                # === УИП НЕ НАЙДЕН — создаём ===
                if existing_uip is None:
                    if product_sku is None:
                        # Создание невозможно: product_sku — обязательное поле (NOT NULL).
                        skipped_count += 1
                        logger.warning(
                            f'УИП {party_number}: не найден активный SKU по GTIN {gtin!r}, '
                            f'создание пропущено.'
                        )
                        continue

                    # Если номер из ЧЗ совпадает с нашим локальным форматом — он был
                    # зарезервирован вручную (RESERVED_LOCAL), иначе сгенерирован ЧЗ.
                    is_local = _is_local_format_number(
                        product_sku, production_date, party_number,
                    )
                    new_status = (
                        PartyStatusChoices.RESERVED_LOCAL
                        if is_local
                        else PartyStatusChoices.RESERVED_CZ
                    )
                    note = (
                        'Создан при синхронизации с ЧЗ (локальный формат)'
                        if is_local
                        else 'Создан при синхронизации с ЧЗ'
                    )

                    uip, was_created = UIP.objects.get_or_create(
                        number=party_number,
                        defaults={
                            'product_sku': product_sku,
                            'status': new_status,
                            'production_date': production_date,
                            'reservation_date': reservation_date,
                            'planned_quantity': party_info.get('expectedQuantity', 0),
                            'is_desync': False,
                            'description': note,
                        },
                    )
                    if not was_created:
                        # Номер создан параллельно (например, накоплением резерва)
                        # — не дублируем, обновит следующий цикл синхронизации.
                        logger.info(
                            f'УИП {party_number} уже создан параллельно — пропуск.'
                        )
                        continue
                    UIPStatusLog.objects.create(
                        uip=uip,
                        from_status=None,
                        to_status=new_status,
                        source='sync',
                        note=note,
                    )
                    created_count += 1
                    logger.info(
                        f'Создан УИП: {party_number} '
                        f'(статус: {new_status}, резерв: {reservation_date})'
                    )
                    continue

                # === УИП НАЙДЕН — обновляем ===
                current_status = existing_uip.status

                if current_status in NORMAL_STATUSES:
                    # Норма: актуализируем данные, статус не меняем, снимаем флаг.
                    existing_uip.product_sku = product_sku or existing_uip.product_sku
                    existing_uip.production_date = production_date or existing_uip.production_date
                    existing_uip.planned_quantity = party_info.get('expectedQuantity', 0)
                    # reservation_date НЕ перезаписываем; заполняем только если он был пуст.
                    if existing_uip.reservation_date is None and reservation_date is not None:
                        existing_uip.reservation_date = reservation_date
                    existing_uip.is_desync = False
                    existing_uip.save()  # updated_at зафиксирует момент синхронизации.
                    logger.info(f'Обновлён УИП: {party_number} (статус: {current_status})')
                elif current_status in (
                        PartyStatusChoices.DRAFT,
                        PartyStatusChoices.DELETED,
                ):
                    # Авторазбор (resolve_desync_uips) эти статусы пропускает,
                    # поэтому рассинхрон для них не ставим — иначе ⚠ висит вечно.
                    logger.debug(
                        f'УИП {party_number} в статусе '
                        f'"{existing_uip.get_status_display()}" числится в резерве ЧЗ — '
                        f'рассинхрон не ставим (статус не разбирается автоматически).'
                    )
                else:
                    # РАССИНХРОН: статус и данные НЕ меняем — только помечаем и логируем.
                    existing_uip.is_desync = True
                    existing_uip.save()
                    desync_count += 1
                    logger.warning(
                        f'РАССИНХРОН: УИП {party_number} имеет статус '
                        f'"{existing_uip.get_status_display()}", но числится '
                        f'зарезервированным в ЧЗ. Требуется проверка администратором.'
                    )

                updated_count += 1

        # === Сверка в обратную сторону: локальные reserved_*, которых НЕТ в ЧЗ.
        # В ЧЗ такой УИП больше не зарезервирован (сгорел/снят не через наш
        # отчёт), но локально всё ещё числится зарезервированным. Помечаем
        # is_desync, статус и данные НЕ меняем — разбирается администратором.
        cz_numbers = {p.get('partyNumber') for p in lst_party_info}
        desync_count += _mark_local_reserved_not_in_cz(cz_numbers)

        # Черновики/удалённые авторазбор пропускает, поэтому застарелый
        # рассинхрон для них только шумит — снимаем.
        cleared_skipped = _clear_draft_deleted_desync()
        if cleared_skipped:
            logger.info(
                f'Снят устаревший рассинхрон у черновиков/удалённых: '
                f'{cleared_skipped}.'
            )

        message = (
            f'Синхронизация завершена. Создано: {created_count}, '
            f'обновлено: {updated_count}'
        )
        if skipped_count:
            message += f', пропущено (не найден SKU): {skipped_count}'
        if desync_count:
            message += f', ⚠ рассинхрон: {desync_count}'
        logger.info(message)

        return {
            'is_error': False,
            'message': message,
            'created': created_count,
            'updated': updated_count,
            'desync': desync_count,
            'skipped': skipped_count,
            'total': len(lst_party_info),
        }

    except Exception as e:
        logger.error(f'Ошибка при синхронизации партий: {e}', exc_info=True)
        return {
            'is_error': True,
            'message': f'Ошибка при сохранении данных: {str(e)}',
            'created': created_count,
            'updated': updated_count,
            'desync': desync_count,
            'skipped': skipped_count,
            'total': len(lst_party_info),
        }


def _collect_uip_codes(uips: list) -> dict:
    """
    Собирает по одному коду DataMatrix из заданий каждого УИП.

    Приоритет — коды, которые завод пометил как нанесённые (APPLIED): у
    больших партий первый по id код может быть ещё «напечатанным», и
    проверка ЧЗ по нему не подтверждает регистрацию.

    :return: {uip_id: code} — по одному коду на УИП.
    """
    codes_by_uip = {}
    applied_rows = (
        CISCode.objects
        .filter(
            production_party__uip__in=uips,
            production_status=ProductionCodeStatusChoices.APPLIED,
        )
        .order_by('production_party__uip_id', 'id')
        .distinct('production_party__uip_id')
        .values_list('production_party__uip_id', 'code')
    )
    for uip_id, code in applied_rows:
        # Ключ — строка: id из БД (uuid.UUID) и id только что созданного
        # объекта (uuid_utils.UUID) не равны друг другу, хотя строка одна.
        codes_by_uip.setdefault(str(uip_id), code)

    missing = [uip for uip in uips if str(uip.id) not in codes_by_uip]
    if missing:
        fallback_rows = (
            CISCode.objects
            .filter(production_party__uip__in=missing)
            .order_by('production_party__uip_id', 'id')
            .distinct('production_party__uip_id')
            .values_list('production_party__uip_id', 'code')
        )
        for uip_id, code in fallback_rows:
            codes_by_uip.setdefault(str(uip_id), code)

    # Код, которым уже отправляли отчёт (в т.ч. из общего резерва), имеет
    # приоритет: именно его статус в ЧЗ подтверждает регистрацию.
    for uip in uips:
        if uip.registration_code:
            codes_by_uip[str(uip.id)] = uip.registration_code
    return codes_by_uip


def _register_uips_with_applied_codes(uips: list) -> tuple[list, list]:
    """
    Определяет по кодам в ЧЗ, какие зарезервированные УИП были нанесены.

    Для каждого УИП берётся один код из его заданий, все коды проверяются
    ОДНИМ пакетным запросом. Код со статусом APPLIED/INTRODUCED означает,
    что УИП зарегистрирован (ушёл из резерва).

    :return: (зарегистрированные UIP, оставшиеся без нанесённых кодов UIP).
    """
    from app_cz.services.code_status import (
        CISCodesStatusChoices,
        get_cises_statuses,
        map_cz_status,
    )

    codes_by_uip = _collect_uip_codes(uips)
    if not codes_by_uip:
        return [], list(uips)

    # Группируем коды по товарной группе (pg — параметр /cises/info).
    uip_by_id = {str(uip.id): uip for uip in uips}
    codes_by_group: dict = {}
    for uip_id, code in codes_by_uip.items():
        uip = uip_by_id.get(uip_id)
        if not uip or not uip.product_sku:
            continue
        group = uip.product_sku.product.group
        codes_by_group.setdefault(group, []).append(code)

    applied_codes = set()
    applied_statuses = {
        CISCodesStatusChoices.APPLIED,
        CISCodesStatusChoices.INTRODUCED_INTO_CIRCULATION,
    }
    for group, codes in codes_by_group.items():
        for code, raw_status in get_cises_statuses(codes, group).items():
            if map_cz_status(raw_status) in applied_statuses:
                applied_codes.add(code)

    registered = []
    not_registered = []
    for uip in uips:
        code = codes_by_uip.get(str(uip.id))
        if code in applied_codes:
            registered.append(uip)
        else:
            not_registered.append(uip)
    return registered, not_registered


def _mark_local_reserved_not_in_cz(cz_numbers: set) -> int:
    """
    Обрабатывает локальные УИП в статусах reserved_cz/reserved_local,
    которых нет в списке зарезервированных партий ЧЗ.

    Для каждого такого УИП берётся код из его задания и пакетно проверяется
    в ЧЗ:
    * код APPLIED/INTRODUCED → УИП был зарегистрирован → статус REGISTERED;
    * иначе → is_desync=True (разбирается администратором).

    УИП, которые есть в ЧЗ, флаг is_desync снимается.

    :param cz_numbers: множество номеров партий, зарезервированных в ЧЗ.
    :return: количество обработанных (зарегистрированных + рассинхрон) УИП.
    """
    reserved_statuses = [
        PartyStatusChoices.RESERVED_CZ,
        PartyStatusChoices.RESERVED_LOCAL,
    ]

    # 1. Локальные reserved_*, которых нет в ЧЗ.
    stale = list(
        UIP.objects.filter(
            status__in=reserved_statuses,
        )
        .exclude(number__in=cz_numbers)
        .select_related('product_sku__product')
    )
    marked = 0
    if stale:
        registered, not_registered = _register_uips_with_applied_codes(stale)
        for uip in registered:
            uip.change_status(
                PartyStatusChoices.REGISTERED,
                source='sync',
                note='УИП зарегистрирован: код нанесён/введён в оборот в ЧЗ',
            )
            if uip.is_desync:
                uip.is_desync = False
                uip.save(update_fields=['is_desync', 'updated_at'])
            marked += 1

        not_registered_ids = [uip.id for uip in not_registered]
        if not_registered_ids:
            UIP.objects.filter(
                id__in=not_registered_ids, is_desync=False
            ).update(is_desync=True, updated_at=timezone.now())
            marked += len(not_registered_ids)

        logger.warning(
            f'РАССИНХРОН: локальных зарезервированных УИП нет в резерве ЧЗ — '
            f'зарегистрировано по кодам: {len(registered)}, '
            f'помечено is_desync: {len(not_registered_ids)}.'
        )

    # 2. Локальные reserved_*, которые есть в ЧЗ → снимаем флаг.
    UIP.objects.filter(
        status__in=reserved_statuses,
        is_desync=True,
        number__in=cz_numbers,
    ).update(is_desync=False, updated_at=timezone.now())

    return marked


def _restore_burned_uip(
        uip: UIP,
        target_status: str,
        source: str,
        note: str,
) -> bool:
    """
    Возвращает «сгоревший» УИП (DELETED) в резерв после повторного
    резервирования в ЧЗ: обновляет дату резервирования и статус.

    :return: True, если УИП был восстановлен.
    """
    if uip.status != PartyStatusChoices.DELETED:
        return False

    if target_status not in (
            PartyStatusChoices.RESERVED_CZ,
            PartyStatusChoices.RESERVED_LOCAL,
    ):
        target_status = PartyStatusChoices.RESERVED_LOCAL

    with transaction.atomic():
        uip.reservation_date = timezone.now().date()
        uip.is_desync = False
        uip.save(update_fields=['reservation_date', 'is_desync', 'updated_at'])
        uip.change_status(target_status, source=source, note=note)

    logger.info(
        f'Повторно зарезервирован сгоревший УИП {uip.number} '
        f'(статус: {target_status})'
    )
    return True


def restore_burned_uips(
        party_numbers: list[str],
        target_status: str = None,
        source: str = 'api',
) -> list[str]:
    """
    Возвращает сгоревшие УИП (DELETED) в резерв по списку номеров.

    Вызывается после успешного резервирования номеров в ЧЗ, когда по УИП
    поступил внешний запрос на использование, а он был удалён по истечении
    30 дней без регистрации. Тот же номер уже повторно зарезервирован в ЧЗ.

    :return: Список номеров восстановленных УИП.
    """
    if not party_numbers:
        return []

    target = _reserved_target_status(target_status)
    restored = []
    for uip in UIP.objects.filter(
        number__in=party_numbers,
        status=PartyStatusChoices.DELETED,
    ):
        if _restore_burned_uip(
            uip,
            target,
            source=source,
            note=(
                'Повторное резервирование сгоревшего УИП '
                'по запросу на использование'
            ),
        ):
            restored.append(uip.number)
    return restored


def _reservation_burned(uip: UIP) -> bool:
    """Истёк ли срок резерва УИП (30 дней с даты резервирования)."""
    from app_cz.services.reserve_monitor import is_uip_burned

    return is_uip_burned(uip)


def _reserve_existing_uip(
        uip: UIP,
        article: str,
        production_date: date,
        target_status: str = None,
) -> dict:
    """
    Резервирует в ЧЗ уже существующий УИП по запросу (задание или ручной).

    Для черновика это первичное резервирование, для сгоревшего
    `reserved_*` — повторное. Без запроса такие УИП не трогаем.
    """
    try:
        product_sku = ProductSKU.objects.get(article=article)
    except ObjectDoesNotExist:
        logger.error(f'Отсутствует продукт указанный в запросе: {article}')
        return {
            'is_error': True,
            'message': 'Проверьте артикул продукта или наличие продукта в базе СУП.'
        }

    reserve_result = reserve_parties_honest_sign(
        product_group=product_sku.product.group,
        party_numbers=[uip.number],
    )
    if reserve_result.get('is_error'):
        return {
            'is_error': True,
            'message': _reservation_error_message(
                reserve_result,
                f'Не удалось зарезервировать УИП {uip.number} по запросу',
            ),
        }

    target = _reserved_target_status(target_status)

    note = (
        'Резервирование по запросу: черновик зарезервирован в ЧЗ'
        if uip.status == PartyStatusChoices.DRAFT
        else 'Повторное резервирование по запросу: сгоревший номер зарезервирован в ЧЗ'
    )
    today = timezone.now().date()

    with transaction.atomic():
        uip.product_sku = product_sku
        if production_date:
            uip.production_date = production_date
        uip.reservation_date = today
        uip.is_desync = False
        uip.save(update_fields=[
            'product_sku', 'production_date', 'reservation_date',
            'is_desync', 'updated_at',
        ])
        changed = uip.change_status(target, source='api', note=note)
        if not changed:
            # Статус уже reserved_*; фиксируем сам факт резервирования.
            UIPStatusLog.objects.create(
                uip=uip,
                from_status=uip.status,
                to_status=uip.status,
                source='api',
                note=note,
            )

    return {
        'is_error': False,
        'uuid_uip': str(uip.id),
        'uuid_task': str(uuid7()),
        'reservation_date': uip.reservation_date,
        'status': str(target),
        'number': uip.number,
        'message': f'УИП {uip.number} зарезервирован в ЧЗ по запросу',
    }


def _re_reserve_burned_uip(
        uip: UIP,
        article: str,
        production_date: date,
        target_status: str = None,
) -> dict:
    """
    Повторно резервирует сгоревший УИП тем же номером в Честном Знаке.

    Вызывается, когда по «сгоревшему» УИП (DELETED после 30 дней без
    регистрации) поступил внешний запрос на использование. Тот же номер
    снова резервируется в ЧЗ, обновляется дата резервирования, статус
    возвращается в reserved_*.
    """
    try:
        product_sku = ProductSKU.objects.get(article=article)
    except ObjectDoesNotExist:
        logger.error(f'Отсутствует продукт указанный в запросе: {article}')
        return {
            'is_error': True,
            'message': 'Проверьте артикул продукта или наличие продукта в базе СУП.'
        }

    reserve_result = reserve_parties_honest_sign(
        product_group=product_sku.product.group,
        party_numbers=[uip.number],
    )
    if reserve_result.get('is_error'):
        return {
            'is_error': True,
            'message': _reservation_error_message(
                reserve_result,
                f'Не удалось повторно зарезервировать сгоревший УИП '
                f'{uip.number}',
            ),
        }

    target = _reserved_target_status(target_status)

    with transaction.atomic():
        uip.product_sku = product_sku
        if production_date:
            uip.production_date = production_date
        uip.save(update_fields=[
            'product_sku', 'production_date', 'updated_at',
        ])
        _restore_burned_uip(
            uip,
            target,
            source='api',
            note=(
                'Повторное резервирование сгоревшего УИП '
                'по запросу на использование'
            ),
        )

    return {
        'is_error': False,
        'uuid_uip': str(uip.id),
        'uuid_task': str(uuid7()),
        'reservation_date': uip.reservation_date,
        'status': str(target),
        'number': uip.number,
        'message': f'Сгоревший УИП {uip.number} повторно зарезервирован в ЧЗ',
    }


def _generate_local_uip(
        article: str,
        gtin: str,
        production_date: date,
        is_external_service: bool,
        party: str = None,
        target_status: str = None,
        skip_cz: bool = None,
        type_formation_uip: int = TypeFormationUIP.general.value,
        force_reserve: bool = False,
) -> dict:
    """
    Создаёт УИП в локальном согласованном формате И резервирует его в ЧЗ.

    Собственный источник Номера партии: (GTIN + дата + артикул + нули),
    но резервирование всё равно проходит на стороне Честного Знака.

    :param is_external_service: Возвращать номер без ошибки, если УИП уже существует.
    :param target_status: Переопределить статус создаваемого УИП.
                          Если None: DRAFT при skip_cz, иначе RESERVED_LOCAL.
    :param skip_cz: Если True — НЕ резервировать в ЧЗ (черновик для тестов).
                    Если None — берётся из настройки UIP_DRAFT_MODE.
    :param force_reserve: Обязательный резерв по сроку годности/дате
                          производства (41–45 — всегда, ≤40 — с 01.03.2027).
                          Игнорирует режим черновиков.
    """
    if skip_cz is None:
        skip_cz = uip_draft_mode()

    # 41–45 дней резервируются всегда, ≤40 — с 01.03.2027: черновик в этих
    # случаях не создаём, даже если включён режим черновиков или передан
    # skip_cz=True.
    if force_reserve:
        skip_cz = False
        if target_status == PartyStatusChoices.DRAFT:
            target_status = None

    number = build_local_party_number(
        gtin,
        production_date,
        party=party,
        article=article,
        type_formation_uip=type_formation_uip
    )

    if not number:
        if type_formation_uip in (
                TypeFormationUIP.natura_01.value,
                TypeFormationUIP.natura_02.value,
        ):
            message = (
                'Не удалось сформировать УИП: номер партии должен состоять '
                'из 5–8 цифр (допускается буква g в конце), итоговый номер — '
                'ровно 32 символа.'
            )
        else:
            message = (
                f'Не удалось сформировать УИП. '
                f'Тип формирования {type_formation_uip}'
            )
        return {'is_error': True, 'message': message}

    # Определяем целевой статус.
    if target_status is None:
        target_status = (
            PartyStatusChoices.DRAFT
            if skip_cz else PartyStatusChoices.RESERVED_LOCAL
        )

    if target_status not in UIP.INITIAL_STATUSES:
        return {
            'is_error': True,
            'message': (
                f'Недопустимый начальный статус: {target_status}. '
                f'Новый УИП создаётся только в статусе draft, '
                f'reserved_cz или reserved_local.'
            )
        }

    # 1. Проверка на дубликат в локальной БД.
    existing_uip = UIP.objects.filter(number=number).first()
    if existing_uip is not None:
        # Повторное резервирование «сгоревшего» УИП по запросу на использование:
        # УИП был удалён после 30 дней без регистрации, но по нему снова пришёл
        # запрос — резервируем тот же номер в ЧЗ заново.
        if (
                existing_uip.status == PartyStatusChoices.DELETED
                and not skip_cz
        ):
            return _re_reserve_burned_uip(
                existing_uip,
                article,
                production_date,
                target_status,
            )

        # Черновик или сгоревший reserved_* резервируем только по запросу
        # (задание/ручной вызов с skip_cz=False), автоматически — нет.
        if not skip_cz and (
            existing_uip.status == PartyStatusChoices.DRAFT
            or (
                existing_uip.status in (
                    PartyStatusChoices.RESERVED_CZ,
                    PartyStatusChoices.RESERVED_LOCAL,
                )
                and _reservation_burned(existing_uip)
            )
        ):
            return _reserve_existing_uip(
                existing_uip,
                article,
                production_date,
                target_status,
            )

        return {
            'is_error': not is_external_service,
            'uuid_uip': str(existing_uip.id),
            'uuid_task': str(uuid7()),
            'reservation_date': existing_uip.reservation_date,
            'status': str(existing_uip.status),
            'number': number,
            'message': f'УИП с номером {number} уже существует.'
        }

    logger.info(
        f'УИП с номером {number} не найден в локальной базе. '
        f'Будет произведена попытка генерации'
    )

    # Получить продукт по его артикулу.
    try:
        product_sku = ProductSKU.objects.get(article=article)
    except ObjectDoesNotExist:
        logger.error(f'Отсутствует продукт указанный в запросе: {article}')
        return {
            'is_error': True,
            'message': f'Проверьте артикул продукта или наличие продукта в базе СУП.'
        }

    # 2. Резервируем сформированный номер в Честном Знаке.
    if not skip_cz:
        reserve_result = reserve_parties_honest_sign(
            product_group=product_sku.product.group,
            party_numbers=[number],
        )
        if reserve_result.get('is_error'):
            return {
                'is_error': True,
                'message': _reservation_error_message(
                    reserve_result,
                    'ЧЗ отклонил резервирование номера',
                ),
            }

    # 3. Сохраняем УИП локально.
    source = 'test' if skip_cz else 'manual_local'
    note = (
        'Черновой УИП для тестирования (без резервирования в ЧЗ)'
        if skip_cz
        else 'Сгенерирован вручную (локальный формат), зарезервирован в ЧЗ'
    )

    try:
        with transaction.atomic():
            uip = UIP.objects.create(
                product_sku=product_sku,
                number=number,
                status=target_status,
                production_date=production_date,
                # Для черновика даты резервирования нет.
                reservation_date=(
                    None
                    if skip_cz
                    else timezone.now().date()
                ),
                description=note,
            )
            UIPStatusLog.objects.create(
                uip=uip,
                from_status=None,
                to_status=target_status,
                source=source,
                note=note,
            )
        logger.info(f'Создан УИП: {number} (статус: {target_status}, skip_cz: {skip_cz})')
        return {
            'is_error': False,
            'uuid_uip': str(uip.id),
            'uuid_task': str(uuid7()),
            'reservation_date': uip.reservation_date,
            'number': number,
            'status': str(target_status),
            'message': f'УИП создан: {number} (статус: {target_status})',
        }
    except Exception as e:
        logger.error(f'Ошибка сохранения УИП: {e}', exc_info=True)
        return {'is_error': True, 'message': f'Ошибка сохранения УИП: {str(e)}'}


def _generate_cz_uip(
        sku: ProductSKU,
        gtin: str,
        production_date: date,
) -> dict:
    """Генерирует УИП через Честный Знак (статус RESERVED_CZ)."""
    party_info = [{
        'gtin': gtin,
        # TrueAPI ожидает полный ISO 8601 datetime (а не только дату):
        # «2026-10-02T00:00:00.000Z». Формат как в «Молвест.Маркировка».
        'productionDate': production_date.strftime('%Y-%m-%dT%H:%M:%S.000Z'),
        'count': 1,
    }]

    result = generate_party_numbers(
        party_info_list=party_info,
        product_group=sku.product.group,
    )

    if result.get('is_error'):
        return {
            'is_error': True,
            'message': result.get('message_error', 'Ошибка генерации в ЧЗ.')
        }

    lst = result.get('lst_party_number_info', [])
    if not lst:
        return {
            'is_error': True,
            'message': 'ЧЗ не вернул номера партий.'
        }

    created = []
    uip = None
    try:
        with transaction.atomic():
            for info in lst:
                number = info.get('partyNumber', '')
                if not number:
                    continue

                # Дата резервирования — из ответа ЧЗ (createdDateTime).
                created_dt = parse_cz_datetime(info.get('createdDateTime'))
                reservation_date = created_dt.date() if created_dt else timezone.now().date()

                existing_uip = UIP.objects.filter(number=number).first()

                if existing_uip is None:
                    # === Создаём новый УИП + лог установки начального статуса. ===
                    uip = UIP.objects.create(
                        number=number,
                        product_sku=sku,
                        status=PartyStatusChoices.RESERVED_CZ,
                        production_date=production_date,
                        reservation_date=reservation_date,
                        description='Сгенерирован вручную через Честный Знак',
                    )
                    UIPStatusLog.objects.create(
                        uip=uip,
                        from_status=None,
                        to_status=PartyStatusChoices.RESERVED_CZ,
                        source='manual_cz',
                        note='Сгенерирован вручную через Честный Знак',
                    )
                else:
                    # === Обновляем существующий. ===
                    uip = existing_uip
                    if not UIP.is_transition_allowed(
                            existing_uip.status,
                            PartyStatusChoices.RESERVED_CZ,
                    ):
                        logger.warning(
                            f'УИП {number} уже в статусе '
                            f'{existing_uip.status}; генерация через ЧЗ '
                            f'не меняет статус.'
                        )
                        created.append(number)
                        continue

                    existing_uip.product_sku = sku
                    existing_uip.production_date = production_date
                    # reservation_date не перезаписываем, заполняем только если пуст.
                    if existing_uip.reservation_date is None:
                        existing_uip.reservation_date = reservation_date
                    existing_uip.description = 'Сгенерирован вручную через Честный Знак'
                    existing_uip.save()
                    # Смена статуса через единый метод.
                    existing_uip.change_status(
                        PartyStatusChoices.RESERVED_CZ,
                        source='manual_cz',
                        note='Повторная генерация через Честный Знак',
                    )

                created.append(number)

        if not created:
            return {
                'is_error': True,
                'message': 'Не удалось сохранить полученные номера.'
            }

        logger.info(f'Создано УИП через ЧЗ: {len(created)} шт.')
        return {
            'is_error': False,
            'number': (
                created[0]
                if len(created) == 1
                else ', '.join(created),
            ),
            'uuid_uip': str(uip.id) if uip else None,
            'uuid_task': str(uuid7()),
            'message': f'Сгенерировано УИП через ЧЗ: {len(created)} шт.',
        }
    except Exception as e:
        logger.error(f'Ошибка сохранения УИП из ЧЗ: {e}', exc_info=True)
        return {
            'is_error': True,
            'message': f'Ошибка сохранения: {str(e)}'
        }


def reserve_manual_uip(
        product_sku: ProductSKU,
        production_date: date,
        serial_part: str,
) -> dict:
    """
    Ручной ввод УИП: номер собирается из GTIN(14) + дата ГГММДД(6) + серийная
    часть и резервируется в Честном Знаке как локальный.

    Требования к номеру:
    * серийная часть — 1-12 символов: цифры, латиница и / . , -;
    * итоговый номер — ровно 32 символа.

    :param product_sku: продукт (источник GTIN и товарной группы).
    :param production_date: дата производства.
    :param serial_part: серийная часть, введённая вручную.
    """
    import re as _re

    serial_part = (serial_part or '').strip()

    if not _re.fullmatch(r'[A-Za-z0-9/.,\-]{1,12}', serial_part):
        return {
            'is_error': True,
            'message': (
                'Серийная часть должна состоять из 1-12 символов: '
                'цифры, латинские буквы и / . , -'
            ),
        }

    gtin = product_sku.product.consumer_gtin
    if not gtin:
        return {
            'is_error': True,
            'message': 'У продукта не указан GTIN потребительской упаковки.',
        }

    number = f'{gtin}{production_date.strftime("%y%m%d")}{serial_part}'
    if len(number) != 32:
        return {
            'is_error': True,
            'message': f'Номер УИП должен быть длиной 32 символа (получено {len(number)}).',
        }

    existing_uip = UIP.objects.filter(number=number).first()
    if existing_uip is not None:
        return {
            'is_error': True,
            'message': f'УИП с номером {number} уже существует.',
        }

    # Резервируем номер в ЧЗ как «свой» (локальный).
    reserve_result = reserve_parties_honest_sign(
        product_group=product_sku.product.group,
        party_numbers=[number],
    )
    if reserve_result.get('is_error'):
        return {
            'is_error': True,
            'message': _reservation_error_message(
                reserve_result,
                'ЧЗ отклонил резервирование номера',
            ),
        }

    note = 'Зарезервирован вручную (номер введён вручную), зарезервирован в ЧЗ'
    try:
        with transaction.atomic():
            uip = UIP.objects.create(
                product_sku=product_sku,
                number=number,
                status=PartyStatusChoices.RESERVED_LOCAL,
                production_date=production_date,
                reservation_date=timezone.now().date(),
                description=note,
            )
            UIPStatusLog.objects.create(
                uip=uip,
                from_status=None,
                to_status=PartyStatusChoices.RESERVED_LOCAL,
                source='manual_local',
                note=note,
            )
        logger.info(f'Создан УИП (ручной ввод): {number}')
        return {
            'is_error': False,
            'uuid_uip': str(uip.id),
            'uuid_task': str(uuid7()),
            'reservation_date': uip.reservation_date,
            'number': number,
            'status': str(PartyStatusChoices.RESERVED_LOCAL),
            'message': f'УИП создан: {number} (статус: {PartyStatusChoices.RESERVED_LOCAL})',
        }
    except Exception as e:
        logger.error(f'Ошибка сохранения УИП (ручной ввод): {e}', exc_info=True)
        return {'is_error': True, 'message': f'Ошибка сохранения УИП: {str(e)}'}


def generate_uip(
        product_sku: ProductSKU,
        production_date: date,
        mode: str,
        party: str = '000',
        is_external_service: bool = False,
        target_status: str = None,
        skip_cz: bool = None,
        type_formation_uip: int = None,
) -> dict:
    """
    Точка входа генерации УИП внутри сервиса.
    :param product_sku: Артикул продукта.
    :param production_date: Дата маркировки (производства).
    :param mode: 'local' — локальный согласованный формат, 'cz' — через Честный Знак.
    :param party: Номер партии.
    :param is_external_service: Запрос УИП из внешней системы.
    :param target_status: Переопределить статус создаваемого УИП.
    :param skip_cz: Не взаимодействовать с ЧЗ (черновик, только для local).
                    None — берётся из настройки UIP_DRAFT_MODE.
    :param type_formation_uip: Явный тип формирования УИП для этого запроса.
        None — используется тип SKU (штатное поведение). Переопределение
        не меняет `ProductSKU.type_formation_uip` и не синхронизирует тип.
    """

    if not product_sku:
        logger.error(
            f"Критическая ошибка. Отсутствует запрошенный продукт: {product_sku}",
            exc_info=True
        )
        return {
            'is_error': True,
            'message': 'Продукт не найден или неактивен.'
        }

    article = product_sku.article
    gtin = product_sku.product.consumer_gtin
    effective_type = (
        product_sku.type_formation_uip
        if type_formation_uip is None
        else type_formation_uip
    )

    if mode == 'local':
        return _generate_local_uip(
            article, gtin, production_date,
            is_external_service, party, target_status, skip_cz,
            effective_type,
            force_reserve=should_reserve_in_cz(
                product_sku, production_date,
            ),
        )
    if mode == 'cz':
        if skip_cz:
            return {
                'is_error': True,
                'message': 'Черновая генерация (skip_cz) доступна только в режиме local.'
            }
        return _generate_cz_uip(product_sku, gtin, production_date)

    return {
        'is_error': True,
        'message': 'Неизвестный режим генерации.'
    }
