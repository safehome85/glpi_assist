"""Тесты Wave 18: интеграция локальной БЗ kb_pilot (kb_index.json) в «💡 Как решить»."""
from __future__ import annotations

import json
from pathlib import Path

from assist.features.categories import digest as digest_mod
from assist.features.categories import local_kb as lkb_mod
from assist.features.categories import solutions as sol_mod
from assist.features.categories.service import CategoriesService


def _sample_index() -> dict:
    return {
        "version": 1,
        "source": "kb_pilot",
        "sections": [
            {"slug": "kassy", "name": "Кассы и чеки", "count": 1},
            {"slug": "pay", "name": "Платёжные системы", "count": 1},
        ],
        "procedures": {
            "П-01": {
                "code": "П-01",
                "title": "Перезапуск связки «касса + принтер чеков»",
                "text": "1. Выключите ПЧ.\n2. Перезагрузите кассу через ИБП 5-7 минут.\n3. Включите ПЧ при отсчёте 1, 2, 3.",
            },
            "П-03": {
                "code": "П-03",
                "title": "Стандартный комплекс для POS-терминала Kaspi/Halyk",
                "text": "1. Переподключите кабели на POS-терминале.\n2. Обесточьте мэджин бокс на 1 минуту.",
            },
        },
        "articles": [
            {
                "id": "kassy-01",
                "num": "01",
                "section_slug": "kassy",
                "section_name": "Кассы и чеки",
                "title": "01. Принтер чеков не печатает чек на кассе",
                "glpi_categories": ["Оборудование > Кассовое оборудование > Принтер чеков"],
                "short": "Чаще всего помогает перезапуск связки «касса + ПЧ» → П-01.",
                "when_to_use": "чек не вышел после оплаты; ошибка ПЧ на экране кассы",
                "clarify": "1. Номер кассы и магазин.\n2. Есть ли бумага в принтере чеков.",
                "steps": "1. Проверьте крышку и ленту.\n2. Выполните перезапуск → П-01.",
                "causes": "1. Зависание связи с ПЧ.\n2. Открыта крышка.",
                "escalation": "Команда поддержки ИТ-оборудования",
                "reply_template": "Перезапуск связки выполнен, контрольный чек вышел.",
                "procedures": ["П-01"],
            },
            {
                "id": "pay-04",
                "num": "04",
                "section_slug": "pay",
                "section_name": "Платёжные системы",
                "title": "04. POS-терминал Kaspi/Halyk не на связи",
                "glpi_categories": ["Системы > Платёжные системы > Kaspi (Каспи)"],
                "short": "Выполните комплекс перезапуска POS-терминала → П-03.",
                "when_to_use": "терминал Kaspi не отвечает, оплата картой не проходит",
                "clarify": "1. Имя терминала KaspiXX/HalykXX.",
                "steps": "1. Выполните → П-03.",
                "causes": "1. Потеря связи LAN.",
                "escalation": "Kaspi Bank / Halyk Bank",
                "reply_template": "Терминал в сети, тестовая оплата прошла.",
                "procedures": ["П-03"],
            },
        ],
    }


def _make_svc(tmp_path, client, llm):
    return CategoriesService(
        client=client,
        llm=llm,
        db_path=str(tmp_path / "lkb.sqlite3"),
        taxonomy=["Оборудование > Кассовое оборудование > Принтер чеков"],
        corrections_path=str(tmp_path / "corr.json"),
        parent_set=set(),
        pool_parquet=str(tmp_path / "empty_pool.parquet"),
        threshold=0.7,
    )


def test_load_index_missing_and_mtime_reload(tmp_path):
    lkb_mod.clear_local_kb_cache()
    missing = tmp_path / "no_such_file.json"
    assert lkb_mod.load_local_kb(str(missing)) == {"articles": [], "procedures": {}, "escalation_groups": []}

    idx_path = tmp_path / "kb_index.json"
    idx_path.write_text("{broken json", encoding="utf-8")
    assert lkb_mod.load_local_kb(str(idx_path)) == {"articles": [], "procedures": {}, "escalation_groups": []}

    data = _sample_index()
    idx_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    loaded = lkb_mod.load_local_kb(str(idx_path))
    assert len(loaded["articles"]) == 2
    assert "П-01" in loaded["procedures"]


