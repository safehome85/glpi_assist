"""HTTP API фичи «Категории» + общие эндпоинты (events, feedback, stats).

Порты эндпоинтов старого сервера на /api/v1/* с теми же ответами.
"""
from __future__ import annotations

import json
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ValidationError

from assist import storage
from assist.paths import BASE_DIR
from assist.security import check_token

DEPLOY_DIR = BASE_DIR / "deploy"

router = APIRouter(dependencies=[Depends(check_token)])


class SuggestIn(BaseModel):
    ticket_id: int


class PredictTextIn(BaseModel):
    title: str = ""
    description: str = ""
    location: str = ""
    group: str = ""
    requester: str = ""
    ticket_id: int = 0


class FeedbackIn(BaseModel):
    ticket_id: int
    chosen: str
    suggested: str = ""
    ticket_type: str = ""
    title: str = ""
    location: str = ""
    description: str = ""


class EventIn(BaseModel):
    ticket_id: int = 0
    type: str = "unknown"


def _svc(request: Request):
    return request.app.state.svc


async def _parse_body(request: Request, model):
    """JSON из тела независимо от Content-Type.

    Прокси api.php 1.3.0 (без фикса d7c79e4) пересылает POST-тело curl'ом
    без Content-Type — тот шлёт application/x-www-form-urlencoded, и
    FastAPI-валидация модели отвечает 422. Читаем тело сами.
    """
    raw = await request.body()
    try:
        data = json.loads(raw or b"{}")
    except Exception:
        raise HTTPException(status_code=422, detail="тело не является JSON")
    validate = getattr(model, "model_validate", None) or model.parse_obj
    try:
        return validate(data)
    except ValidationError as e:
        raise HTTPException(status_code=422, detail=str(e)[:300])


# ---------------------------------------------------------------- categories

@router.post("/categories/suggest")
async def categories_suggest(request: Request):
    svc = _svc(request)
    payload = await _parse_body(request, SuggestIn)
    # suggest_by_id делает синхронные сетевые вызовы к GLPI/LLM (может занимать
    # десятки секунд при их деградации) — уводим в threadpool, чтобы не блокировать
    # event loop и, с ним, все остальные запросы этого воркера (включая /health).
    result = await run_in_threadpool(svc.suggest_by_id, int(payload.ticket_id))
    status = int(result.get("status") or 0)
    if status:
        raise HTTPException(status_code=status, detail=result.get("error") or "error")
    if not result.get("found"):
        return result
    return svc.attach_ids(result)


@router.post("/categories/solve")
async def categories_solve(request: Request):
    from .solutions import suggest_solution

    svc = _svc(request)
    payload = await _parse_body(request, SuggestIn)
    try:
        result = await run_in_threadpool(suggest_solution, svc, int(payload.ticket_id))
    except Exception as e:
        logger.exception("categories_solve %s: %s", payload.ticket_id, e)
        raise HTTPException(status_code=502, detail="ошибка подбора решения")
    status = int(result.get("status") or 0)
    if status:
        raise HTTPException(status_code=status, detail=result.get("error") or "error")
    return result


@router.get("/categories/solve-cached/{ticket_id}")
def categories_solve_cached(ticket_id: int):
    from .solutions import get_cached_solve

    cached = get_cached_solve(int(ticket_id))
    if cached and cached.get("found"):
        return cached
    return {"found": False}


@router.get("/categories/kb-search")
async def categories_kb_search(request: Request, q: str = ""):
    from .solutions import search_all_kb

    svc = _svc(request)
    items = await run_in_threadpool(search_all_kb, svc, q)
    return {"items": items}


@router.get("/categories/completeness/{ticket_id}")
async def categories_completeness(ticket_id: int, request: Request):
    from .solutions import check_ticket_completeness

    svc = _svc(request)
    res = await run_in_threadpool(check_ticket_completeness, svc, int(ticket_id))
    status = int(res.get("status") or 0)
    if status:
        raise HTTPException(status_code=status, detail=res.get("error") or "error")
    return res


@router.post("/categories/solved-rag/refresh")
async def categories_solved_rag_refresh(request: Request, limit: int = 200):
    from .solutions import refresh_solved_rag_index

    svc = _svc(request)
    return await run_in_threadpool(refresh_solved_rag_index, svc.client, int(limit))


