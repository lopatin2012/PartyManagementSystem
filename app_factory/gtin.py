# app_factory/gtin.py

"""
Нормализация GTIN в едином месте.

GTIN в НК и Молвесте может приходить 13-значным (EAN-13) или 8-значным;
для хранения и запросов в ЧЗ нужен 14-значный GTIN-14. Не держим копии
этой функции в сервисах — импортируем отсюда.
"""


from django.core.exceptions import ValidationError


def _gtin_check_digit(body: str) -> int:
    """Контрольная цифра GTIN (GS1 mod 10) для цифр без контрольного разряда."""
    total = 0
    for index, char in enumerate(reversed(body)):
        total += int(char) * (3 if index % 2 == 0 else 1)
    return (10 - total % 10) % 10


def is_valid_gtin(value) -> bool:
    """Проверяет формат (8/13/14 цифр) и контрольную сумму GTIN."""
    raw = str(value or '').strip()
    if not raw.isdigit() or len(raw) not in (8, 13, 14):
        return False
    return _gtin_check_digit(raw[:-1]) == int(raw[-1])


def validate_gtin(value) -> None:
    """Django-валидатор контрольной суммы GTIN (для форм/админки)."""
    raw = str(value or '').strip()
    if len(raw) == 14 and raw.isdigit() and not is_valid_gtin(raw):
        raise ValidationError(
            'Некорректный GTIN: неверная контрольная сумма.'
        )


def normalize_gtin(value) -> str:
    """
    Приводит цифровой GTIN к 14 знакам, дополняя ведущими нулями.

    Нецифровые и слишком длинные значения возвращаются как есть — это
    поведение нужно при разборе «грязных» данных НК/Молвеста.
    """
    raw = str(value or '').strip()
    if raw.isdigit() and len(raw) < 14:
        return raw.zfill(14)
    return raw


def normalize_gtin_strict(value) -> str | None:
    """
    Строгая нормализация для импорта Молвеста.

    Допустимы только 8, 13 и 14 цифр с корректной контрольной суммой GTIN;
    всё остальное — None.
    """
    raw = str(value or '').strip()
    if not raw.isdigit() or len(raw) not in (8, 13, 14):
        return None
    normalized = normalize_gtin(raw)
    if not is_valid_gtin(normalized):
        return None
    return normalized
