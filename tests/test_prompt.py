"""Тесты промпта и парсера ответа модели (порты с сохранённой семантикой)."""
import pytest

from assist.features.categories.prompt import (
    TicketContext,
    _extract_json,
    _match_category,
    build_fewshot_section,
    build_prediction_prompt,
    has_meaningful_context,
    parse_llm_response,
)

CATS = [
    "Оборудование > Кассовое оборудование > POS-терминал Halyk",
    "Оборудование > Инженерное оборудование > Электрооборудование",
    "Системы > Платёжные системы",
    "Системы > Платёжные системы > Kaspi",
    "Сервис > Прочее",
]
PARENTS = {"Оборудование > Кассовое оборудование", "Системы > Платёжные системы"}


# ---------------------------------------------------------------- extract_json

def test_extract_json_plain():
    obj = _extract_json('{"category": "A", "confidence": 0.9}')
    assert obj == {"category": "A", "confidence": 0.9}


def test_extract_json_fenced():
    obj = _extract_json('```json\n{"category": "A"}\n```')
    assert obj == {"category": "A"}


def test_extract_json_embedded():
    obj = _extract_json('Вот ответ: {"category": "A"} спасибо')
    assert obj == {"category": "A"}


def test_extract_json_garbage():
    assert _extract_json("никакого json тут нет") is None
    assert _extract_json("") is None


# ---------------------------------------------------------------- match

def test_match_exact():
    assert _match_category(CATS[0], CATS) == CATS[0]


def test_match_casefold():
    assert _match_category("сервис > прочее", CATS) == "Сервис > Прочее"


def test_match_no_hit():
    assert _match_category("Совсем другая категория", CATS) is None


# ---------------------------------------------------------------- parse

def test_parse_valid_leaf_auto():
    raw = '{"category": "Системы > Платёжные системы > Kaspi", "confidence": 0.93, "type": "2", "type_confidence": 0.8, "alternatives": ["Сервис > Прочее"], "reason": "qr"}'
    p = parse_llm_response(raw, CATS, 0.7, parent_categories=PARENTS)
    assert p.category == "Системы > Платёжные системы > Kaspi"
    assert not p.needs_review
    assert p.ticket_type == "2"
    assert p.alternatives == ["Сервис > Прочее"]


def test_parse_low_confidence_needs_review():
    raw = '{"category": "Сервис > Прочее", "confidence": 0.5}'
    p = parse_llm_response(raw, CATS, 0.7)
    assert p.needs_review


def test_parse_parent_always_rejected():
    # родительская категория запрещена в GLPI без листа → всегда ручная проверка, независимо от confidence
    for conf in (0.75, 0.9, 0.99):
        raw = '{"category": "Системы > Платёжные системы", "confidence": %s}' % conf
        p = parse_llm_response(raw, CATS, 0.7, parent_categories=PARENTS)
        assert p.needs_review
        assert p.category == ""
        assert p.error == "родительская категория запрещена"


def test_parse_out_of_list():
    raw = '{"category": "Нет такой категории", "confidence": 0.99}'
    p = parse_llm_response(raw, CATS, 0.7)
    assert p.error == "категория вне закрытого списка"
    assert p.needs_review


def test_parse_no_json():
    p = parse_llm_response("модель ответила текстом без json", CATS, 0.7)
    assert p.error == "ответ модели не содержит корректный JSON"


def test_parse_alternatives_dedup_and_cap():
    raw = '{"category": "Сервис > Прочее", "confidence": 0.9, "alternatives": ["Сервис > Прочее", "сервис > прочее", "Системы > Платёжные системы > Kaspi", "Оборудование > Кассовое оборудование > POS-терминал Halyk", "Ещё одна"]}'
    p = parse_llm_response(raw, CATS, 0.7)
    assert len(p.alternatives) == 2  # дубль самого category убран, повтор совпадения убран, кап 3


# ---------------------------------------------------------------- context

def test_has_meaningful_context_false_on_stopwords_only():
    ctx = TicketContext(title="не работает", description="нужно это", followups="")
    assert not has_meaningful_context(ctx, 2)


def test_has_meaningful_context_true():
    ctx = TicketContext(title="принтер HP не печатает", description="кассы №4", followups="")
    assert has_meaningful_context(ctx, 2)


# ---------------------------------------------------------------- prompt build

def test_build_prompt_contains_taxonomy_and_rules():
    ctx = TicketContext(ticket_id=42, title="Тема", description="Описание")
    prompt = build_prediction_prompt(ctx, CATS, examples=None)
    assert "- Сервис > Прочее" in prompt
    assert "Тема: Тема" in prompt
    assert "Заявка #42" in prompt
    assert "ПРАВИЛА РАЗГРАНИЧЕНИЯ" in prompt  # правила v4 подмешаны из файла


def test_fewshot_section_with_negative():
    ex = [{"title": "Т", "description": "Д", "category": "A", "not_category": "B"}]
    section = build_fewshot_section(ex)
    assert "Правильная категория: A" in section
    assert "НЕ B" in section


def test_disambiguation_rules_cached_and_reloads_on_change(tmp_path, monkeypatch):
    import os
    from assist.features.categories import prompt as prompt_mod

    rules_file = tmp_path / "rules.txt"
    rules_file.write_text("ПРАВИЛО ВЕРСИЯ 1", encoding="utf-8")
    monkeypatch.setattr(prompt_mod, "RULES_FILE", rules_file)
    assert "ПРАВИЛО ВЕРСИЯ 1" in prompt_mod._disambiguation_rules()

    rules_file.write_text("ПРАВИЛО ВЕРСИЯ 2 ОБНОВЛЕНО", encoding="utf-8")
    st = rules_file.stat()
    os.utime(rules_file, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    assert "ПРАВИЛО ВЕРСИЯ 2 ОБНОВЛЕНО" in prompt_mod._disambiguation_rules()


def test_long_description_truncated_in_prompt():
    from assist.features.categories.prompt import TicketContext, build_prediction_prompt
    ctx = TicketContext(ticket_id=1, title="т", description="слово " * 2000)
    p = build_prediction_prompt(ctx, ["A > B"])
    line = [l for l in p.splitlines() if l.startswith("Описание:")][0]
    assert len(line) <= len("Описание: ") + 1500 + 1 and line.endswith("…")


def test_long_example_description_truncated():
    from assist.features.categories.prompt import build_fewshot_section
    ex = [{"title": "t", "description": "слово " * 500, "category": "A > B"}]
    sec = build_fewshot_section(ex)
    line = [l for l in sec.splitlines() if l.strip().startswith("Описание:")][0]
    assert len(line.strip()) <= len("Описание: ") + 500 + 1 and line.endswith("…")