@router.get("/categories/kb-gaps")
async def categories_kb_gaps(request: Request, days: int = 14, min_count: int = 3, with_drafts: bool = False):
    from .kb_gaps import generate_kb_gap_drafts

    svc = _svc(request)
    llm = (getattr(svc, "llm_interactive", None) or svc.llm) if with_drafts else None
    return await run_in_threadpool(
        generate_kb_gap_drafts,
        svc.db_path,
        llm,
        days=int(days),
        min_count=int(min_count),
    )


@router.get("/categories/cached/{ticket_id}")
def categories_cached(ticket_id: int, request: Request):
    svc = _svc(request)
    prompt_hash = getattr(svc, "prompt_hash", None) or None
    cached = storage.get_cached(svc.db_path, int(ticket_id), prompt_hash=prompt_hash)
    if cached and cached["category"]:
        return svc.attach_ids({"found": True, **cached})
    recent = svc.get_recent_suggest(int(ticket_id)) if hasattr(svc, "get_recent_suggest") else None
    if recent and recent.get("category"):
        return svc.attach_ids({"found": True, "ticket_id": int(ticket_id), **recent})
    return {"found": False}


@router.post("/categories/predict-text")
async def categories_predict_text(request: Request):
    payload = await _parse_body(request, PredictTextIn)
    if not payload.title.strip() and not payload.description.strip():
        raise HTTPException(status_code=400, detail="пустая заявка")
    svc = _svc(request)
    try:
        result = await run_in_threadpool(
            svc.predict_ticket,
            title=payload.title, description=payload.description,
            location=payload.location, group=payload.group,
            requester=payload.requester, ticket_id=int(payload.ticket_id or 0),
        )
    except Exception:
        raise HTTPException(status_code=502, detail="модель недоступна")
    tid = int(payload.ticket_id or 0)
    if tid and not result["needs_review"]:
        await run_in_threadpool(svc.predict_and_cache, tid, result)
    await run_in_threadpool(storage.log_event, svc.db_path, tid, "predicted", {
        "category": result["category"], "confidence": result["confidence"],
    })
    return {"found": True, **result}


# ---------------------------------------------------------------- общий

def _squeeze(s: str) -> str:
    """Нормализация пути категории для сравнения (пробелы/регистр не важны)."""
    return " ".join(str(s or "").split()).casefold()


def _identity(request: Request) -> dict:
    """Identity GLPI-пользователя от прокси плагина (X-GLPI-User-Id/Login)."""
    uid = (request.headers.get("x-glpi-user-id") or "").strip()
    login = (request.headers.get("x-glpi-user-login") or "").strip()
    out: dict = {}
    if uid.isdigit():
        out["user_id"] = int(uid)
    if login:
        out["user_login"] = login[:64]
    return out


def _resolve_chosen_category(chosen: str, svc) -> str:
    """Валидирует и нормализует категорию специалиста по таксономии/карте категорий.

    В GLPI 11 селект категории может содержать как полный путь ('Родитель > Лист'),
    так и короткое имя листа ('Лист'). Если известна карта категорий, возвращаем
    канонический полный путь или кидаем 400 для значений вне таксономии.
    """
    raw = str(chosen or "").strip()
    cat_ids = getattr(svc, "category_ids", None) or {}
    if not cat_ids:
        return raw
    taxonomy = list(getattr(svc, "taxonomy", None) or [])
    candidates = taxonomy + [k for k in cat_ids if k not in taxonomy]
    target_sq = _squeeze(raw)
    for c in candidates:
        if _squeeze(c) == target_sq:
            return c
    target_leaf_sq = _squeeze(raw.split(">")[-1])
    if target_leaf_sq:
        for c in candidates:
            if _squeeze(c.split(">")[-1]) == target_leaf_sq:
                return c
    raise HTTPException(status_code=400, detail="категория вне таксономии GLPI")


