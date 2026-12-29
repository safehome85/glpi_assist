"""Этап 3.1: ансамбль (без сети, поддельные клиенты)."""
import json

import pytest
import requests

from assist import settings
from assist.features.categories.ensemble import make_sampler_llm
from assist.features.categories.orchestrator import ensemble_confidence, predict_ensemble, predict_single
from assist.features.categories.prompt import TicketContext
from assist.features.categories.service import compute_prompt_hash
from assist.llm_client import LLMClient, LLMError

A, B, C, D = "Системы > A", "Системы > B", "Системы > C", "Системы > D"
CATS = [A, B, C, D]
CTX = TicketContext(ticket_id=1, title="не работает касса при оплате", description="подробное описание проблемы")


def resp(cat, conf=0.9, alts=()):
    return json.dumps({"category": cat, "confidence": conf, "alternatives": list(alts), "type": "1", "reason": "r"})


class FakeLLM:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    def complete(self, messages, **kw):
        self.calls.append(kw)
        a = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(a, Exception):
            raise a
        return a


def run(main, samples, n=2, rule="unanimous", **kw):
    return predict_ensemble(CTX, CATS, main, samples=n, sample_llm=samples, rule=rule, **kw)


def test_unanimous_3_of_3():
    p = run(FakeLLM(resp(A, 0.9)), FakeLLM(resp(A, 0.8)))
    assert p.category == A and p.votes == [A, A, A] and p.agreement == 1.0 and p.ensemble
    assert p.confidence == pytest.approx((0.9 + 0.8 + 0.8) / 3, abs=1e-3) and not p.needs_review


def test_unanimous_low_main_self_confidence():
    p = run(FakeLLM(resp(A, 0.6)), FakeLLM(resp(A, 0.9)))
    assert p.confidence == 0.5 and p.needs_review


def test_two_of_three_majority_rule():
    p = run(FakeLLM(resp(A, 0.9)), FakeLLM(resp(A, 0.9), resp(B, 0.9, [C])), rule="majority")
    assert p.category == A and p.agreement == pytest.approx(0.6667, abs=1e-3)
    assert p.confidence == pytest.approx(0.9 * 0.6667, abs=1e-3) and p.needs_review
    assert p.alternatives[0] == B


def test_two_of_three_unanimous_rule_is_review():
    p = run(FakeLLM(resp(A, 0.95)), FakeLLM(resp(A, 0.95), resp(B)), rule="unanimous")
    assert p.category == A and p.confidence == 0.5 and p.needs_review


def test_agreement_only():
    full = run(FakeLLM(resp(A, 0.3)), FakeLLM(resp(A, 0.3)), rule="agreement_only")
    assert full.confidence == 1.0 and not full.needs_review
    part = run(FakeLLM(resp(A, 0.99)), FakeLLM(resp(A), resp(B)), rule="agreement_only")
    assert part.confidence == pytest.approx(0.6667, abs=1e-3) and part.needs_review


def test_all_different_tie_goes_to_main():
    p = run(FakeLLM(resp(A)), FakeLLM(resp(B), resp(C)))
    assert p.category == A and p.votes[0] == A and sorted(p.votes[1:]) == [B, C] and p.agreement == pytest.approx(0.3333, abs=1e-3)
    assert p.needs_review and set(p.alternatives) == {B, C}


def test_main_loses_to_majority_of_samples():
    p = run(FakeLLM(resp(A)), FakeLLM(resp(B)))
    assert p.category == B and p.votes == [A, B, B]


def test_failed_sample_does_not_vote():
    s = FakeLLM(resp(A), LLMError("503"))
    p = run(FakeLLM(resp(A, 0.9)), s)
    assert p.votes[0] == A and sorted(p.votes[1:]) == ["", A] and p.voters == 2 and p.agreement == 1.0 and p.ensemble
    assert sorted(c["ok"] for c in p.call_stats) == [False, True, True]  # порядок выборок в потоках не фиксирован


def test_non_json_sample_does_not_vote():
    p = run(FakeLLM(resp(A, 0.9)), FakeLLM("не json", resp(A, 0.9)))
    assert p.votes[0] == A and sorted(p.votes[1:]) == ["", A] and p.voters == 2


def test_all_samples_failed_returns_main_as_single():
    main_raw = resp(A, 0.85, [B])
    p = run(FakeLLM(main_raw), FakeLLM(LLMError("503")))
    single = predict_single(CTX, CATS, FakeLLM(main_raw))
    assert not p.ensemble
    assert (p.category, p.confidence, p.alternatives, p.needs_review, p.error) == \
           (single.category, single.confidence, single.alternatives, single.needs_review, single.error)


def test_main_failure_raises_like_single():
    with pytest.raises(LLMError):
        run(FakeLLM(LLMError("down")), FakeLLM(resp(A)))


def test_main_invalid_category_returned_as_is():
    p = run(FakeLLM(resp("Нет такой")), FakeLLM(resp(A)))
    assert not p.ensemble and p.needs_review and p.error


def test_temperatures_reach_complete():
    main, smp = FakeLLM(resp(A)), FakeLLM(resp(A))
    predict_ensemble(CTX, CATS, main, samples=2, sample_llm=smp, sample_temp=0.55)
    assert main.calls[0]["temperature"] == 0.0
    assert [c["temperature"] for c in smp.calls] == [0.55, 0.55]


