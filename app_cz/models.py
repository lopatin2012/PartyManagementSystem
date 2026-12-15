from django.db import models
from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db.models.functions import Upper
from django.utils import timezone

from django.contrib.postgres.indexes import OpClass

from app_factory.models import PackagingLevelChoices


class CISCodesStatusChoices(models.IntegerChoices):
    """Статус кода со стороны Честного Знака."""
    EMITTED = 1, 'Эмитирован'
    APPLIED = 2, 'Нанесён (оплачен)'
    INTRODUCED_INTO_CIRCULATION = 3, 'Введён в оборот'
    WITHDRAWN_FROM_CIRCULATION = 4, 'Выведен из оборота'


class ProductionCodeStatusChoices(models.IntegerChoices):
    """Статус кода со стороны производства."""
    FREE = 1, 'Свободный'
    PENDING = 2, 'Напечатан'
    APPLIED = 3, 'Нанесён'
    REJECTED = 4, 'Отбракован'
    SHIPPED = 5, 'Отгружен'


class CISCode(models.Model):
    """Код маркировки DM (DataMatrix)"""

    production_party = models.ForeignKey(
        to='app_uip.ProductionParty',
        on_delete=models.PROTECT,
        verbose_name='Производственная партия',
        related_name='cis_codes'
    )

    product_packaging = models.ForeignKey(
        to='app_factory.ProductPackaging',
        on_delete=models.PROTECT,
        verbose_name='Упаковка продукта (GTIN)',
        related_name='cis_codes'
    )

    code = models.CharField(
        max_length=255,
        unique=True,
        verbose_name='Код маркировки'
    )

    # Дублируем уровень упаковки для быстрого доступа и фильтрации без JOIN.
    # Отдельные индексы по этим полям не нужны: level/cz_status в данных почти
    # не различаются, а фильтры админки идут по PK (-id). См. Meta.indexes.
    level = models.PositiveSmallIntegerField(
        choices=PackagingLevelChoices.choices,
        verbose_name='Уровень упаковки',
    )

    cz_status = models.PositiveSmallIntegerField(
        choices=CISCodesStatusChoices.choices,
        default=CISCodesStatusChoices.EMITTED,
        verbose_name='Статус со стороны ЧЗ',
    )

    production_status = models.PositiveSmallIntegerField(
        choices=ProductionCodeStatusChoices.choices,
        default=ProductionCodeStatusChoices.FREE,
        verbose_name='Статус со стороны производства',
    )

    parent = models.ForeignKey(
        'self',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        verbose_name='Родительский код (агрегация)',
        related_name='children'
    )

    created_at = models.DateTimeField(auto_now_add=True, verbose_name='Создано')
    updated_at = models.DateTimeField(auto_now=True, verbose_name='Обновлено')

    class Meta:
        verbose_name = 'Код маркировки'
        verbose_name_plural = '1. Коды маркировки'
        ordering = ('-created_at',)
        indexes = [
            # Карточка партии: свежие коды партии по created_at.
            models.Index(fields=['production_party', '-created_at']),
            # Desync берёт первые коды партии в порядке id (а не created_at),
            # поэтому порядок именно (production_party, id). production_status
            # в INCLUDE оставляет COUNT(*) по APPLIED index-only.
            models.Index(
                fields=['production_party', 'id'],
                include=['production_status'],
                name='cis_code_party_id_status_idx',
            ),
            models.Index(fields=['parent', 'level']),
            # Индекс под поиск по началу кода: UPPER(code) LIKE 'prefix%'.
            # Без него префиксный поиск на миллионах кодов делает полный скан.
            models.Index(
                OpClass(Upper('code'), name='varchar_pattern_ops'),
                name='cis_code_upper_prefix_idx',
            ),
        ]

    def __str__(self) -> str:
        return f'{self.code} ({self.get_cz_status_display()})'

    # ==========================================
    # Свойства для быстрого доступа.
    # ==========================================
    @property
    def product_sku(self):
        """Получаем SKU через упаковку и продукт (без хранения лишнего ID в БД)."""
        return self.product_packaging.product.skus.first()

    @property
    def uip(self):
        """Получаем УИП через производственную партию."""
        return self.production_party.uip

    @property
    def product(self):
        """Продукт кода (через упаковку)."""
        return self.product_packaging.product

    @property
    def article(self) -> str:
        """
        Артикул активного SKU продукта (для отображения в результатах поиска).
        Использует prefetch_related('product_packaging__product__skus'),
        чтобы не порождать запрос на каждую карточку.
        """
        for sku in self.product_packaging.product.skus.all():
            if sku.is_active:
                return sku.article
        return ''

    def clean(self):
        """Проверяем согласованность уровня упаковки."""
        if self.product_packaging_id and self.level != self.product_packaging.level:
            raise ValidationError({
                'level': 'Уровень упаковки кода должен соответствовать уровню упаковки продукта (GTIN)'
            })

    def save(self, *args, **kwargs):
        # Автоматически проставляем уровень упаковки из product_packaging при создании.
        if self.product_packaging_id and not self.level:
            self.level = self.product_packaging.level

        super().save(*args, **kwargs)


