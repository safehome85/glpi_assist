"""Триаж критичности 1-й линии: окно времени, промпт, разбор ответа, поллер, алерты, API."""
import json
from datetime import date, datetime

import pytest

from assist import settings, storage
from assist.features.triage import candidates
from assist.features.triage.prompt import (
    TriageTicket,
    build_user_message,
    compute_window,
    content_hash,
    find_neighbors,
    parse_holidays,
    parse_triage,
    ticket_from_search,
)
from assist.features.triage.service import TriageService, format_alert
from assist.llm_client import LLMError

H = {"X-Assist-Token": "secret-token"}


def ans(priority="P3", route="L1_QUEUE", clar=False, summary="s"):
    return json.dumps({"reasoning": "r", "priority": priority, "route": route,
                       "needs_clarification": clar, "short_summary": summary})


# ------------------------------------------------------------------ окно времени
@pytest.mark.parametrize("dt,expected", [
    (datetime(2026, 12, 7, 18, 15), "peak"),        # понедельник 18:15
    (datetime(2026, 12, 7, 21, 0), "normal"),       # будни: пик до 21:00 не включительно
    (datetime(2026, 12, 7, 12, 0), "normal"),       # будни днём
    (datetime(2026, 12, 12, 12, 0), "peak"),        # суббота 12:00
    (datetime(2026, 12, 12, 19, 59), "peak"),
    (datetime(2026, 12, 12, 20, 30), "normal"),
    (datetime(2026, 12, 7, 8, 0), "pre_open"),
    (datetime(2026, 12, 7, 7, 29), "normal"),
    (datetime(2026, 12, 7, 22, 45), "shift_close"),
    (datetime(2026, 12, 7, 23, 30), "normal"),
])
def test_compute_window(dt, expected):
    assert compute_window(dt) == expected


def test_holiday_is_day_off():
    hol = parse_holidays("2026-12-16, 2026-12-17;bad")
    assert hol == {date(2026, 12, 16), date(2026, 12, 17)}
    assert compute_window(datetime(2026, 12, 16, 12, 0), hol) == "peak"     # среда, но праздник
    assert compute_window(datetime(2026, 12, 16, 12, 0)) == "normal"


# ------------------------------------------------------------------ промпт
def rec(tid, title="t", loc="Small-1", opened="2026-12-07 18:00:00", desc="d"):
    return {"2": tid, "1": title, "21": f"<p>{desc}</p>", "83": loc, "15": opened, "8": ["Команда первой линии"],
            "4": "Иванов", "3": "Средний", "12": 1}


def test_ticket_from_search_cleans_fields():
    t = ticket_from_search(rec(5, desc="касса &amp; весы"))
    assert t.ticket_id == 5 and t.description == "касса & весы"
    assert t.group == "Команда первой линии" and t.opened == datetime(2026, 12, 7, 18, 0)


def test_neighbors_other_locations_within_window():
    me = ticket_from_search(rec(1, loc="Small-1", opened="2026-12-07 18:00:00"))
    others = [
        ticket_from_search(rec(2, title="не проходит каспи", loc="Small-2", opened="2026-12-07 17:45:00")),
        ticket_from_search(rec(3, loc="Small-1", opened="2026-12-07 18:05:00")),   # та же локация
        ticket_from_search(rec(4, loc="Small-3", opened="2026-12-07 16:00:00")),   # вне окна
        me,
    ]
    n = find_neighbors(me, others, 30)
    assert [x["ticket_id"] for x in n] == [2]
    msg = build_user_message(TriageTicket(**{**me.__dict__, "neighbors": n}), mass_window_min=30)
    assert "Small-2: не проходит каспи" in msg and "час пик (будни 17:00–21:00)" in msg
    assert "понедельник" in msg and "Приоритет в GLPI" in msg


def test_message_without_neighbors_says_none():
    t = ticket_from_search(rec(1))
    assert "из других локаций за ±30 мин: нет" in build_user_message(t, mass_window_min=30)


# ------------------------------------------------------------------ разбор ответа
def test_parse_valid():
    r = parse_triage(ans("P1", "DISPATCH_FIELD", True, "весы"))
    assert r == {"priority": "P1", "route": "DISPATCH_FIELD", "reasoning": "r", "short_summary": "весы",
                 "needs_clarification": True, "parse_error": False}


