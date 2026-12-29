"""Тесты Wave 24: Anti-Hallucination Guard (проверка П-NN, групп эскалации и ссылок)."""
from __future__ import annotations

import json

from assist import storage
from assist.features.categories import guard as guard_mod
from assist.features.categories import local_kb as lkb_mod
from assist.features.categories import solutions as sol_mod
from assist.features.categories.service import CategoriesService


def test_guard_strips_unknown_procedures_and_keeps_valid():
    res = guard_mod.validate_solution_facts(
        steps=["Выполните перезапуск → П-01", "Проверьте блок → П-99"],
        draft_reply="Выполните П-01 и П-15.",
        escalation=None,
        ticket_id=126678,
        valid_procedures={"П-01", "П-02"},
        valid_groups={"Группа специалистов второй линии ИТ-поддержки"},
    )
    assert "П-01" in res["steps"][0]
    assert "П-99" not in res["steps"][1]
    assert "П-15" not in res["draft_reply"]
    assert any("П-99" in w for w in res["warnings"])
    assert any("П-15" in w for w in res["warnings"])


def test_guard_normalizes_synonyms_and_flags_unknown_escalation_group():
    syn = guard_mod.validate_solution_facts(
        steps=["Шаг 1"],
        draft_reply="Ответ",
        escalation={"group": "вторая линия", "attach": "логи"},
        ticket_id=1,
        valid_procedures=set(),
        valid_groups={"Группа специалистов второй линии ИТ-поддержки"},
    )
    assert syn["escalation"]["group"] == "Группа специалистов второй линии ИТ-поддержки"
    assert not syn["escalation"].get("unverified")

    unk = guard_mod.validate_solution_facts(
        steps=["Шаг 1"],
        draft_reply="Ответ",
        escalation={"group": "Отдел космических касс", "attach": "фото"},
        ticket_id=1,
        valid_procedures=set(),
        valid_groups={"Группа специалистов второй линии ИТ-поддержки"},
    )
    assert unk["escalation"]["unverified"] is True
    assert any("Отдел космических касс" in w for w in unk["warnings"])


def test_guard_checks_ticket_and_kb_references():
    res = guard_mod.validate_solution_facts(
        steps=["См. заявку #999888 и БЗ #888"],
        draft_reply="По заявке #126678 и БЗ #42",
        escalation=None,
        ticket_id=126678,
        valid_procedures=set(),
        valid_groups=set(),
        allowed_ticket_ids={126678},
        allowed_kb_ids={42},
    )
    assert any("999888" in w for w in res["warnings"])
    assert any("888" in w for w in res["warnings"])
    assert not any("126678" in w for w in res["warnings"])
    assert not any("#42" in w for w in res["warnings"])


def test_suggest_solution_logs_guard_warning_to_sqlite(tmp_path, monkeypatch):
    sol_mod.clear_kb_cache()
    lkb_mod.clear_local_kb_cache()
    idx_path = tmp_path / "kb_index.json"
    idx_path.write_text(json.dumps({
        "version": 1,
        "procedures": {"П-01": {"code": "П-01", "title": "П-01", "text": "Шаг"}},
        "escalation_groups": ["Группа специалистов второй линии ИТ-поддержки"],
        "articles": [],
    }, ensure_ascii=False), encoding="utf-8")

    monkeypatch.setattr(sol_mod, "LOCAL_KB_PATH", str(idx_path))
    monkeypatch.setattr(sol_mod, "LOCAL_KB_MODE", "fallback")
    monkeypatch.setattr(sol_mod, "EMBED_URL", "")

    class Client:
        def get_ticket(self, tid):
            return {"id": tid, "name": "Тест", "content": "Сбой кассы", "itilcategories_id": "Касса"}

        def get_knowbase_items(self):
            return []

    class LLM:
        def complete(self, messages, temperature=None, json_mode=None):
            return json.dumps({
                "has_solution": True,
                "steps": ["Выполните → П-99"],
                "escalation": {"group": "Выдуманная группа 123", "attach": "фото"},
                "draft_reply": "Просим проверить.",
                "summary": "Тест",
            }, ensure_ascii=False)

    db_path = str(tmp_path / "guard.sqlite3")
    svc = CategoriesService(
        client=Client(),
        llm=LLM(),
        db_path=db_path,
        taxonomy=["Касса"],
        corrections_path=str(tmp_path / "corr.json"),
        parent_set=set(),
        pool_parquet=str(tmp_path / "empty_pool.parquet"),
        threshold=0.7,
    )
    out = sol_mod.suggest_solution(svc, 400101)
    assert out["escalation"]["unverified"] is True
    assert "П-99" not in out["steps"][0]
    assert len(out["guard_warnings"]) >= 2

    with storage.connect(db_path) as con:
        rows = con.execute("SELECT type, payload FROM events WHERE ticket_id=400101 AND type='solve_guard_warning'").fetchall()
    assert len(rows) == 1
