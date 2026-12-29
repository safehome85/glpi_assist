"""Утренняя сводка «висяков»: открытые (не решённые и не закрытые) заявки 1-й линии старше N часов.

Каждое утро в TRIAGE_STALE_HOUR (местное время) — одно сообщение (или несколько, если длинно) в Telegram.
Группировка по срочности из триажа, внутри — самые старые сверху.
"""
from __future__ import annotations

import html
import logging
from contextlib import closing
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional

from assist import settings, storage

from .candidates import search_triage_tickets
from .prompt import field_str, parse_glpi_date

logger = logging.getLogger("assist.triage.stale")

STATUS_LABELS = {1: "🆕 новая", 2: "🔧 в работе", 3: "📅 запланирована", 4: "⏸ в ожидании"}
SECTIONS = [
    ("P1", "🔥 Горит"),
    ("P2", "⚡ Срочно"),
    ("P3", "🕐 Обычные"),
    ("P4", "🌿 Не горит"),
    ("", "❔ Без оценки ИИ"),
]
TG_LIMIT = 3800


def _status(val: Any) -> int:
    try:
        return int(str(val).strip())
    except (TypeError, ValueError):
        return 0


def fmt_age(delta: timedelta) -> str:
    hours = int(delta.total_seconds() // 3600)
    days, h = divmod(hours, 24)
    if days:
        return f"{days} дн {h} ч" if h else f"{days} дн"
    return f"{h} ч"


_user_names: Dict[str, str] = {}


def _ids(val: Any) -> List[str]:
    vals = val if isinstance(val, (list, tuple)) else [val]
    return [str(v).strip() for v in vals if str(v or "").strip() not in ("", "0", "None")]


def resolve_user_names(client, ids: List[str]) -> Dict[str, str]:
    """id пользователя GLPI → «Фамилия Имя» (поиск отдаёт id, а не имя). Кэш на процесс."""
    for uid in set(ids):
        if uid in _user_names or not uid.isdigit():
            continue
        name = ""
        try:
            res = client.request_with_retry("GET", f"{client.base_url}/apirest.php/User/{uid}",
                                            headers=client._get_headers(), timeout=30)
            if res.status_code == 200:
                u = res.json()
                name = " ".join(x for x in (str(u.get("realname") or "").strip(),
                                            str(u.get("firstname") or "").strip()) if x) or str(u.get("name") or "")
        except Exception as e:
            logger.warning("User/%s: %s", uid, e)
        if name:
            _user_names[uid] = name
    return {uid: _user_names.get(uid, uid) for uid in ids}


def collect_stale(records: List[Dict[str, Any]], triage: Dict[int, Dict[str, Any]], now: datetime,
                  min_hours: int, names: Optional[Dict[str, str]] = None) -> List[Dict[str, Any]]:
    out = []
    for r in records:
        st = _status(r.get("12"))
        if st not in STATUS_LABELS:          # 5 решена / 6 закрыта — не висяк
            continue
        opened = parse_glpi_date(r.get("15"))
        if not opened or now - opened < timedelta(hours=min_hours):
            continue
        try:
            tid = int(str(r.get("2")))
        except (TypeError, ValueError):
            continue
        tr = triage.get(tid) or {}
        out.append({
            "ticket_id": tid, "title": field_str(r.get("1")), "location": field_str(r.get("83")),
            "tech": ", ".join((names or {}).get(u, u) for u in _ids(r.get("5"))),
            "status": st, "age": now - opened,
            "priority": tr.get("priority") or "", "short_summary": tr.get("short_summary") or "",
        })
    out.sort(key=lambda x: x["age"], reverse=True)
    return out


def build_report(items: List[Dict[str, Any]], now: datetime, base_url: str, min_hours: int,
                 label: str = "") -> List[str]:
    """HTML-сообщения для Telegram (parse_mode=HTML), разбитые по лимиту длины."""
    e = html.escape
    prefix = f"[{e(label)}] " if label else ""
    head = [f"{prefix}📋 <b>Висяки 1-й линии</b> на {now:%d.%m %H:%M}"]
    if not items:
        head.append(f"Открытых заявок старше {min_hours} ч нет 🎉")
        return ["\n".join(head)]
    by_st: Dict[int, int] = {}
    for it in items:
        by_st[it["status"]] = by_st.get(it["status"], 0) + 1
    parts = ", ".join(f"{STATUS_LABELS[s].split(' ', 1)[1]} {n}" for s, n in sorted(by_st.items()))
    head.append(f"Открыты дольше {min_hours} ч: <b>{len(items)}</b> ({parts})")
    head.append(f"Самая старая висит {fmt_age(items[0]['age'])}")
    no_tech = sum(1 for it in items if not it["tech"])
    if no_tech:
        head.append(f"Без специалиста: <b>{no_tech}</b>")

    lines: List[str] = ["\n".join(head)]
    for code, title in SECTIONS:
        group = [it for it in items if it["priority"] == code]
        if not group:
            continue
        lines.append("")
        lines.append(f"<b>{title} ({len(group)})</b>")
        for it in group:
            link = f'<a href="{e(base_url)}/front/ticket.form.php?id={it["ticket_id"]}">#{it["ticket_id"]}</a>'
            who = ("исп.: " + e(it["tech"])) if it["tech"] else "<i>исполнителя нет — никто не взял</i>"
            what = it["short_summary"] or it["title"]
            loc = f"{e(it['location'])} — " if it["location"] else ""
            lines.append(f"• {link} · {fmt_age(it['age'])} · {STATUS_LABELS[it['status']]} · {who}\n   {loc}{e(what[:120])}")

    msgs: List[str] = []
    cur = ""
    for ln in lines:
        if cur and len(cur) + len(ln) + 1 > TG_LIMIT:
            msgs.append(cur)
            cur = ln
        else:
            cur = f"{cur}\n{ln}" if cur else ln
    if cur:
        msgs.append(cur)
    return msgs


def make_report(client, db_path: str, now: datetime) -> List[str]:
    since = (now - timedelta(days=settings.TRIAGE_STALE_DAYS)).strftime("%Y-%m-%d %H:%M:00")
    records = search_triage_tickets(client, since, settings.TRIAGE_GROUP_ID, limit=1000)
    ids = []
    for r in records:
        try:
            ids.append(int(str(r.get("2"))))
        except (TypeError, ValueError):
            pass
    triage = storage.triage_for_ids(db_path, ids)
    tech_ids = [u for r in records for u in _ids(r.get("5"))]
    names = resolve_user_names(client, tech_ids)
    items = collect_stale(records, triage, now, settings.TRIAGE_STALE_MIN_HOURS, names=names)
    import os

    label = (os.getenv("ASSIST_CONTOUR_LABEL") or "").strip()
    base = (settings.GLPI_URL or "https://glpi.example.com").rstrip("/")
    return build_report(items, now, base, settings.TRIAGE_STALE_MIN_HOURS, label=label)


def _sent_today(db_path: str, day: str) -> bool:
    with closing(storage.connect(db_path)) as conn:
        rows = conn.execute(
            "SELECT payload FROM events WHERE type='tg_stale_report' ORDER BY id DESC LIMIT 5"
        ).fetchall()
    return any(f'"date": "{day}"' in str(r["payload"] or "") for r in rows)


def maybe_send_stale_report(client, db_path: str, now: datetime, send: Callable[[str], bool],
                            force: bool = False,
                            extra: Optional[Callable[[], List[str]]] = None) -> Optional[int]:
    """Шлёт сводку раз в день начиная с TRIAGE_STALE_HOUR. Возвращает число отправленных сообщений или None."""
    day = now.strftime("%Y-%m-%d")
    if not force:
        if not settings.TRIAGE_STALE_REPORT or now.hour < settings.TRIAGE_STALE_HOUR:
            return None
        if _sent_today(db_path, day):
            return None
    msgs = make_report(client, db_path, now)
    if extra is not None:
        try:
            msgs += extra()
        except Exception as e:     # сбой блока нарушений не должен срывать сводку висяков
            logger.error("сводка: блок нарушений: %s", e)
    sent = 0
    for m in msgs:
        if send(m):
            sent += 1
    if sent:
        storage.log_event(db_path, 0, "tg_stale_report", {"date": day, "messages": sent, "forced": force})
        logger.info("сводка висяков отправлена (%s сообщ.)", sent)
    return sent
