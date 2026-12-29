"""Конфигурация сервиса: env-переменные (.env) с теми же именами, что у старой системы.

Все значения имеют дефолты, согласованные с боевым поведением ~/glpi-assistant.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv

from .paths import BASE_DIR


def resolve_env_file() -> Path:
    """Путь к .env-файлу контура (переопределяется через ASSIST_ENV_FILE)."""
    custom = os.getenv("ASSIST_ENV_FILE", "").strip()
    return Path(custom) if custom else (BASE_DIR / ".env")


load_dotenv(resolve_env_file())


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip() in ("1", "true", "True", "yes")


# --- GLPI (GET-only) ---
GLPI_URL = os.getenv("GLPI_URL", "").strip().rstrip("/")
GLPI_APP_TOKEN = os.getenv("GLPI_APP_TOKEN", "").strip()
GLPI_USER_TOKEN = os.getenv("GLPI_USER_TOKEN", "").strip()
GLPI_LOGIN = os.getenv("GLPI_LOGIN", "").strip()       # дев-альтернатива user_token
GLPI_PASSWORD = os.getenv("GLPI_PASSWORD", "").strip()

# --- Авторизация панели/моста ---
ASSISTANT_TOKEN = os.getenv("ASSISTANT_TOKEN", "").strip()
TRUSTED_PROXY_IPS = {
    ip.strip() for ip in os.getenv("ASSIST_TRUSTED_IPS", "").split(",") if ip.strip()
}

# --- HTTP ---
ASSIST_HOST = os.getenv("ASSIST_HOST", "0.0.0.0")
ASSIST_PORT = _int("ASSIST_PORT", 8777)

# --- LLM (OpenAI-совместимый; основное — внутренний шлюз llm.example.com) ---
LLM_API_KEY = os.getenv("CATEGORY_LLM_API_KEY", "").strip() or os.getenv("DEEPSEEK_API_KEY", "").strip()
LLM_BASE_URL = (os.getenv("CATEGORY_LLM_BASE_URL", "").strip() or os.getenv("DEEPSEEK_BASE_URL", "")).strip().rstrip("/")
LLM_MODEL = os.getenv("CATEGORY_LLM_MODEL", "").strip() or os.getenv("DEEPSEEK_MODEL", "").strip()
LLM_TEMPERATURE = _float("DEEPSEEK_TEMPERATURE", 0.0)
LLM_TIMEOUT = _int("DEEPSEEK_TIMEOUT", 120)
LLM_MAX_RETRIES = _int("DEEPSEEK_MAX_RETRIES", 3)
# Интерактивные запросы специалиста (мост ждёт ≲30 с): короткий таймаут, 1 попытка, без повтора timeout
LLM_INTERACTIVE_TIMEOUT = _int("LLM_INTERACTIVE_TIMEOUT", 25)
LLM_INTERACTIVE_RETRIES = _int("LLM_INTERACTIVE_RETRIES", 1)
# 0 = не задавать max_tokens (включать только после замера p99 completion_tokens по логу «LLM ok»)
LLM_MAX_TOKENS = _int("LLM_MAX_TOKENS", 0)
LLM_JSON_MODE = _bool("DEEPSEEK_JSON_MODE", True)
# Выключить «рассуждение» модели (chat_template_kwargs.enable_thinking=false). Включать
# только после eval «с рассуждением / без» — eval/think_ab.py.
LLM_DISABLE_THINKING = _bool("LLM_DISABLE_THINKING", False)
# Гибрид: без «рассуждения» только интерактивный клиент (человек ждёт), поллер — с рассуждением.
# A/B 300 заявок прода 2026-12-01: top3 93,3→93,0, top1 81,0→77,6, точность «Авто» 85,4→85,5,
# p50 3,1→1,2 с, p90 11,3→1,5 с. Уверенные интерактивные ответы кэшируются под тем же prompt_hash
# (точность «Авто» та же), неуверенные в кэш не идут — их поллер пересчитает с рассуждением.
LLM_DISABLE_THINKING_INTERACTIVE = _bool("LLM_DISABLE_THINKING_INTERACTIVE", False)

# --- Внешний RAG SetRetail10 (опционально) ---
SETRETAIL_RAG_URL = os.getenv("SETRETAIL_RAG_URL", "").strip().rstrip("/")
SETRETAIL_RAG_TIMEOUT = _float("SETRETAIL_RAG_TIMEOUT", 6.0)

# --- Локальная БЗ kb_pilot (опционально) ---
LOCAL_KB_PATH = os.getenv("ASSIST_LOCAL_KB_PATH", "").strip()
LOCAL_KB_MODE = os.getenv("ASSIST_LOCAL_KB_MODE", "off").strip().lower() or "off"
LOCAL_KB_EMBED_CACHE = os.getenv("ASSIST_LOCAL_KB_EMBED_CACHE", "").strip()

# --- Семантические эмбеддинги (Ollama bge-m3, опционально) ---
EMBED_URL = os.getenv("ASSIST_EMBED_URL", "").strip().rstrip("/")
EMBED_MODEL = os.getenv("ASSIST_EMBED_MODEL", "bge-m3:latest").strip()
EMBED_TIMEOUT = _float("ASSIST_EMBED_TIMEOUT", 2.0)
EMBED_WEIGHT = _float("ASSIST_EMBED_WEIGHT", 0.7)

# --- Логика предсказания ---
CONFIDENCE_THRESHOLD = _float("CATEGORY_CONFIDENCE_THRESHOLD", 0.7)
MAX_ATTEMPTS = _int("CATEGORY_MAX_ATTEMPTS", 3)
MIN_CONTEXT_TOKENS = _int("CATEGORY_MIN_CONTEXT_TOKENS", 2)
PROMPT_DESC_MAX = _int("CATEGORY_PROMPT_DESC_MAX", 1500)             # описание заявки в промпте
PROMPT_EXAMPLE_DESC_MAX = _int("CATEGORY_PROMPT_EXAMPLE_DESC_MAX", 500)  # описание few-shot примера
PANEL_TOP_N = _int("PANEL_TOP_N", 3)
PANEL_CONF_THRESHOLD = _float("PANEL_CONF_THRESHOLD", 0.95)

# --- Пул / фон ---
GROUP_FILTER = os.getenv("ASSISTANT_GROUP_FILTER", "первой линии").strip()
POLL_INTERVAL = _int("ASSISTANT_POLL_INTERVAL", 90)
WINDOW_HOURS = _int("ASSISTANT_WINDOW_HOURS", 48)
MAX_PER_POLL = _int("ASSISTANT_MAX_PER_POLL", 25)
POOL_REFRESH_HOURS = _int("ASSISTANT_POOL_REFRESH_HOURS", 12)
RECONCILE_HOURS = _int("ASSISTANT_RECONCILE_HOURS", 6)
# Сколько ещё не сверенных заявок проверять за один проход (GET Ticket на каждую, пауза 0,2 с).
RECONCILE_LIMIT = _int("ASSISTANT_RECONCILE_LIMIT", 600)
PREDICT_TTL_HOURS = _int("ASSISTANT_PREDICT_TTL_HOURS", 24)
POOL_DAYS = _int("CATEGORY_POOL_DAYS", 7)
EMBEDDING_WEIGHT = _float("CATEGORY_EMBEDDING_WEIGHT", 0.6)
# --- Этап 2 точности (все выкл./как раньше по умолчанию) ---
POOL_RESOLVE = _bool("CATEGORY_POOL_RESOLVE", False)             # чистка противоречий в пуле
POOL_RESOLVE_SHARE = _float("CATEGORY_POOL_RESOLVE_SHARE", 0.6)
FEWSHOT_K = _int("CATEGORY_FEWSHOT_K", 4)                        # число few-shot примеров
CORRECTION_BOOST = _float("CATEGORY_CORRECTION_BOOST", 0.5)      # буст автокоррекций в подборе
# --- Этап 3: уверенность = согласие нескольких ответов (по умолчанию выкл.) ---
ENSEMBLE = _bool("CATEGORY_ENSEMBLE", False)
ENSEMBLE_SAMPLES = _int("CATEGORY_ENSEMBLE_SAMPLES", 2)          # число ДОПОЛНИТЕЛЬНЫХ выборок
ENSEMBLE_TEMP = _float("CATEGORY_ENSEMBLE_TEMP", 0.7)
ENSEMBLE_SAMPLER = os.getenv("CATEGORY_ENSEMBLE_SAMPLER", "glm_think").strip() or "glm_think"  # glm_think|glm_nothink|deepseek
ENSEMBLE_RULE = os.getenv("CATEGORY_ENSEMBLE_RULE", "unanimous").strip() or "unanimous"        # unanimous|majority|agreement_only
# --- Этап 4: выбор из вариантов при неуверенности (по умолчанию выкл.) ---
# CATEGORY_CACHE_UNSURE=1 включает этап: поллер кэширует и неуверенные результаты (специалист получает их сразу,
# перепроверки needs_review сохраняются), ядро отдаёт choices/choice_mode, мост v2.4.0 показывает режим выбора.
CACHE_UNSURE = _bool("CATEGORY_CACHE_UNSURE", False)
CHOICE_THRESHOLD = _float("CATEGORY_CHOICE_THRESHOLD", _float("CATEGORY_CONFIDENCE_THRESHOLD", 0.7))  # ниже — режим выбора
CHOICE_MAX = _int("CATEGORY_CHOICE_MAX", 3)                      # сколько вариантов показывать (основной + альтернативы)
ENSEMBLE_MODEL = os.getenv("CATEGORY_ENSEMBLE_MODEL", "vllm/deepseek-v4.1-flash").strip()        # id модели для sampler=deepseek

# --- Триаж критичности заявок 1-й линии (features/triage, по умолчанию выкл.) ---
TRIAGE_ENABLED = _bool("TRIAGE_ENABLED", False)          # фоновая оценка P1–P4 + маршрут
TRIAGE_UI = _bool("TRIAGE_UI", False)                    # 0 = тень: бейдж в GLPI скрыт
TRIAGE_UI_QUIET = _bool("TRIAGE_UI_QUIET", True)        # тихий бейдж «● P2 · ИИ-тест» (тестовый период)
TRIAGE_ALERTS = _bool("TRIAGE_ALERTS", False)            # Telegram-алерт на P1
TRIAGE_GROUP_ID = _int("TRIAGE_GROUP_ID", 25)            # «Команда первой линии»
TRIAGE_POLL_INTERVAL = _int("TRIAGE_POLL_INTERVAL", 60)
TRIAGE_WINDOW_HOURS = _int("TRIAGE_WINDOW_HOURS", 720)   # все открытые заявки группы за 30 дней (их ~50)
TRIAGE_MAX_PER_POLL = _int("TRIAGE_MAX_PER_POLL", 20)
TRIAGE_WORKERS = _int("TRIAGE_WORKERS", 3)
TRIAGE_MASS_WINDOW_MIN = _int("TRIAGE_MASS_WINDOW_MIN", 30)   # соседние заявки для «массового сбоя»
TRIAGE_ALERT_MAX_AGE_MIN = _int("TRIAGE_ALERT_MAX_AGE_MIN", 120)  # старые заявки не алертим (первый запуск)
TRIAGE_UTC_OFFSET = _int("TRIAGE_UTC_OFFSET", 5)         # локальное время магазинов (Казахстан, UTC+5)
TRIAGE_THINKING = _bool("TRIAGE_THINKING", False)       # рассуждение модели (медленнее; reasoning в JSON и так есть)
TRIAGE_STALE_REPORT = _bool("TRIAGE_STALE_REPORT", False)   # утренняя сводка висяков 1-й линии в Telegram
TRIAGE_STALE_HOUR = _int("TRIAGE_STALE_HOUR", 9)            # час отправки, местное время (TRIAGE_UTC_OFFSET)
TRIAGE_STALE_MIN_HOURS = _int("TRIAGE_STALE_MIN_HOURS", 12)  # висяк = открыта дольше N часов
TRIAGE_STALE_DAYS = _int("TRIAGE_STALE_DAYS", 365)          # насколько глубоко искать открытые заявки
TRIAGE_VIOLATIONS = _bool("TRIAGE_VIOLATIONS", False)        # в утренней сводке: закрытия без ожидания ответа инициатора
TRIAGE_FEEDBACK_WAIT_HOURS = _int("TRIAGE_FEEDBACK_WAIT_HOURS", 48)  # сколько ждать ответа инициатора до закрытия
TRIAGE_HOLIDAYS = os.getenv("TRIAGE_HOLIDAYS", "").strip()  # праздники РК: «2026-12-16,2026-12-17,...»
TRIAGE_BURSTS = _bool("TRIAGE_BURSTS", False)            # массовый сбой считает код (bursts.py), а не модель
TRIAGE_BURST_ALERTS = _bool("TRIAGE_BURST_ALERTS", False)  # одно сообщение на всплеск вместо P1 на каждую заявку
TRIAGE_BURST_WINDOW_MIN = _int("TRIAGE_BURST_WINDOW_MIN", 60)
TRIAGE_BURST_MIN_STORES = _int("TRIAGE_BURST_MIN_STORES", 4)
TRIAGE_BURST_P = _float("TRIAGE_BURST_P", 1e-4)            # насколько необычным должен быть всплеск для этого часа
TRIAGE_BURST_HISTORY_DAYS = _int("TRIAGE_BURST_HISTORY_DAYS", 28)
TRIAGE_BURST_COOLDOWN_HOURS = _int("TRIAGE_BURST_COOLDOWN_HOURS", 3)
TRIAGE_P1_GUARD = _bool("TRIAGE_P1_GUARD", False)          # P1 без всплеска и без явного масштаба в тексте → P2 + уточнить

# --- Уборка кэша предсказаний / событий ---
PREDICT_CLEANUP_DAYS = _int("ASSIST_PREDICT_CLEANUP_DAYS", 14)
EVENTS_CLEANUP_DAYS = _int("ASSIST_EVENTS_CLEANUP_DAYS", 90)


def require_llm_config() -> None:
    missing = [n for n, v in (
        ("CATEGORY_LLM_API_KEY/DEEPSEEK_API_KEY", LLM_API_KEY),
        ("CATEGORY_LLM_BASE_URL/DEEPSEEK_BASE_URL", LLM_BASE_URL),
    ) if not v]
    if missing:
        raise SystemExit("Нет LLM-ключа: заполните в .env: " + ", ".join(missing))


def llm_origin_label() -> str:
    """Хост шлюза для /health (без пути и без ключа)."""
    from urllib.parse import urlparse
    try:
        p = urlparse(LLM_BASE_URL)
        return p.netloc or LLM_BASE_URL
    except Exception:
        return LLM_BASE_URL


__all__ = [n for n in dir() if not n.startswith("_")]
