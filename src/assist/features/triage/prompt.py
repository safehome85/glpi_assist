"""Промпт триажа и разбор ответа.

Системный промпт — текст владельца дословно (data/rules/triage_prompt.txt).
Всё, что модель считает плохо (время суток, выходные/праздники, соседние заявки),
вычисляет код и передаёт готовыми полями.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Set

from assist.features.categories.prompt import _extract_json
from assist.text import clean_html_text, truncate_words

PRIORITIES = ("P1", "P2", "P3", "P4")
ROUTES = ("L1_IMMEDIATE", "L1_QUEUE", "ESCALATE_L2", "DISPATCH_FIELD")

WEEKDAYS_RU = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")

WINDOW_LABELS = {
    "peak": "час пик",
    "pre_open": "утро до открытия (07:30–09:00)",
    "shift_close": "конец смены (22:00–23:30)",
    "normal": "обычное время",
}

DESC_MAX = 1500


@dataclass
class TriageTicket:
    ticket_id: int
    title: str = ""
    description: str = ""
    location: str = ""
    requester: str = ""
    group: str = ""
    glpi_priority: str = ""
    opened: Optional[datetime] = None   # локальное время магазинов (как в GLPI)
    followups: str = ""
    kb_hint: str = ""
    neighbors: List[Dict[str, Any]] = field(default_factory=list)
    burst_checked: bool = False          # True — массовый сбой проверил код (bursts.py), соседей модели не даём
    burst: Optional[Dict[str, Any]] = None


# ---------------------------------------------------------------- время / окно
def parse_holidays(raw: str) -> Set[date]:
    out: Set[date] = set()
    for part in re.split(r"[,\s;]+", raw or ""):
        part = part.strip()
        if not part:
            continue
        try:
            out.add(date.fromisoformat(part))
        except ValueError:
            continue
    return out


def parse_glpi_date(val: Any) -> Optional[datetime]:
    s = str(val or "").strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(s[:19], fmt)
        except ValueError:
            continue
    return None


def local_now(utc_offset_hours: int) -> datetime:
    return (datetime.now(timezone.utc) + timedelta(hours=int(utc_offset_hours))).replace(tzinfo=None)


def is_day_off(dt: datetime, holidays: Set[date]) -> bool:
    return dt.weekday() >= 5 or dt.date() in holidays


def compute_window(dt: datetime, holidays: Optional[Set[date]] = None) -> str:
    """peak | pre_open | shift_close | normal — по модификаторам промпта владельца."""
    hol = holidays or set()
    minutes = dt.hour * 60 + dt.minute
    if is_day_off(dt, hol):
        if 11 * 60 <= minutes < 20 * 60:
            return "peak"
    elif 17 * 60 <= minutes < 21 * 60:
        return "peak"
    if 7 * 60 + 30 <= minutes < 9 * 60:
        return "pre_open"
    if 22 * 60 <= minutes < 23 * 60 + 30:
        return "shift_close"
    return "normal"


def window_text(dt: datetime, holidays: Optional[Set[date]] = None) -> str:
    hol = holidays or set()
    w = compute_window(dt, hol)
    label = WINDOW_LABELS[w]
    if w == "peak":
        label += " (выходной/праздник 11:00–20:00)" if is_day_off(dt, hol) else " (будни 17:00–21:00)"
    day = WEEKDAYS_RU[dt.weekday()]
    if dt.date() in hol:
        day += ", праздничный день"
    return f"{dt.strftime('%Y-%m-%d %H:%M')} ({day}); окно: {label}"


# ---------------------------------------------------------------- поля поиска GLPI
def field_str(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, (list, tuple)):
        return ", ".join(s for s in (field_str(v) for v in val) if s)
    s = str(val).strip()
    return "" if s in ("0", "None") else s


def ticket_from_search(rec: Dict[str, Any]) -> TriageTicket:
    try:
        tid = int(str(rec.get("2") or 0))
    except (TypeError, ValueError):
        tid = 0
    return TriageTicket(
        ticket_id=tid,
        title=field_str(rec.get("1")),
        description=clean_html_text(field_str(rec.get("21"))),
        location=field_str(rec.get("83")),
        requester=field_str(rec.get("4")),
        group=field_str(rec.get("8")),
        glpi_priority=field_str(rec.get("3")),
        opened=parse_glpi_date(rec.get("15")),
    )


def content_hash(t: TriageTicket) -> str:
    raw = "\n".join((t.title or "", t.description or "", t.followups or ""))
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def prompt_hash(system_prompt: str, model: str) -> str:
    raw = f"triage-v1\n{model}\n{system_prompt}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def find_neighbors(
    target: TriageTicket, others: Iterable[TriageTicket], window_min: int, limit: int = 15,
) -> List[Dict[str, Any]]:
    """Заявки той же группы из ДРУГИХ локаций, открытые за window_min минут до/после target."""
    if not target.opened or window_min <= 0:
        return []
    lo = target.opened - timedelta(minutes=window_min)
    hi = target.opened + timedelta(minutes=window_min)
    own_loc = (target.location or "").strip().casefold()
    out = []
    for o in others:
        if o.ticket_id == target.ticket_id or not o.opened:
            continue
        if not (lo <= o.opened <= hi):
            continue
        loc = (o.location or "").strip().casefold()
        if own_loc and loc == own_loc:
            continue
        out.append({"ticket_id": o.ticket_id, "time": o.opened.strftime("%H:%M"),
                    "location": o.location or "локация не указана", "title": o.title})
    out.sort(key=lambda d: d["time"])
    return out[:limit]


# ---------------------------------------------------------------- сообщения
def build_user_message(t: TriageTicket, holidays: Optional[Set[date]] = None,
                       now: Optional[datetime] = None, mass_window_min: int = 30) -> str:
    dt = t.opened or now or datetime.now()
    parts = [f"Заявка #{t.ticket_id}", f"timestamp: {window_text(dt, holidays)}"]
    if t.title:
        parts.append(f"Тема: {t.title}")
    if t.description:
        parts.append(f"Описание: {truncate_words(t.description, DESC_MAX)}")
    parts.append(f"Магазин/локация: {t.location or 'не указана'}")
    if t.requester:
        parts.append(f"Заявитель: {t.requester}")
    if t.glpi_priority:
        parts.append(f"Приоритет в GLPI (выставлен по умолчанию или заявителем, только справка): {t.glpi_priority}")
    if t.kb_hint:
        parts.append(f"Справка из Базы знаний: {t.kb_hint}")
    if t.followups:
        parts.append(f"Переписка по заявке:\n{t.followups}")
    if t.burst_checked:
        parts.append(burst_text(t.burst))
    elif t.neighbors:
        lines = [f"- [{n['time']}] {n['location']}: {n['title']}" for n in t.neighbors]
        parts.append(
            f"Другие заявки 1-й линии из ДРУГИХ локаций за ±{mass_window_min} мин "
            "(для оценки массового сбоя, п. P1.6):\n" + "\n".join(lines)
        )
    else:
        parts.append(f"Другие заявки 1-й линии из других локаций за ±{mass_window_min} мин: нет.")
    return "\n".join(parts)


def burst_text(b: Optional[Dict[str, Any]]) -> str:
    if not b:
        return ("Массовый сбой: всплеска похожих заявок из других магазинов НЕТ (код сравнил последний час "
                "с обычным фоном за 4 недели). Оценивай заявку как одиночный инцидент.")
    lines = [f"- [{n['time']}] {n['location']}: {n['title']}" for n in b.get("tickets", [])]
    return (f"ВСПЛЕСК ПОДТВЕРЖДЁН КОДОМ: симптом «{b['label']}» — {b['stores']} магазинов за последний час, "
            f"обычно в это время ≈ {b['expected']:.1f}. Возможен массовый сбой (п. P1.6):\n" + "\n".join(lines))


# Явные признаки масштаба P1 в тексте заявки. Без них (и без подтверждённого всплеска) P1 не ставим.
_P1_SCALE = re.compile(
    r"\bвсе\b|\bвсех\b|\bвсё\b|\bвесь\b|\bвся\b|ни одн|ни один|больше половин|половин|только одна|"
    r"барлық|барлығ|бірде[- ]?бір|ешқайсы|"
    r"интернет|связ[иь]|\bvpn|впн|\bбаз[аеуы]\b|базаг|базада|\b1[сc]\b|сервер|"
    r"при[её]мк|отгруз|\bрц\b|маркировк|\bофд\b"
)


def p1_has_evidence(t: TriageTicket) -> bool:
    """P1 допустим, только если код подтвердил всплеск или в тексте явно назван масштаб/инфраструктура."""
    if t.burst:
        return True
    text = " ".join((t.title or "", t.description or "", t.followups or "")).lower()
    return bool(_P1_SCALE.search(text))


_HARDWARE_OR_TRIED_RE = re.compile(
    r"сгорел|не включается|ч[её]рный экран|запах гари|сломан физич|разбит|"
    r"нет доступа|не хватает прав|проверил|перезагрузил|не помогло|переда[юё] на|эскалац",
    re.IGNORECASE,
)


def analyze_followup_state(followups: str) -> Dict[str, bool]:
    """Определяет по ролевой переписке, отвечал ли специалист и ждём ли мы клиента."""
    if not followups or not followups.strip():
        return {"specialist_replied": False, "waiting_client": False}
    last_role = ""
    specialist_replied = False
    for line in followups.splitlines():
        s = line.strip()
        if s.startswith("[Специалист"):
            specialist_replied = True
            if not s.startswith("[Специалист (заметка)]"):
                last_role = "specialist"
        elif s.startswith("[Клиент"):
            last_role = "client"
    return {
        "specialist_replied": specialist_replied,
        "waiting_client": specialist_replied and last_role == "specialist",
    }


def kb_context_for_ticket(title: str, description: str = "") -> Optional[Dict[str, Any]]:
    """Находит ближайшую статью в kb_index.json для подсказки триажу (без сетевых вызовов)."""
    query = f"{title or ''} {description or ''}".strip()
    if not query:
        return None
    try:
        from assist.features.categories.local_kb import search_local_kb
        hits = search_local_kb(query, limit=1)
    except Exception:
        return None
    if not hits:
        return None
    art = hits[0]
    steps = art.get("steps") or []
    esc_group = str(art.get("escalation_group") or "").strip()
    art_title = str(art.get("title") or "").strip()
    has_steps = bool(steps)
    hint_parts = [f"Статья БЗ: «{art_title}»"]
    if has_steps:
        hint_parts.append(f"есть инструкция для 1-й линии ({len(steps)} шагов)")
    if esc_group:
        hint_parts.append(f"группа эскалации при неудаче: {esc_group}")
    return {
        "title": art_title,
        "has_l1_steps": has_steps,
        "escalation_group": esc_group,
        "hint": "; ".join(hint_parts),
    }


def apply_triage_guards(
    res: Dict[str, Any],
    t: TriageTicket,
    kb_ctx: Optional[Dict[str, Any]] = None,
    p1_guard: bool = True,
) -> Dict[str, Any]:
    """Пост-валидация триажа: защита от ложного P1, преждевременного L2 и устаревших тревог."""
    out = dict(res)
    if p1_guard and out.get("priority") == "P1" and not p1_has_evidence(t):
        out["priority"] = "P2"
        out["needs_clarification"] = True
        out["reasoning"] = ("[код: P1→P2 — масштаб в тексте не назван, всплеска нет] " + (out.get("reasoning") or ""))[:600]

    fstate = analyze_followup_state(t.followups)
    out["waiting_client"] = fstate["waiting_client"]
    if fstate["waiting_client"] and out.get("priority") == "P1":
        out["priority"] = "P2"
        out["reasoning"] = ("[код: Ждём клиента — 1-я линия уже ответила] " + (out.get("reasoning") or ""))[:600]

    if out.get("route") == "ESCALATE_L2" and kb_ctx and kb_ctx.get("has_l1_steps"):
        combined = " ".join((t.title or "", t.description or "", t.followups or ""))
        if not _HARDWARE_OR_TRIED_RE.search(combined):
            out["route"] = "L1_IMMEDIATE" if out.get("priority") in ("P1", "P2") else "L1_QUEUE"
            out["reasoning"] = (
                f"[код: L2→L1 — есть инструкция для 1-й линии: {kb_ctx.get('title', '')}] "
                + (out.get("reasoning") or "")
            )[:600]

    out["escalation_group"] = (kb_ctx.get("escalation_group") or "") if kb_ctx else ""
    return out


def build_messages(system_prompt: str, t: TriageTicket, **kw) -> List[Dict[str, str]]:
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": build_user_message(t, **kw)},
    ]


# ---------------------------------------------------------------- разбор ответа
def _norm_enum(val: Any, allowed: Iterable[str]) -> Optional[str]:
    s = str(val or "").strip().upper().replace("-", "_").replace(" ", "_")
    for a in allowed:
        if s == a:
            return a
    for a in allowed:          # «P1 — критичный», «ESCALATE_L2 (2-я линия)»
        if s.startswith(a):
            return a
    return None


def _as_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    return str(val or "").strip().lower() in ("true", "1", "yes", "да")


def parse_triage(raw_text: str, title: str = "") -> Dict[str, Any]:
    """JSON владельца → нормализованный dict. Невалидный ответ — консервативно P2 + needs_clarification."""
    obj = _extract_json(raw_text or "")
    priority = route = None
    if obj:
        priority = _norm_enum(obj.get("priority"), PRIORITIES)
        route = _norm_enum(obj.get("route"), ROUTES)
    if not obj or not priority or not route:
        return {
            "priority": priority or "P2",
            "route": route or "L1_IMMEDIATE",
            "reasoning": str((obj or {}).get("reasoning") or "Ответ модели не разобран — консервативная оценка P2.")[:600],
            "short_summary": str((obj or {}).get("short_summary") or title or "")[:200],
            "needs_clarification": True,
            "parse_error": True,
        }
    return {
        "priority": priority,
        "route": route,
        "reasoning": str(obj.get("reasoning") or "").strip()[:600],
        "short_summary": str(obj.get("short_summary") or title or "").strip()[:200],
        "needs_clarification": _as_bool(obj.get("needs_clarification")),
        "parse_error": False,
    }
