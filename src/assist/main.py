"""Точка входа FastAPI: сборка приложения, реестр фич, фоновые потоки."""
from __future__ import annotations

import logging
import threading
from contextlib import asynccontextmanager
from datetime import datetime
from typing import List, Optional

from fastapi import FastAPI

from . import __version__, storage
from .bridge.routes import router as bridge_router
from .logging_setup import setup_logging
from .paths import CORRECTIONS_FILE, DB_PATH, POOL_FILE, RULES_FILE
from .settings import (
    ASSIST_HOST,
    ASSIST_PORT,
    GROUP_FILTER,
    LLM_API_KEY,
    LLM_BASE_URL,
    LLM_INTERACTIVE_RETRIES,
    LLM_INTERACTIVE_TIMEOUT,
    LLM_MAX_RETRIES,
    LLM_MAX_TOKENS,
    LLM_DISABLE_THINKING,
    LLM_DISABLE_THINKING_INTERACTIVE,
    LLM_MODEL,
    LLM_TEMPERATURE,
    LLM_TIMEOUT,
    TRIAGE_ENABLED,
    TRIAGE_GROUP_ID,
    TRIAGE_THINKING,
    TRIAGE_UI,
    llm_origin_label,
    require_llm_config,
)

logger = logging.getLogger("assist.main")

_started_at = datetime.now().isoformat(timespec="seconds")


def build_real_components():
    """Реальные компоненты для прода (требуют заполненного .env)."""
    from .features.categories.service import CategoriesService
    from .features.categories.taxonomy import fetch_taxonomy, load_taxonomy, parent_categories
    from .glpi_client import GLPIClient
    from .llm_client import LLMClient

    client = GLPIClient(persistent=True)
    client.init_session()
    llm = LLMClient(
        api_key=LLM_API_KEY, base_url=LLM_BASE_URL, model=LLM_MODEL,
        temperature=LLM_TEMPERATURE, timeout=LLM_TIMEOUT,
        max_retries=LLM_MAX_RETRIES, json_mode=True,
        max_tokens=LLM_MAX_TOKENS or None, disable_thinking=LLM_DISABLE_THINKING,
    )
    llm_interactive = LLMClient(
        api_key=LLM_API_KEY, base_url=LLM_BASE_URL, model=LLM_MODEL,
        temperature=LLM_TEMPERATURE, timeout=LLM_INTERACTIVE_TIMEOUT,
        max_retries=LLM_INTERACTIVE_RETRIES, json_mode=True,
        max_tokens=LLM_MAX_TOKENS or None, retry_on_timeout=False,
        disable_thinking=LLM_DISABLE_THINKING or LLM_DISABLE_THINKING_INTERACTIVE,
    )
    try:
        taxonomy = load_taxonomy()
    except Exception:
        taxonomy = fetch_taxonomy(client)
    if not taxonomy:
        logger.warning(
            "taxonomy пуста после загрузки (кэш и GLPI не дали категорий) — "
            "предсказания будут деградировать до полного обновления"
        )
    svc = CategoriesService(
        client=client, llm=llm, llm_interactive=llm_interactive, db_path=str(DB_PATH),
        taxonomy=taxonomy, corrections_path=str(CORRECTIONS_FILE),
        parent_set=parent_categories(taxonomy),
        pool_parquet=str(POOL_FILE),
        group_filter=GROUP_FILTER,
        model_label=LLM_MODEL,
    )
    svc.reload_pool_from_cache()
    svc.triage = build_triage(client) if TRIAGE_ENABLED else None
    try:
        svc.refresh_category_ids()
    except Exception as e:  # не критично: мост сработает по текстовому матчингу
        logger.warning("category_ids не построены: %s", e)
    return client, llm, taxonomy, svc


def build_triage(client):
    """Сервис триажа 1-й линии (отдельный LLM-клиент: без рассуждения, короткий таймаут)."""
    from .features.triage.service import TriageService
    from .llm_client import LLMClient
    from .paths import TRIAGE_PROMPT_FILE

    system_prompt = TRIAGE_PROMPT_FILE.read_text(encoding="utf-8")
    llm = LLMClient(
        api_key=LLM_API_KEY, base_url=LLM_BASE_URL, model=LLM_MODEL,
        temperature=0.0, timeout=60, max_retries=2, json_mode=True,
        max_tokens=LLM_MAX_TOKENS or None, disable_thinking=not TRIAGE_THINKING,
    )
    logger.info("триаж включён: группа %s, промпт %s", TRIAGE_GROUP_ID, TRIAGE_PROMPT_FILE)
    return TriageService(client=client, llm=llm, db_path=str(DB_PATH),
                         system_prompt=system_prompt, model_label=LLM_MODEL)


