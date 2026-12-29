"""Этап 2.2: K few-shot примеров."""
from assist import settings
from assist.features.categories import service as svc_mod
from assist.features.categories.service import compute_prompt_hash
from test_service import make_service

A = "Системы > Платёжные системы > Kaspi"


def rec(i, title, cat, source=""):
    return {"id": i, "title": title, "description": "", "category": cat, "source": source}


def test_k_reaches_build_examples(tmp_path, monkeypatch):
    seen = {}

    def fake(pool, ctx, **kw):
        seen.update(kw)
        return []

    monkeypatch.setattr(svc_mod, "build_examples", fake)
    monkeypatch.setattr(settings, "FEWSHOT_K", 8)
    svc = make_service(tmp_path)
    svc.set_pool([rec(1, "касса kaspi", A)])
    svc.predict_ticket(title="касса kaspi", description="d", location="", ticket_id=1)
    assert seen["k"] == 8


def test_defaults_unchanged():
    assert settings.FEWSHOT_K == 4 and settings.POOL_RESOLVE is False


def test_prompt_hash_changes_with_stage2_flags(tmp_path, monkeypatch):
    rules = tmp_path / "r.txt"
    rules.write_text("r", encoding="utf-8")
    base = compute_prompt_hash("m", str(rules), ["A"])
    seen = {base}
    for name, val in (("FEWSHOT_K", 8), ("POOL_RESOLVE", True)):
        monkeypatch.setattr(settings, name, val)
        h = compute_prompt_hash("m", str(rules), ["A"])
        assert h not in seen
        seen.add(h)
    monkeypatch.setattr(settings, "FEWSHOT_K", 4)
    monkeypatch.setattr(settings, "POOL_RESOLVE", False)
    assert compute_prompt_hash("m", str(rules), ["A"]) == base