def test_parse_fenced_and_loose_enums():
    raw = "```json\n" + json.dumps({"priority": "p2 — высокий", "route": "escalate-l2",
                                    "needs_clarification": "false"}) + "\n```"
    r = parse_triage(raw, title="T")
    assert (r["priority"], r["route"], r["needs_clarification"], r["short_summary"]) == ("P2", "ESCALATE_L2", False, "T")


@pytest.mark.parametrize("raw", ["", "не json", json.dumps({"priority": "P9", "route": "L1_QUEUE"}),
                                 json.dumps({"priority": "P3", "route": "куда-то"})])
def test_parse_garbage_is_conservative_p2(raw):
    r = parse_triage(raw, title="T")
    assert r["priority"] in ("P2", "P3") and r["needs_clarification"] and r["parse_error"]
    if "P9" in raw or not raw.startswith("{"):
        assert r["priority"] == "P2"


# ------------------------------------------------------------------ поиск
class FakeResp:
    def __init__(self, data):
        self.status_code = 200
        self._data = data
        self.text = ""

    def json(self):
        return {"data": self._data}


class FakeGLPI:
    base_url = "https://glpi.test"

    def __init__(self, data):
        self.data = data
        self.params = None

    def _get_headers(self):
        return {}

    def request_with_retry(self, method, url, headers=None, params=None, timeout=None):
        self.params = params
        return FakeResp(list(self.data))


def test_search_filters_group_by_id_without_category():
    g = FakeGLPI([rec(1)])
    out = candidates.search_triage_tickets(g, "2026-12-06 00:00:00", 25)
    p = g.params
    assert out and p["criteria[2][field]"] == 8 and p["criteria[2][searchtype]"] == "equals"
    assert p["criteria[2][value]"] == 25
    assert 7 not in [v for k, v in p.items() if k.endswith("[field]")]     # без фильтра по категории
    assert p["forcedisplay[8]"] == 3                                       # приоритет GLPI


# ------------------------------------------------------------------ сервис
class FakeLLM:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    def complete(self, messages, **kw):
        self.calls.append(messages)
        a = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(a, Exception):
            raise a
        return a


NOW = datetime(2026, 12, 7, 18, 30)


@pytest.fixture()
def db(tmp_path):
    path = str(tmp_path / "t.sqlite3")
    storage.init_db(path)
    return path


@pytest.fixture()
def tcfg(monkeypatch):
    monkeypatch.setattr(settings, "TRIAGE_ALERTS", True)
    monkeypatch.setattr(settings, "TRIAGE_HOLIDAYS", "")
    monkeypatch.setattr(settings, "TRIAGE_ALERT_MAX_AGE_MIN", 120)


def make_svc(db, data, llm, sent):
    return TriageService(FakeGLPI(data), llm, db, system_prompt="SYS", model_label="m",
                         send_message=lambda text: sent.append(text) or True,
                         fetch_followups=lambda c, ids: {ids[0]: "специалист: перезагрузили"})


def test_triage_once_saves_and_skips_known(db, tcfg):
    sent = []
    llm = FakeLLM(ans("P3"))
    svc = make_svc(db, [rec(1, opened="2026-12-07 18:10:00"), rec(2, opened="2026-12-07 18:20:00")], llm, sent)
    assert svc.triage_once(now=NOW) == 2
    assert len(llm.calls) == 2 and llm.calls[0][0] == {"role": "system", "content": "SYS"}
    assert storage.latest_triage(db, 1)["priority"] == "P3"
    assert svc.triage_once(now=NOW) == 0 and len(llm.calls) == 2      # уже оценены
    assert sent == []                                                  # P3 — без алерта


def test_retriage_on_content_change(db, tcfg):
    llm = FakeLLM(ans("P3"), ans("P1", "ESCALATE_L2"))
    data = [rec(1, desc="одна касса", opened="2026-12-07 18:10:00")]
    sent = []
    svc = make_svc(db, data, llm, sent)
    svc.triage_once(now=NOW)
    svc.client.data = [rec(1, desc="встали все кассы", opened="2026-12-07 18:10:00")]
    assert svc.triage_once(now=NOW) == 1
    assert storage.latest_triage(db, 1)["priority"] == "P1" and len(sent) == 1


