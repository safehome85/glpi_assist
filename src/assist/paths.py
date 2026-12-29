"""Канонические пути проекта (все модули берут пути только отсюда)."""
from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[2]          # корень репозитория
# Каталог данных переопределяется для docker (в контейнере пакет установлен в
# site-packages, и BASE_DIR/data указывал бы в слой образа, а не на том).
DATA_DIR = Path(os.getenv("ASSIST_DATA_DIR") or (BASE_DIR / "data"))
RULES_FILE = Path(os.getenv("ASSIST_RULES_PATH", str(DATA_DIR / "rules" / "category_rules_text.txt")))
TRIAGE_PROMPT_FILE = Path(os.getenv("ASSIST_TRIAGE_PROMPT_PATH", str(DATA_DIR / "rules" / "triage_prompt.txt")))
CORRECTIONS_FILE =Path(os.getenv("ASSIST_CORRECTIONS_PATH", str(DATA_DIR / "corrections" / "category_corrections.json")))
TAXONOMY_FILE = Path(os.getenv("ASSIST_TAXONOMY_PATH", str(DATA_DIR / "taxonomy" / "category_list.json")))
EVAL_DIR = DATA_DIR / "eval"
# По умолчанию общий с прод/server-контуром файл (как и раньше); dev-контур
# переопределяет через ASSIST_POOL_PATH, чтобы не затирать боевой few-shot
# пул тестовыми заявками из локального Docker-GLPI.
# Имя файла отражает окно пула (CATEGORY_POOL_DAYS), чтобы кэши разных окон
# не путались: category_pool_30d.parquet и т.п. settings.py сам импортирует
# paths.py, поэтому здесь читаем переменную напрямую, без циклического импорта.
_POOL_DAYS = int(os.getenv("CATEGORY_POOL_DAYS", "7") or 7)

POOL_FILE = Path(os.getenv("ASSIST_POOL_PATH") or str(EVAL_DIR / f"category_pool_{_POOL_DAYS}d.parquet"))
SESSION_TOKEN_FILE = DATA_DIR / ".glpi_session_token"
USERS_CACHE_FILE = DATA_DIR / "users_cache.json"

DB_PATH = Path(os.getenv("ASSIST_DB_PATH", str(BASE_DIR / "assist.sqlite3")))
BRIDGE_STATIC_DIR = Path(__file__).resolve().parent / "bridge" / "static"


def session_token_file_for(base_url: str) -> Path:
    """Файл кэша GLPI-сессии: уникален на хост GLPI (прод и дев не перетирают друг друга)."""
    env = os.getenv("ASSIST_SESSION_TOKEN_PATH")
    if env:
        return Path(env)
    import hashlib

    h = hashlib.sha1(str(base_url).encode()).hexdigest()[:8]
    return DATA_DIR / f".glpi_session_{h}.token"