@router.post("/feedback")
async def feedback(request: Request):
    from assist.paths import CORRECTIONS_FILE
    from assist.text import clean_html_text
    from .corrections import apply_corrections_to_pool, correction_store

    payload = await _parse_body(request, FeedbackIn)
    svc = _svc(request)
    if not payload.chosen.strip():
        raise HTTPException(status_code=400, detail="нужны ticket_id и chosen")
    # A1: принимаем коррекцию только для категории из таксономии GLPI
    canonical_chosen = _resolve_chosen_category(payload.chosen, svc)

    title = payload.title.strip()
    description = payload.description.strip()
    location = payload.location.strip()
    ticket_type = str(payload.ticket_type or "").strip()
    if ticket_type not in ("1", "2"):
        ticket_type = ""
    client = getattr(svc, "client", None)
    if (not title or not description or not ticket_type) and payload.ticket_id > 0 and hasattr(client, "get_ticket"):
        try:
            t = await run_in_threadpool(client.get_ticket, int(payload.ticket_id))
        except Exception:
            t = None
        if isinstance(t, dict):
            if not title:
                title = clean_html_text(t.get("name"))
            if not description:
                description = clean_html_text(t.get("content"))
            if not location:
                location = clean_html_text(t.get("locations_id"))
            if not ticket_type:
                raw_t = str(t.get("type") or "").strip()
                if raw_t in ("1", "2"):
                    ticket_type = raw_t

    suggested_clean = str(payload.suggested or "").strip()
    not_category = suggested_clean if (suggested_clean and suggested_clean.casefold() != canonical_chosen.casefold()) else ""

    corr_path = str(CORRECTIONS_FILE)

    def _write_correction() -> None:
        # correction_store лочит по пути файла: конкурентный /feedback и фоновый
        # reconcile_once не затирают правки друг друга (были независимые
        # read-modify-write без синхронизации — правка специалиста терялась молча).
        with correction_store(corr_path) as store:
            store.add(payload.ticket_id, canonical_chosen,
                      title=title[:200],
                      location=location,
                      description=description[:1500],
                      ticket_type=ticket_type,
                      not_category=not_category)
        if hasattr(svc, "pool"):
            lock = getattr(svc, "_pool_lock", None)
            if lock is not None:
                with lock:
                    svc.pool = apply_corrections_to_pool(list(svc.pool or []), corr_path)
            else:
                svc.pool = apply_corrections_to_pool(list(svc.pool or []), corr_path)

    try:
        await run_in_threadpool(_write_correction)
    except Exception:
        raise HTTPException(status_code=500, detail="не сохранено")
    await run_in_threadpool(storage.log_event, svc.db_path, payload.ticket_id, "feedback", {
        "suggested": payload.suggested or "", "chosen": canonical_chosen,
        **_identity(request),
    })
    return {"ok": True}


@router.post("/events")
async def events(request: Request):
    svc = _svc(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="нужен JSON")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="нужен JSON-объект")
    tid = int(body.get("ticket_id") or 0)
    ev_type = str(body.get("type") or "unknown")
    ev_payload = {k: v for k, v in body.items() if k not in ("ticket_id", "type")}
    ev_payload.update(_identity(request))
    await run_in_threadpool(storage.log_event, svc.db_path, tid, ev_type, ev_payload)
    return {"ok": True}


# ---------------------------------------------------------------- B1: статус

def _ping_llm(svc) -> Dict[str, Any]:
    """Лёгкий ping LLM (B1: кнопка «Проверить соединение»). Не кидает исключений."""
    import time as _t
    import requests
    from assist.settings import LLM_API_KEY, LLM_BASE_URL, LLM_MODEL
    base = (LLM_BASE_URL or "").rstrip("/")
    if not base:
        return {"llm_ok": None, "llm_error": "LLM не настроен"}
    model = _get_llm_model(svc) or LLM_MODEL
    api_key = _get_llm_key(svc) or LLM_API_KEY
    llm = getattr(svc, "llm", None)
    session = getattr(llm, "_session", None)
    post_fn = session.post if hasattr(session, "post") else requests.post
    t0 = _t.time()
    try:
        resp = post_fn(
            base + "/chat/completions",
            headers={"Authorization": "Bearer " + api_key, "Content-Type": "application/json"},
            json={"model": model, "messages": [{"role": "user", "content": "ping"}], "max_tokens": 1},
            timeout=5,
        )
        ms = int((_t.time() - t0) * 1000)
        return {"llm_ok": resp.status_code < 500, "llm_ms": ms,
                "llm_error": None if resp.status_code < 400 else f"HTTP {resp.status_code}"}
    except Exception as e:
        return {"llm_ok": False, "llm_ms": int((_t.time() - t0) * 1000), "llm_error": str(e)[:120]}


def _get_llm_key(svc) -> str:
    llm = getattr(svc, "llm", None)
    return getattr(llm, "api_key", "") or ""


def _get_llm_model(svc) -> str:
    llm = getattr(svc, "llm", None)
    return getattr(llm, "model", "") or getattr(svc, "model_label", "")


@router.get("/admin/status")
async def admin_status(request: Request):
    """B1: состояние ядра для кнопки «Проверить соединение»."""
    from assist import __version__
    from assist.settings import llm_origin_label

    svc = _svc(request)
    out = {
        "version": __version__,
        "model": getattr(svc, "model_label", "") or _get_llm_model(svc),
        "llm_host": llm_origin_label(),
        "taxonomy_count": len(getattr(svc, "taxonomy", None) or []),
        "pool_size": len(getattr(svc, "pool", None) or []),
        "prompt_hash": getattr(svc, "prompt_hash", ""),
        "taxonomy_updated_at": getattr(svc, "taxonomy_updated_at", None),
    }
    out.update(await run_in_threadpool(_ping_llm, svc))
    return out


