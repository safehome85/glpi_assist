"""Всплески («массовый сбой» считает код) и страж P1."""
import json
from datetime import datetime, timedelta

import pytest

from assist import settings, storage
from assist.features.triage.bursts import (
    BurstDetector,
    Item,
    format_burst_alert,
    poisson_tail,
    symptom_of,
)
from assist.features.triage.prompt import TriageTicket, build_user_message, p1_has_evidence
from assist.features.triage.service import TriageService


def ans(priority="P2", route="L1_IMMEDIATE"):
    return json.dumps({"reasoning": "r", "priority": priority, "route": route,
                       "needs_clarification": False, "short_summary": "s"})


@pytest.mark.parametrize("text,expected", [
    ("Маг 39 касса 4 х отчет внесение көрінбейді", "xreport"),
    ("Аст 37 z отрет разница", "zreport"),
    ("Ала 26 касса 13 КСО оплата прошла чек не вышел", "receipt"),
    ("5 касса чек шыкпай қалды", "receipt"),
    ("2 касса халык зарядкасы истеми", "pos"),
    ("Весы істемейтұр", "scales"),
    ("Интернета нету 198.51.100.1", "network"),
    ("Ала44, база істемей тұр", "db"),
    ("Прошу открыть доступ на СКУД", "access"),
    ("8 касса отырмай тұр", "till"),
    ("Настройка сделать надо", "other"),
])
def test_symptom_of(text, expected):
    assert symptom_of(text) == expected


def test_poisson_tail():
    assert poisson_tail(0, 1.0) == 1.0
    assert poisson_tail(3, 0.0) == 0.0
    assert abs(poisson_tail(1, 1.0) - (1 - 2.718281828 ** -1)) < 1e-6
    assert poisson_tail(4, 0.2) < 1e-4 < poisson_tail(4, 3.0)


T0 = datetime(2026, 12, 8, 8, 0)   # вторник


def history(symptom_title, per_day, hour, days=28, end=T0):
    """per_day заявок симптома в час `hour` каждый будний день истории (разные магазины)."""
    out, tid = [], 1000
    for d in range(1, days + 1):
        day = end - timedelta(days=d)
        if day.weekday() >= 5:
            continue
        for n in range(per_day):
            tid += 1
            out.append(Item(tid, day.replace(hour=hour, minute=5 + n), f"S-H{n}", symptom_of(symptom_title), symptom_title))
    return out


def detector(items):
    d = BurstDetector(window_min=60, min_stores=4, p_max=1e-4, history_days=28)
    d.add(items)
    d.rebuild_baseline(T0)
    return d


def recent(d, title, n, start=T0 - timedelta(minutes=50)):
    for i in range(n):
        d.add([Item(5000 + i, start + timedelta(minutes=10 * i), f"S-NEW{i}", symptom_of(title), title)])


def test_rare_symptom_burst_detected():
    d = detector(history("x отчет внесение", 0, 8))
    recent(d, "х отчет внесение не видно", 3)
    b = d.check(6000, T0, "S-ALA039", "касса 4 х отчет внесение")
    assert b and b["symptom"] == "xreport" and b["stores"] == 4 and b["expected"] == 0
    assert [t["ticket_id"] for t in b["tickets"]][-1] == 6000


def test_common_symptom_is_background():
    d = detector(history("оплата прошла чек не вышел", 6, 8) + history("оплата прошла чек не вышел", 6, 7))
    recent(d, "оплата прошла чек не вышел", 5)
    assert d.check(6000, T0, "S-ALA026", "КСО 13 оплата прошла чек не вышел") is None


def test_needs_min_distinct_stores_and_only_past():
    d = detector([])
    # 3 заявки из ОДНОГО магазина — не всплеск
    d.add([Item(5000 + i, T0 - timedelta(minutes=10 * i), "S-SAME", "network", "нет интернета") for i in range(3)])
    assert d.check(6000, T0, "S-OTHER", "нет интернета") is None
    # будущие заявки (после target) не учитываются
    d.add([Item(7000 + i, T0 + timedelta(minutes=5 + i), f"S-F{i}", "network", "нет интернета") for i in range(5)])
    assert d.check(6000, T0, "S-OTHER", "нет интернета") is None


