"""Тесты Wave 29: быстрый поиск по всей БЗ (П-01..П-14 + kb_pilot + БЗ GLPI)."""
from __future__ import annotations

import json
from fastapi.testclient import TestClient

from assist.features.categories import local_kb as lkb_mod
from assist.features.categories import solutions as sol_mod
from assist.features.categories.service import CategoriesService
from assist.main import create_app


def _make_svc(tmp_path, client):
    class DummyLLM:
        def complete(self, messages, temperature=None, json_mode=None):
            return "{}"

    return CategoriesService(
        client=client,
        llm=DummyLLM(),
        db_path=str(tmp_path / "kbs.sqlite3"),
        taxonomy=["Касса"],
        corrections_path=str(tmp_path / "corr.json"),
        parent_set=set(),
        pool_parquet=str(tmp_path / "empty_pool.parquet"),
        threshold=0.7,
    )


def test_search_all_kb_finds_procedures_local_kb_and_glpi_kb(tmp_path, monkeypatch):
    sol_mod.clear_kb_cache()
    lkb_mod.clear_local_kb_cache()
    idx_path = tmp_path / "kb_index.json"
    idx_path.write_text(json.dumps({
        "version": 1,
        "procedures": {
            "П-01": {"code": "П-01", "title": "Перезапуск связки касса + ПЧ", "text": "1. Выключите ПЧ.\n2. Перезагрузите кассу."},
        },
        "escalation_groups": [],
        "articles": [
            {
                "id": "kassy-01",
                "section_slug": "kassy",
                "section_name": "Кассы и чеки",
                "title": "01. Принтер чеков не печатает чек на кассе",
                "glpi_categories": ["Касса"],
                "short": "Перезапуск связки касса + ПЧ.",
                "when_to_use": "чек не вышел после оплаты",
                "steps": "1. Проверьте ленту.\n2. Выполните П-01.",
                "causes": "Сбой ПЧ.",
                "escalation": "Команда поддержки ИТ-оборудования",
                "reply_template": "Перезапуск выполнен, чек вышел.",
                "procedures": ["П-01"],
            }
        ],
    }, ensure_ascii=False), encoding="utf-8")

    monkeypatch.setattr(sol_mod, "LOCAL_KB_PATH", str(idx_path))
    monkeypatch.setattr(sol_mod, "LOCAL_KB_MODE", "fallback")
    monkeypatch.setattr(sol_mod, "EMBED_URL", "")

    class Client:
        def get_knowbase_items(self):
            return [
                {"id": 15, "name": "Настройка принтера чеков", "answer": "Установите драйвер принтера", "category": "Для ИИ"},
            ]

    svc = _make_svc(tmp_path, Client())

    # Поиск по коду процедуры П-01
    p_hits = sol_mod.search_all_kb(svc, "П-01")
    assert any(h["type"] == "proc" and h["id"] == "П-01" for h in p_hits)

    # Поиск по тексту находит и kb_pilot, и БЗ GLPI
    hits = sol_mod.search_all_kb(svc, "принтер чеков")
    types = {h["type"] for h in hits}
    assert "local_kb" in types
    assert "glpi_kb" in types
    lkb_hit = next(h for h in hits if h["type"] == "local_kb")
    assert lkb_hit["reply_template"] == "Перезапуск выполнен, чек вышел."


def test_kb_search_endpoint_returns_items_with_token(tmp_path, monkeypatch):
    sol_mod.clear_kb_cache()
    lkb_mod.clear_local_kb_cache()
    monkeypatch.setattr(sol_mod, "LOCAL_KB_PATH", "")
    monkeypatch.setattr(sol_mod, "EMBED_URL", "")
    monkeypatch.setattr("assist.security.ASSISTANT_TOKEN", "tok-123")

    class Client:
        def get_knowbase_items(self):
            return [{"id": 22, "name": "Сброс пароля 1С", "answer": "Обратитесь в доступы", "category": "БЗ"}]

    svc = _make_svc(tmp_path, Client())
    app = create_app(svc=svc, start_jobs=False)
    with TestClient(app) as tc:
        r = tc.get("/api/v1/categories/kb-search?q=пароля", headers={"X-Assist-Token": "tok-123"})
        assert r.status_code == 200
        data = r.json()
        assert len(data["items"]) == 1
        assert data["items"][0]["id"] == "22"
