"""Тесты Wave 19: гибридный подбор, LLM-rerank, учёт переписки, vision и эскалация."""
from __future__ import annotations

import json

from assist.features.categories import local_kb as lkb_mod
from assist.features.categories import solutions as sol_mod
from assist.features.categories.service import CategoriesService


def _make_svc(tmp_path, client, llm):
    return CategoriesService(
        client=client,
        llm=llm,
        db_path=str(tmp_path / "v2.sqlite3"),
        taxonomy=["Оборудование > Кассовое оборудование > Касса"],
        corrections_path=str(tmp_path / "corr.json"),
        parent_set=set(),
        pool_parquet=str(tmp_path / "empty_pool.parquet"),
        threshold=0.7,
    )


def _index_with_kassy18():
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
                "short": "Запустите обновление цен и акций на все кассы магазина.",
                "when_to_use": "не проходят акционные товары, неверная цена товара на кассе",
                "clarify": "Номер магазина и кассы, фото ценника.",
                "steps": "1. Запустите выгрузку цен/акций на кассу.\n2. Проверьте через 20 минут.",
                "causes": "На кассу не дошло обновление акций.",
                "escalation": "Команда поддержки ИТ-оборудования | Номер кассы, фото товара и результата обновления",
                "reply_template": "Обновление цен отправлено.",
                "procedures": [],
            }
        ],
    }


def test_hybrid_rerank_picks_local_kb_over_irrelevant_glpi_kb(tmp_path, monkeypatch):
    sol_mod.clear_kb_cache()
    lkb_mod.clear_local_kb_cache()
    idx_path = tmp_path / "kb_index.json"
    idx_path.write_text(json.dumps(_index_with_kassy18(), ensure_ascii=False), encoding="utf-8")

    monkeypatch.setattr(sol_mod, "LOCAL_KB_PATH", str(idx_path))
    monkeypatch.setattr(sol_mod, "LOCAL_KB_MODE", "fallback")

    class Client:
        def get_ticket(self, tid):
            return {
                "id": tid,
                "name": "52 маг. На кассе №27",
                "content": "На кассе №27 не проходят акционные товары",
                "itilcategories_id": "Оборудование > Кассовое оборудование > Касса",
            }

        def get_knowbase_items(self):
            return [
                {"id": 15, "name": "Добавление товара в список быстрого доступа", "answer": "Откройте пик-лист и добавьте товар на кассу", "category": "БЗ", "is_faq": False},
                {"id": 22, "name": "Удаление товара из шаблона пик-листов", "answer": "Удалите товар из шаблона кассы", "category": "БЗ", "is_faq": False},
            ]

        def get_ticket_images(self, tid, max_images=2):
            return [{"mime": "image/png", "b64": "ZmFrZQ=="}]

    calls = []

    class LLM:
        def complete(self, messages, temperature=None, json_mode=None):
            calls.append(messages)
            # 1-й вызов: rerank
            if len(calls) == 1:
                return json.dumps({"selected": ["lkb:kassy-18"]}, ensure_ascii=False)
            # 2-й вызов: синтез (должен содержать картинку и инструкцию про followups)
            return json.dumps({
                "has_solution": True,
                "steps": ["Проверьте выгрузку акций в Set Centrum", "Перезагрузите кассу при необходимости"],
                "escalation": {
                    "group": "Команда поддержки ИТ-оборудования",
                    "attach": "Номер кассы, фото товара",
                },
                "draft_reply": "Здравствуйте! Запустили обновление акций на кассу №27.",
                "summary": "Обновление акций на кассе",
            }, ensure_ascii=False)

    svc = _make_svc(tmp_path, Client(), LLM())
    out = sol_mod.suggest_solution(svc, 126678)

    assert out["found"] is True
    assert out["source"] == "local_kb"
    assert out["local_kb_articles"][0]["id"] == "kassy-18"
    assert out["kb_articles"] == []
    assert out["escalation"]["group"] == "Команда поддержки ИТ-оборудования"
    assert "Номер кассы" in out["escalation"]["attach"]
    # Проверяем, что во 2-м вызове передана картинка (multimodal list)
    synth_content = calls[1][0]["content"]
    assert isinstance(synth_content, list)
    assert any(part.get("type") == "image_url" for part in synth_content)


def test_hybrid_rerank_rejects_all_irrelevant_and_falls_back_to_history(tmp_path, monkeypatch):
    sol_mod.clear_kb_cache()
    lkb_mod.clear_local_kb_cache()
    monkeypatch.setattr(sol_mod, "LOCAL_KB_PATH", "")
    monkeypatch.setattr(sol_mod, "LOCAL_KB_MODE", "off")

    class Client:
        def get_ticket(self, tid):
            return {"id": tid, "name": "Уникальная ошибка 999", "content": "Неизвестный сбой товара на кассе", "itilcategories_id": "Касса"}

        def get_knowbase_items(self):
            return [{"id": 15, "name": "Добавление товара в пик-лист на кассе", "answer": "Нажмите добавить товар", "category": "БЗ", "is_faq": False}]

    calls = []

    class LLM:
        def complete(self, messages, temperature=None, json_mode=None):
            calls.append(messages)
            if len(calls) == 1:
                return json.dumps({"selected": []}, ensure_ascii=False)
            return json.dumps({
                "has_solution": False,
                "steps": [],
                "escalation": {"group": "", "attach": ""},
                "draft_reply": "Пришлите, пожалуйста, фото ошибки и номер кассы.",
                "summary": "Недостаточно данных",
            }, ensure_ascii=False)

    svc = _make_svc(tmp_path, Client(), LLM())
    out = sol_mod.suggest_solution(svc, 999001)
    assert out["source"] == "none"
    assert out["kb_articles"] == []
    assert out["has_solution"] is False
