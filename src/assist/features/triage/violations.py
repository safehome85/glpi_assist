"""Нарушения специалистов 1-й линии за прошлый день: закрытие без ожидания обратной связи от инициатора.

Правило владельца: закрыть заявку из-за отсутствия ответа инициатора можно, только если с последнего
сообщения инициатора в комментариях (или с создания заявки, если он ничего не писал) прошло ≥ 48 ч.

Алгоритм (GLPI — только GET):
1. Заявки группы 25 с датой решения (поле 17) за вчера.
2. Журнал (Log): первая смена статуса на «Решена»/«Закрыта» вчера, сделанная человеком (не cron) и не самим инициатором.
3. Инициатор = заявители (Ticket_User type=1) + создатель заявки (users_id_recipient, в т.ч. шлюз).
4. Кандидат: с последнего сообщения инициатора (или создания) до закрытия < 48 ч и последним писал не инициатор.
5. LLM по переписке решает, ждал ли специалист ответа инициатора (вопрос/просьба/проверка) — иначе это
   обычное закрытие после решения и не нарушение.
"""
from __future__ import annotations

import html
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional

from assist import settings, storage
from assist.features.categories.prompt import _extract_json
from assist.text import clean_html_text, truncate_words

logger = logging.getLogger("assist.triage.violations")

# Шаблонные сообщения бота/специалиста — не «вопрос инициатору».
_TEMPLATE_RE = re.compile(r"(?i)ваша заявка (принята в работу|передана другому специалисту)")
_USER_ID_RE = re.compile(r"\((\d+)\)\s*$")
STATUS_NAMES = {"1": "новая", "2": "в работе", "3": "запланирована", "4": "в ожидании"}

JUDGE_SYSTEM = (
    "Ты проверяешь работу специалиста 1-й линии ИТ-поддержки торговой сети. Тебе дана переписка по заявке "
    "до момента, когда специалист её закрыл (перевёл в «Решена»).\n"
    "Вопрос: закрыл ли специалист заявку, НЕ ДОЖДАВШИСЬ ответа инициатора? То есть специалист ждал от "
    "инициатора ответа, информации или действия (задал вопрос; попросил прислать фото/видео/IP/номер/подробности; "
    "попросил проверить, перезвонить, подтвердить) — и закрыл, не получив ответа.\n"
    "НЕ считается: специалист сам решил проблему и сообщил результат («чек вышел», «доступ выдан», «готово»); "
    "инициатор сам написал, что всё работает или заявка не актуальна; дубль; заявка перенаправлена в другой "
    "отдел/линию с объяснением; специалист дал инструкцию или указал, куда обратиться (к КМ, в кадры, создать "
    "новую заявку позже), и ответа по этой заявке не требуется; сообщения «заявка принята в работу/передана "
    "другому специалисту» — служебные.\n"
    "Нарушение — только если по смыслу последнего содержательного сообщения специалиста ему нужен ответ инициатора, "
    "чтобы продолжить работу по ЭТОЙ заявке (прислать данные/фото, ответить на вопрос, подтвердить результат проверки).\n"
    "Статус «в ожидании» перед закрытием — сильный признак того, что ждали инициатора, но смотри по смыслу переписки.\n"
    'Ответ строго JSON: {"waited_for_initiator": true|false, "request": "что специалист ждал от инициатора, '
    'до 12 слов, или пустая строка"}'
)


