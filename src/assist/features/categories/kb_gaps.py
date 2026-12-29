"""Wave 37: Авто-пополнение БЗ из «белых пятен» (KB Gap Auto-Drafting)."""
from __future__ import annotations

import json
import logging
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from assist import storage
from .prompt import _extract_json

logger = logging.getLogger("assist.categories.kb_gaps")


def collect_gap_clusters(
    db_path: str,
    *,
    days: int = 14,
    min_count: int = 3,
    limit: int = 10,
) -> List[Dict[str, Any]]:
    """Группирует события kb_gap и solve_dislike по категории для выявления пробелов в БЗ."""
    since = (datetime.now(timezone.utc) - timedelta(days=max(1, days))).strftime("%Y-%m-%d %H:%M:%S")
    by_cat: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    with closing(storage.connect(db_path)) as conn:
        rows = conn.execute(
            "SELECT ticket_id, type, payload, created_at FROM events "
            "WHERE type IN ('kb_gap', 'solve_dislike') AND created_at >= ? "
            "ORDER BY id DESC LIMIT 500",
            (since,),
        ).fetchall()
    seen_tids: set[int] = set()
    for r in rows:
        tid = int(r["ticket_id"] or 0)
        if tid in seen_tids:
            continue
        seen_tids.add(tid)
        try:
            payload = json.loads(r["payload"] or "{}") if r["payload"] else {}
        except Exception:
            payload = {}
        cat = str(payload.get("category") or "Без категории").strip()
        by_cat[cat].append({
            "ticket_id": tid,
            "event": r["type"],
            "title": str(payload.get("title") or "").strip(),
            "summary": str(payload.get("summary") or payload.get("reason_tag") or "").strip(),
        })
    clusters: List[Dict[str, Any]] = []
    for cat, items in by_cat.items():
        if len(items) < min_count:
            continue
        clusters.append({
            "category": cat,
            "count": len(items),
            "samples": items[:8],
        })
    clusters.sort(key=lambda c: c["count"], reverse=True)
    return clusters[:limit]


def draft_kb_article_from_cluster(llm: Any, cluster: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Генерирует черновик статьи в формате kb_pilot по кластеру заявок-пробелов."""
    if not llm or not cluster.get("samples"):
        return None
    lines = [
        f"- #{it['ticket_id']}: {it.get('title') or ''} | {it.get('summary') or ''}"
        for it in cluster["samples"][:6]
    ]
    prompt = (
        "Ты — редактор Базы знаний 1-й линии ИТ-поддержки ритейла.\n"
        "По повторяющимся заявкам без статьи в БЗ составь черновик новой статьи в формате kb_pilot.\n"
        f"Категория: {cluster['category']} (случаев: {cluster['count']})\n"
        "Примеры заявок:\n" + "\n".join(lines) + "\n\n"
        "Ответь ТОЛЬКО валидным JSON:\n"
        '{"title": "<заголовок>", "section": "<раздел>", "symptoms": "<симптомы>", '
        '"clarify": "<что уточнить>", "steps": ["шаг 1", "шаг 2"], '
        '"escalation_group": "<группа эскалации>", "reply_template": "<шаблон ответа клиенту>"}'
    )
    try:
        raw = llm.complete([{"role": "user", "content": prompt}])
        obj = _extract_json(raw) or {}
    except Exception as e:
        logger.warning("kb_gap draft error: %s", e)
        return None
    if not obj.get("title"):
        return None
    return {
        "category": cluster["category"],
        "count": cluster["count"],
        "title": str(obj.get("title") or "").strip(),
        "section": str(obj.get("section") or cluster["category"]).strip(),
        "symptoms": str(obj.get("symptoms") or "").strip(),
        "clarify": str(obj.get("clarify") or "").strip(),
        "steps": [str(s).strip() for s in (obj.get("steps") or []) if str(s).strip()],
        "escalation_group": str(obj.get("escalation_group") or "").strip(),
        "reply_template": str(obj.get("reply_template") or "").strip(),
    }


def generate_kb_gap_drafts(
    db_path: str,
    llm: Any = None,
    *,
    days: int = 14,
    min_count: int = 3,
    max_clusters: int = 5,
) -> Dict[str, Any]:
    clusters = collect_gap_clusters(db_path, days=days, min_count=min_count, limit=max_clusters)
    drafts: List[Dict[str, Any]] = []
    if llm is not None:
        for cl in clusters:
            d = draft_kb_article_from_cluster(llm, cl)
            if d:
                drafts.append(d)
    return {"clusters": clusters, "drafts": drafts}