class CISCodeArchive(models.Model):
    """
    Архивная копия кода маркировки (денормализованный снимок).

    Хранится в отдельной архивной базе ('archive') через ArchiveRouter.
    Коды старше ARCHIVE_AFTER_DAYS дней переносятся сюда командой
    `archive_old_codes` и удаляются из рабочей таблицы — историчность
    данных сохраняется в архиве, чистка архива выполняется вручную.
    """

    # Исходный идентификатор кода (для трассировки).
    id = models.BigIntegerField(primary_key=True, verbose_name='Исходный ID кода')
    code = models.CharField(
        max_length=255,
        unique=True,
        verbose_name='Код маркировки'
    )
    level = models.PositiveSmallIntegerField(
        choices=PackagingLevelChoices.choices,
        verbose_name='Уровень упаковки',
        db_index=True
    )
    cz_status = models.PositiveSmallIntegerField(
        choices=CISCodesStatusChoices.choices,
        verbose_name='Статус со стороны ЧЗ',
        db_index=True
    )
    production_status = models.PositiveSmallIntegerField(
        choices=ProductionCodeStatusChoices.choices,
        verbose_name='Статус со стороны производства',
        db_index=True
    )
    parent_code = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        verbose_name='Родительский код (агрегация)'
    )

    # Привязка к производству (денормализовано — без внешних ключей).
    production_party_id = models.UUIDField(
        null=True,
        blank=True,
        db_index=True,
        verbose_name='Производственная партия (ID)'
    )
    party_number = models.CharField(
        max_length=32,
        null=True,
        blank=True,
        verbose_name='Номер партии'
    )
    party_status = models.CharField(
        max_length=20,
        null=True,
        blank=True,
        verbose_name='Статус партии'
    )
    uip_id = models.UUIDField(
        null=True,
        blank=True,
        db_index=True,
        verbose_name='УИП (ID)'
    )
    uip_number = models.CharField(
        max_length=32,
        null=True,
        blank=True,
        db_index=True,
        verbose_name='Номер УИП'
    )
    product_id = models.UUIDField(
        null=True,
        blank=True,
        db_index=True,
        verbose_name='Продукт (ID)'
    )
    product_name = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        verbose_name='Наименование продукта'
    )
    product_sku_id = models.UUIDField(
        null=True,
        blank=True,
        db_index=True,
        verbose_name='Номенклатура (SKU, ID)'
    )
    sku_article = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        verbose_name='Артикул (SKU)'
    )
    packaging_id = models.UUIDField(
        null=True,
        blank=True,
        db_index=True,
        verbose_name='Упаковка (ID)'
    )
    gtin = models.CharField(
        max_length=14,
        null=True,
        blank=True,
        db_index=True,
        verbose_name='GTIN'
    )

    # Даты.
    created_at = models.DateTimeField(db_index=True, verbose_name='Создано')
    updated_at = models.DateTimeField(verbose_name='Обновлено')
    archived_at = models.DateTimeField(auto_now_add=True, verbose_name='Архивировано')

    class Meta:
        verbose_name = 'Код маркировки (архив)'
        verbose_name_plural = '2. Коды маркировки (архив)'
        ordering = ('-created_at',)
        indexes = [
            models.Index(fields=['production_party_id', '-created_at']),
            models.Index(fields=['cz_status', '-created_at']),
            models.Index(fields=['production_status', '-created_at']),
            models.Index(fields=['level', '-created_at']),
        ]

    def __str__(self) -> str:
        return f'{self.code} (архив)'


