# app_cz/services/token_log.py

"""Записи о полученных токенах СУЗ и True API."""

import logging
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from app_cz.models import SUZAccount, SUZTokenRecord

logger = logging.getLogger(__name__)

DEFAULT_RETENTION_DAYS = 1


def record_token_issued(
        token_type: str,
        token: str,
        account: SUZAccount = None,
        expires_at=None,
):
    """
    Сохраняет запись о полученном токене.

    Ошибка записи не должна ломать получение и сохранение самого токена,
    поэтому она только логируется. Вложенная транзакция (savepoint) не даёт
    ошибке записи испортить внешнюю транзакцию вызывающего кода.
    """
    if not token:
        return None
    try:
        with transaction.atomic():
            return SUZTokenRecord.objects.create(
                token_type=token_type,
                token=token,
                account=account if isinstance(account, SUZAccount) else None,
                expires_at=expires_at,
            )
    except Exception:  # noqa: BLE001 — журнал токенов не должен ломать авторизацию
        logger.warning(
            'Не удалось сохранить запись о полученном токене %s',
            token_type,
            exc_info=True,
        )
        return None


def cleanup_old_token_records(days: int = None) -> dict:
    """
    Удаляет записи о полученных токенах старше `days` дней.

    По умолчанию срок хранения — один день
    (`TOKEN_RECORD_RETENTION_DAYS`).
    """
    if days is None:
        try:
            days = int(getattr(
                settings, 'TOKEN_RECORD_RETENTION_DAYS',
                DEFAULT_RETENTION_DAYS,
            ))
        except (TypeError, ValueError):
            days = DEFAULT_RETENTION_DAYS
    days = max(1, int(days))

    cutoff = timezone.now() - timedelta(days=days)
    deleted, _details = SUZTokenRecord.objects.filter(
        created_at__lt=cutoff,
    ).delete()
    message = (
        f'Очистка записей о токенах: удалено {deleted} '
        f'(старше {days} дн.)'
    )
    logger.info(message)
    return {
        'table': 'SUZTokenRecord',
        'deleted': deleted,
        'days': days,
        'message': message,
    }