def create_app(
    client=None,
    llm=None,
    taxonomy: Optional[List[str]] = None,
    svc=None,
    start_jobs: bool = True,
) -> FastAPI:
    """Фабрика приложения. Все компоненты инъецируемы — тесты идут с фейками."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        setup_logging()
        # Дефолтный anyio-лимитер (40 потоков) делят все run_in_threadpool-вызовы
        # (suggest/predict-text/feedback/events). При деградации GLPI/LLM несколько
        # одновременно открытых специалистами заявок могут занять весь пул и
        # подвинуть остальные запросы в очередь — расширяем запас заранее.
        import anyio.to_thread

        anyio.to_thread.current_default_thread_limiter().total_tokens = 100
        if svc is None:
            require_llm_config()
            storage.init_db(str(DB_PATH))
            _client, _llm, _tax, real_svc = build_real_components()
            app.state.svc = real_svc
        else:
            storage.init_db(svc.db_path)
            app.state.svc = svc
        if start_jobs:
            from assist.features.categories.solutions import warmup_local_kb_embeddings

            threading.Thread(target=warmup_local_kb_embeddings, name="assist-kb-embed", daemon=True).start()
            loops = list(app.state.svc.loops())
            triage = getattr(app.state.svc, "triage", None)
            if triage is not None:
                loops += triage.loops()
            for name, loop in loops:
                threading.Thread(target=loop, name=f"assist-{name}", daemon=True).start()
            logger.info("фоновые потоки запущены")
        logger.info("assist v%s запущен", __version__)
        yield
        logger.info("assist остановлен")

    app = FastAPI(title="GLPI AI Assistant", version=__version__, lifespan=lifespan)

    @app.get("/health")
    def health():
        s = app.state.svc
        return {
            "ok": True,
            "version": __version__,
            "model": getattr(s, "model_label", ""),
            "llm_host": llm_origin_label(),
            "prompt_hash": getattr(s, "prompt_hash", ""),
            "pool_size": len(s.pool),
            "pool_ts": s.pool_ts,
            "last_poll": s.last_poll,
            "last_reconcile": s.last_reconcile,
            "triage_last_poll": getattr(getattr(s, "triage", None), "last_poll", None),
            "started": _started_at,
        }

    app.include_router(bridge_router)
    from .features import Feature, register
    from .features.categories.routes import router as categories_router

    categories = Feature(
        name="categories",
        title="Подсказки категорий",
        router=categories_router,
        enabled=True,
        description="Топ-3 категории заявки по правилам v4 + few-shot + LLM",
        slots={
            "suggest": {"method": "POST", "path": "/api/v1/categories/suggest",
                        "body": {"ticket_id": "int"}},
            "cached": {"method": "GET", "path": "/api/v1/categories/cached/{ticket_id}"},
            "predict_text": {"method": "POST", "path": "/api/v1/categories/predict-text"},
            "feedback": {"method": "POST", "path": "/api/v1/feedback"},
            "events": {"method": "POST", "path": "/api/v1/events"},
        },
    )
    register(categories)
    app.include_router(categories.router, prefix="/api/v1")

    from .features.triage.routes import router as triage_router

    triage = Feature(
        name="triage",
        title="Критичность заявки",
        router=triage_router,
        enabled=TRIAGE_UI,   # в режиме тени мост бейдж не рисует
        description="Приоритет P1–P4 и маршрут (1-я линия / 2-я линия / выезд)",
        slots={
            "get": {"method": "GET", "path": "/api/v1/triage/{ticket_id}"},
            "batch": {"method": "GET", "path": "/api/v1/triage/batch"},
            "feedback": {"method": "POST", "path": "/api/v1/triage/feedback"},
        },
    )
    register(triage)
    app.include_router(triage.router, prefix="/api/v1")
    return app


app = create_app(start_jobs=True)


def main() -> None:
    import uvicorn

    uvicorn.run("assist.main:app", host=ASSIST_HOST, port=ASSIST_PORT, log_level="info")


if __name__ == "__main__":
    main()