class SUZAccount(models.Model):
    """
    Учётная запись для взаимодействия с СУЗ и TrueAPI.
    """

    # Основные данные.
    is_active = models.BooleanField(
        default=False,
        verbose_name="Активная запись",
        help_text="Только одна запись может быть активной одновременно."
    )
    certificate_name = models.CharField(
        max_length=150,
        verbose_name="Наименование сертификата"
    )
    serial_number = models.CharField(
        max_length=64,
        unique=True,
        verbose_name="Серийный номер сертификата"
    )
    inn = models.CharField(
        max_length=12,
        validators=[
            RegexValidator(
                regex=r'^\d{10,12}$',
                message='ИНН должен содержать 10 или 12 цифр'
            )
        ],
        verbose_name="ИНН организации"
    )

    # Сроки действия.
    valid_from = models.DateTimeField(
        blank=True, null=True,
        verbose_name="Действителен с"
    )
    valid_to = models.DateTimeField(
        blank=True, null=True,
        verbose_name="Действителен по"
    )

    # Параметры подключения.
    oms_id = models.CharField(
        max_length=100,
        verbose_name="СУЗ ID (omsId)"
    )
    device_name = models.CharField(
        max_length=150,
        verbose_name="Название устройства (suz_device_name)"
    )
    connection_identifier = models.CharField(
        max_length=100,
        verbose_name="Идентификатор соединения (identifier_id)"
    )

    # Токены.
    dynamic_token = models.CharField(
        max_length=512,
        blank=True, null=True,
        verbose_name="Текущий динамический токен (client_token)"
    )
    token_expires_at = models.DateTimeField(
        blank=True, null=True,
        verbose_name="Токен действителен до"
    )

    # Единый токен True API в формате UUID. Живёт 10 часов и считается
    # действующим на стороне ЧЗ, поэтому его нельзя запрашивать на каждую
    # операцию (лимит — 1000 действующих токенов на пользователя).
    true_api_token = models.CharField(
        max_length=512,
        blank=True, null=True,
        verbose_name="Единый токен True API (UUID)"
    )
    true_api_token_expires_at = models.DateTimeField(
        blank=True, null=True,
        verbose_name="Токен True API действителен до"
    )

    # Аудит.
    created_at = models.DateTimeField(
        auto_now_add=True,
        verbose_name="Дата добавления"
    )
    updated_at = models.DateTimeField(
        auto_now=True,
        verbose_name="Дата и время изменения"
    )

    class Meta:
        verbose_name = "Учётная запись СУЗ"
        verbose_name_plural = "3. Учётные записи СУЗ"
        ordering = ["-is_active", "-updated_at"]

        constraints = [
            models.UniqueConstraint(
                fields=['is_active'],
                condition=models.Q(is_active=True),
                name='unique_active_suz_account'
            )
        ]

    def __str__(self):
        status = "Активна" if self.is_active else "Неактивна"
        return f'{self.certificate_name} ({self.inn}) | {status}'

    def save(self, *args, **kwargs):
        """
        Переопределяем save, чтобы при активации этой записи,
        все остальные записи автоматически деактивировались.
        """
        update_fields = kwargs.get('update_fields')
        # Обновление только токенов не должно трогать другие записи.
        if self.is_active and (
            update_fields is None or 'is_active' in update_fields
        ):
            # Снимаем флаг активности со всех остальных записей.
            SUZAccount.objects.exclude(pk=self.pk).update(is_active=False)

        super().save(*args, **kwargs)

    def clear_tokens(self):
        """Сбрасывает сохранённые токены (при сбросе/смене учётной записи)."""
        if self.pk:
            type(self).objects.filter(pk=self.pk).update(
                dynamic_token=None,
                token_expires_at=None,
                true_api_token=None,
                true_api_token_expires_at=None,
                updated_at=timezone.now(),
            )
        self.dynamic_token = None
        self.token_expires_at = None
        self.true_api_token = None
        self.true_api_token_expires_at = None

    @property
    def is_token_valid(self) -> bool:
        """Проверяет, не истёк ли срок действия текущего динамического токена."""
        if not self.dynamic_token or not self.token_expires_at:
            return False

        # Добавляем небольшой буфер (например, 5 минут), чтобы не использовать токен на грани истечения.
        return timezone.now() < (self.token_expires_at - timezone.timedelta(minutes=5))

    def get_active_account(self):
        """Получение активной записи для работы с СУЗ/TrueAPI."""
        return SUZAccount.objects.filter(is_active=True).first()