@router.get("/admin/plugin-info")
def admin_plugin_info():
    """Информация о последней собранной версии плагина для автообновления."""
    import re
    latest_zip = DEPLOY_DIR / "skillassist-latest.zip"
    version = "1.5.0"
    candidates = []
    if DEPLOY_DIR.exists():
        for p in DEPLOY_DIR.glob("skillassist-*.zip"):
            if p.name == "skillassist-latest.zip":
                continue
            m = re.search(r"skillassist-(\d+\.\d+\.\d+)\.zip", p.name)
            if m:
                candidates.append((tuple(map(int, m.group(1).split("."))), m.group(1), p))
    if candidates:
        candidates.sort()
        version = candidates[-1][1]
    return {
        "version": version,
        "filename": f"skillassist-{version}.zip",
        "has_package": latest_zip.exists() or bool(candidates),
        "download_url": "/api/v1/admin/plugin-download",
    }


@router.get("/admin/plugin-download")
def admin_plugin_download():
    """Скачивание последнего архива плагина для автообновления."""
    import re
    from fastapi.responses import FileResponse
    latest_zip = DEPLOY_DIR / "skillassist-latest.zip"
    if latest_zip.exists():
        return FileResponse(str(latest_zip), media_type="application/zip", filename=latest_zip.name)
    candidates = []
    if DEPLOY_DIR.exists():
        for p in DEPLOY_DIR.glob("skillassist-*.zip"):
            m = re.search(r"skillassist-(\d+\.\d+\.\d+)\.zip", p.name)
            if m:
                candidates.append((tuple(map(int, m.group(1).split("."))), p))
    if candidates:
        candidates.sort()
        best_path = candidates[-1][1]
        return FileResponse(str(best_path), media_type="application/zip", filename=best_path.name)
    raise HTTPException(status_code=404, detail="архив плагина не найден")


# ---------------------------------------------------------------- B3: очередь

@router.get("/categories/queue")
async def categories_queue(request: Request, limit: int = 50):
    """C1: открытые заявки без категории + готовые предсказания (кэш).

    GLPI пишет только человек: ядро лишь отдаёт список — специалист открывает
    заявку, панель разворачивается сама.
    """
    svc = _svc(request)
    try:
        limit = max(1, min(int(limit), 100))
    except (TypeError, ValueError):
        limit = 50
    items = await run_in_threadpool(svc.queue_items, limit)
    return {"items": items}


