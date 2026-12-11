# app_uip/serializers.py

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from app_cz.enums import TypeProduct
from app_cz.models import CISCode, CISCodeArchive

from app_uip.models import UIP, PartyStatusChoices


class _UIPStatusFlagsMixin:
    """
    Флаги is_registered/is_reserved с возможностью переопределить их
    результатом проверки в ЧЗ (context['status_flags'][number]).
    """

    def _get_flag(self, obj, flag: str) -> bool:
        flags = (self.context.get('status_flags') or {}).get(obj.number) or {}
        if flag in flags:
            return bool(flags[flag])
        return bool(getattr(obj, flag))

    @extend_schema_field(serializers.BooleanField)
    def get_is_registered(self, obj):
        return self._get_flag(obj, 'is_registered')

    @extend_schema_field(serializers.BooleanField)
    def get_is_reserved(self, obj):
        return self._get_flag(obj, 'is_reserved')

    @extend_schema_field(serializers.CharField)
    def get_status_description(self, obj):
        """Готовое человекочитаемое описание статуса для внешних систем."""
        is_registered = self.get_is_registered(obj)
        is_reserved = self.get_is_reserved(obj)

        if obj.status == PartyStatusChoices.DRAFT:
            return 'УИП в статусе «Черновик» и не зарезервирован в ЧЗ.'
        if obj.status == PartyStatusChoices.DELETED:
            return 'УИП удалён: срок резерва истёк или регистрация не выполнена.'
        if obj.status in (
                PartyStatusChoices.RESERVED_CZ,
                PartyStatusChoices.RESERVED_LOCAL,
        ):
            if is_registered:
                return (
                    'УИП уже зарегистрирован в ГИС МТ, но локальный статус '
                    'ещё не обновлён.'
                )
            if is_reserved:
                return 'УИП зарезервирован в ЧЗ, но ещё не зарегистрирован.'
            return (
                'УИП не найден в резерве ЧЗ; регистрация не подтверждена.'
            )
        if obj.status == PartyStatusChoices.REGISTERED:
            return 'УИП зарегистрирован в ГИС МТ.'
        if obj.status == PartyStatusChoices.CLOSED:
            return 'УИП зарегистрирован в ГИС МТ; партия закрыта.'
        if obj.status == PartyStatusChoices.ARCHIVED:
            return 'УИП зарегистрирован в ГИС МТ; партия в архиве.'
        return obj.get_status_display()


class UIPStatusSerializer(serializers.ModelSerializer):
    """Сериализатор для статуса одного УИП."""
    is_active = serializers.SerializerMethodField()
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    detail = serializers.SerializerMethodField()

    class Meta:
        model = UIP
        fields = [
            'number',
            'status',
            'status_display',
            'is_active',
            'detail'
        ]

    @extend_schema_field(serializers.BooleanField)
    def get_is_active(self, obj):
        """
        Определяет, можно ли использовать УИП.
        Действующие: reserved_cz, reserved_local, registered, closed, archived
        Недействующие: draft, deleted
        """
        return obj.status in UIP.ACTIVE_STATUSES

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_detail(self, obj):
        """Возвращает причину, почему УИП не найден/недействующий."""
        if obj.status == PartyStatusChoices.DRAFT:
            return "УИП находится в статусе черновика и не зарезервирован в ЧЗ"
        elif obj.status == PartyStatusChoices.DELETED:
            return "УИП удалён по истечению 30 дней"

        return None


class UIPStatusV2Serializer(_UIPStatusFlagsMixin, UIPStatusSerializer):
    """Статус УИП (v2): описание, is_registered и is_reserved."""

    status_description = serializers.SerializerMethodField()
    is_registered = serializers.SerializerMethodField()
    is_reserved = serializers.SerializerMethodField()

    class Meta(UIPStatusSerializer.Meta):
        fields = UIPStatusSerializer.Meta.fields + [
            'status_description',
            'is_registered',
            'is_reserved',
        ]