def test_p1_alerted_exactly_once(db, tcfg):
    sent = []
    svc = make_svc(db, [rec(7, title="все кассы", opened="2026-12-07 18:10:00")], FakeLLM(ans("P1", "DISPATCH_FIELD")), sent)
    svc.triage_once(now=NOW)
    svc.triage_once(now=NOW)
    assert svc.flush_alerts(now=NOW) == 0
    assert len(sent) == 1 and "#7" in sent[0] and "выезд" in sent[0] and "ticket.form.php?id=7" in sent[0]
    assert storage.latest_triage(db, 7)["alerted_at"]


def test_old_ticket_not_alerted(db, tcfg):
    sent = []
    svc = make_svc(db, [rec(8, opened="2026-12-07 10:00:00")], FakeLLM(ans("P1")), sent)
    svc.triage_once(now=NOW)
    assert sent == []


def test_alert_retried_after_send_failure(db, tcfg):
    attempts = []
    svc = make_svc(db, [rec(9, opened="2026-12-07 18:10:00")], FakeLLM(ans("P1")), [])
    svc._send = lambda text: attempts.append(text) and False
    svc.triage_once(now=NOW)
    svc._send = lambda text: attempts.append(text) or True
    assert svc.flush_alerts(now=NOW) == 1 and len(attempts) == 2


def test_alerts_disabled(db, tcfg, monkeypatch):
    monkeypatch.setattr(settings, "TRIAGE_ALERTS", False)
    sent = []
    make_svc(db, [rec(10, opened="2026-12-07 18:10:00")], FakeLLM(ans("P1")), sent).triage_once(now=NOW)
    assert sent == []


def test_llm_error_not_saved_and_cooldown(db, tcfg):
    svc = make_svc(db, [rec(11, opened="2026-12-07 18:10:00")], FakeLLM(LLMError("LLM HTTP 503: busy")), [])
    assert svc.triage_once(now=NOW) == 0
    assert storage.latest_triage(db, 11) is None and svc._cooldown_until > 0


def test_followups_and_neighbors_reach_prompt(db, tcfg):
    llm = FakeLLM(ans())
    svc = make_svc(db, [rec(1, loc="Small-1", opened="2026-12-07 18:10:00"),
                        rec(2, title="каспи не работает", loc="Small-2", opened="2026-12-07 18:00:00")], llm, [])
    svc.triage_once(now=NOW)
    user_msgs = [m[1]["content"] for m in llm.calls]
    assert any("специалист: перезагрузили" in u for u in user_msgs)
    assert any("Small-2: каспи не работает" in u for u in user_msgs)


def test_format_alert_contains_essentials():
    text = format_alert({"ticket_id": 3, "priority": "P1", "route": "ESCALATE_L2", "short_summary": "ОФД",
                         "location": "Small-22", "reasoning": "все кассы", "needs_clarification": True})
    assert "Бросай всё" in text and "P1" in text and "ОФД" in text and "2-ю линию" in text and "Small-22" in text and "❓" in text


def test_migration_idempotent(db):
    storage.init_db(db)
    storage.save_triage(db, {"ticket_id": 1, "prompt_hash": "h", "priority": "P4", "route": "L1_QUEUE"})
    storage.save_triage(db, {"ticket_id": 1, "prompt_hash": "h", "priority": "P2", "route": "L1_QUEUE"})
    assert storage.latest_triage(db, 1)["priority"] == "P2"


# ------------------------------------------------------------------ API
def test_api_requires_token(client):
    assert client.get("/api/v1/triage/1").status_code == 401
    assert client.get("/api/v1/triage/batch?ids=1").status_code == 401


