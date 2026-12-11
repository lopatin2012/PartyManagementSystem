# app_factory/gtin.py

"""
Нормализация GTIN в едином месте.

GTIN в НК и Молвесте может приходить 13-значным (EAN-13) или 8-значным;
для хранения и запросов в ЧЗ нужен 14-значный GTIN-14. Не держим копии
этой функции в сервисах — импортируем отсюда.
"""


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

    Допустимы только 8, 13 и 14 цифр; всё остальное — None.
    """
    raw = str(value or '').strip()
    if not raw.isdigit() or len(raw) not in (8, 13, 14):
        return None
    return normalize_gtin(raw)