@router.get("/categories/queue_page")
async def categories_queue_page(request: Request) -> Response:
    """C1 без обновления плагина: HTML-страница очереди, отдаваемая ядром.

    Проксируется доменом GLPI как /plugins/skillassist/js/api.php?p=categories/queue_page
    (путь без query проходит regex api.php и в 1.3.0) — обновление файлов
    плагина на сервере не требуется. Ссылки на заявки относительные
    (/front/ticket.form.php?id=N) — работают в любом контуре через прокси.
    """
    svc = _svc(request)
    items = await run_in_threadpool(svc.queue_items, 100)

    def esc(s: Any) -> str:
        return (str(s or "").replace("&", "&amp;").replace("<", "&lt;")
                .replace(">", "&gt;").replace('"', "&quot;"))

    rows = []
    for it in items:
        tid = esc(it.get("id", ""))
        title = esc(it.get("title") or "(без темы)")
        date = esc((it.get("date") or "")[:16].replace("T", " "))
        pred = esc(it.get("predicted") or "— предсказание считается —")
        conf = it.get("confidence")
        conf_txt = f" ({int(round(conf * 100))}%)" if isinstance(conf, (int, float)) else ""
        rows.append(
            "<tr>"
            f'<td class="num">{tid}</td>'
            f'<td><a href="/front/ticket.form.php?id={tid}" target="_blank" rel="noopener">{title}</a></td>'
            f"<td>{date}</td>"
            f"<td>{pred}{conf_txt}</td>"
            "</tr>"
        )
    body = "".join(rows) or '<tr><td colspan="4" class="empty">Нет открытых заявок без категории 🎉</td></tr>'
    html = (
        '<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        "<title>GLPI Ассистент — очередь без категории</title>"
        "<style>"
        "body{font:14px/1.5 -apple-system,Segoe UI,Roboto,sans-serif;margin:24px;color:#1f2328;background:#f6f8fa}"
        "h1{font-size:18px;margin:0 0 4px}.sub{color:#57606a;margin:0 0 16px}"
        "table{border-collapse:collapse;width:100%;background:#fff;border:1px solid #d0d7de;border-radius:8px;overflow:hidden}"
        "th,td{padding:8px 12px;border-bottom:1px solid #d8dee4;text-align:left;vertical-align:top}"
        "th{background:#f6f8fa;font-size:12px;text-transform:uppercase;letter-spacing:.04em;color:#57606a}"
        "tr:last-child td{border-bottom:0}td.num{color:#57606a;white-space:nowrap}"
        "a{color:#0969da;text-decoration:none}a:hover{text-decoration:underline}"
        ".empty{text-align:center;color:#57606a;padding:24px}"
        ".bar{display:flex;justify-content:space-between;align-items:center;margin-bottom:8px}"
        "button{font:inherit;border:1px solid #d0d7de;background:#fff;border-radius:6px;padding:4px 12px;cursor:pointer}"
        "button:hover{background:#f3f4f6}"
        "</style></head><body>"
        "<h1>🤖 GLPI Ассистент — очередь без категории</h1>"
        '<p class="sub">Открытые заявки без категории за 7 дней. Открыв заявку, специалист видит '
        "подсказку панели и ставит категорию сам — GLPI всегда пишет человек.</p>"
        '<div class="bar"><span>Заявок: <b>' + str(len(items)) + "</b></span>"
        '<button onclick="location.reload()">Обновить</button></div>'
        "<table><thead><tr><th>№</th><th>Тема</th><th>Создана</th><th>Предсказание ИИ</th></tr></thead>"
        "<tbody>" + body + "</tbody></table>"
        "<script>setTimeout(function(){location.reload()},60000);</script>"
        "</body></html>"
    )
    return Response(content=html, media_type="text/html")


@router.get("/stats")
def stats(request: Request):
    svc = _svc(request)
    counts = storage.event_type_counts(svc.db_path, days=7)
    total_pred = storage.count_predictions(svc.db_path)
    shown = counts.get("shown", 0)
    applied = counts.get("applied", 0)
    feedback = counts.get("feedback", 0)
    return {
        "predictions_cached": total_pred,
        "week": {
            "shown": shown,
            "applied": applied,
            "applied_pct": round(100 * applied / shown, 1) if shown else None,
            "corrections_from_specialists": feedback,
            "other": {k: v for k, v in counts.items() if k not in ("shown", "applied", "feedback")},
            "top_mismatches": storage.top_mismatch_pairs(svc.db_path, days=7, limit=10),
        },
        "dislikes": storage.dislike_summary(svc.db_path, days=7),
    }


@router.post("/admin/digest")
async def admin_digest(request: Request):
    """Ручная/тестовая отправка ежедневной сводки в Telegram."""
    import os
    from .digest import build_digest_text, send_telegram_message

    svc = _svc(request)
    token = (os.getenv("ASSIST_TG_BOT_TOKEN") or "").strip()
    chat_id = (os.getenv("ASSIST_TG_CHAT_ID") or "").strip()
    label = (os.getenv("ASSIST_CONTOUR_LABEL") or "").strip()
    if not token or not chat_id:
        return {"ok": False, "sent": False, "error": "ASSIST_TG_BOT_TOKEN / ASSIST_TG_CHAT_ID не заданы"}
    text = await run_in_threadpool(build_digest_text, svc.db_path, label)
    sent = await run_in_threadpool(send_telegram_message, token, chat_id, text)
    return {"ok": sent, "sent": sent}


@router.post("/admin/kb-proposals")
async def admin_kb_proposals(request: Request):
    """Ручной запуск «Куратора БЗ»: черновики новых статей по повторяющимся заявкам."""
    import os
    from .kb_curator import send_kb_proposals

    svc = _svc(request)
    token = (os.getenv("ASSIST_TG_BOT_TOKEN") or "").strip()
    chat_id = (os.getenv("ASSIST_TG_KB_CHAT_ID") or os.getenv("ASSIST_TG_CHAT_ID") or "").strip()
    if not token or not chat_id:
        return {"ok": False, "sent": 0, "error": "ASSIST_TG_BOT_TOKEN / ASSIST_TG_CHAT_ID не заданы"}
    sent = await run_in_threadpool(send_kb_proposals, svc)
    return {"ok": True, "sent": sent}
