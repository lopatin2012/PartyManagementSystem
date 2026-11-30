"""
Определение версии сервиса.

Версия показывается в `/health/`, `/helper/api/v1/status_service/` и в футере
страниц, поэтому она должна меняться при каждом обновлении кода. Источники
проверяются в порядке убывания приоритета:

1. `SERVICE_VERSION` из окружения — его выставляет деплой (`deploy.sh` /
   `deploy.ps1`) или ручной запуск;
2. git в каталоге проекта — для локальной разработки и Docker с volume mount
   `.:/app`: сгенерированный `config/_version.py` остаётся от прошлого
   `pip install -e .`, а git всегда отражает текущую ревизию;
3. `config/_version.py` от setuptools-scm — единственный источник в собранном
   образе без `.git` (там версия передаётся при сборке);
4. `0.0.0-dev` — если ничего не доступно.
"""

from __future__ import annotations

import importlib
import os
import subprocess
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

FALLBACK_VERSION = '0.0.0-dev'

# git вызывается при старте каждого процесса; ограничиваем время ожидания,
# чтобы зависший git не блокировал запуск приложения.
GIT_TIMEOUT_SECONDS = 5


def _git(*args: str) -> str:
    """Выполнить git в каталоге проекта; пустая строка, если он недоступен."""
    try:
        result = subprocess.run(
            ['git', '-c', 'safe.directory=*', *args],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return ''
    if result.returncode != 0:
        return ''
    return result.stdout.strip()


def get_git_version() -> str:
    """
    Версия из git.

    С тегами — `v2.0.0-12-gabc1234`, без тегов — короткий хеш коммита
    (`abc1234`), с локальными изменениями — суффикс `-dirty`.
    """
    return _git('describe', '--tags', '--always', '--dirty')


def get_file_version() -> str:
    """
    Версия из `config/_version.py`, сгенерированного setuptools-scm.

    Модуль может найтись в чужой копии проекта (старая editable-установка
    `pip install -e .` указывает на свой каталог `src/`), поэтому версию
    принимаем только из файла внутри текущего проекта.
    """
    try:
        module = importlib.import_module(f'{__package__}._version')
    except ImportError:  # файла ещё нет (свежий checkout без pip install -e .)
        return ''

    module_path = getattr(module, '__file__', '') or ''
    if not module_path:
        return ''
    if Path(module_path).resolve().parent != (PROJECT_ROOT / 'config').resolve():
        # Версия из чужой копии проекта (старая editable-установка) не
        # относится к текущему коду — игнорируем.
        return ''

    version = getattr(module, 'version', '')
    if not version:
        return ''
    return str(version).strip()


def get_service_version() -> str:
    """Итоговая версия сервиса (см. приоритет источников в docstring модуля)."""
    env_version = os.getenv('SERVICE_VERSION', '').strip()
    if env_version:
        return env_version
    return get_git_version() or get_file_version() or FALLBACK_VERSION
