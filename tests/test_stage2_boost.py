"""Этап 2.3: вес автокоррекций."""
from assist import settings
from assist.features.categories import service as svc_mod
from assist.features.categories.service import compute_prompt_hash
from test_service import make_service


def test_boost_reaches_build_examples(tmp_path, monkeypatch):
    seen = {}

    def fake(pool, ctx, **kw):
        seen.update(kw)
        return []

    monkeypatch.setattr(svc_mod, "build_examples", fake)
    monkeypatch.setattr(settings, "CORRECTION_BOOST", 0.2)
    svc = make_service(tmp_path)
    svc.set_pool([{"id": 1, "title": "касса", "description": "", "category": "Сервис > Прочее"}])
    svc.predict_ticket(title="касса", description="d", location="", ticket_id=1)
    assert seen["corrected_boost"] == 0.2


def test_boost_default_and_hash(tmp_path, monkeypatch):
    assert settings.CORRECTION_BOOST == 0.5
    rules = tmp_path / "r.txt"
    rules.write_text("r", encoding="utf-8")
    base = compute_prompt_hash("m", str(rules), ["A"])
    monkeypatch.setattr(settings, "CORRECTION_BOOST", 0.0)
    assert compute_prompt_hash("m", str(rules), ["A"]) != base
    monkeypatch.setattr(settings, "CORRECTION_BOOST", 0.5)
    assert compute_prompt_hash("m", str(rules), ["A"]) == base