def test_access_never_bursts():
    d = detector([])
    recent(d, "доступ на СКУД", 6)
    assert d.check(6000, T0, "S-X", "открыть доступ на СКУД") is None


def test_baseline_drops_old_items():
    d = detector(history("весы", 1, 8, days=60))
    assert all(it.opened >= T0 - timedelta(days=29) for it in d._items.values())


def test_burst_alert_text():
    d = detector([])
    recent(d, "нет интернета", 3)
    b = d.check(6000, T0, "S-PVL005", "Интернета нету")
    text = format_burst_alert(b, "https://glpi.test")
    assert "массовый сбой" in text and "интернет / связь" in text and "id=6000" in text and "2-ю линию" in text


# ------------------------------------------------------------------ промпт и страж P1
def test_message_with_and_without_burst():
    t = TriageTicket(1, title="весы", opened=T0, burst_checked=True)
    assert "всплеска похожих заявок из других магазинов НЕТ" in build_user_message(t)
    t.burst = {"label": "весы / стикеры", "stores": 5, "expected": 0.3,
               "tickets": [{"time": "07:50", "location": "S-1", "title": "весы"}]}
    msg = build_user_message(t)
    assert "ВСПЛЕСК ПОДТВЕРЖДЁН КОДОМ" in msg and "S-1: весы" in msg


@pytest.mark.parametrize("title,desc,ok", [
    ("Весы істемейтұр", "", False),
    ("Ала 26 касса 13 КСО", "оплата прошла чек не вышел", False),
    ("Не работают все кассы", "", True),
    ("Интернета нету 198.51.100.1", "", True),
    ("барлық кассалар х отчет", "", True),
    ("интернет бар база жұмыс жасамай", "", True),
    ("Не вышли расходные накладные", "отгрузка в регионы стоит", True),
])
def test_p1_evidence(title, desc, ok):
    assert p1_has_evidence(TriageTicket(1, title=title, description=desc)) is ok


def test_p1_evidence_from_burst():
    assert p1_has_evidence(TriageTicket(1, title="весы", burst={"symptom": "scales"}))


# ------------------------------------------------------------------ сервис
class FakeResp:
    status_code = 200
    text = ""

    def __init__(self, data):
        self._data = data

    def json(self):
        return {"data": self._data}


class FakeGLPI:
    base_url = "https://glpi.test"

    def __init__(self, open_recs, history_recs):
        self.open_recs, self.history_recs = open_recs, history_recs

    def _get_headers(self):
        return {}

    def request_with_retry(self, method, url, headers=None, params=None, timeout=None):
        if params.get("criteria[1][field]") == 12:      # поиск открытых (candidates)
            return FakeResp(list(self.open_recs))
        start = int(params["range"].split("-")[0])
        return FakeResp(list(self.history_recs)[start:start + 500])


class FakeLLM:
    def __init__(self, answer):
        self.answer, self.calls = answer, []

    def complete(self, messages, **kw):
        self.calls.append(messages)
        return self.answer


def rec(tid, title, loc, opened):
    return {"2": tid, "1": title, "21": "", "83": loc, "15": opened, "12": 2, "8": "1-я линия"}


@pytest.fixture()
def db(tmp_path):
    path = str(tmp_path / "t.sqlite3")
    storage.init_db(path)
    return path


