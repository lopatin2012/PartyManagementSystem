# app_factory\models.py

from django.conf import settings
from django.db import models
from django.core.validators import RegexValidator

from app_factory.gtin import validate_gtin

from app_helper.models import UUIDModel
from app_factory.gtin import normalize_gtin


# ==========================================
# Справочники и Константы
# ==========================================
PRODUCT_GROUP_CZ_IDS = {
    'null': 0,
    'milk': 8,
    'bio': 17,
}


class ProductGroupChoices(models.TextChoices):
    """Товарная группа"""
    NOT_SELECTED = 'null', 'Товарная группа не выбрана'
    MILK = 'milk', 'Молочная продукция'
    BIO = 'bio', 'Специализированная пищевая продукция и БАД к пище'

    @classmethod
    def ch_group_id(cls, group_value):
        return PRODUCT_GROUP_CZ_IDS.get(group_value, 0)


class PackagingLevelChoices(models.IntegerChoices):
    """Уровни упаковки для агрегации в Честном ЗНАКе"""
    UNIT = 1, 'Потребительская (Штука)'
    GROUP = 2, 'Групповая (Коробка/Блок)'
    TRANSPORT = 3, 'Транспортная (Паллет)'


class TypeFormationUIP(models.IntegerChoices):
    """Тип формата УИПа"""
    general = 1, 'Обычный'
        # GTIN(14) + дата ГГММДД(6) + артикул(5) + добивка нулями до 32.'
        # Пример: 04601751029980260724143620000000'
    party_beginning = 2, 'Обычный + партия в начале'
        # Пример: 04601751029980260724143629990000'
    party_end = 3, 'Обычный + партия в конце' # До 3-х символов. 999
        # Пример: 04601751029980260724143620000999'
    natura = 4, 'НатураПРО'
        # Партия вводится вручную: 26(год) + 19(неделя) + 5(день недели) + 20(партия за день)
        # Пример: 046017510299802607240000-2619520
    natura_auto = 5, 'НатураПРО (авто)'
        # Партия формируется автоматически из даты производства:
        # ГГ + ISO-неделя(2) + день недели(1) + «00» (партия за день не передаётся).
        # Год и неделя берутся из ISO-календаря (ГОСТ/ISO 8601): на стыке года
        # неделя может принадлежать соседнему году.
        # Пример: 046017510299802607240000-2630500
    natura_01 = 6, 'НатураПРО (01)'
        # Как «НатураПРО», но партия вводится от 5 до 8 цифр (можно с буквой g
        # в конце); в УИП входят первые 5 цифр, а последние 2 символа номера
        # партии фиксированы как «01».
        # Пример: 046017510299802607240000-2635701
    natura_02 = 7, 'НатураПРО (02)'
        # Как «НатураПРО», но партия вводится от 5 до 8 цифр (можно с буквой g
        # в конце); в УИП входят первые 5 цифр, а последние 2 символа номера
        # партии фиксированы как «02».
        # Пример: 046017510299802607240000-2635702


class StateConditionChoices(models.TextChoices):
    """Состояние товара"""
    NOT_READY_ORDER_KM = 'not_ready_order_km', 'Не готов к заказу КМ'
    READY_ORDER_KM = 'ready_order_km', 'Готов к заказу КМ'
    READY_COMMERCIALIZATION = 'ready_commercialization', 'Готов к вводу в оборот'


class CardStateChoices(models.TextChoices):
    """Состояние карточки в ЧЗ"""
    DRAFT = 'draft', 'Черновик'
    ON_MODERATION = 'on_moderation', 'На модерации'
    REQUIRES_MODERATION = 'requires_moderation', 'Требует модерацию'
    AWAITING_SIGNATURE = 'awaiting_signature', 'Ожидает подписания'
    PUBLISHED = 'published', 'Опубликована'
    IN_ARCHIVE = 'in_archive', 'В архиве'
    REQUIRES_PROCESSING = 'requires_processing', 'Требует обработки'


class ProductionBatchChoices(models.TextChoices):
    """Статусы производственной партии"""
    DRAFT = 'draft', 'Черновик'
    IN_PROGRESS = 'in_progress', 'В производстве'
    COMPLETED = 'completed', 'Завершен'
    CANCELLED = 'cancelled', 'Отменен'


