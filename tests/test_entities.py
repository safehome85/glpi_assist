"""Тесты Wave 25: извлечение сущностей заявки (магазин, касса/КСО, POS, IP, ШК, AnyDesk)."""
from __future__ import annotations

import json

from assist.features.categories import entities as ent_mod
from assist.features.categories import solutions as sol_mod
from assist.features.categories.service import CategoriesService


def test_extract_ticket_entities_parses_all_fields_and_skips_phones():
    ent = ent_mod.extract_ticket_entities(
        title="52 маг. На кассе №27 и КСО 3 не проходит оплата",
        description="Терминал Kaspi12 (IP 192.0.2.45), ШК 4660085151637, AnyDesk 987654321, тел +77011234567",
        followups="[Клиент] Также проверьте Halyk04",
        location="S-ALA052",
    )
    assert ent["store"] == "S-ALA052"
    assert "№27" in ent["kassa"] or "27" in ent["kassa"]
    assert "КСО 3" in ent["kassa"]
    assert "Kaspi12" in ent["terminal"]
    assert "Halyk04" in ent["terminal"]
    assert ent["ip"] == "192.0.2.45"
    assert ent["barcode"] == "4660085151637"
    assert ent["anydesk"] == "987654321"
    # Телефон не должен попасть в barcode
    assert "77011234567" not in ent["barcode"]


def test_merge_and_format_entities():
    base = {"store": "52", "kassa": "касса №27", "terminal": "", "ip": "", "barcode": "", "anydesk": ""}
    merged = ent_mod.merge_entities(base, {"barcode": "4660085151637", "store": "99"})
    assert merged["store"] == "52"  # не перезаписывает уже найденное регуляркой
    assert merged["barcode"] == "4660085151637"
    line = ent_mod.format_entities_line(merged)
    assert "Магазин: 52" in line
    assert "Касса/КСО: касса №27" in line
    assert "ШК: 4660085151637" in line


def test_suggest_solution_returns_entities_and_passes_to_synth(tmp_path, monkeypatch):
    sol_mod.clear_kb_cache()
    monkeypatch.setattr(sol_mod, "LOCAL_KB_PATH", "")
    monkeypatch.setattr(sol_mod, "LOCAL_KB_MODE", "off")
    monkeypatch.setattr(sol_mod, "EMBED_URL", "")

    class Client:
        def get_ticket(self, tid):
            return {
                "id": tid,
                "name": "52 маг. Касса №27",
                "content": "IP 192.0.2.45 не печатает",
                "locations_id": "S-ALA052",
                "itilcategories_id": "Касса",
            }

        def get_knowbase_items(self):
            return []

    prompts = []

    class LLM:
        def complete(self, messages, temperature=None, json_mode=None):
            content = messages[0]["content"]
            txt = content if isinstance(content, str) else content[0]["text"]
            prompts.append(txt)
            if "Определи, какие данные уже есть" in txt:
                return json.dumps({
                    "known": ["магазин S-ALA052", "касса №27"],
                    "missing": ["фото ошибки"],
                    "entities": {"barcode": "4660085151637"},
                }, ensure_ascii=False)
            return json.dumps({
                "has_solution": False,
                "steps": [],
                "escalation": {"group": "", "attach": ""},
                "draft_reply": "Пришлите фото ошибки.",
                "summary": "Нет фото",
            }, ensure_ascii=False)

    svc = CategoriesService(
        client=Client(),
        llm=LLM(),
        db_path=str(tmp_path / "ent.sqlite3"),
        taxonomy=["Касса"],
        corrections_path=str(tmp_path / "corr.json"),
        parent_set=set(),
        pool_parquet=str(tmp_path / "empty_pool.parquet"),
        threshold=0.7,
    )
    out = sol_mod.suggest_solution(svc, 126678)
    assert out["entities"]["store"] == "S-ALA052"
    assert out["entities"]["ip"] == "192.0.2.45"
    assert out["entities"]["barcode"] == "4660085151637"
    assert "Реквизиты заявки:" in prompts[-1]
    assert "4660085151637" in prompts[-1]