class UIPBatchStatusSerializer(serializers.Serializer):
    """Сериализатор для проверки списка УИП."""
    numbers = serializers.ListField(
        child=serializers.CharField(max_length=32),
        min_length=1,
        max_length=100,
        help_text="Список номеров УИП для проверки"
    )


class UIPBatchResultSerializer(serializers.Serializer):
    """Результат проверки списка УИП."""
    total = serializers.IntegerField()
    found = serializers.IntegerField()
    not_found = serializers.ListField(child=serializers.CharField())
    details = UIPStatusSerializer(many=True)


class UIPBatchResultV2Serializer(serializers.Serializer):
    """Результат пакетной проверки списка УИП (v2)."""
    total = serializers.IntegerField()
    found = serializers.IntegerField()
    not_found = serializers.ListField(child=serializers.CharField())
    details = UIPStatusV2Serializer(many=True)


class UIPActiveListSerializer(serializers.ModelSerializer):
    """Сериализатор для списка действующих УИП."""
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    product_name = serializers.CharField(source='product_sku.product.name', read_only=True)
    product_article = serializers.CharField(source='product_sku.article', read_only=True)

    class Meta:
        model = UIP
        fields = [
            'id',
            'number',
            'gtin',
            'status',
            'status_display',
            'product_name',
            'product_article',
            'planned_quantity',
            'produced_quantity',
            'production_date',
            'reservation_date'
        ]


class UIPActiveListV2Serializer(_UIPStatusFlagsMixin, UIPActiveListSerializer):
    """Список УИП (v2): описание, is_registered и is_reserved."""

    status_description = serializers.SerializerMethodField()
    is_registered = serializers.SerializerMethodField()
    is_reserved = serializers.SerializerMethodField()

    class Meta(UIPActiveListSerializer.Meta):
        fields = UIPActiveListSerializer.Meta.fields + [
            'status_description',
            'is_registered',
            'is_reserved',
        ]


class CISCodeSearchResultSerializer(serializers.ModelSerializer):
    """Сериализатор результата поиска по коду маркировки."""
    uip_number = serializers.SerializerMethodField()
    gtin = serializers.CharField(source='product_packaging.gtin', read_only=True)
    level_display = serializers.CharField(source='get_level_display', read_only=True)
    cz_status_display = serializers.CharField(source='get_cz_status_display', read_only=True)
    production_status_display = serializers.CharField(
        source='get_production_status_display', read_only=True
    )

    class Meta:
        model = CISCode
        fields = [
            'id', 'code', 'uip_number', 'gtin',
            'level', 'level_display',
            'cz_status', 'cz_status_display',
            'production_status', 'production_status_display',
            'created_at', 'updated_at',
        ]

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_uip_number(self, obj):
        return obj.production_party.uip.number if obj.production_party.uip else None


class CISCodeArchiveSearchResultSerializer(serializers.ModelSerializer):
    """Результат поиска по коду в архиве (денормализованные поля)."""
    level_display = serializers.CharField(source='get_level_display', read_only=True)
    cz_status_display = serializers.CharField(source='get_cz_status_display', read_only=True)
    production_status_display = serializers.CharField(
        source='get_production_status_display', read_only=True
    )
    uip_number = serializers.CharField(read_only=True)
    archived = serializers.SerializerMethodField()

    class Meta:
        model = CISCodeArchive
        fields = [
            'id', 'code', 'uip_number', 'gtin',
            'level', 'level_display',
            'cz_status', 'cz_status_display',
            'production_status', 'production_status_display',
            'created_at', 'updated_at', 'archived',
        ]

    @extend_schema_field(serializers.BooleanField)
    def get_archived(self, obj):
        return True


