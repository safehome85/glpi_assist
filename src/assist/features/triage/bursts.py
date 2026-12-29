"""Детектор всплесков: «массовый сбой» считает код, а не модель.

Модель видела сырой список соседних заявок за ±30 мин и почти всегда находила «2+ магазина» —
при 15–35 заявках в час это обычный фон (чек не вышел, весы, X-отчёт). Здесь:

1. Симптом заявки — по ключевым словам (русский + казахский), без LLM.
2. Фон — сколько заявок с этим симптомом обычно приходит в этот час (будни/выходные)
   по истории группы за TRIAGE_BURST_HISTORY_DAYS дней.
3. Всплеск — за последние 60 мин (только прошлое, без «будущих» заявок) симптом пришёл из
   ≥ TRIAGE_BURST_MIN_STORES разных магазинов, и при обычном фоне такое случается с
   вероятностью < TRIAGE_BURST_P (хвост Пуассона).

Проверено на 4 неделях истории (2026-11-09…12-08): ловит 28.11 интернет (23 магазина),
03.12 «Астор/база/терминалы», 08.12 «внесение/X-отчёт»; вечерний поток «чек не вышел» 07.12 — не всплеск.
"""
from __future__ import annotations

import logging
import math
import re
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Tuple

from assist.text import clean_html_text

logger = logging.getLogger("assist.triage.bursts")

# Порядок важен: первый совпавший симптом выигрывает (специфичные — раньше общих).
SYMPTOMS: List[Tuple[str, str, str]] = [
    ("xreport", "внесение / X-отчёт", r"внесени|внесен|[xх][- ]?(отч|отер|отр)|[xх] ?отчет"),
    ("zreport", "Z-отчёт / закрытие-открытие смены",
     r"[zз][- ]?(отч|отер|отр)|закрыт\w* смен|открыт\w* смен|смен[аыу] не|смена ашыл|смена жаб"),
    ("receipt", "оплата прошла — чек не печатается",
     r"оплат\w* прош|чек\w* (не |шық|шык|жоқ)|не (вышел|выходит|печата\w*) чек|чек шық|чек шык|чек не"),
    ("pos", "POS-терминал / Kaspi / Halyk", r"kaspi|каспи|halyk|халык|халық|терминал|алакан|эквайр"),
    ("refund", "возвраты", r"возврат"),
    ("scales", "весы / стикеры", r"\bвес[ыаов]|весах|тараз|стикер"),
    ("price", "ценники", r"ценник|переоценк"),
    ("network", "интернет / связь", r"интернет|\bvpn|впн|нет связи|связь|wi-?fi|вай ?фай|вайфай"),
    ("db", "база / 1С / сервер", r"\bбаз[аеуы]\b|базаг|базада|\b1с\b|\b1c\b|сервер"),
    ("tsd", "ТСД", r"тсд|picker|пикер"),
    ("marking", "маркировка", r"маркировк|datamatrix|мпт"),
    ("access", "доступы / пароли", r"доступ|парол|логин|учетн|учётн|\bарм\b"),
    ("till", "кассы (общее)", r"касс|ксо|ккм"),
]
_COMPILED = [(k, label, re.compile(p)) for k, label, p in SYMPTOMS]
LABELS = {k: label for k, label, _ in SYMPTOMS}
NO_BURST = {"access", "other"}   # заявки на доступы и прочее всплеском не считаем


def symptom_of(title: str, description: str = "") -> str:
    t = f"{title or ''} {description or ''}".lower()
    for key, _label, rx in _COMPILED:
        if rx.search(t):
            return key
    return "other"


def poisson_tail(k: int, lam: float) -> float:
    """P(X ≥ k) для Пуассона с параметром lam."""
    if k <= 0:
        return 1.0
    if lam <= 0:
        return 0.0
    term, cdf = math.exp(-lam), 0.0
    for i in range(k):
        if i:
            term *= lam / i
        cdf += term
    return max(0.0, 1.0 - cdf)


def _daytype(dt: datetime) -> str:
    return "we" if dt.weekday() >= 5 else "wd"


@dataclass
class Item:
    ticket_id: int
    opened: datetime
    location: str
    symptom: str
    title: str


def item_from_search(rec: Dict[str, Any]) -> Optional[Item]:
    from .prompt import field_str, parse_glpi_date

    try:
        tid = int(str(rec.get("2") or 0))
    except (TypeError, ValueError):
        return None
    opened = parse_glpi_date(rec.get("15"))
    if tid <= 0 or opened is None:
        return None
    title = field_str(rec.get("1"))
    desc = clean_html_text(field_str(rec.get("21")))[:600]
    return Item(tid, opened, field_str(rec.get("83")) or f"?{tid}", symptom_of(title, desc), title)