def test_api_get_batch_feedback(client, fake_svc, monkeypatch):
    monkeypatch.setattr(settings, "TRIAGE_UI", True)
    storage.save_triage(fake_svc.db_path, {"ticket_id": 5, "prompt_hash": "h", "priority": "P1",
                                           "route": "DISPATCH_FIELD", "reasoning": "весы", "content_hash": "c"})
    r = client.get("/api/v1/triage/5", headers=H).json()
    assert r["found"] and r["ui"] and r["quiet"] is True and r["priority"] == "P1" and "content_hash" not in r
    assert client.get("/api/v1/triage/6", headers=H).json()["found"] is False
    b = client.get("/api/v1/triage/batch?ids=5,6", headers=H).json()
    assert list(b["items"]) == ["5"]
    assert client.get("/api/v1/triage/batch?ids=x", headers=H).status_code == 422
    ok = client.post("/api/v1/triage/feedback", headers=H, json={"ticket_id": 5, "priority": "p3"})
    assert ok.json() == {"ok": True}
    ev = storage.events_for_ticket(fake_svc.db_path, 5, ["triage_feedback"])
    assert ev and ev[0]["priority"] == "P3" and ev[0]["suggested_priority"] == "P1"
    assert client.post("/api/v1/triage/feedback", headers=H, json={"ticket_id": 5, "priority": "P7"}).status_code == 422


def test_manifest_hides_triage_in_shadow(client):
    names = [f["name"] for f in client.get("/bridge-manifest.json").json().get("features", [])]
    assert "triage" not in names     # TRIAGE_UI=0 по умолчанию


# ------------------------------------------------------------------ сводка висяков
from assist.features.triage import stale  # noqa: E402

SNOW = datetime(2026, 12, 8, 9, 5)


def srec(tid, opened, status=2, tech="Петров П.", title="t", loc="S-1"):
    return {"2": tid, "1": title, "15": opened, "12": status, "5": tech, "83": loc}


def test_collect_stale_filters_age_and_status():
    recs = [
        srec(1, "2026-12-08 01:00:00"),             # 8 ч — ещё не висяк
        srec(2, "2026-12-07 20:00:00"),             # 13 ч — висяк
        srec(3, "2026-12-01 09:00:00", status=4),   # в ожидании, 7 дней
        srec(4, "2026-12-01 09:00:00", status=5),   # решена — не висяк
    ]
    items = stale.collect_stale(recs, {2: {"priority": "P1", "short_summary": "кассы"}}, SNOW, 12)
    assert [i["ticket_id"] for i in items] == [3, 2]          # самые старые сверху
    assert items[1]["priority"] == "P1" and items[0]["priority"] == ""


def test_build_report_sections_and_escape():
    items = stale.collect_stale([
        srec(2, "2026-12-07 20:00:00", tech="", title="<b>касса</b>"),
        srec(3, "2026-12-01 09:00:00", status=4),
    ], {2: {"priority": "P1"}}, SNOW, 12)
    msgs = stale.build_report(items, SNOW, "https://glpi.test", 12, label="PROD")
    text = "\n".join(msgs)
    assert text.startswith("[PROD] 📋 <b>Висяки 1-й линии</b>")
    assert "дольше 12 ч: <b>2</b>" in text and "Без специалиста: <b>1</b>" in text
    assert text.index("🔥 Горит (1)") < text.index("❔ Без оценки ИИ (1)")
    assert '<a href="https://glpi.test/front/ticket.form.php?id=2">#2</a>' in text
    assert "&lt;b&gt;касса" in text and "никто не взял" in text and "7 дн" in text and "⏸ в ожидании" in text


def test_build_report_empty_and_split():
    assert "нет 🎉" in stale.build_report([], SNOW, "https://g", 12)[0]
    many = stale.collect_stale([srec(i, "2026-12-01 09:00:00", title="x" * 100) for i in range(1, 120)], {}, SNOW, 12)
    msgs = stale.build_report(many, SNOW, "https://g", 12)
    assert len(msgs) > 1 and all(len(m) <= stale.TG_LIMIT + 300 for m in msgs)


