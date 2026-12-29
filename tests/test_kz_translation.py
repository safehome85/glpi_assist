"""Тесты Wave 21: детектор казахского языка, переводчик kz->ru и разделение языка ответа."""
from __future__ import annotations

import json

from assist.features.categories import local_kb as lkb_mod
from assist.features.categories import solutions as sol_mod
from assist.features.categories.service import CategoriesService


def _make_svc(tmp_path, client, llm):
    return CategoriesService(
        client=client,
        llm=llm,
        db_path=str(tmp_path / "kz.sqlite3"),
        taxonomy=["Оборудование > Кассовое оборудование > Принтер чеков"],
        corrections_path=str(tmp_path / "corr.json"),
        parent_set=set(),
        pool_parquet=str(tmp_path / "empty_pool.parquet"),
        threshold=0.7,
    )


def _index_kassy01():
    return {
        "version": 1,
        "source": "kb_pilot",
        "sections": [{"slug": "kassy", "name": "Кассы и чеки", "count": 1}],
        "procedures": {},
        "articles": [
            {
                "id": "kassy-01",
                "num": "01",
                "section_slug": "kassy",
                "section_name": "Кассы и чеки",
                "title": "01. Принтер чеков не печатает чек на кассе",
                "glpi_categories": ["Оборудование > Кассовое оборудование > Принтер чеков"],
                "short": "Перезапуск связки касса + ПЧ.",
                "when_to_use": "чек не вышел после оплаты",
                "clarify": "Номер кассы.",
                "steps": "1. Перезапустите связку касса + ПЧ.",
                "causes": "Сбой связи с ПЧ.",
                "escalation": "Команда поддержки ИТ-оборудования",
                "reply_template": "Чек напечатан.",
                "procedures": [],
            }
        ],
    }


def test_has_kazakh_detector():
    assert sol_mod.has_kazakh("чек шықпай қалды") is True
    assert sol_mod.has_kazakh("Терминал Істемей тұр") is True
    assert sol_mod.has_kazakh("Принтер чеков не печатает чек") is False


def test_translate_kz_to_ru_and_fallback():
    class GoodLLM:
        def complete(self, messages, temperature=None, json_mode=None):
            return json.dumps({"ru": "Не печатает чек на кассе №2"}, ensure_ascii=False)

    assert sol_mod.translate_kz_to_ru(GoodLLM(), "Касса №2 чек шықпай қалды", "") == "Не печатает чек на кассе №2"

    class BrokenLLM:
        def complete(self, messages, temperature=None, json_mode=None):
            raise RuntimeError("llm down")

    assert sol_mod.translate_kz_to_ru(BrokenLLM(), "Касса №2 чек шықпай қалды", "") == ""


def test_suggest_solution_translates_kz_and_instructs_split_languages(tmp_path, monkeypatch):
    sol_mod.clear_kb_cache()
    lkb_mod.clear_local_kb_cache()
    idx_path = tmp_path / "kb_index.json"
    idx_path.write_text(json.dumps(_index_kassy01(), ensure_ascii=False), encoding="utf-8")

    monkeypatch.setattr(sol_mod, "LOCAL_KB_PATH", str(idx_path))
    monkeypatch.setattr(sol_mod, "LOCAL_KB_MODE", "fallback")
    monkeypatch.setattr(sol_mod, "EMBED_URL", "")

    class Client:
        def get_ticket(self, tid):
            return {
                "id": tid,
                "name": "Касса №2 чек шықпай қалды",
                "content": "Төлем өтті, бірақ чек басылмады",
                "itilcategories_id": "Принтер чеков",
            }

        def get_knowbase_items(self):
            return []

    calls = []

    class LLM:
        def complete(self, messages, temperature=None, json_mode=None):
            calls.append(messages[0]["content"])
            # 1-й вызов: перевод kz -> ru
            if len(calls) == 1:
                return json.dumps({"ru": "Касса №2 не печатает чек. Оплата прошла, но чек не вышел"}, ensure_ascii=False)
            # 2-й вызов: rerank
            if len(calls) == 2:
                return json.dumps({"selected": ["lkb:kassy-01"]}, ensure_ascii=False)
            # 3-й вызов: синтез
            return json.dumps({
                "has_solution": True,
                "steps": ["Перезапустите связку касса + ПЧ"],
                "escalation": {"group": "Команда поддержки ИТ-оборудования", "attach": "Номер кассы"},
                "draft_reply": "Сәлеметсіз бе! Касса мен чек принтерін қайта қосып көріңізші.",
                "summary": "Перезапуск связки касса+ПЧ",
            }, ensure_ascii=False)

    svc = _make_svc(tmp_path, Client(), LLM())
    out = sol_mod.suggest_solution(svc, 300101)
    assert out["source"] == "local_kb"
    assert len(calls) >= 3
    # В rerank переданы и оригинал KZ, и перевод RU
    assert "чек шықпай қалды" in calls[1]
    assert "не печатает чек" in calls[1]
    # В синтезе есть явная инструкция: steps на русском, draft_reply на казахском
    assert "на казахском" in calls[-1].lower() or "казахск" in calls[-1].lower()
    assert "Сәлеметсіз бе" in out["draft_reply"]
