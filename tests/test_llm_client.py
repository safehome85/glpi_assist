"""T5/T15: LLM-клиент (override таймаутов/max_tokens, retry_on_timeout) и пауза поллера."""
import copy
import time
from types import SimpleNamespace

import pytest
import requests

from assist.llm_client import LLMClient, LLMError


class Resp:
    def __init__(self, status=200, body=None, text=""):
        self.status_code = status
        self._body = body if body is not None else {
            "choices": [{"message": {"content": "{}"}}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 7},
        }
        self.text = text

    def json(self):
        return self._body


class FakeSession:
    def __init__(self, *results):
        self.results = list(results)
        self.calls = []

    def post(self, url, **kw):
        self.calls.append(copy.deepcopy(kw))
        r = self.results.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def _client(session, **kw):
    return LLMClient("k", "http://x/v1", "m", session=session, **kw)


def test_overrides_reach_post():
    s = FakeSession(Resp())
    _client(s, timeout=120).complete([{"role": "user", "content": "q"}], timeout=25, max_tokens=500)
    assert s.calls[0]["timeout"] == 25
    assert s.calls[0]["json"]["max_tokens"] == 500


def test_max_tokens_absent_by_default():
    s = FakeSession(Resp())
    _client(s).complete([{"role": "user", "content": "q"}])
    assert "max_tokens" not in s.calls[0]["json"]


def test_no_retry_on_timeout_when_disabled():
    s = FakeSession(requests.exceptions.ReadTimeout("slow"), Resp())
    with pytest.raises(LLMError):
        _client(s, max_retries=3).complete([{"role": "user", "content": "q"}], retry_on_timeout=False)
    assert len(s.calls) == 1


def test_timeout_retried_by_default(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda *_: None)
    s = FakeSession(requests.exceptions.ReadTimeout("slow"), Resp())
    _client(s, max_retries=3).complete([{"role": "user", "content": "q"}])
    assert len(s.calls) == 2


def test_logs_latency_and_tokens(caplog):
    caplog.set_level("INFO", logger="assist.llm")
    _client(FakeSession(Resp())).complete([{"role": "user", "content": "q"}])
    assert any("LLM ok" in r.message and "prompt_tokens=11" in r.message and "completion_tokens=7" in r.message
               for r in caplog.records)


def test_thinking_kwargs_absent_by_default():
    s = FakeSession(Resp())
    _client(s).complete([{"role": "user", "content": "q"}])
    assert "chat_template_kwargs" not in s.calls[0]["json"]


def test_disable_thinking_sends_chat_template_kwargs():
    s = FakeSession(Resp())
    c = _client(s, disable_thinking=True)
    c.complete([{"role": "user", "content": "q"}])
    assert s.calls[0]["json"]["chat_template_kwargs"] == {"enable_thinking": False}
    assert c.last_usage["completion_tokens"] == 7 and "seconds" in c.last_usage


def test_disable_thinking_dropped_if_gateway_rejects():
    s = FakeSession(Resp(status=400, body={"error": {"message": "unknown field"}}), Resp())
    _client(s, disable_thinking=True).complete([{"role": "user", "content": "q"}])
    assert "chat_template_kwargs" in s.calls[0]["json"]
    assert "chat_template_kwargs" not in s.calls[1]["json"]
    assert s.calls[1]["json"]["response_format"] == {"type": "json_object"}


def test_prompt_hash_changes_with_thinking_flag(monkeypatch, tmp_path):
    from assist import settings
    from assist.features.categories.service import compute_prompt_hash
    rules = tmp_path / "r.txt"
    rules.write_text("x")
    monkeypatch.setattr(settings, "LLM_DISABLE_THINKING", False)
    a = compute_prompt_hash("m", str(rules), ["A"])
    monkeypatch.setattr(settings, "LLM_DISABLE_THINKING", True)
    assert compute_prompt_hash("m", str(rules), ["A"]) != a


def test_poller_pauses_after_503(tmp_path, monkeypatch):
    from assist.features.categories import service as svc_mod
    from test_service import FakeLLM, make_service

    class Overloaded(FakeLLM):
        def complete(self, messages, **kw):
            self.calls += 1
            raise LLMError("LLM HTTP 503: litellm.ServiceUnavailableError")

    clock = {"t": 1_000_000.0}
    monkeypatch.setattr(svc_mod, "time", SimpleNamespace(time=lambda: clock["t"], sleep=time.sleep))
    monkeypatch.setattr(
        svc_mod, "search_tickets_without_category",
        lambda client, since, start, end, group_filter="": [
            {"2": str(950 + i), "1": f"Касса {i} не работает Kaspi", "21": "оплата QR не проходит", "7": ""}
            for i in range(3)],
    )
    monkeypatch.setattr(svc_mod, "fetch_followups_batch", lambda client, ids: {})
    monkeypatch.setenv("ASSIST_POLLER_WORKERS", "1")
    svc = make_service(tmp_path, llm=Overloaded())
    svc.poller_once()
    assert svc.llm.calls == 1          # остаток батча не считается
    svc.poller_once()
    assert svc.llm.calls == 1          # в пределах 120 с — тишина
    clock["t"] += 121
    svc.poller_once()
    assert svc.llm.calls == 2          # пауза закончилась


def test_interactive_uses_interactive_client(tmp_path):
    from test_service import FakeLLM, make_service

    bg, fg = FakeLLM(), FakeLLM()
    svc = make_service(tmp_path, llm=bg)
    svc.llm_interactive = fg
    svc.predict_ticket(title="Касса Kaspi QR", description="оплата не проходит", ticket_id=1, interactive=True)
    svc.predict_ticket(title="Касса Kaspi QR", description="оплата не проходит", ticket_id=2)
    assert (fg.calls, bg.calls) == (1, 1)


def test_nothink_interactive_marked_in_model(tmp_path):
    from test_service import FakeLLM, make_service

    bg, fg = FakeLLM(), FakeLLM()
    fg.disable_thinking = True
    svc = make_service(tmp_path, llm=bg)
    svc.llm_interactive = fg
    fast = svc.predict_ticket(title="Касса Kaspi QR", description="оплата не проходит", ticket_id=1, interactive=True)
    slow = svc.predict_ticket(title="Касса Kaspi QR", description="оплата не проходит", ticket_id=2)
    assert fast["model"].endswith("+nothink")
    assert not slow["model"].endswith("+nothink")