def test_stale_report_once_daily_after_hour(db, monkeypatch):
    monkeypatch.setattr(settings, "TRIAGE_STALE_REPORT", True)
    monkeypatch.setattr(settings, "TRIAGE_STALE_HOUR", 9)
    sent = []
    svc = TriageService(FakeGLPI([srec(2, "2026-12-07 20:00:00")]), FakeLLM(ans()), db, "SYS",
                        send_message=lambda t: True, send_html=lambda t: sent.append(t) or True)
    assert svc.stale_report_once(now=datetime(2026, 12, 8, 8, 59)) is None     # рано
    assert svc.stale_report_once(now=SNOW) == 1
    assert svc.stale_report_once(now=datetime(2026, 12, 8, 15, 0)) is None     # уже отправлено сегодня
    assert svc.stale_report_once(now=datetime(2026, 12, 8, 15, 0), force=True) == 1
    assert svc.stale_report_once(now=datetime(2026, 12, 9, 9, 0)) == 1         # новый день
    assert len(sent) == 3 and "#2" in sent[0]


def test_stale_report_disabled(db, monkeypatch):
    monkeypatch.setattr(settings, "TRIAGE_STALE_REPORT", False)
    svc = TriageService(FakeGLPI([]), FakeLLM(ans()), db, "SYS", send_html=lambda t: True)
    assert svc.stale_report_once(now=SNOW) is None


def test_stale_report_api_without_triage(client):
    assert client.post("/api/v1/triage/stale-report", headers=H).status_code == 503


def test_resolve_user_names_and_fallback():
    class G(FakeGLPI):
        def request_with_retry(self, method, url, headers=None, params=None, timeout=None):
            r = FakeResp(None)
            if url.endswith("/User/77"):
                r.json = lambda: {"realname": "Сапарова", "firstname": "Айгерим", "name": "a.saparova"}
            else:
                r.status_code = 404
            return r
    stale._user_names.clear()
    names = stale.resolve_user_names(G([]), ["77", "88"])
    assert names == {"77": "Сапарова Айгерим", "88": "88"}
    items = stale.collect_stale([srec(1, "2026-12-07 01:00:00", tech=["77", "88"])], {}, SNOW, 12, names=names)
    assert items[0]["tech"] == "Сапарова Айгерим, 88"


# ------------------------------------------------------------------ нарушения: закрытие без ожидания ответа
from assist.features.triage import violations as viol  # noqa: E402

VDAY = datetime(2026, 12, 6)


def vticket(created="2026-12-06 08:00:00", recipient=500):
    return {"id": 9, "name": "касса", "date": created, "users_id_recipient": recipient}


def vlog(when="2026-12-06 09:00:00", who="Оспанов Дастан (1597)", old="4", new="5"):
    return [{"id": 1, "date_mod": when, "user_name": who, "id_search_option": 12, "old_value": old, "new_value": new}]


def fup(when, uid, text="t", private=0):
    return {"date": when, "users_id": uid, "content": f"<p>{text}</p>", "is_private": private}


REQ = [{"users_id": 700, "type": 1}, {"users_id": 1597, "type": 2}]


def test_violation_candidate_basic():
    c = viol.analyze_ticket(vticket(), vlog(), REQ,
                            [fup("2026-12-06 08:30:00", 1597, "пришлите фото")], VDAY, 48)
    assert c and c["closer"] == "Оспанов Дастан" and c["gap_h"] == 1.0 and not c["initiator_wrote"]
    assert c["conversation"][-1] == {"date": "2026-12-06 08:30", "who": "Специалист", "text": "пришлите фото"}


def test_violation_anchor_is_last_initiator_message():
    f = [fup("2026-12-04 07:00:00", 700, "не работает"), fup("2026-12-04 08:00:00", 1597, "IP?")]
    # 04.12 07:00 → 06.12 06:00 = 47 ч < 48 — кандидат
    c = viol.analyze_ticket(vticket("2026-12-01 08:00:00"), vlog("2026-12-06 06:00:00"), REQ, f, VDAY, 48)
    assert c and c["gap_h"] == 47.0 and c["initiator_wrote"]
    # 04.12 07:00 → 06.12 08:00 = 49 ч — можно закрывать
    assert viol.analyze_ticket(vticket("2026-12-01 08:00:00"), vlog("2026-12-06 08:00:00"), REQ, f, VDAY, 48) is None


def test_no_initiator_messages_counts_from_creation():
    old = vticket("2026-12-04 06:00:00")
    assert viol.analyze_ticket(old, vlog("2026-12-06 07:00:00"), REQ, [fup("2026-12-04 06:10:00", 1597, "?")], VDAY, 48) is None
    assert viol.analyze_ticket(old, vlog("2026-12-06 05:00:00"), REQ, [fup("2026-12-04 06:10:00", 1597, "?")], VDAY, 48)