class Factory(UUIDModel):
    """Завод."""
    name = models.CharField(max_length=50, unique=True, verbose_name='Наименование')
    photo = models.ImageField(
        blank=True, null=True,
        upload_to='factory_image',
        verbose_name='Фотография'
    )
    ip_address = models.GenericIPAddressField(
        blank=True, null=True,
        verbose_name='ip-адрес локального приложения',
        help_text='Локально приложение должно поддерживать необходимые методы'
    )
    port_address = models.IntegerField(
        blank=True, null=True,
        verbose_name='порт-адрес локального приложения',
        help_text='Локально приложение должно поддерживать необходимые методы'
    )
    is_active = models.BooleanField(default=True, verbose_name='Действующий')

    # Состояние синхронизации заданий с внешним сервисом «Молвест.Маркировка».
    # Метка хранится PER-ЗАВОД и двигается только при УСПЕШНОЙ выгрузке —
    # недоступность одного завода не пропускает его окно изменений.
    external_sync_changed_since = models.DateTimeField(
        null=True, blank=True,
        verbose_name='Метка синхронизации заданий',
        help_text='Задания, изменённые после этого момента, выгружаются при следующей синхронизации'
    )
    external_sync_success_at = models.DateTimeField(
        null=True, blank=True,
        verbose_name='Последняя успешная синхронизация заданий'
    )
    external_sync_error = models.TextField(
        blank=True, default='',
        verbose_name='Последняя ошибка синхронизации заданий'
    )

    class Meta:
        verbose_name = "Завод"
        verbose_name_plural = "1. Заводы"
        ordering = ('-id',)

    def __str__(self) -> str:
        return self.name


class Workshop(UUIDModel):
    """Цеха"""
    factory = models.ForeignKey(to=Factory, on_delete=models.CASCADE, verbose_name='Завод')
    name = models.CharField(max_length=50, verbose_name='Наименование')
    photo = models.ImageField(
        blank=True, null=True,
        upload_to='workshop_image',
        verbose_name='Фотография'
    )
    is_active = models.BooleanField(default=True, verbose_name='Действующий')

    class Meta:
        verbose_name = "Цех"
        verbose_name_plural = "2. Цеха"
        ordering = ('-id',)
        constraints = [
            models.UniqueConstraint(fields=['factory', 'name'], name='unique_workshop_per_factory')
        ]

    def __str__(self) -> str:
        return f'{self.name} ({self.factory.name})'


class Line(UUIDModel):
    """Линия"""
    workshop = models.ForeignKey(to=Workshop, on_delete=models.CASCADE, verbose_name='Цех')
    name = models.CharField(max_length=50, verbose_name='Наименование')
    photo = models.ImageField(
        blank=True, null=True,
        upload_to='line_image',
        verbose_name='Фотография'
    )
    is_active = models.BooleanField(default=True, verbose_name='Действующая')

    class Meta:
        verbose_name = "Линия"
        verbose_name_plural = "3. Линии"
        ordering = ('-id',)
        constraints = [
            models.UniqueConstraint(fields=['workshop', 'name'], name='unique_line_per_workshop')
        ]

    def __str__(self) -> str:
        return f'{self.name} ({self.workshop.name})'

# ==========================================
# Продукция и Упаковки
# ==========================================
class Product(UUIDModel):
    """Логическая сущность товара (без привязки к конкретному GTIN)"""
    group = models.CharField(
        max_length=50, choices=ProductGroupChoices.choices, verbose_name='Товарная группа продукта'
    )
    name = models.CharField(max_length=255, verbose_name='Наименование')
    shelf_life_in_days = models.IntegerField(verbose_name='Срок годности в днях')
    shelf_life_in_minutes = models.IntegerField(default=0, verbose_name='Срок годности в минутах')
    item_condition = models.CharField(
        max_length=50, choices=StateConditionChoices.choices, verbose_name='Состояние товара'
    )
    card_status = models.CharField(
        max_length=50, choices=CardStateChoices.choices, verbose_name='Состояние карточки'
    )
    national_product = models.ForeignKey(
        'NationalCatalogProduct',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='local_products',
        verbose_name='Товар из Национального каталога',
        help_text='Связь с товаром из НК (если создан из Национального каталога)',
    )
    is_active = models.BooleanField(default=True, verbose_name='Активен')

    class Meta:
        verbose_name = 'Продукт'
        verbose_name_plural = '4. Продукты'
        ordering = ('group', 'name')

    def __str__(self):
        product_name = (
            f"{self.name[:20]}..."
            if len(self.name) > 20
            else self.name
        )
        return f'{product_name}'

    @property
    def is_set(self) -> bool:
        """Является ли продукт набором/комплектом по карточке НК."""
        if not self.national_product_id:
            return False
        raw_data = self.national_product.raw_data or {}
        return bool(raw_data.get('is_set') or raw_data.get('is_kit'))

    @property
    def set_gtin(self) -> str | None:
        """
        GTIN набора/комплекта из карточки НК.

        У набора это собственный идентификатор товара, а не потребительская
        упаковка. Приводим 13-значный GTIN к 14-значному формату.
        """
        if not self.is_set or not self.national_product_id:
            return None
        gtin = normalize_gtin(self.national_product.gtin)
        if not gtin:
            raw_data = self.national_product.raw_data or {}
            gtin = normalize_gtin(raw_data.get('gtin'))
        return gtin or None

    @property
    def consumer_gtin(self):
        """
        GTIN для формирования УИП и заказа кодов.

        У набора — собственный GTIN набора из НК (потребительской упаковки
        у набора нет). У обычного продукта — GTIN потребительской упаковки
        (уровень 1). Перебираем prefetch-кэш, чтобы не делать запрос на
        каждый вызов в списках.
        """
        if self.is_set:
            gtin = self.set_gtin
            if gtin:
                return gtin
        packaging = next(
            (
                item for item in self.packagings.all()
                if item.level == PackagingLevelChoices.UNIT
            ),
            None,
        )
        return packaging.gtin if packaging else None


