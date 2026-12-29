"""Фоновый триаж: каждые TRIAGE_POLL_INTERVAL с оценивает новые заявки 1-й линии.

GLPI — только чтение. Результат: таблица triage (бейдж в мосте/очереди) и Telegram-алерт на P1.
"""
from __future__ import annotations

import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional

from assist import settings, storage
from assist.llm_client import LLMError

from .candidates import search_triage_tickets
from .prompt import (
    TriageTicket,
    apply_triage_guards,
    build_messages,
    compute_window,
    content_hash,
    find_neighbors,
    kb_context_for_ticket,
    local_now,
    p1_has_evidence,
    parse_holidays,
    parse_triage,
    prompt_hash,
    ticket_from_search,
)

logger = logging.getLogger("assist.triage.service")

ROUTE_LABELS = {
    "L1_IMMEDIATE": "решай сам, удалённо, прямо сейчас",
    "L1_QUEUE": "решай сам, в порядке очереди",
    "ESCALATE_L2": "➡️ сразу передай на 2-ю линию",
    "DISPATCH_FIELD": "🚗 нужен выезд — передай выездным инженерам",
}


def _cfg(name: str):
    return getattr(settings, name)


class TriageService:
    def __init__(self, client, llm, db_path: str, system_prompt: str, model_label: str = "",
                 send_message: Optional[Callable[[str], bool]] = None,
                 fetch_followups: Optional[Callable[[Any, List[int]], Dict[int, str]]] = None,
                 send_html: Optional[Callable[[str], bool]] = None):
        self.client = client
        self.llm = llm
        self.db_path = db_path
        self.system_prompt = system_prompt
        self.model_label = model_label
        mode = ""
        if _cfg("TRIAGE_BURSTS") or _cfg("TRIAGE_P1_GUARD"):
            mode = f"\n#bursts={int(bool(_cfg('TRIAGE_BURSTS')))} p1guard={int(bool(_cfg('TRIAGE_P1_GUARD')))}"
        self.prompt_hash = prompt_hash(system_prompt + mode, model_label)
        self.bursts = None
        self._bursts_full_at: Optional[datetime] = None
        self._bursts_ok = False
        self._send = send_message or _telegram_sender
        self._send_html = send_html or _telegram_html_sender
        self._fetch_followups = fetch_followups or _default_followups
        self._cooldown_until = 0.0
        self.last_poll: Optional[str] = None

    # ------------------------------------------------------------ один проход
    def triage_once(self, now: Optional[datetime] = None) -> int:
        """Оценивает новые/изменённые заявки. Возвращает число сохранённых оценок."""
        self.last_poll = datetime.now().isoformat(timespec="seconds")
        if time.time() < self._cooldown_until:
            return 0
        now = now or local_now(_cfg("TRIAGE_UTC_OFFSET"))
        since = (now - timedelta(hours=_cfg("TRIAGE_WINDOW_HOURS"))).strftime("%Y-%m-%d %H:%M:00")
        recs = search_triage_tickets(self.client, since, _cfg("TRIAGE_GROUP_ID"))
        tickets = [t for t in (ticket_from_search(r) for r in recs) if t.ticket_id > 0]
        known = storage.triage_known(self.db_path, self.prompt_hash, [t.ticket_id for t in tickets])
        todo = [t for t in tickets if known.get(t.ticket_id) != content_hash(t)]
        todo = todo[: max(1, _cfg("TRIAGE_MAX_PER_POLL"))]
        saved = 0
        if todo:
            if self._fetch_followups is _default_followups:
                req_ids = {t.ticket_id: t.requester for t in todo if str(t.requester or "").strip().isdigit()}
                fups = _default_followups(self.client, [t.ticket_id for t in todo], requester_ids=req_ids) or {}
            else:
                fups = self._fetch_followups(self.client, [t.ticket_id for t in todo]) or {}
            mass_min = _cfg("TRIAGE_MASS_WINDOW_MIN")
            use_bursts = bool(_cfg("TRIAGE_BURSTS"))
            if use_bursts:
                self._update_bursts(now, tickets)
            for t in todo:
                t.followups = fups.get(t.ticket_id, "")
                if use_bursts:
                    t.burst_checked = True
                    if self._bursts_ok:
                        t.burst = self.bursts.check(t.ticket_id, t.opened, t.location, t.title, t.description)
                else:
                    t.neighbors = find_neighbors(t, tickets, mass_min)
            if use_bursts and _cfg("TRIAGE_BURST_ALERTS"):
                for t in todo:
                    if t.burst:
                        self._maybe_alert_burst(t.burst, now)
            with ThreadPoolExecutor(max_workers=max(1, _cfg("TRIAGE_WORKERS"))) as pool:
                futures = {pool.submit(self.triage_one, t, now): t for t in todo}
                for fut in as_completed(futures):
                    try:
                        if fut.result():
                            saved += 1
                    except Exception as e:
                        logger.error("triage #%s: %s", futures[fut].ticket_id, e)
            logger.info("triage: кандидатов %d, новых/изменённых %d, оценено %d", len(tickets), len(todo), saved)
        self.flush_alerts(now)
        return saved

    def triage_one(self, t: TriageTicket, now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
        holidays = parse_holidays(_cfg("TRIAGE_HOLIDAYS"))
        now = now or local_now(_cfg("TRIAGE_UTC_OFFSET"))
        kb_ctx = kb_context_for_ticket(t.title, t.description)
        if kb_ctx and not t.kb_hint:
            t.kb_hint = kb_ctx["hint"]
        msgs = build_messages(self.system_prompt, t, holidays=holidays, now=now,
                              mass_window_min=_cfg("TRIAGE_MASS_WINDOW_MIN"))
        try:
            raw = self.llm.complete(msgs)
        except LLMError as e:
            self._note_overload(e)
            logger.warning("triage #%s: LLM недоступна: %s", t.ticket_id, str(e)[:200])
            return None
        res = parse_triage(raw, title=t.title)
        if res["parse_error"]:
            logger.warning("triage #%s: ответ не разобран: %r", t.ticket_id, (raw or "")[:200])
        res = apply_triage_guards(res, t, kb_ctx=kb_ctx, p1_guard=bool(_cfg("TRIAGE_P1_GUARD")))
        rec = {
            **res,
            "ticket_id": t.ticket_id,
            "prompt_hash": self.prompt_hash,
            "content_hash": content_hash(t),
            "time_window": compute_window(t.opened or now, holidays),
            "glpi_priority": t.glpi_priority,
            "title": t.title,
            "location": t.location,
            "ticket_date": t.opened.isoformat(sep=" ", timespec="seconds") if t.opened else "",
            "model": self.model_label,
        }
        storage.save_triage(self.db_path, rec)
        if t.burst and _cfg("TRIAGE_BURST_ALERTS") and rec["priority"] == "P1":
            # всплеск уже объявлен одним сообщением — не дублируем «Бросай всё» по каждой заявке
            storage.mark_triage_alerted(self.db_path, t.ticket_id, self.prompt_hash)
            storage.log_event(self.db_path, t.ticket_id, "triage_alert_in_burst",
                              {"symptom": t.burst.get("symptom"), "priority": rec["priority"]})
        return rec

    # ------------------------------------------------------------ всплески (массовый сбой)
    def _update_bursts(self, now: datetime, open_tickets: List[TriageTicket]) -> None:
        from .bursts import BurstDetector, Item, item_from_search, search_group_history, symptom_of

        if self.bursts is None:
            self.bursts = BurstDetector(
                window_min=_cfg("TRIAGE_BURST_WINDOW_MIN"), min_stores=_cfg("TRIAGE_BURST_MIN_STORES"),
                p_max=_cfg("TRIAGE_BURST_P"), history_days=_cfg("TRIAGE_BURST_HISTORY_DAYS"),
                cooldown_hours=_cfg("TRIAGE_BURST_COOLDOWN_HOURS"))
        group = _cfg("TRIAGE_GROUP_ID")
        try:
            if self._bursts_full_at is None or now - self._bursts_full_at > timedelta(hours=6):
                since = (now - timedelta(days=_cfg("TRIAGE_BURST_HISTORY_DAYS") + 1)).strftime("%Y-%m-%d %H:%M:00")
                recs = search_group_history(self.client, since, group)
                self.bursts.add(item_from_search(r) for r in recs)
                self.bursts.rebuild_baseline(now)
                self._bursts_full_at = now
                self._bursts_ok = True
                logger.info("triage: фон всплесков пересчитан по %d заявкам", len(recs))
            else:
                # заявки, которые успели закрыть за минуту, в поиске открытых не видны — берём все статусы
                since = (now - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:00")
                self.bursts.add(item_from_search(r) for r in search_group_history(self.client, since, group))
        except Exception as e:   # без фона всплеск не объявляем (иначе любой симптом выглядит редким)
            logger.warning("triage: история для всплесков недоступна: %s", str(e)[:200])
        self.bursts.add(
            Item(t.ticket_id, t.opened, t.location or f"?{t.ticket_id}", symptom_of(t.title, t.description), t.title)
            for t in open_tickets if t.opened
        )

    def _maybe_alert_burst(self, b: Dict[str, Any], now: datetime) -> bool:
        cooldown = timedelta(hours=_cfg("TRIAGE_BURST_COOLDOWN_HOURS"))
        for ev in reversed(storage.events_for_ticket(self.db_path, 0, ["triage_burst"])):
            if ev.get("symptom") != b["symptom"]:
                continue
            at = _parse_iso(ev.get("at"))
            if at is not None and now - at < cooldown:
                return False
            break
        from .bursts import format_burst_alert

        label = (os.getenv("ASSIST_CONTOUR_LABEL") or "").strip()
        text = format_burst_alert(b, settings.GLPI_URL or "https://glpi.example.com")
        if label:
            text = f"[{label}] " + text
        if not self._send(text):
            return False
        storage.log_event(self.db_path, 0, "triage_burst", {
            "symptom": b["symptom"], "at": now.isoformat(timespec="seconds"), "stores": b["stores"],
            "expected": b["expected"], "tickets": [x["ticket_id"] for x in b["tickets"]]})
        return True

    def _note_overload(self, err: Exception, cooldown_sec: int = 120) -> None:
        msg = str(err)
        if "HTTP 503" in msg or "HTTP 502" in msg or "network error" in msg:
            self._cooldown_until = time.time() + cooldown_sec
            logger.warning("triage: LLM перегружена — пауза %d с", cooldown_sec)

    # ------------------------------------------------------------ алерты
    def flush_alerts(self, now: Optional[datetime] = None) -> int:
        """Шлёт алерты по P1 без alerted_at. Неудачная отправка повторится на следующем проходе."""
        if not _cfg("TRIAGE_ALERTS"):
            return 0
        now = now or local_now(_cfg("TRIAGE_UTC_OFFSET"))
        max_age = timedelta(minutes=_cfg("TRIAGE_ALERT_MAX_AGE_MIN"))
        sent = 0
        for rec in storage.triage_pending_alerts(self.db_path, self.prompt_hash):
            if storage.triage_was_alerted(self.db_path, rec["ticket_id"]):
                continue
            opened = _parse_iso(rec.get("ticket_date"))
            if opened is None or now - opened > max_age:
                continue   # старые заявки (например, при первом запуске) не будоражат линию
            if self._send(format_alert(rec)):
                storage.mark_triage_alerted(self.db_path, rec["ticket_id"], self.prompt_hash)
                storage.log_event(self.db_path, rec["ticket_id"], "triage_alert",
                                  {"priority": rec["priority"], "route": rec["route"]})
                sent += 1
        return sent

    # ------------------------------------------------------------ утренняя сводка висяков
    def stale_report_once(self, now: Optional[datetime] = None, force: bool = False) -> Optional[int]:
        from .stale import maybe_send_stale_report

        now = now or local_now(_cfg("TRIAGE_UTC_OFFSET"))
        extra = (lambda: self.violations_messages(now)) if _cfg("TRIAGE_VIOLATIONS") else None
        return maybe_send_stale_report(self.client, self.db_path, now, self._send_html, force=force, extra=extra)

    def stale_report_preview(self, now: Optional[datetime] = None) -> List[str]:
        from .stale import make_report

        now = now or local_now(_cfg("TRIAGE_UTC_OFFSET"))
        msgs = make_report(self.client, self.db_path, now)
        if _cfg("TRIAGE_VIOLATIONS"):
            msgs += self.violations_messages(now)
        return msgs

    def violations_messages(self, now: datetime) -> List[str]:
        """Нарушения за вчерашний день (считаются один раз, дальше из кэша в events)."""
        from .violations import build_violations_report, cached_or_detect

        res = cached_or_detect(self.client, self.llm, self.db_path, now - timedelta(days=1))
        base = (settings.GLPI_URL or "https://glpi.example.com").rstrip("/")
        label = (os.getenv("ASSIST_CONTOUR_LABEL") or "").strip()
        return build_violations_report(res, base, _cfg("TRIAGE_FEEDBACK_WAIT_HOURS"), label=label)

    # ------------------------------------------------------------ фон
    def loops(self) -> List[tuple]:
        def _triage():
            time.sleep(20)
            while True:
                try:
                    self.triage_once()
                except Exception as e:
                    logger.error("triage: %s", e)
                time.sleep(max(15, _cfg("TRIAGE_POLL_INTERVAL")))

        def _stale():
            time.sleep(90)
            while True:
                try:
                    self.stale_report_once()
                except Exception as e:
                    logger.error("stale_report: %s", e)
                time.sleep(600)

        return [("triage", _triage), ("triage_stale", _stale)]


def _parse_iso(val: Any) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(val or "").strip()) if val else None
    except ValueError:
        return None


def format_alert(rec: Dict[str, Any]) -> str:
    base = (settings.GLPI_URL or "https://glpi.example.com").rstrip("/")
    label = (os.getenv("ASSIST_CONTOUR_LABEL") or "").strip()
    prefix = f"[{label}] " if label else ""
    tid = rec["ticket_id"]
    lines = [f"{prefix}🔥 Бросай всё! Заявка #{tid} ({rec.get('priority')})"]
    if rec.get("short_summary"):
        lines.append(str(rec["short_summary"]))
    if rec.get("location"):
        lines.append(f"📍 {rec['location']}")
    lines.append(f"Что делать: {ROUTE_LABELS.get(rec.get('route'), rec.get('route'))}")
    if rec.get("needs_clarification"):
        lines.append("❓ Мало данных — уточни у заявителя")
    if rec.get("reasoning"):
        lines.append(f"Почему: {rec['reasoning']}")
    lines.append(f"{base}/front/ticket.form.php?id={tid}")
    return "\n".join(lines)


def _telegram_sender(text: str) -> bool:
    from assist.features.categories.digest import send_telegram_message

    token = os.getenv("ASSIST_TG_BOT_TOKEN") or ""
    chat = os.getenv("ASSIST_TG_TRIAGE_CHAT_ID") or os.getenv("ASSIST_TG_CHAT_ID") or ""
    return send_telegram_message(token, chat, text)


def _telegram_html_sender(text: str) -> bool:
    from assist.features.categories.digest import send_telegram_message

    token = os.getenv("ASSIST_TG_BOT_TOKEN") or ""
    chat = os.getenv("ASSIST_TG_STALE_CHAT_ID") or os.getenv("ASSIST_TG_CHAT_ID") or ""
    return send_telegram_message(token, chat, text, parse_mode="HTML")


def _default_followups(client, ids: List[int], requester_ids: Optional[Dict[int, Any]] = None) -> Dict[int, str]:
    from assist.features.categories.followups import fetch_followups_batch

    return fetch_followups_batch(client, ids, requester_ids=requester_ids)