@pytest.fixture()
def bcfg(monkeypatch):
    for k, v in {"TRIAGE_ALERTS": True, "TRIAGE_HOLIDAYS": "", "TRIAGE_ALERT_MAX_AGE_MIN": 120,
                 "TRIAGE_BURSTS": True, "TRIAGE_BURST_ALERTS": True, "TRIAGE_P1_GUARD": True,
                 "TRIAGE_BURST_WINDOW_MIN": 60, "TRIAGE_BURST_MIN_STORES": 4, "TRIAGE_BURST_P": 1e-4,
                 "TRIAGE_BURST_HISTORY_DAYS": 28, "TRIAGE_BURST_COOLDOWN_HOURS": 3}.items():
        monkeypatch.setattr(settings, k, v)


def make_svc(db, open_recs, history_recs, llm, sent):
    return TriageService(FakeGLPI(open_recs, history_recs), llm, db, system_prompt="SYS", model_label="m",
                         send_message=lambda text: sent.append(text) or True,
                         fetch_followups=lambda c, ids: {})


NOW = datetime(2026, 12, 8, 8, 5)


def test_guard_downgrades_unsupported_p1(db, bcfg):
    sent = []
    svc = make_svc(db, [rec(1, "Весы істемейтұр", "S-AST005", "2026-12-08 08:00:00")], [], FakeLLM(ans("P1")), sent)
    svc.triage_once(now=NOW)
    r = storage.latest_triage(db, 1)
    assert r["priority"] == "P2" and r["needs_clarification"] and r["reasoning"].startswith("[код: P1→P2")
    assert sent == []


def test_guard_keeps_supported_p1(db, bcfg):
    sent = []
    svc = make_svc(db, [rec(2, "Интернета нету", "S-PVL005", "2026-12-08 08:00:00")], [],
                   FakeLLM(ans("P1", "ESCALATE_L2")), sent)
    svc.triage_once(now=NOW)
    assert storage.latest_triage(db, 2)["priority"] == "P1" and len(sent) == 1 and "Бросай всё" in sent[0]


def test_burst_one_alert_and_no_per_ticket_p1(db, bcfg):
    opened = ["2026-12-08 07:20:00", "2026-12-08 07:35:00", "2026-12-08 07:50:00", "2026-12-08 08:00:00"]
    open_recs = [rec(10 + i, "касса х отчет внесение не видно", f"S-ALA0{i}", o) for i, o in enumerate(opened)]
    sent = []
    llm = FakeLLM(ans("P1", "ESCALATE_L2"))
    svc = make_svc(db, open_recs, open_recs, llm, sent)
    svc.triage_once(now=NOW)
    bursts = [s for s in sent if "массовый сбой" in s]
    assert len(bursts) == 1 and "внесение / X-отчёт" in bursts[0]
    assert not any("Бросай всё" in s for s in sent)          # заявки всплеска не дублируют «Бросай всё»
    assert any("ВСПЛЕСК ПОДТВЕРЖДЁН КОДОМ" in m[1]["content"] for m in llm.calls)
    # повтор в пределах cooldown — без нового сообщения
    svc.client.open_recs = open_recs + [rec(20, "х отчет внесение", "S-ALA09", "2026-12-08 08:04:00")]
    svc.triage_once(now=NOW)
    assert len([s for s in sent if "массовый сбой" in s]) == 1


def test_bursts_off_keeps_old_neighbors(db, bcfg, monkeypatch):
    monkeypatch.setattr(settings, "TRIAGE_BURSTS", False)
    llm = FakeLLM(ans())
    svc = make_svc(db, [rec(1, "весы", "S-1", "2026-12-08 08:00:00"), rec(2, "каспи", "S-2", "2026-12-08 07:55:00")],
                   [], llm, [])
    svc.triage_once(now=NOW)
    assert any("S-2: каспи" in m[1]["content"] for m in llm.calls)


def test_mode_changes_prompt_hash(db, bcfg, monkeypatch):
    on = make_svc(db, [], [], FakeLLM(ans()), []).prompt_hash
    monkeypatch.setattr(settings, "TRIAGE_BURSTS", False)
    monkeypatch.setattr(settings, "TRIAGE_P1_GUARD", False)
    assert make_svc(db, [], [], FakeLLM(ans()), []).prompt_hash != on