def _P(s: Any) -> Optional[datetime]:
    try:
        return datetime.strptime(str(s)[:19], "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None


def _uid(user_name: Any) -> int:
    m = _USER_ID_RE.search(str(user_name or ""))
    return int(m.group(1)) if m else 0


def _name(user_name: Any) -> str:
    return _USER_ID_RE.sub("", str(user_name or "")).strip()


class _Glpi:
    def __init__(self, client):
        self.c = client
        self.base = f"{client.base_url}/apirest.php"

    def get(self, path: str, **params) -> Any:
        res = self.c.request_with_retry("GET", self.base + path, headers=self.c._get_headers(), params=params, timeout=60)
        if res.status_code not in (200, 206):
            return None
        try:
            return res.json()
        except ValueError:
            return None


def find_closed_ids(client, day: datetime, group_id: int) -> List[int]:
    g = _Glpi(client)
    d0 = day.replace(hour=0, minute=0, second=0, microsecond=0)
    params = {
        "criteria[0][field]": 17, "criteria[0][searchtype]": "morethan",
        "criteria[0][value]": (d0 - timedelta(seconds=1)).strftime("%Y-%m-%d %H:%M:%S"),
        "criteria[1][link]": "AND", "criteria[1][field]": 17, "criteria[1][searchtype]": "lessthan",
        "criteria[1][value]": (d0 + timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S"),
        "criteria[2][link]": "AND", "criteria[2][field]": 8, "criteria[2][searchtype]": "equals", "criteria[2][value]": int(group_id),
        "range": "0-1999", "forcedisplay[0]": 2,
    }
    data = (g.get("/search/Ticket", **params) or {}).get("data", []) or []
    out = []
    for d in data:
        try:
            out.append(int(str(d.get("2"))))
        except (TypeError, ValueError):
            pass
    return out


def analyze_ticket(ticket: Dict[str, Any], log: List[Dict[str, Any]], users: List[Dict[str, Any]],
                   followups: List[Dict[str, Any]], day: datetime, wait_hours: int) -> Optional[Dict[str, Any]]:
    """Чистая функция: кандидат в нарушение или None."""
    d0 = day.replace(hour=0, minute=0, second=0, microsecond=0)
    d1 = d0 + timedelta(days=1)
    log = sorted(log or [], key=lambda e: (str(e.get("date_mod")), int(e.get("id") or 0)))
    # Момент закрытия = переход в «Решена»/«Закрыта» человеком. 5→6 (закрыть уже решённую) не считаем:
    # решение о закрытии было принято при переходе в «Решена». Если за день заявку решали несколько раз
    # (инициатор переоткрыл), проверяем каждое решение и показываем первое нарушение.
    closes = [e for e in log if str(e.get("id_search_option")) == "12" and str(e.get("new_value")) in ("5", "6")
              and str(e.get("old_value")) not in ("5", "6")
              and not str(e.get("user_name", "")).startswith("cron") and (_P(e.get("date_mod")) or d1) >= d0
              and (_P(e.get("date_mod")) or d1) < d1]
    initiators = {int(u.get("users_id") or 0) for u in users or [] if int(u.get("type") or 0) == 1}
    initiators.add(int(ticket.get("users_id_recipient") or 0))
    initiators.discard(0)
    created = _P(ticket.get("date"))
    assignees = [str(int(u.get("users_id") or 0)) for u in users or [] if int(u.get("type") or 0) == 2 and u.get("users_id")]
    for ev in closes:
        case = _check_close(ticket, ev, initiators, followups, created, wait_hours)
        if case:
            case["solves_that_day"] = len(closes)
            case["assignee_ids"] = assignees
            return case
    return None


def _check_close(ticket: Dict[str, Any], ev: Dict[str, Any], initiators: set, followups: List[Dict[str, Any]],
                 created: Optional[datetime], wait_hours: int) -> Optional[Dict[str, Any]]:
    T = _P(ev["date_mod"])
    closer_id = _uid(ev.get("user_name"))
    if closer_id and closer_id in initiators:
        return None                                     # закрыл сам инициатор
    pub = sorted([f for f in followups or [] if not f.get("is_private") and _P(f.get("date")) and _P(f["date"]) <= T],
                 key=lambda f: str(f["date"]))
    init_msgs = [f for f in pub if int(f.get("users_id") or 0) in initiators]
    anchor = _P(init_msgs[-1]["date"]) if init_msgs else (created or T)
    gap_h = (T - anchor).total_seconds() / 3600
    if gap_h >= wait_hours:
        return None
    if pub and int(pub[-1].get("users_id") or 0) in initiators:
        return None                                     # последним писал инициатор — ждать было нечего
    return {
        "ticket_id": int(ticket.get("id") or 0),
        "title": str(ticket.get("name") or ""),
        "closed_at": T.isoformat(sep=" "),
        "closer": _name(ev.get("user_name")),
        "closer_id": closer_id,
        "prev_status": str(ev.get("old_value") or ""),
        "gap_h": round(gap_h, 1),
        "initiator_wrote": bool(init_msgs),
        "conversation": [
            {"date": str(f["date"])[:16], "who": "Инициатор" if int(f.get("users_id") or 0) in initiators else "Специалист",
             "text": clean_html_text(f.get("content"))}
            for f in pub[-8:]
        ],
    }


def judge_messages(case: Dict[str, Any]) -> List[Dict[str, str]]:
    lines = [f"Заявка #{case['ticket_id']}: {case['title']}",
             f"Статус перед закрытием: {STATUS_NAMES.get(case['prev_status'], case['prev_status'])}",
             f"Закрыта: {case['closed_at'][:16]}, специалист {case['closer']}",
             "Инициатор в комментариях: " + ("писал" if case["initiator_wrote"] else "ни разу не писал"),
             "Переписка (последние сообщения, публичные):"]
    for m in case["conversation"]:
        tag = " [служебное]" if _TEMPLATE_RE.search(m["text"]) else ""
        lines.append(f"[{m['date']}] {m['who']}{tag}: {truncate_words(m['text'], 400)}")
    if not case["conversation"]:
        lines.append("(комментариев нет)")
    return [{"role": "system", "content": JUDGE_SYSTEM}, {"role": "user", "content": "\n".join(lines)}]


def judge(llm, case: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    try:
        raw = llm.complete(judge_messages(case))
    except Exception as e:
        logger.warning("violations #%s: LLM: %s", case["ticket_id"], str(e)[:200])
        return None
    obj = _extract_json(raw or "") or {}
    w = obj.get("waited_for_initiator")
    waited = w if isinstance(w, bool) else str(w).strip().lower() in ("true", "1", "да")
    return {"waited": waited, "request": str(obj.get("request") or "").strip()[:160]}


def detect_violations(client, llm, day: datetime, group_id: int, wait_hours: int = 48,
                      workers: int = 4) -> Dict[str, Any]:
    g = _Glpi(client)
    ids = find_closed_ids(client, day, group_id)

    def one(tid: int) -> Optional[Dict[str, Any]]:
        t = g.get(f"/Ticket/{tid}") or {}
        if not t:
            return None
        log = g.get(f"/Ticket/{tid}/Log", range="0-999") or []
        users = g.get(f"/Ticket/{tid}/Ticket_User") or []
        fups = g.get(f"/Ticket/{tid}/ITILFollowup") or []
        case = analyze_ticket(t, log if isinstance(log, list) else [], users if isinstance(users, list) else [],
                              fups if isinstance(fups, list) else [], day, wait_hours)
        if not case:
            return None
        verdict = judge(llm, case)
        if verdict is None:
            case["waited"], case["request"], case["llm_error"] = True, "", True   # без вердикта — показываем как «проверить»
        else:
            case.update(verdict)
        return case

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        cases = [c for c in pool.map(one, ids) if c]
    violations = [c for c in cases if c.get("waited")]
    from .stale import resolve_user_names

    names = resolve_user_names(client, [u for c in violations for u in c.get("assignee_ids", [])])
    for c in violations:
        c["assignee"] = ", ".join(names.get(u, u) for u in c.pop("assignee_ids", []))
    violations.sort(key=lambda c: (c["closer"], c["gap_h"]))
    for c in violations:
        c.pop("conversation", None)
    return {"day": day.strftime("%Y-%m-%d"), "closed": len(ids), "candidates": len(cases), "violations": violations}


def fmt_gap(h: float) -> str:
    if h < 1:
        return f"{int(round(h * 60))} мин"
    d, hh = divmod(int(h), 24)
    return f"{d} дн {hh} ч" if d else f"{hh} ч"


def build_violations_report(res: Dict[str, Any], base_url: str, wait_hours: int, label: str = "",
                            limit_chars: int = 3800) -> List[str]:
    e = html.escape
    prefix = f"[{e(label)}] " if label else ""
    day = datetime.strptime(res["day"], "%Y-%m-%d")
    vs = res["violations"]
    head = [f"{prefix}🚫 <b>Нарушения 1-й линии за {day:%d.%m}</b>",
            f"Закрыто заявок: {res['closed']}. Закрыты, не дождавшись ответа инициатора (меньше {wait_hours // 24} суток): "
            f"<b>{len(vs)}</b>"]
    if not vs:
        head.append("Нарушений нет 👍")
        return ["\n".join(head)]
    by: Dict[str, int] = {}
    for v in vs:
        by[v["closer"]] = by.get(v["closer"], 0) + 1
    head.append("По специалистам: " + ", ".join(f"{e(k)} — {n}" for k, n in sorted(by.items(), key=lambda kv: -kv[1])))
    lines = ["\n".join(head)]
    cur_closer = None
    for v in vs:
        if v["closer"] != cur_closer:
            cur_closer = v["closer"]
            lines.append(f"\n<b>Закрыл(а): {e(cur_closer)}</b>")
        link = f'<a href="{e(base_url)}/front/ticket.form.php?id={v["ticket_id"]}">#{v["ticket_id"]}</a>'
        since = "после последнего ответа инициатора" if v["initiator_wrote"] else "после создания (инициатор не писал)"
        req = f"\n   ждали: {e(v['request'])}" if v.get("request") else ""
        chk = " ⚠️ проверить вручную" if v.get("llm_error") else ""
        if "assignee" in v:                   # старые записи кэша — без исполнителя
            who = e(v["assignee"]) if v["assignee"] else "<i>не назначен</i>"
            if v["assignee"] and v["assignee"] == v["closer"]:
                who += " — закрыл(а) сам(а)"
            ex = f"\n   исполнитель: {who}"
        else:
            ex = ""
        lines.append(f"• {link} · закрыта через {fmt_gap(v['gap_h'])} {since}{chk}{ex}{req}")
    msgs, cur = [], ""
    for ln in lines:
        if cur and len(cur) + len(ln) + 1 > limit_chars:
            msgs.append(cur)
            cur = ln.lstrip("\n")
        else:
            cur = f"{cur}\n{ln}" if cur else ln
    if cur:
        msgs.append(cur)
    return msgs


def cached_or_detect(client, llm, db_path: str, day: datetime) -> Dict[str, Any]:
    """Результат за день считается один раз и хранится в events (повторный показ/предпросмотр — из кэша)."""
    key = day.strftime("%Y-%m-%d")
    with closing(storage.connect(db_path)) as conn:
        rows = conn.execute(
            "SELECT payload FROM events WHERE type='triage_violations' ORDER BY id DESC LIMIT 10"
        ).fetchall()
    import json

    for r in rows:
        try:
            p = json.loads(r["payload"] or "{}")
        except ValueError:
            continue
        if p.get("day") == key:
            return p
    res = detect_violations(client, llm, day, settings.TRIAGE_GROUP_ID, settings.TRIAGE_FEEDBACK_WAIT_HOURS,
                            workers=max(1, settings.TRIAGE_WORKERS))
    storage.log_event(db_path, 0, "triage_violations", res)
    logger.info("нарушения за %s: закрыто %s, кандидатов %s, нарушений %s",
                key, res["closed"], res["candidates"], len(res["violations"]))
    return res
