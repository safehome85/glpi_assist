"""Wave 14: «Куратор БЗ» — отбор повторяющихся решённых заявок без статьи в БЗ и генерация черновиков."""
from __future__ import annotations

import hashlib
import logging
import os
from datetime import datetime
from typing import Any, Dict, List, Optional

from assist import storage
from assist.settings import GLPI_URL

from .followups import fetch_followups_batch
from .prompt import _extract_json
from .retrieval import significant_tokens
from .solutions import _is_substantive, get_cached_kb, match_kb_articles

logger = logging.getLogger("assist.categories.kb_curator")


def _cluster_key(category: str, tokens: set[str]) -> str:
    core = sorted(tokens)[:4]
    raw = f"{category.strip().lower()}|{' '.join(core)}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def find_kb_candidates(
    pool: List[Dict[str, Any]],
    kb_items: List[Dict[str, Any]],
    *,
    min_cluster: int = 2,
    max_candidates: int = 3,
    scan_limit: int = 600,
) -> List[Dict[str, Any]]:
    """Находит повторяющиеся кластеры заявок из пула, по которым нет статьи в БЗ GLPI."""
    if not pool:
        return []
    clusters: List[Dict[str, Any]] = []
    # Берём свежую часть пула (последние scan_limit записей)
    for rec in reversed(pool[-scan_limit:]):
        tid = int(rec.get("id") or 0)
        title = str(rec.get("title") or "").strip()
        desc = str(rec.get("description") or "").strip()
        cat = str(rec.get("category") or "").strip()
        if not tid or not title or not cat:
            continue
        toks = significant_tokens(f"{title} {desc}")
        if len(toks) < 2:
            continue
        # Пропускаем темы, которые уже покрыты статьёй в БЗ
        if kb_items and match_kb_articles(title, desc, kb_items):
            continue

        matched_cluster = None
        for cl in clusters:
            if cl["category"] != cat:
                continue
            overlap = len(toks & cl["tokens"])
            if overlap >= 2 and overlap / max(1, min(len(toks), len(cl["tokens"]))) >= 0.4:
                matched_cluster = cl
                break
        if matched_cluster is not None:
            matched_cluster["tickets"].append(rec)
            matched_cluster["ticket_ids"].append(tid)
            matched_cluster["tokens"] &= toks
            if not matched_cluster["tokens"]:
                matched_cluster["tokens"] = set(toks)
        else:
            clusters.append({
                "category": cat,
                "tokens": set(toks),
                "tickets": [rec],
                "ticket_ids": [tid],
            })

    recurring = [c for c in clusters if len(c["tickets"]) >= min_cluster]
    recurring.sort(key=lambda c: len(c["tickets"]), reverse=True)
    for cl in recurring:
        cl["cluster_key"] = _cluster_key(cl["category"], cl["tokens"])
    return recurring[:max_candidates]


def _already_proposed(db_path: str, cluster_key: str) -> bool:
    try:
        with storage.connect(db_path) as con:
            rows = con.execute(
                "SELECT payload FROM events WHERE type='tg_kb_proposal' ORDER BY id DESC LIMIT 200"
            ).fetchall()
            for r in rows:
                if cluster_key in str(r["payload"] or ""):
                    return True
    except Exception:
        return False
    return False


