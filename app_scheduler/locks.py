# app_scheduler/locks.py

"""
Межпроцессные блокировки периодических задач через PostgreSQL.

Advisory lock не создаёт таблиц и не требует миграций: PostgreSQL хранит
блокировку у сессии подключения. Если процесс/контейнер упадёт, соединение
закроется и блокировка снимется автоматически.
"""

import logging

from django.db import connection

logger = logging.getLogger(__name__)

# Произвольный ключ для синхронизации партий и кодов с внешним сервисом.
SYNC_EXTERNAL_PARTIES_LOCK_KEY = 2026121401


def try_acquire_advisory_lock(key: int) -> bool:
    """Пытается взять advisory lock без ожидания."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s)", [key])
        return bool(cursor.fetchone()[0])


def release_advisory_lock(key: int) -> None:
    """Снимает advisory lock; ошибка не должна скрывать результат задачи."""
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock(%s)", [key])
    except Exception:
        logger.warning(
            'Не удалось снять advisory lock %s', key, exc_info=True,
        )
