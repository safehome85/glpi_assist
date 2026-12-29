"""Тесты Wave 30: индикатор полноты данных до начала работы (/categories/completeness/{ticket_id})."""
from __future__ import annotations

import json
from fastapi.testclient import TestClient

from assist.features.categories import solutions as sol_mod
from assist.features.categories.service import CategoriesService
from assist.main import create_app


def _make_svc(tmp_path, client, llm):
    return CategoriesService(
        client=client,
        llm=llm,
        db_path=str(tmp_path / "comp.sqlite3"),
        taxonomy=["Касса"],
        corrections_path=str(tmp_path / "corr.json"),
        parent_set=set(),
        pool_parquet=str(tmp_path / "empty_pool.parquet"),
        threshold=0.7,
    )


def test_check_ticket_completeness_caches_and_returns_missing_and_draft(tmp_path):
    sol_mod.clear_kb_cache()

    class Client:
        def get_ticket(self, tid):
            return {"id": tid, "name": "Не работает касса", "content": "Помогите", "locations_id": ""}

    llm_calls = []

    class LLM:
        def complete(self, messages, temperature=None, json_mode=None):
            llm_calls.append(messages)
            return json.dumps({
                "complete": False,
                "missing": ["номер магазина", "номер кассы", "фото/текст ошибки"],
                "draft_request": "Здравствуйте! Уточните, пожалуйста, номер магазина, номер кассы и пришлите фото ошибки.",
            }, ensure_ascii=False)

    svc = _make_svc(tmp_path, Client(), LLM())
    out1 = sol_mod.check_ticket_completeness(svc, 600101)
    assert out1["found"] is True
    assert out1["complete"] is False
    assert "номер кассы" in out1["missing"]
    assert "Уточните, пожалуйста" in out1["draft_request"]
    assert len(llm_calls) == 1

    # Повторный вызов берётся из кэша
    out2 = sol_mod.check_ticket_completeness(svc, 600101)
    assert out2["missing"] == out1["missing"]
    assert len(llm_calls) == 1


def test_completeness_endpoint_returns_json_with_token(tmp_path, monkeypatch):
    sol_mod.clear_kb_cache()
    monkeypatch.setattr("assist.security.ASSISTANT_TOKEN", "tok-comp")

    class Client:
        def get_ticket(self, tid):
            return {"id": tid, "name": "52 маг. Касса №27 не печатает чек", "content": "Ошибка ПЧ", "locations_id": "S-ALA052"}

    class LLM:
        def complete(self, messages, temperature=None, json_mode=None):
            return json.dumps({"complete": True, "missing": [], "draft_request": ""}, ensure_ascii=False)

    svc = _make_svc(tmp_path, Client(), LLM())
    app = create_app(svc=svc, start_jobs=False)
    with TestClient(app) as tc:
        r = tc.get("/api/v1/categories/completeness/600102", headers={"X-Assist-Token": "tok-comp"})
        assert r.status_code == 200
        d = r.json()
        assert d["complete"] is True
        assert d["missing"] == []