class BurstDetector:
    def __init__(self, window_min: int = 60, min_stores: int = 4, p_max: float = 1e-4,
                 history_days: int = 28, cooldown_hours: int = 3):
        self.window = timedelta(minutes=window_min)
        self.min_stores = min_stores
        self.p_max = p_max
        self.history_days = history_days
        self.cooldown = timedelta(hours=cooldown_hours)
        self._items: Dict[int, Item] = {}
        self._rate: Dict[Tuple[str, int, str], float] = {}
        self._lock = threading.Lock()
        self.loaded_at: Optional[datetime] = None

    # ---------------------------------------------------------------- данные
    def add(self, items: Iterable[Optional[Item]]) -> None:
        with self._lock:
            for it in items:
                if it is not None:
                    self._items[it.ticket_id] = it

    def rebuild_baseline(self, until: datetime) -> None:
        """Средняя частота симптома в час (по часу суток и типу дня) по ПОЛНЫМ дням до `until`.

        Сегодняшние заявки в фон не входят — иначе идущий всплеск сам поднимет себе «обычный» уровень.
        """
        day0 = datetime.combine(until.date(), datetime.min.time())
        lo = day0 - timedelta(days=self.history_days)
        counts: Dict[Tuple[str, int, str], int] = {}
        days: Dict[str, set] = {"wd": set(), "we": set()}
        with self._lock:
            for it in list(self._items.values()):
                if not (lo <= it.opened < day0):
                    continue
                dt = _daytype(it.opened)
                days[dt].add(it.opened.date())
                key = (it.symptom, it.opened.hour, dt)
                counts[key] = counts.get(key, 0) + 1
            # старше окна истории — не нужно держать в памяти
            for tid in [t for t, it in self._items.items() if it.opened < lo - timedelta(days=1)]:
                del self._items[tid]
            self._rate = {k: v / max(1, len(days[k[2]])) for k, v in counts.items()}
        self.loaded_at = until

    def expected(self, symptom: str, at: datetime) -> float:
        """Ожидаемое число заявок симптома за окно, заканчивающееся в `at` (среднее двух соседних часов)."""
        dt = _daytype(at)
        prev = at - timedelta(hours=1)
        per_hour = (self._rate.get((symptom, at.hour, dt), 0.0)
                    + self._rate.get((symptom, prev.hour, _daytype(prev)), 0.0)) / 2
        return per_hour * (self.window.total_seconds() / 3600.0)

    # ---------------------------------------------------------------- проверка
    def check(self, ticket_id: int, opened: Optional[datetime], location: str,
              title: str, description: str = "") -> Optional[Dict[str, Any]]:
        """Всплеск, в который попадает заявка, или None. Смотрит только назад: (opened − окно, opened]."""
        if opened is None:
            return None
        sym = symptom_of(title, description)
        if sym in NO_BURST:
            return None
        lo = opened - self.window
        with self._lock:
            win = [it for it in self._items.values()
                   if it.symptom == sym and lo < it.opened <= opened and it.ticket_id != ticket_id]
        win.append(Item(ticket_id, opened, location or f"?{ticket_id}", sym, title))
        stores = {(it.location or "").strip().casefold() for it in win}
        k = len(stores)
        if k < self.min_stores:
            return None
        lam = self.expected(sym, opened)
        p = poisson_tail(k, lam)
        if p >= self.p_max:
            return None
        win.sort(key=lambda it: it.opened)
        return {
            "symptom": sym,
            "label": LABELS.get(sym, sym),
            "stores": k,
            "expected": round(lam, 2),
            "p": p,
            "started": win[0].opened.isoformat(sep=" ", timespec="minutes"),
            "tickets": [{"ticket_id": it.ticket_id, "time": it.opened.strftime("%H:%M"),
                         "location": it.location, "title": it.title} for it in win[-12:]],
        }


# ---------------------------------------------------------------- GLPI (только GET)
HISTORY_FIELDS = [2, 1, 21, 15, 83]


def search_group_history(client, since: str, group_id: int, page: int = 500,
                         max_rows: int = 20000) -> List[Dict[str, Any]]:
    """Все заявки группы (любой статус), открытые после `since`, постранично."""
    url = f"{client.base_url}/apirest.php/search/Ticket"
    out: List[Dict[str, Any]] = []
    start = 0
    while start < max_rows:
        params: Dict[str, Any] = {
            "criteria[0][field]": 15, "criteria[0][searchtype]": "morethan", "criteria[0][value]": since,
            "criteria[1][link]": "AND", "criteria[1][field]": 8, "criteria[1][searchtype]": "equals",
            "criteria[1][value]": int(group_id),
            "range": f"{start}-{start + page - 1}", "sort": 15, "order": "ASC",
        }
        for n, fid in enumerate(HISTORY_FIELDS):
            params[f"forcedisplay[{n}]"] = fid
        res = client.request_with_retry("GET", url, headers=client._get_headers(), params=params, timeout=180)
        if res.status_code not in (200, 206):
            raise RuntimeError(f"Search group history failed: HTTP {res.status_code} - {res.text[:200]}")
        data = res.json().get("data", []) or []
        if not isinstance(data, list):
            break
        out.extend(data)
        if len(data) < page:
            break
        start += page
    return out


def format_burst_alert(b: Dict[str, Any], glpi_base: str = "") -> str:
    base = (glpi_base or "").rstrip("/")
    lines = [
        "⚠️ Похоже на массовый сбой",
        f"Симптом: {b['label']}",
        f"Магазинов за последний час: {b['stores']} (обычно в это время ≈ {b['expected']:.1f})",
        f"Началось: {b['started'][11:16]}",
        "Заявки:",
    ]
    for t in b["tickets"][-8:]:
        ref = f"{base}/front/ticket.form.php?id={t['ticket_id']}" if base else f"#{t['ticket_id']}"
        lines.append(f"• {t['time']} {t['location']}: {t['title'][:60]} — {ref}")
    lines.append("Проверьте общую причину и передайте на 2-ю линию одной задачей; заявителям — «массовая проблема, ожидайте».")
    return "\n".join(lines)