class UIPReserveItemSerializer(serializers.Serializer):
    """Один запрос резервирования УИП (генерация или своих номеров)."""
    # === Путь генерации нового УИП (через generate_uip). ===
    article = serializers.CharField(
        max_length=100, required=False, allow_blank=True,
        help_text='Артикул продукта или набора (для генерации)'
    )
    gtin = serializers.CharField(
        max_length=14, required=False, allow_blank=True,
        help_text='GTIN продукта, упаковки или набора (для генерации)'
    )
    production_date = serializers.DateField(
        required=False,
        help_text='Дата производства (ГГГГ-ММ-ДД)'
    )
    mode = serializers.ChoiceField(
        choices=['local', 'cz'], default='local', required=False,
        help_text='local — согласованный формат, cz — формирует Честный Знак'
    )
    count = serializers.IntegerField(
        min_value=1, max_value=50, required=False, default=1,
        help_text='Сколько УИП сгенерировать (только для пути генерации)'
    )
    party = serializers.CharField(
        required=False, allow_blank=True,
        help_text='Номер партии (для local)'
    )
    target_status = serializers.CharField(
        required=False, allow_blank=True,
        help_text='Переопределить статус создаваемого УИП'
    )
    skip_cz = serializers.BooleanField(
        required=False, allow_null=True, default=None,
        help_text='Создать черновик (только для local); '
                  'не указано — из настройки UIP_DRAFT_MODE'
    )
    type_formation_uip = serializers.IntegerField(
        required=False, allow_null=True, default=None,
        help_text=(
            'Тип формирования УИП для нового SKU набора. Для существующего '
            'SKU тип берётся из СУП.'
        ),
    )

    # === Путь резервирования своих номеров. ===
    product_group = serializers.ChoiceField(
        choices=[choice.value for choice in TypeProduct],
        required=False,
        help_text='Товарная группа (для резервирования своих номеров)'
    )
    party_numbers = serializers.ListField(
        child=serializers.CharField(min_length=21, max_length=32),
        min_length=1, max_length=50, required=False,
        help_text='Список номеров УИП для резервирования'
    )

    def validate(self, attrs):
        has_generate = bool(attrs.get('article') or attrs.get('gtin'))
        has_reserve_own = bool(attrs.get('party_numbers'))

        if has_generate and has_reserve_own:
            raise serializers.ValidationError(
                'Нельзя одновременно указать параметры генерации и party_numbers.'
            )
        if not has_generate and not has_reserve_own:
            raise serializers.ValidationError(
                'Укажите article/gtin (генерация) или party_numbers (резервирование своих номеров).'
            )
        if has_generate and not attrs.get('production_date'):
            raise serializers.ValidationError(
                'Для генерации укажите production_date.'
            )
        if has_reserve_own and not attrs.get('product_group'):
            raise serializers.ValidationError(
                'Для резервирования своих номеров укажите product_group.'
            )
        return attrs


class UIPReserveRequestSerializer(UIPReserveItemSerializer):
    """
    Тело запроса: один объект или список объектов.

    Принимает либо один объект (поля см. выше), либо массив таких объектов.
    Каждый объект — либо генерация нового УИП (article/gtin + production_date [+ count]),
    либо резервирование своих номеров (product_group + party_numbers).
    """
    def to_internal_value(self, data):
        if isinstance(data, dict):
            item = UIPReserveItemSerializer(data=data)
            item.is_valid(raise_exception=True)
            return item.validated_data
        if isinstance(data, list):
            if not data:
                raise serializers.ValidationError(
                    'Список запросов не может быть пустым.'
                )
            results = []
            for d in data:
                item = UIPReserveItemSerializer(data=d)
                item.is_valid(raise_exception=True)
                results.append(item.validated_data)
            return results
        raise serializers.ValidationError(
            'Тело запроса должно быть объектом или списком объектов.'
        )

    def validate(self, attrs):
        # Валидация каждого элемента уже выполнена в to_internal_value.
        if isinstance(attrs, list):
            return attrs
        return super().validate(attrs)

    def to_representation(self, instance):
        return instance