@pytest.mark.parametrize("case", ["initiator_last", "self_close", "cron", "other_day", "recipient_is_initiator"])
def test_not_violation_cases(case):
    f = [fup("2026-12-06 08:10:00", 1597, "вопрос")]
    log, users, t = vlog(), REQ, vticket()
    if case == "initiator_last":
        f.append(fup("2026-12-06 08:40:00", 700, "всё работает"))
    elif case == "self_close":
        log = vlog(who="Заявитель (700)")
    elif case == "cron":
        log = vlog(who="cron_autoclose")
    elif case == "other_day":
        log = vlog(when="2026-12-07 01:00:00")
    elif case == "recipient_is_initiator":           # заявка через шлюз: ответ пришёл от создателя (шлюза)
        users = [{"users_id": 1597, "type": 2}]
        f.append(fup("2026-12-06 08:40:00", 500, "ответ через шлюз"))
    assert viol.analyze_ticket(t, log, users, f, VDAY, 48) is None


def test_private_followups_ignored():
    f = [fup("2026-12-06 08:10:00", 1597, "вопрос"), fup("2026-12-06 08:40:00", 700, "приватно", private=1)]
    assert viol.analyze_ticket(vticket(), vlog(), REQ, f, VDAY, 48)


def test_judge_parsing_and_template_tag():
    c = viol.analyze_ticket(vticket(), vlog(), REQ,
                            [fup("2026-12-06 08:05:00", 1597, "Добрый день! Ваша заявка принята в работу."),
                             fup("2026-12-06 08:10:00", 1597, "пришлите IP")], VDAY, 48)
    msgs = viol.judge_messages(c)
    assert "[служебное]" in msgs[1]["content"] and "в ожидании" in msgs[1]["content"]
    assert viol.judge(FakeLLM('{"waited_for_initiator": true, "request": "IP"}'), c) == {"waited": True, "request": "IP"}
    assert viol.judge(FakeLLM('{"waited_for_initiator": "false"}'), c)["waited"] is False
    assert viol.judge(FakeLLM(LLMError("HTTP 503")), c) is None


def test_violations_report_grouped():
    res = {"day": "2026-12-06", "closed": 10, "candidates": 3, "violations": [
        {"ticket_id": 1, "closer": "Б", "gap_h": 0.1, "initiator_wrote": False, "request": "фото"},
        {"ticket_id": 2, "closer": "А", "gap_h": 47.5, "initiator_wrote": True, "request": "", "llm_error": True},
        {"ticket_id": 3, "closer": "Б", "gap_h": 5, "initiator_wrote": True, "request": "IP"},
    ]}
    res["violations"].sort(key=lambda c: (c["closer"], c["gap_h"]))
    text = "\n".join(viol.build_violations_report(res, "https://g", 48, label="PROD"))
    assert "Нарушения 1-й линии за 06.12" in text and "<b>3</b>" in text
    assert "По специалистам: Б — 2, А — 1" in text
    assert "закрыта через 6 мин после создания" in text and "1 дн 23 ч после последнего ответа" in text
    assert "ждали: фото" in text and "проверить вручную" in text
    assert text.index("<b>Закрыл(а): А</b>") < text.index("<b>Закрыл(а): Б</b>")
    assert "исполнитель" not in text          # старый кэш без поля assignee — строку не выводим
    assert "Нарушений нет" in viol.build_violations_report({**res, "violations": []}, "https://g", 48)[0]


def test_violations_cached_per_day(db, monkeypatch):
    calls = []
    monkeypatch.setattr(viol, "detect_violations",
                        lambda *a, **k: calls.append(1) or {"day": "2026-12-06", "closed": 1, "candidates": 0, "violations": []})
    viol.cached_or_detect(None, None, db, VDAY)
    viol.cached_or_detect(None, None, db, VDAY)
    assert len(calls) == 1