def test_zero_samples_equals_single():
    p = predict_ensemble(CTX, CATS, FakeLLM(resp(A, 0.8)), samples=0)
    assert not p.ensemble and p.confidence == 0.8


def test_low_context_short_circuits():
    p = predict_ensemble(TicketContext(ticket_id=2, title="", description=""), CATS, FakeLLM(resp(A)))
    assert p.needs_review and not p.ensemble


def test_ensemble_confidence_rules():
    assert ensemble_confidence("agreement_only", 0.67, [0.9], 0.9, False) == 0.67
    assert ensemble_confidence("majority", 1.0, [0.9, 0.9, 0.9], 0.9, True) == pytest.approx(0.9)
    assert ensemble_confidence("unanimous", 0.67, [0.9], 0.9, False) == 0.5


# --- обрыв соединения: LLMClient повторяет, а не падает ---
class _Resp:
    status_code = 200
    text = ""

    def json(self):
        return {"choices": [{"message": {"content": "{}"}}], "usage": {}}


class _Session:
    def __init__(self, *results):
        self.results = list(results)

    def post(self, url, **kw):
        r = self.results.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def test_llm_client_retries_connection_reset(monkeypatch):
    monkeypatch.setattr("assist.llm_client.time.sleep", lambda s: None)
    err = requests.exceptions.ConnectionError("Connection aborted: RemoteDisconnected")
    c = LLMClient("k", "http://x/v1", "m", session=_Session(err, _Resp()), max_retries=2)
    assert c.complete([{"role": "user", "content": "x"}]) == "{}"


def test_llm_client_connection_reset_exhausted_raises(monkeypatch):
    monkeypatch.setattr("assist.llm_client.time.sleep", lambda s: None)
    err = requests.exceptions.ConnectionError("RemoteDisconnected")
    c = LLMClient("k", "http://x/v1", "m", session=_Session(err, err), max_retries=2)
    with pytest.raises(LLMError):
        c.complete([{"role": "user", "content": "x"}])


def test_sample_dropped_by_connection_reset_does_not_vote(monkeypatch):
    monkeypatch.setattr("assist.llm_client.time.sleep", lambda s: None)
    err = requests.exceptions.ConnectionError("RemoteDisconnected")
    bad = LLMClient("k", "http://x/v1", "m", session=_Session(err, err), max_retries=2)
    p = predict_ensemble(CTX, CATS, FakeLLM(resp(A, 0.9)), samples=1, sample_llm=bad)
    assert not p.ensemble and p.category == A


# --- фабрика клиентов выборки ---
def test_sampler_clients():
    g = make_sampler_llm("glm_think", "k", "http://x/v1", "glm")
    n = make_sampler_llm("glm_nothink", "k", "http://x/v1", "glm")
    d = make_sampler_llm("deepseek", "k", "http://x/v1", "glm", "ds-model")
    assert (g.model, g.disable_thinking) == ("glm", False)
    assert (n.model, n.disable_thinking) == ("glm", True)
    assert (d.model, d.disable_thinking) == ("ds-model", False)  # без GLM-специфичного chat_template_kwargs
    with pytest.raises(ValueError):
        make_sampler_llm("x", "k", "http://x/v1", "glm")


def test_deepseek_payload_has_no_glm_params():
    sess = _Session(_Resp())
    sent = {}
    orig = sess.post

    def post(url, **kw):
        sent.update(kw["json"])
        return orig(url, **kw)

    sess.post = post
    d = make_sampler_llm("deepseek", "k", "http://x/v1", "glm", "ds-model")
    d._session = sess
    d.complete([{"role": "user", "content": "x"}], temperature=0.7)
    assert "chat_template_kwargs" not in sent and "reasoning_effort" not in sent
    assert sent["model"] == "ds-model" and sent["temperature"] == 0.7


# --- настройки и hash ---
def test_defaults_off_and_hash(tmp_path, monkeypatch):
    assert settings.ENSEMBLE is False and settings.ENSEMBLE_SAMPLES == 2 and settings.ENSEMBLE_TEMP == 0.7
    rules = tmp_path / "r.txt"
    rules.write_text("r", encoding="utf-8")
    base = compute_prompt_hash("m", str(rules), ["A"])
    monkeypatch.setattr(settings, "ENSEMBLE", True)
    h_on = compute_prompt_hash("m", str(rules), ["A"])
    assert h_on != base
    for name, val in (("ENSEMBLE_SAMPLES", 1), ("ENSEMBLE_TEMP", 0.5), ("ENSEMBLE_SAMPLER", "deepseek"),
                      ("ENSEMBLE_RULE", "majority"), ("ENSEMBLE_MODEL", "x")):
        monkeypatch.setattr(settings, name, val)
        h = compute_prompt_hash("m", str(rules), ["A"])
        assert h not in (base, h_on)
        h_on = h
    monkeypatch.setattr(settings, "ENSEMBLE", False)
    assert compute_prompt_hash("m", str(rules), ["A"]) == base


def test_vote_alts_exposed_per_answer():
    p = run(FakeLLM(resp(A, 0.9, [B])), FakeLLM(resp(A, 0.9, [C]), LLMError("x")))
    assert p.vote_alts[0] == [B] and len(p.vote_alts) == 3
    assert sorted(map(tuple, p.vote_alts[1:])) == [(), (C,)]
