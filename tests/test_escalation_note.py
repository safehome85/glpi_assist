"""Тесты Wave 26: конструктор заметки эскалации (escalation.note) для 2-й линии."""
from __future__ import annotations

import json

from assist.features.categories import solutions as sol_mod
from assist.features.categories.service import CategoriesService


def test_build_escalation_note_formats_all_sections():
    note = sol_mod.build_escalation_note(
        ticket_id=126678,
        title="52 маг. На кассе №27",
        escalation={"group": "Группа специалистов второй линии ИТ-поддержки", "attach": "фото экрана кассы, ШК 4660085515163"},
        entities_line="Магазин: S-ALA052 | Касса/КСО: касса №27 | ШК: 4660085515163",
        steps=["Запустите обновление цен в Set Centrum", "Сверьте цену на другой кассе"],
    )
    assert "Куда: Группа специалистов второй линии ИТ-поддержки" in note
    assert "Заявка: #126678 — 52 маг. На кассе №27" in note
    assert "Реквизиты: Магазин: S-ALA052 | Касса/КСО: касса №27 | ШК: 4660085515163" in note
    assert "- Запустите обновление цен в Set Centrum" in note
    assert "Приложено: фото экрана кассы, ШК 4660085515163" in note


def test_suggest_solution_populates_escalation_note(tmp_path, monkeypatch):
    sol_mod.clear_kb_cache()
    monkeypatch.setattr(sol_mod, "LOCAL_KB_PATH", "")
    monkeypatch.setattr(sol_mod, "LOCAL_KB_MODE", "off")
    monkeypatch.setattr(sol_mod, "EMBED_URL", "")

    class Client:
        def get_ticket(self, tid):
            return {
                "id": tid,
                "name": "52 маг. На кассе №27",
                "content": "Не проходят акционные товары",
                "locations_id": "S-ALA052",
                "itilcategories_id": "Касса",
            }

        def get_knowbase_items(self):
            return []

    class LLM:
        def complete(self, messages, temperature=None, json_mode=None):
            content = messages[0]["content"]
            txt = content if isinstance(content, str) else content[0]["text"]
            if "Определи, какие данные уже есть" in txt:
                return json.dumps({"known": ["касса №27"], "missing": []}, ensure_ascii=False)
            return json.dumps({
                "has_solution": True,
                "steps": ["Перезагрузите кассу через ИБП"],
                "escalation": {"group": "Команда поддержки ИТ-оборудования", "attach": "фото ошибки"},
                "draft_reply": "Перезагрузите кассу.",
                "summary": "Перезагрузка",
            }, ensure_ascii=False)

    svc = CategoriesService(
        client=Client(),
        llm=LLM(),
        db_path=str(tmp_path / "en.sqlite3"),
        taxonomy=["Касса"],
        corrections_path=str(tmp_path / "corr.json"),
        parent_set=set(),
        pool_parquet=str(tmp_path / "empty_pool.parquet"),
        threshold=0.7,
    )
    out = sol_mod.suggest_solution(svc, 126678)
    note = out["escalation"]["note"]
    assert "Куда: Команда поддержки ИТ-оборудования" in note
    assert "S-ALA052" in note
    assert "Перезагрузите кассу через ИБП" in note
    assert "Приложено: фото ошибки" in note
