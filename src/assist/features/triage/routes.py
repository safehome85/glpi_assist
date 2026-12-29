"""HTTP API триажа: бейдж для панели заявки и очереди, обратная связь «оценка неверна»."""
from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from assist import settings, storage
from assist.security import check_token

from .prompt import PRIORITIES, ROUTES, kb_context_for_ticket

router = APIRouter(dependencies=[Depends(check_token)])


class TriageFeedbackIn(BaseModel):
    ticket_id: int
    priority: str = ""      # правильный приоритет по мнению специалиста (P1–P4), можно пусто
    route: str = ""         # правильный маршрут, можно пусто
    comment: str = ""


def _db(request: Request) -> str:
    return request.app.state.svc.db_path


def _public(rec: Dict[str, Any]) -> Dict[str, Any]:
    keys = ("ticket_id", "priority", "route", "reasoning", "short_summary", "needs_clarification",
            "time_window", "glpi_priority", "created_at", "alerted_at", "model")
    out = {k: rec.get(k) for k in keys}
    out["waiting_client"] = "[код: Ждём клиента" in (rec.get("reasoning") or "")
    esc_group = ""
    if rec.get("route") == "ESCALATE_L2":
        kb_ctx = kb_context_for_ticket(rec.get("title") or "", "")
        if kb_ctx:
            esc_group = kb_ctx.get("escalation_group") or ""
    out["escalation_group"] = esc_group
    return out


@router.get("/triage/batch")
def triage_batch(request: Request, ids: str = ""):
    try:
        id_list = [int(x) for x in ids.split(",") if x.strip()]
    except ValueError:
        raise HTTPException(status_code=422, detail="ids: список чисел через запятую")
    found = storage.triage_for_ids(_db(request), id_list)
    return {"ui": settings.TRIAGE_UI, "items": {str(k): _public(v) for k, v in found.items()}}


@router.post("/triage/stale-report")
def triage_stale_report(request: Request, send: bool = False):
    """Сводка висяков 1-й линии: send=false — только текст (предпросмотр), send=true — отправить в Telegram."""
    tr = getattr(request.app.state.svc, "triage", None)
    if tr is None:
        raise HTTPException(status_code=503, detail="триаж выключен (TRIAGE_ENABLED=0)")
    if send:
        return {"sent": tr.stale_report_once(force=True) or 0}
    return {"messages": tr.stale_report_preview()}


@router.get("/triage/{ticket_id}")
def triage_get(ticket_id: int, request: Request):
    rec = storage.latest_triage(_db(request), ticket_id)
    if not rec:
        return {"found": False, "ui": settings.TRIAGE_UI, "ticket_id": ticket_id}
    return {"found": True, "ui": settings.TRIAGE_UI, "quiet": settings.TRIAGE_UI_QUIET, **_public(rec)}


@router.post("/triage/feedback")
def triage_feedback(body: TriageFeedbackIn, request: Request):
    pr = body.priority.strip().upper()
    rt = body.route.strip().upper()
    if pr and pr not in PRIORITIES:
        raise HTTPException(status_code=422, detail="priority: P1–P4")
    if rt and rt not in ROUTES:
        raise HTTPException(status_code=422, detail="route: " + ", ".join(ROUTES))
    db = _db(request)
    rec = storage.latest_triage(db, body.ticket_id) or {}
    storage.log_event(db, body.ticket_id, "triage_feedback", {
        "suggested_priority": rec.get("priority"), "suggested_route": rec.get("route"),
        "priority": pr, "route": rt, "comment": body.comment[:500],
    })
    return {"ok": True}
