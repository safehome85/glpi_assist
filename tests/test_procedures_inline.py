"""Тесты Wave 27: отдача упомянутых процедур П-01..П-14 для раскрытия в панели."""
from __future__ import annotations

import json

from assist.features.categories import local_kb as lkb_mod
from assist.features.categories import solutions as sol_mod
from assist.features.categories.service import CategoriesService


def test_collect_mentioned_procedures_extracts_unique_in_order():
    procs_map = {
        "П-01": {"code": "П-01", "title": "Перезапуск связки", "text": "1. Выключите ПЧ."},
        "П-02": {"code": "П-02", "title": "ИБП 5-7 минут", "text": "1. Отключите ИБП."},
        "П-03": {"code": "П-03", "title": "POS-терминал", "text": "1. Переподключите кабели."},
    }
    res = sol_mod.collect_mentioned_procedures(
        steps=["Выполните → П-02", "Затем → П-01 и снова П-02"],
        draft_reply="Не упоминает П-99",
        procedures_map=procs_map,
    )
    assert [p["code"] for p in res] == ["П-02", "П-01"]
    assert res[0]["title"] == "ИБП 5-7 минут"


def test_suggest_solution_returns_mentioned_procedures(tmp_path, monkeypatch):
    sol_mod.clear_kb_cache()
    lkb_mod.clear_local_kb_cache()
    idx_path = tmp_path / "kb_index.json"
    idx_path.write_text(json.dumps({
        "version": 1,
        "procedures": {
            "П-01": {"code": "П-01", "title": "Перезапуск связки касса+ПЧ", "text": "1. Выключите ПЧ.\n2. Перезагрузите кассу."},
        },
        "escalation_groups": [],
        "articles": [],
    }, ensure_ascii=False), encoding="utf-8")

    monkeypatch.setattr(sol_mod, "LOCAL_KB_PATH", str(idx_path))
    monkeypatch.setattr(sol_mod, "LOCAL_KB_MODE", "fallback")
    monkeypatch.setattr(sol_mod, "EMBED_URL", "")

    class Client:
        def get_ticket(self, tid):
            return {"id": tid, "name": "Не печатает чек", "content": "Ошибка ПЧ", "itilcategories_id": "Принтер чеков"}

        def get_knowbase_items(self):
            return []

    class LLM:
        def complete(self, messages, temperature=None, json_mode=None):
            content = messages[0]["content"]
            txt = content if isinstance(content, str) else content[0]["text"]
            if "Определи, какие данные уже есть" in txt:
                return json.dumps({"known": [], "missing": []}, ensure_ascii=False)
            return json.dumps({
                "has_solution": True,
                "steps": ["Выполните перезапуск по → П-01"],
                "escalation": {"group": "", "attach": ""},
                "draft_reply": "Перезапустите кассу.",
                "summary": "Перезапуск по П-01",
            }, ensure_ascii=False)

    svc = CategoriesService(
        client=Client(),
        llm=LLM(),
        db_path=str(tmp_path / "procs.sqlite3"),
        taxonomy=["Принтер чеков"],
        corrections_path=str(tmp_path / "corr.json"),
        parent_set=set(),
        pool_parquet=str(tmp_path / "empty_pool.parquet"),
        threshold=0.7,
    )
    out = sol_mod.suggest_solution(svc, 500101)
    assert len(out["procedures"]) == 1
    assert out["procedures"][0]["code"] == "П-01"
    assert "Выключите ПЧ" in out["procedures"][0]["text"]
