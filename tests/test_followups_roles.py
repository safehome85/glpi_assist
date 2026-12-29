"""Тесты Wave 22: разделение переписки по ролям [Клиент]/[Специалист] и фильтрация шума."""
from __future__ import annotations

import json

from assist.features.categories import followups as fu_mod
from assist.features.categories import solutions as sol_mod
from assist.features.categories.service import CategoriesService


def test_clean_followup_content_strips_quotes_and_noise():
    assert fu_mod.clean_followup_content("Заявка №12345 зарегистрирована. Статус: Новая") == ""
    assert fu_mod.clean_followup_content("Принято в работу") == ""
    assert fu_mod.clean_followup_content("Передано в 2-ю линию") == ""
    # Передача с причиной сохраняется
    msg = fu_mod.clean_followup_content("Передано в 2-ю линию: не проходит пинг до кассы 198.51.100.3")
    assert "не проходит пинг" in msg
    # Почтовая цитата обрезается
    quoted = "Проверили кассу, обновление запущено.\n> On Fri, Dec 18 wrote:\n> старое письмо"
    cleaned = fu_mod.clean_followup_content(quoted)
    assert "обновление запущено" in cleaned
    assert "старое письмо" not in cleaned


def test_followups_to_text_labels_roles_and_filters_noise():
    fus = [
        {"date": "2026-12-18 10:00", "users_id": 100, "is_private": False, "content": "Ваша заявка зарегистрирована"},
        {"date": "2026-12-18 10:05", "users_id": 500, "is_private": False, "content": "Проверил кассу №27, запустил обновление цен"},
        {"date": "2026-12-18 10:10", "users_id": 500, "is_private": True, "content": "Внутренняя заметка: проверить лог ОФД"},
        {"date": "2026-12-18 10:15", "users_id": 100, "is_private": False, "content": "Проверили, всё равно не пробивается акция"},
    ]
    txt = fu_mod.followups_to_text(fus, requester_id=100)
    assert "зарегистрирована" not in txt
    assert "[Специалист]" in txt
    assert "[Специалист (заметка)]" in txt
    assert "[Клиент]" in txt
    assert txt.index("[Специалист]") < txt.index("[Специалист (заметка)]") < txt.index("[Клиент]")


def test_solutions_passes_role_labeled_followups_to_llm(tmp_path, monkeypatch):
    sol_mod.clear_kb_cache()
    monkeypatch.setattr(sol_mod, "LOCAL_KB_PATH", "")
    monkeypatch.setattr(sol_mod, "LOCAL_KB_MODE", "off")
    monkeypatch.setattr(sol_mod, "EMBED_URL", "")

    class FakeResp:
        def __init__(self, data):
            self.status_code = 200
            self._data = data

        def json(self):
            return self._data

    class Client:
        base_url = "https://glpi.local"

        def _get_headers(self):
            return {}

        def request_with_retry(self, method, url, headers=None, timeout=30):
            return FakeResp([
                {"date_creation": "2026-12-18 10:00", "users_id": 777, "is_private": False, "content": "Перезапустили кассу по П-01"},
                {"date_creation": "2026-12-18 10:05", "users_id": 100, "is_private": False, "content": "Не помогло, ошибка осталась"},
            ])

        def get_ticket(self, tid):
            return {
                "id": tid,
                "name": "Ошибка кассы",
                "content": "Не печатает",
                "itilcategories_id": "Касса",
                "users_id_recipient": 100,
            }

        def get_knowbase_items(self):
            return []

    prompts = []

    class LLM:
        def complete(self, messages, temperature=None, json_mode=None):
            prompts.append(messages[0]["content"])
            return json.dumps({
                "has_solution": False,
                "steps": [],
                "escalation": {"group": "", "attach": ""},
                "draft_reply": "Уточните, пожалуйста, фото ошибки.",
                "summary": "Ошибка после П-01",
            }, ensure_ascii=False)

    svc = CategoriesService(
        client=Client(),
        llm=LLM(),
        db_path=str(tmp_path / "fu.sqlite3"),
        taxonomy=["Касса"],
        corrections_path=str(tmp_path / "corr.json"),
        parent_set=set(),
        pool_parquet=str(tmp_path / "empty_pool.parquet"),
        threshold=0.7,
    )
    sol_mod.suggest_solution(svc, 555001)
    assert "[Специалист]" in prompts[-1]
    assert "[Клиент]" in prompts[-1]