class ProductPackaging(UUIDModel):
    """Физическая упаковка продукта с собственным GTIN (для агрегации)"""
    product = models.ForeignKey(
        Product,
        on_delete=models.PROTECT,
        related_name='packagings',
        verbose_name='Продукт'
    )
    level = models.PositiveSmallIntegerField(
        choices=PackagingLevelChoices.choices,
        verbose_name='Уровень упаковки'
    )
    gtin = models.CharField(
        max_length=14,
        blank=False, null=False,
        unique=True,
        validators=[
            RegexValidator(
                regex=r'^\d{14}$',
                message='GTIN должен состоять ровно из 14 цифр',
            ),
            validate_gtin,
        ],
        verbose_name='GTIN',
        help_text='14-значный номер GTIN для данной упаковки'
    )
    quantity_inside = models.PositiveIntegerField(
        verbose_name='Количество в упаковке',
        help_text='Сколько штук (или коробок) помещается в эту упаковку. Для штуки = 1.'
    )
    code_storage_period_in_days = models.IntegerField(
        default=60, verbose_name='Срок хранения кодов в днях'
    )
    code_tnved = models.CharField(
        blank=True, null=True,
        max_length=50,
        verbose_name='Код ТНВЭД', help_text='Ветеринарный номер'
    )
    is_active = models.BooleanField(default=True, verbose_name='Активна')

    class Meta:
        verbose_name = 'Упаковка продукта (GTIN)'
        verbose_name_plural = '5. Упаковки продукта (GTIN)'
        ordering = ('product', 'level')
        # ВАЖНО: у одного продукта может быть несколько упаковок ОДНОГО уровня
        # (например, две коробки разной вместимости с разными GTIN).
        # Уникальность обеспечивается самим полем gtin (unique=True).
        # Не добавлять сюда UniqueConstraint на (product, level).

    def __str__(self):
        level_name = self.get_level_display()
        return f'{self.product.name} | {level_name} | GTIN: {self.gtin}'


class ProductSKU(UUIDModel):
    """Конкретная номенклатура в учётной системе производства (1С)"""
    product = models.ForeignKey(
        Product,
        on_delete=models.PROTECT,
        verbose_name='Продукт',
        related_name='skus',
    )
    article = models.CharField(
        max_length=100,
        unique=True,
        help_text='Уникальный код внутри организации (например, из 1С)',
        verbose_name='Код внутри организации'
    )
    other_codes = models.JSONField(
        default=list,
        blank=True,
        verbose_name='Другие коды внутри организации',
        help_text='Все коды товара в учётной системе поставщика из Национального каталога',
    )
    type_formation_uip = models.PositiveSmallIntegerField(
        default=TypeFormationUIP.general,
        choices=TypeFormationUIP.choices,
        verbose_name='Тип формирования УИП'
    )
    reserve_days = models.PositiveSmallIntegerField(
        default=5,
        verbose_name='Резерв УИП, дней',
        help_text='На сколько дней вперёд поддерживать резерв УИП (сегодня + N дней)'
    )
    sku_links = models.JSONField(
        default=list,
        blank=True,
        verbose_name='Связи с внешними системами',
        help_text=(
            'Записи вида {system, molvest_uuid, gtin, article, factory, active} — '
            'сопоставление артикула с продуктом завода (артикул уникален на завод)'
        ),
    )
    is_active = models.BooleanField(default=True, verbose_name='Используется')

    class Meta:
        verbose_name = 'Номенклатура (SKU)'
        verbose_name_plural = '6. Номенклатуры (SKUs)'
        ordering = ('product', 'article')

    def __str__(self):
        status = 'Исп.' if self.is_active else 'Выведен'
        product_name = (
            f"{self.product.name[:20]}..."
            if len(self.product.name) > 20
            else self.product.name
        )
        return f'{self.article} | {product_name} [{status}]'


