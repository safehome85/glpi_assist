"""Тесты Wave 23: проверка «что уже есть в заявке и на фото» (known / missing)."""
from __future__ import annotations

import json

from assist.features.categories import local_kb as lkb_mod
from assist.features.categories import solutions as sol_mod
from assist.features.categories.service import CategoriesService


def _make_svc(tmp_path, client, llm):
    return CategoriesService(
        client=client,
        llm=llm,
        db_path=str(tmp_path / "cg.sqlite3"),
        taxonomy=["Оборудование > Кассовое оборудование > Касса"],
        corrections_path=str(tmp_path / "corr.json"),
        parent_set=set(),
        pool_parquet=str(tmp_path / "empty_pool.parquet"),
        threshold=0.7,
    )


def _index_kassy18():
    return {
        "version": 1,
        "source": "kb_pilot",
        "sections": [{"slug": "kassy", "name": "Кассы и чеки", "count": 1}],
        "procedures": {},
        "articles": [
            {
                "id": "kassy-18",
                "num": "18",
                "section_slug": "kassy",
                "section_name": "Кассы и чеки",
                "title": "18. На кассе пробивается неверная цена товара",
                "glpi_categories": ["Оборудование > Кассовое оборудование > Касса"],
                "short": "Запустите обновление цен и акций.",
                "when_to_use": "не проходят акционные товары",
                "clarify": "1. Магазин и номер кассы.\n2. Фото товара/чека и штрихкод.\n3. Ожидаемая и фактическая цена.",
                "steps": "1. Запустите обновление цен.",
                "causes": "Не дошло обновление.",
                "escalation": "Ответственный специалист по кассам",
                "reply_template": "Обновление отправлено.",
                "procedures": [],
            }
        ],
    }


def test_extract_clarify_gaps_passes_images_and_parses_known_missing():
    seen = []

    class LLM:
        def complete(self, messages, temperature=None, json_mode=None):
            seen.append(messages)
            return json.dumps({
                "known": ["магазин 52", "касса №27", "фото товара Snickers (ШК 4660085515163)"],
                "missing": ["ожидаемая и фактическая цена"],
            }, ensure_ascii=False)

    known, missing = sol_mod._extract_clarify_gaps(
        LLM(),
        title="52 маг. На кассе №27",
        description="Не проходят акционные товары",
        followups="",
        clarify_text="1. Магазин и номер кассы.\n2. Фото товара/чека.\n3. Ожидаемая и фактическая цена.",
        images=[{"mime": "image/png", "b64": "ZmFrZQ=="}],
    )
    assert "магазин 52" in known
    assert missing == ["ожидаемая и фактическая цена"]
    assert isinstance(seen[0][0]["content"], list)
    assert any(p.get("type") == "image_url" for p in seen[0][0]["content"])


def test_suggest_solution_returns_missing_info_and_forbids_known_in_prompt(tmp_path, monkeypatch):
    sol_mod.clear_kb_cache()
    lkb_mod.clear_local_kb_cache()
    idx_path = tmp_path / "kb_index.json"
    idx_path.write_text(json.dumps(_index_kassy18(), ensure_ascii=False), encoding="utf-8")

    monkeypatch.setattr(sol_mod, "LOCAL_KB_PATH", str(idx_path))
    monkeypatch.setattr(sol_mod, "LOCAL_KB_MODE", "fallback")
    monkeypatch.setattr(sol_mod, "EMBED_URL", "")

    class Client:
        def get_ticket(self, tid):
            return {
                "id": tid,
                "name": "52 маг. На кассе №27",
                "content": "Не проходят акционные товары",
                "itilcategories_id": "Касса",
            }

        def get_knowbase_items(self):
            return []

        def get_ticket_images(self, tid, max_images=2):
            return [{"mime": "image/png", "b64": "ZmFrZQ=="}]

    prompts = []

    class LLM:
        def complete(self, messages, temperature=None, json_mode=None):
            content = messages[0]["content"]
            txt = content if isinstance(content, str) else content[0]["text"]
            prompts.append(txt)
            if "Выбери до 2 ID кандидатов" in txt:
                return json.dumps({"selected": ["lkb:kassy-18"]}, ensure_ascii=False)
            if "Уже известно в заявке" not in txt and "Определи, какие данные уже есть" in txt:
                return json.dumps({
                    "known": ["магазин 52", "касса №27", "фото товара"],
                    "missing": ["ожидаемая и фактическая цена"],
                }, ensure_ascii=False)
            return json.dumps({
                "has_solution": True,
                "steps": ["Запустите обновление цен"],
                "escalation": {"group": "Ответственный специалист по кассам", "attach": "Ожидаемая и фактическая цена"},
                "draft_reply": "Уточните, пожалуйста, ожидаемую и фактическую цену товара.",
                "summary": "Обновление цен",
            }, ensure_ascii=False)

    svc = _make_svc(tmp_path, Client(), LLM())
    out = sol_mod.suggest_solution(svc, 126678)
    assert out["missing_info"] == ["ожидаемая и фактическая цена"]
    synth_prompt = prompts[-1]
    assert "магазин 52" in synth_prompt
    assert "НЕ запрашивай повторно" in synth_prompt or "НЕ спрашивай" in synth_prompt
