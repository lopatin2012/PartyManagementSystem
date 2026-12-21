# app_cz/services/rate_limit.py

"""
Ограничитель частоты запросов к API «Честного Знака».

Соблюдает документированные лимиты API Национального каталога (API_НК v5.71)
и СУЗ-Облако (API_СУЗ_3.0.txt):

- API НК, общий лимит — 500 запросов за серию (окно 5 минут);
- API НК /v3/product, /v3/feed-product, /v3/short-product — 100 запросов
  за серию (окно 5 минут), до 25 good_id/gtin за запрос;
- СУЗ-Облако — не более 100 запросов в секунду на пару «IP и omsId».

Для массовых операций СУЗ/True API (отчёты о нанесении, список резерва)
держим более консервативные 10 запросов в секунду — см. `wait_suz_request`.

Ограничитель потокобезопасен и равномерно «размазывает» запросы (min interval =
window / limit), чтобы не было резких всплесков и долгих пауз после первого
порыва (это «замораживало» прогресс синхронизации). Блокировка на время
ожидания видна через callback `on_wait` (прогресс синхронизации).

ВАЖНО: лимитер живёт в рамках одного процесса. Ручная синхронизация (web) и
фоновая задача (worker) разделены межпроцессной блокировкой NKSyncState
(app_cz/services/nk_sync_state.py), поэтому запросы к True API всегда идут
только из одного процесса одновременно.
"""

import threading
import time
from typing import Callable, Optional


class RateLimiter:
    """Потокобезопасный ограничитель частоты с равномерным шагом.

    Для каждого ключа разрешает не более `limit` обращений за последние
    `window_seconds` секунд, выдерживая паузу не меньше window/limit между
    последовательными запросами. Метод `wait` блокирует поток до разрешения.
    """

    def __init__(self):
        self._lock = threading.Lock()
        # key -> время последнего разрешённого запроса (time.monotonic).
        self._last = {}

    def wait(
        self,
        key: str,
        limit: int,
        window_seconds: float,
        on_wait: Optional[Callable[[float], None]] = None,
    ):
        """Блокирует поток до разрешения очередного запроса.

        :param on_wait: вызывается с временем ожидания (сек) перед паузой,
                        чтобы обновить прогресс (например, «ожидание лимита»).
        """
        min_interval = window_seconds / limit
        while True:
            with self._lock:
                now = time.monotonic()
                last = self._last.get(key)
                if last is None or now - last >= min_interval:
                    self._last[key] = now
                    return
                delay = min_interval - (now - last)
            if on_wait is not None:
                on_wait(delay)
            time.sleep(delay)


# Общий ограничитель True API (один на процесс).
true_api_limiter = RateLimiter()

# Лимиты API Национального каталога (API_НК v5.71, раздел 2.1).
# Общий лимит по организации — 500 запросов за серию (окно 5 минут).
NK_GLOBAL_LIMIT = (500, 300)
# Частный лимит методов получения информации о товаре — 100 запросов за серию.
NK_PRODUCT_LIMIT = (100, 300)
NK_PRODUCT_ENDPOINTS = (
    '/v3/product',
    '/v3/short-product',
    '/v3/feed-product',
)
# Консервативный лимит для массовых запросов СУЗ/True API (ЧЗ рекомендует
# не более 100 в секунду, берём 10 с запасом).
SUZ_REQUEST_LIMIT = (10, 1)


def wait_nk_endpoint(endpoint: str, on_wait: Optional[Callable[[float], None]] = None):
    """Ожидает разрешения для обращения к методу API Национального каталога."""
    started = time.perf_counter()
    true_api_limiter.wait(
        'nk:global', *NK_GLOBAL_LIMIT, on_wait=on_wait,
    )
    if endpoint in NK_PRODUCT_ENDPOINTS:
        true_api_limiter.wait(
            f'nk:{endpoint}', *NK_PRODUCT_LIMIT, on_wait=on_wait,
        )

    # Ожидание лимита — часть реальной нагрузки: видно в /monitoring/
    # отдельным сервисом cz_rate_limit.
    waited_ms = (time.perf_counter() - started) * 1000
    if waited_ms >= 1:
        from app_helper import metrics

        metrics.record_external_call(
            service='cz_rate_limit',
            method='WAIT',
            outcome='ok',
            duration_ms=waited_ms,
            endpoint=endpoint,
        )


def wait_suz_request(endpoint: str, on_wait: Optional[Callable[[float], None]] = None):
    """Ожидает разрешения на запрос к СУЗ/True API (не более 10 в секунду)."""
    started = time.perf_counter()
    true_api_limiter.wait('suz:global', *SUZ_REQUEST_LIMIT, on_wait=on_wait)

    waited_ms = (time.perf_counter() - started) * 1000
    if waited_ms >= 1:
        from app_helper import metrics

        metrics.record_external_call(
            service='cz_rate_limit',
            method='WAIT',
            outcome='ok',
            duration_ms=waited_ms,
            endpoint=endpoint,
        )