def test_stale_report_includes_violations(db, monkeypatch):
    monkeypatch.setattr(settings, "TRIAGE_STALE_REPORT", True)
    monkeypatch.setattr(settings, "TRIAGE_VIOLATIONS", True)
    monkeypatch.setattr(viol, "detect_violations",
                        lambda *a, **k: {"day": "2026-12-07", "closed": 5, "candidates": 0, "violations": []})
    sent = []
    svc = TriageService(FakeGLPI([]), FakeLLM(ans()), db, "SYS", send_html=lambda t: sent.append(t) or True)
    assert svc.stale_report_once(now=SNOW) == 2
    assert "Висяки" in sent[0] and "Нарушения 1-й линии за 07.12" in sent[1]


def test_second_solve_same_day_is_checked():
    # 1-е решение в 09:00 законно (инициатор ответил последним), инициатор переоткрыл в 10:00,
    # специалист спросил в 10:05 и через 5 минут снова решил — нарушение по 2-му решению.
    log = [
        {"id": 1, "date_mod": "2026-12-06 09:00:00", "user_name": "Оспанов Дастан (1597)", "id_search_option": 12, "old_value": "2", "new_value": "5"},
        {"id": 2, "date_mod": "2026-12-06 10:00:00", "user_name": "Заявитель (700)", "id_search_option": 12, "old_value": "5", "new_value": "2"},
        {"id": 3, "date_mod": "2026-12-06 10:10:00", "user_name": "Оспанов Дастан (1597)", "id_search_option": 12, "old_value": "2", "new_value": "5"},
    ]
    f = [fup("2026-12-06 08:50:00", 700, "работает, спасибо"), fup("2026-12-06 10:00:00", 700, "опять сломалось"),
         fup("2026-12-06 10:05:00", 1597, "пришлите фото")]
    c = viol.analyze_ticket(vticket(), log, REQ, f, VDAY, 48)
    assert c and c["closed_at"] == "2026-12-06 10:10:00" and c["solves_that_day"] == 2


def test_close_of_already_solved_not_counted():
    # «Решена» вчера 05.12, сегодня специалист перевёл 5→6 — это не новое закрытие
    log = vlog(when="2026-12-06 09:00:00", old="5", new="6")
    assert viol.analyze_ticket(vticket(), log, REQ, [fup("2026-12-06 08:10:00", 1597, "?")], VDAY, 48) is None


def test_direct_close_to_closed_counted():
    log = vlog(old="2", new="6")
    assert viol.analyze_ticket(vticket(), log, REQ, [fup("2026-12-06 08:10:00", 1597, "пришлите IP")], VDAY, 48)


def test_violation_assignee_shown():
    res = {"day": "2026-12-06", "closed": 3, "candidates": 2, "violations": [
        {"ticket_id": 1, "closer": "Оспанов Дастан", "gap_h": 0.1, "initiator_wrote": False, "request": "",
         "assignee": "Оспанов Дастан"},
        {"ticket_id": 2, "closer": "Оспанов Дастан", "gap_h": 1, "initiator_wrote": False, "request": "",
         "assignee": "Жиенқұл Айдана"},
        {"ticket_id": 3, "closer": "Оспанов Дастан", "gap_h": 2, "initiator_wrote": False, "request": "", "assignee": ""},
    ]}
    text = "\n".join(viol.build_violations_report(res, "https://g", 48))
    assert "исполнитель: Оспанов Дастан — закрыл(а) сам(а)" in text
    assert "исполнитель: Жиенқұл Айдана" in text and "исполнитель: <i>не назначен</i>" in text


def test_analyze_collects_assignees():
    users = REQ + [{"users_id": 1400, "type": 2}]
    c = viol.analyze_ticket(vticket(), vlog(), users, [fup("2026-12-06 08:30:00", 1597, "?")], VDAY, 48)
    assert c["assignee_ids"] == ["1597", "1400"]


def test_stale_line_shows_assignee_label():
    items = stale.collect_stale([srec(2, "2026-12-07 20:00:00", tech="Петров П."),
                                 srec(3, "2026-12-07 20:00:00", tech="")], {}, SNOW, 12)
    text = "\n".join(stale.build_report(items, SNOW, "https://g", 12))
    assert "исп.: Петров П." in text and "исполнителя нет" in text