def test_match_local_kb_ranks_and_attaches_procedures(tmp_path):
    lkb_mod.clear_local_kb_cache()
    idx_path = tmp_path / "kb_index.json"
    idx_path.write_text(json.dumps(_sample_index(), ensure_ascii=False), encoding="utf-8")
    index = lkb_mod.load_local_kb(str(idx_path))

    hits, procs = lkb_mod.match_local_kb(
        "Не печатает чек принтер чеков на кассе",
        "После оплаты чек не вышел, ошибка ПЧ",
        "Оборудование > Кассовое оборудование > Принтер чеков",
        index,
    )
    assert len(hits) >= 1
    assert hits[0]["id"] == "kassy-01"
    assert any(p["code"] == "П-01" for p in procs)

    # Нерелевантный запрос не должен матчиться
    empty_hits, empty_procs = lkb_mod.match_local_kb(
        "Отпуск сотрудника в 1С ЗУП",
        "Нужно оформить приказ на отпуск",
        "Системы > 1С ЗУП",
        index,
    )
    assert empty_hits == []
    assert empty_procs == []


def test_suggest_solution_uses_local_kb_as_fallback_and_passes_procedures(tmp_path, monkeypatch):
    sol_mod.clear_kb_cache()
    lkb_mod.clear_local_kb_cache()
    idx_path = tmp_path / "kb_index.json"
    idx_path.write_text(json.dumps(_sample_index(), ensure_ascii=False), encoding="utf-8")

    monkeypatch.setattr(sol_mod, "LOCAL_KB_PATH", str(idx_path))
    monkeypatch.setattr(sol_mod, "LOCAL_KB_MODE", "fallback")

    tg_calls = []
    monkeypatch.setattr(digest_mod, "send_telegram_message", lambda tok, cid, txt: tg_calls.append(txt) or True)
    monkeypatch.setenv("ASSIST_TG_BOT_TOKEN", "bot-tok")
    monkeypatch.setenv("ASSIST_TG_CHAT_ID", "chat-1")

    captured_prompts = []

    class Client:
        def get_ticket(self, tid):
            return {
                "id": tid,
                "name": "Принтер чеков не печатает чек на кассе",
                "content": "После оплаты чек не вышел",
                "itilcategories_id": "Оборудование > Кассовое оборудование > Принтер чеков",
            }

        def get_knowbase_items(self):
            return []  # В штатной БЗ GLPI пусто

    class LLM:
        def complete(self, messages, temperature=None, json_mode=None):
            captured_prompts.append(messages[0]["content"])
            return json.dumps({
                "has_solution": True,
                "steps": ["Проверьте крышку и ленту", "Выполните перезапуск П-01"],
                "draft_reply": "Здравствуйте! Перезагрузите кассу по инструкции и проверьте печать.",
                "summary": "Перезапуск связки касса+ПЧ",
            }, ensure_ascii=False)

    svc = _make_svc(tmp_path, Client(), LLM())
    out = sol_mod.suggest_solution(svc, 200101)
    assert out["found"] is True
    assert out["source"] == "local_kb"
    assert out["local_kb_articles"][0]["id"] == "kassy-01"
    assert "П-01" in captured_prompts[-1]
    assert "Перезагрузите кассу через ИБП 5-7 минут" in captured_prompts[-1]
    assert len(tg_calls) == 1
    assert "kb_pilot" in tg_calls[0]


def test_glpi_kb_wins_over_local_kb_in_fallback_mode(tmp_path, monkeypatch):
    sol_mod.clear_kb_cache()
    lkb_mod.clear_local_kb_cache()
    idx_path = tmp_path / "kb_index.json"
    idx_path.write_text(json.dumps(_sample_index(), ensure_ascii=False), encoding="utf-8")

    monkeypatch.setattr(sol_mod, "LOCAL_KB_PATH", str(idx_path))
    monkeypatch.setattr(sol_mod, "LOCAL_KB_MODE", "fallback")

    class Client:
        def get_ticket(self, tid):
            return {
                "id": tid,
                "name": "Принтер чеков не печатает чек на кассе",
                "content": "После оплаты чек не вышел",
                "itilcategories_id": "Принтер чеков",
            }

        def get_knowbase_items(self):
            return [{
                "id": 77,
                "name": "Принтер чеков не печатает чек на кассе",
                "answer": "Перезапустите принтер чеков",
                "category": "Для ИИ",
                "is_faq": False,
            }]

    class LLM:
        def complete(self, messages, temperature=None, json_mode=None):
            return json.dumps({
                "has_solution": True,
                "steps": ["Перезапустите принтер чеков"],
                "draft_reply": "Перезапустите принтер чеков.",
                "summary": "Перезапуск ПЧ",
            }, ensure_ascii=False)

    svc = _make_svc(tmp_path, Client(), LLM())
    out = sol_mod.suggest_solution(svc, 200102)
    assert out["source"] == "kb"
    assert out["kb_articles"][0]["id"] == 77
    assert out["local_kb_articles"] == []