# ==========================================
# Привязка продукта к линии.
# ==========================================
class ProductProductionLocation(UUIDModel):
    product_sku = models.ForeignKey(
        ProductSKU,
        on_delete=models.PROTECT,
        verbose_name='Номенклатура (SKU)',
        related_name='product_production_locations'
    )
    line = models.ForeignKey(
        Line,
        on_delete=models.PROTECT,
        verbose_name='Производственная линия',
        related_name='product_production_locations'
    )
    is_active = models.BooleanField(default=True, verbose_name='Используется')

    class Meta:
        verbose_name = 'Место производства продукции'
        verbose_name_plural = '7. Места производства продукции'
        ordering = ('-id',)
        constraints = [
            models.UniqueConstraint(
                fields=['product_sku', 'line'],
                name='unique_sku_on_line'
            )
        ]

    def __str__(self):
        return f'{self.product_sku.product.name} | {self.product_sku.article}'

    @property
    def product(self):
        return self.product_sku.product

    @property
    def gtin(self):
        """GTIN потребительской упаковки для заказа кодов маркировки"""
        return self.product.consumer_gtin

    @property
    def cz_group_code(self):
        return self.product.group

    @property
    def cz_group_id(self):
        return ProductGroupChoices.ch_group_id(self.product.group)


# ==========================================
# Национальный каталог (ГИС МТ).
# ==========================================
class NationalCatalogProduct(UUIDModel):
    """Товар из «Национального каталога» (кэш локальной выгрузки)."""

    good_id = models.PositiveBigIntegerField(
        unique=True, verbose_name='Идентификатор товара в Национальном каталоге'
    )
    etag = models.CharField(
        max_length=64, blank=True, default='', verbose_name='Хеш содержимого карточки'
    )
    gtin = models.CharField(
        max_length=14, blank=True, default='', verbose_name='Код товара (GTIN)'
    )
    name = models.TextField(
        blank=True, default='', verbose_name='Наименование товара'
    )
    brand_name = models.TextField(
        blank=True, default='', verbose_name='Товарный знак'
    )
    categories = models.JSONField(
        default=list, blank=True, verbose_name='Категории товара'
    )
    product_group = models.CharField(
        max_length=32, blank=True, default='', verbose_name='Товарная группа (код)'
    )
    product_group_name = models.TextField(
        blank=True, default='', verbose_name='Товарная группа'
    )
    card_state = models.CharField(
        max_length=32,
        choices=CardStateChoices.choices,
        blank=True, default='',
        verbose_name='Состояние карточки',
    )
    state_condition = models.CharField(
        max_length=32,
        choices=StateConditionChoices.choices,
        blank=True, default='',
        verbose_name='Состояние товара',
    )
    image_url = models.TextField(
        blank=True, default='', verbose_name='Изображение товара'
    )
    create_date = models.DateTimeField(
        null=True, blank=True, verbose_name='Дата создания карточки в НК'
    )
    raw_data = models.JSONField(
        default=dict, blank=True, verbose_name='Сырые данные из НК'
    )
    synced_at = models.DateTimeField(
        auto_now=True, verbose_name='Дата синхронизации'
    )

    @property
    def is_ready_for_production(self) -> bool:
        """Карточка опубликована и готов к заказу КМ / вводу в оборот."""
        return (
            self.card_state == CardStateChoices.PUBLISHED
            and self.state_condition in (
                StateConditionChoices.READY_ORDER_KM,
                StateConditionChoices.READY_COMMERCIALIZATION,
            )
        )

    class Meta:
        verbose_name = 'Товар Национального каталога'
        verbose_name_plural = '8. Товары Национального каталога'
        ordering = ('-synced_at', 'good_id')
        indexes = [
            models.Index(fields=['gtin']),
            models.Index(fields=['name']),
            models.Index(fields=['product_group']),
            models.Index(fields=['card_state']),
        ]

    def __str__(self):
        return f'{self.name or f"Товар #{self.good_id}"} ({self.gtin or "—"})'


# ==========================================
# Доступ к контролю продукции: привязка к заводу.
# ==========================================
class UserFactory(UUIDModel):
    """
    Привязка учётной записи к заводу.

    Используется для ограничения видимости продукции на странице контроля:
    если привязка есть — пользователь видит только продукцию этого завода,
    если привязки нет — продукцию всех заводов.
    Завод может быть не указан (тогда ограничения тоже нет).
    """

    user = models.OneToOneField(
        to=settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='factory_binding',
        verbose_name='Пользователь',
    )
    factory = models.ForeignKey(
        to=Factory,
        on_delete=models.CASCADE,
        null=True, blank=True,
        related_name='user_bindings',
        verbose_name='Завод',
        help_text='Если не указан — пользователь видит продукцию всех заводов',
    )

    class Meta:
        verbose_name = 'Привязка пользователя к заводу'
        verbose_name_plural = '9. Привязки пользователей к заводам'

    def __str__(self):
        return f'{self.user} → {self.factory or "все заводы"}'