def _ran_today(db_path: str, today_prefix: str) -> bool:
    try:
        with storage.connect(db_path) as con:
            row = con.execute(
                "SELECT created_at FROM events WHERE type='tg_kb_curator_run' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            return bool(row and str(row["created_at"] or "").startswith(today_prefix))
    except Exception:
        return False


def _collect_cluster_evidence(client: Any, ticket_ids: List[int]) -> List[Dict[str, Any]]:
    tids = ticket_ids[:3]
    fu_map = fetch_followups_batch(client, tids, max_chars=700) if tids else {}
    evidence: List[Dict[str, Any]] = []
    for tid in tids:
        sol = client.get_ticket_solutions(tid) if hasattr(client, "get_ticket_solutions") else ""
        fu = fu_map.get(tid, "")
        combined = " | ".join(p for p in (sol, fu) if p)
        if _is_substantive(combined):
            evidence.append({"id": tid, "solution": sol, "followups": fu})
    return evidence


def generate_kb_draft(
    llm: Any,
    *,
    category: str,
    tickets: List[Dict[str, Any]],
    evidence: List[Dict[str, Any]],
) -> Optional[Dict[str, str]]:
    """Генерирует структурированный 4-блочный черновик статьи БЗ по решённым заявкам."""
    if not evidence:
        return None
    parts = [f"Категория GLPI: {category}", "\nПримеры заявок:"]
    for t in tickets[:3]:
        parts.append(f"- #{t.get('id')}: {t.get('title')} — {str(t.get('description') or '')[:300]}")
    parts.append("\nРешения и переписка:")
    for ev in evidence:
        s = f"Решение: {ev['solution']}; " if ev.get("solution") else ""
        f = f"Переписка: {ev['followups']}" if ev.get("followups") else ""
        parts.append(f"- #{ev['id']}: {s}{f}")

    prompt = (
        "Ты — «Куратор Базы знаний» ИТ-поддержки. На основе уже решённых похожих заявок составь "
        "структурированный черновик статьи для Базы знаний GLPI (для специалистов 1-й линии).\n"
        "Ответь ТОЛЬКО валидным JSON:\n"
        '{"title": "<чёткий поисковый заголовок статьи>", '
        '"symptoms": "<как выглядит обращение / симптомы>", '
        '"clarify": "<что нужно уточнить у клиента и чего НЕ спрашивать лишнего>", '
        '"resolution": "<пошаговое решение на 1-й линии или кому/на какую линию передать>"}\n\n'
        + "\n".join(parts)
    )
    raw = llm.complete([{"role": "user", "content": prompt}])
    parsed = _extract_json(raw) or {}
    title = str(parsed.get("title") or "").strip()
    symptoms = str(parsed.get("symptoms") or "").strip()
    clarify = str(parsed.get("clarify") or "").strip()
    resolution = str(parsed.get("resolution") or "").strip()
    if not title or not resolution:
        return None
    return {
        "title": title,
        "symptoms": symptoms,
        "clarify": clarify,
        "resolution": resolution,
    }


def _format_proposal_message(
    draft: Dict[str, str],
    *,
    category: str,
    ticket_ids: List[int],
    label: str = "",
) -> str:
    base = (GLPI_URL or "https://glpi.example.com").rstrip("/")
    prefix = f"[{label}] " if label else ""
    links = ", ".join(f"#{tid} ({base}/front/ticket.form.php?id={tid})" for tid in ticket_ids[:4])
    lines = [
        f"📝 {prefix}Куратор БЗ: предложение новой статьи",
        f"Заголовок: {draft['title']}",
        f"Раздел / категория: Для ИИ ({category})",
        "",
        f"Симптомы: {draft['symptoms']}",
        f"Что уточнить: {draft['clarify']}",
        f"Решение / куда передать: {draft['resolution']}",
        "",
        f"Источники: {links}",
        f"Создать статью в GLPI: {base}/front/knowbaseitem.form.php",
    ]
    return "\n".join(lines)


def send_kb_proposals(
    svc: Any,
    *,
    max_candidates: int = 3,
    min_cluster: int = 2,
    token: str = "",
    chat_id: str = "",
) -> int:
    """Находит повторяющиеся решённые заявки без статьи в БЗ и шлёт черновики в Telegram."""
    tok = (token or os.getenv("ASSIST_TG_BOT_TOKEN") or "").strip()
    cid = (chat_id or os.getenv("ASSIST_TG_KB_CHAT_ID") or os.getenv("ASSIST_TG_CHAT_ID") or "").strip()
    if not tok or not cid:
        return 0
    pool = svc._pool_snapshot() if hasattr(svc, "_pool_snapshot") else []
    if not pool:
        return 0
    kb_items = get_cached_kb(svc.client)
    candidates = find_kb_candidates(
        pool, kb_items, min_cluster=min_cluster, max_candidates=max_candidates * 2,
    )
    if not candidates:
        return 0

    from .digest import send_telegram_message

    label = (os.getenv("ASSIST_CONTOUR_LABEL") or "").strip()
    sent = 0
    for cl in candidates:
        if sent >= max_candidates:
            break
        ckey = cl["cluster_key"]
        if _already_proposed(svc.db_path, ckey):
            continue
        evidence = _collect_cluster_evidence(svc.client, cl["ticket_ids"])
        draft = generate_kb_draft(
            svc.llm, category=cl["category"], tickets=cl["tickets"], evidence=evidence,
        )
        if not draft:
            continue
        msg = _format_proposal_message(
            draft, category=cl["category"], ticket_ids=cl["ticket_ids"], label=label,
        )
        if send_telegram_message(tok, cid, msg):
            storage.log_event(svc.db_path, int(cl["ticket_ids"][0]), "tg_kb_proposal", {
                "cluster_key": ckey,
                "title": draft["title"][:120],
                "tickets": cl["ticket_ids"][:5],
            })
            sent += 1
    return sent


def maybe_send_kb_proposals(
    svc: Any,
    *,
    target_hour: int = 10,
    now: Optional[datetime] = None,
    token: str = "",
    chat_id: str = "",
) -> int:
    """Ежедневный запуск Куратора БЗ после target_hour (не чаще 1 раза в день)."""
    cur = now or datetime.now()
    if cur.hour < int(target_hour):
        return 0
    today_prefix = cur.strftime("%Y-%m-%d")
    if _ran_today(svc.db_path, today_prefix):
        return 0
    sent = send_kb_proposals(svc, token=token, chat_id=chat_id)
    storage.log_event(svc.db_path, 0, "tg_kb_curator_run", {"date": today_prefix, "sent": sent})
    return sent