class NKSyncState(models.Model):
    """
    Синглтон: состояние синхронизации Национального каталога (id=1).

    Используется как сквозная (межпроцессная) блокировка: ручная синхронизация
    (web-процесс) и фоновая задача (worker-процесс) не могут выполняться
    одновременно, т.к. обе пишут в эту строку через SELECT ... FOR UPDATE.
    Хранит прогресс, чтобы страница «Национальный каталог» и окно «Фоновые
    задачи» показывали актуальное состояние независимо от процесса-инициатора.
    """

    id = models.PositiveSmallIntegerField(
        primary_key=True, default=1, editable=False,
        verbose_name='ID (всегда 1)'
    )
    is_running = models.BooleanField(
        default=False, verbose_name='Синхронизация выполняется'
    )
    started_by = models.CharField(
        max_length=20, blank=True, default='',
        verbose_name='Инициатор (manual / scheduler)'
    )
    started_at = models.DateTimeField(
        null=True, blank=True, verbose_name='Начало синхронизации'
    )
    finished_at = models.DateTimeField(
        null=True, blank=True, verbose_name='Окончание синхронизации'
    )
    message = models.TextField(
        blank=True, default='', verbose_name='Сообщение'
    )
    progress = models.JSONField(
        default=dict, blank=True, verbose_name='Прогресс (JSON)'
    )
    updated_at = models.DateTimeField(
        auto_now=True, verbose_name='Обновлено'
    )

    class Meta:
        verbose_name = 'Состояние синхронизации Национального каталога'
        verbose_name_plural = '4. Состояние синхронизации Национального каталога'

    def __str__(self):
        return f'НК-синхронизация: {self.started_by or "—"} / running={self.is_running}'


class SUZTokenRecord(models.Model):
    """Запись о полученном токене СУЗ или True API."""

    class TokenType(models.TextChoices):
        SUZ = 'suz', 'СУЗ (динамический)'
        TRUE_API = 'true_api', 'True API (единый)'

    token_type = models.CharField(
        max_length=20,
        choices=TokenType.choices,
        verbose_name='Тип токена',
        db_index=True,
    )
    token = models.CharField(
        max_length=512,
        verbose_name='Токен',
    )
    account = models.ForeignKey(
        SUZAccount,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        verbose_name='Учётная запись СУЗ',
        related_name='token_records',
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
        db_index=True,
        verbose_name='Получен',
    )
    expires_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name='Действует до',
    )

    class Meta:
        verbose_name = 'Полученный токен'
        verbose_name_plural = '5. Полученные токены СУЗ и True API'
        ordering = ('-created_at',)

    def __str__(self):
        return f'{self.get_token_type_display()}: {self.token}'
