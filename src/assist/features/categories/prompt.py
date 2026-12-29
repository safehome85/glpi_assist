"""Промпт предсказания категории + парсер ответа модели.

Порт category_prompt.py (тексты промпта сохранены дословно — они выверены eval-ами).
Правила разграничения подмешиваются из data/rules/category_rules_text.txt.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set

from assist import settings
from assist.paths import RULES_FILE
from assist.text import truncate_words


_rules_cache_key: Optional[tuple] = None
_rules_cache_val: str = ""


def _disambiguation_rules() -> str:
    """Секция правил из файла (необязательна, кэшируется по mtime); CATEGORY_RULES_OFF=1 отключает."""
    global _rules_cache_key, _rules_cache_val
    if os.getenv("CATEGORY_RULES_OFF", "").strip() in ("1", "true", "True"):
        return ""
    path = str(RULES_FILE)
    try:
        st = os.stat(path)
        key = (path, st.st_mtime_ns, st.st_size)
        if _rules_cache_key == key:
            return _rules_cache_val
        with open(path, encoding="utf-8") as f:
            text = f.read().strip()
        _rules_cache_val = (text + "\n\n") if text else ""
        _rules_cache_key = key
        return _rules_cache_val
    except OSError:
        return ""


@dataclass
class TicketContext:
    ticket_id: int = 0
    title: str = ""
    description: str = ""
    location: str = ""
    group: str = ""
    requester: str = ""
    status: str = ""
    date_open: str = ""
    source: str = ""
    followups: str = ""
    has_images: bool = False


def format_ticket_context(raw: Dict[str, Any]) -> TicketContext:
    """Контекст заявки из «сырой» записи search API (поля: 2=id, 1=тема, 21=описание...)."""
    from assist.text import clean_html_text

    try:
        tid = int(str(raw.get("2") or 0))
    except (TypeError, ValueError):
        tid = 0
    return TicketContext(
        ticket_id=tid,
        title=clean_html_text(raw.get("1")),
        description=clean_html_text(raw.get("21")),
        location=clean_html_text(raw.get("83")),
        group=clean_html_text(raw.get("8")),
        requester=clean_html_text(raw.get("4")),
        status=clean_html_text(raw.get("12")),
        date_open=str(raw.get("15") or "").strip(),
        source=clean_html_text(raw.get("9")),
    )


def has_meaningful_context(ctx: TicketContext, min_significant_tokens: int = 2) -> bool:
    """False → модель не вызываем, сразу «Ручная проверка» (без значимых слов)."""
    from .retrieval import significant_tokens

    text = " ".join([ctx.title, ctx.description, ctx.followups]).strip()
    if not text:
        return False
    return len(significant_tokens(text)) >= min_significant_tokens


def build_fewshot_section(examples: Optional[List[Dict[str, Any]]] = None) -> str:
    if not examples:
        return ""
    blocks = []
    for i, ex in enumerate(examples, 1):
        title = str(ex.get("title") or "").strip()
        desc = truncate_words(str(ex.get("description") or "").strip(), settings.PROMPT_EXAMPLE_DESC_MAX)
        cat = str(ex.get("category") or "").strip()
        not_cat = str(ex.get("not_category") or "").strip()
        tt = str(ex.get("ticket_type") or "").strip()
        not_tt = str(ex.get("not_type") or "").strip()
        if not cat:
            continue
        lines = [f"Пример {i}:"]
        if title:
            lines.append(f"  Тема: {title}")
        if desc:
            lines.append(f"  Описание: {desc}")
        if title or desc:
            lines.append(f"  Правильная категория: {cat}")
            if not_cat and not_cat != cat:
                lines.append(f"  Внимание: это НЕ {not_cat}, даже если текст похож — не путай с ним.")
            if tt in TICKET_TYPE_MAP:
                lines.append(f"  Правильный тип: {TICKET_TYPE_MAP[tt]}")
            if not_tt in TICKET_TYPE_MAP and not_tt != tt:
                lines.append(f"  Внимание: это НЕ {TICKET_TYPE_MAP[not_tt]}.")
            blocks.append("\n".join(lines))
    if not blocks:
        return ""
    return "Известные примеры из истории (тема/описание -> правильная категория):\n" + "\n\n".join(blocks) + "\n\n"


def build_prediction_prompt(
    ctx: TicketContext,
    category_list: List[str],
    examples: Optional[List[Dict[str, Any]]] = None,
    parent_categories: Optional[Set[str]] = None,
) -> str:
    leaf_list = [c for c in category_list if not parent_categories or c not in parent_categories]
    if not leaf_list:
        leaf_list = list(category_list)
    listed = "\n".join(f"- {c}" for c in leaf_list)
    parts = [f"Заявка #{ctx.ticket_id}"]
    if ctx.title:
        parts.append(f"Тема: {ctx.title}")
    if ctx.description:
        parts.append(f"Описание: {truncate_words(ctx.description, settings.PROMPT_DESC_MAX)}")
    if ctx.location:
        parts.append(f"Магазин/локация: {ctx.location}")
    if ctx.group:
        parts.append(f"Группа: {ctx.group}")
    if ctx.requester:
        parts.append(f"Заявитель: {ctx.requester}")
    if ctx.source:
        parts.append(f"Источник: {ctx.source}")
    if ctx.followups:
        parts.append(f"Переписка по заявке:\n{ctx.followups}")
    if getattr(ctx, "has_images", False):
        parts.append(
            "Вложения: к заявке прикреплены изображения/скриншоты — обязательно изучи их "
            "(текст ошибок, название программы, модель терминала/оборудования) и учитывай в reason."
        )
    hist = getattr(ctx, "history_stats", "")
    if hist:
        parts.append(hist)
    context = "\n".join(parts)

    return (
        "Ты — эксперт по категоризации заявок ИТ-поддержки. "
        "Определи категорию заявки строго из приведённого закрытого списка КОНЕЧНЫХ (листовых) категорий. "
        "Правила выбора:\n"
        "1. Выбирай ТОЛЬКО конечную (листовую) категорию из списка ниже — в GLPI запрещено указывать "
        "родительские категории без листа (стремись к максимально точному листу: марка оборудования, "
        "конкретная система, конкретный тип работ).\n"
        "2. Категории вида «… > Прочее…» используй ТОЛЬКО если ни один конкретный лист не подходит.\n"
        "3. Если к поддереву подходят несколько равнозначных листовых категорий "
        "(разные банки Kaspi/Halyk, модели оборудования, подсистемы), а в тексте заявки "
        "и переписке НЕ указано, какая именно из них нужна — выбери наиболее вероятный лист, "
        "укажи конкурирующие варианты в `alternatives`, поставь сниженную уверенность "
        "`confidence <= 0.65` (не ставь 0.85–0.99 без точного признака) и в `reason` кратко "
        "отметь, какого уточнения не хватает.\n"
        "4. Если ни один лист совсем не подходит — верни \"category\": \"\" и "
        "\"confidence\": 0 (заявка уйдёт на ручную проверку, не выдумывай категории вне списка).\n\n"
        + _disambiguation_rules() +
        "Доступные конечные категории (выбирай только из этого списка):\n"
        f"{listed}\n\n"
        "Ответь ТОЛЬКО валидным JSON без пояснений в таком виде:\n"
        '{"category": "<конечная категория из списка, либо пусто>", "confidence": <0..1>, '
        '"type": "1"|"2", "type_confidence": <0..1>, '
        + '"alternatives": ["<'
        + os.getenv("CATEGORY_MAX_ALTS", "2-3") + ' альтернативы из списка>"], "reason": "<краткое обоснование '
        'по-человечески: 1–2 предложения, что именно в заявке указывает на эту категорию; '
        'без ссылок на номера правил и служебных формулировок>"}\n\n'
        "Также определи ТИП заявки и верни в поле \"type\": \"1\" (Инцидент) — что-то "
        "СЛОМАЛОСЬ/НЕ РАБОТАЕТ/ошибка/сбой («не работает», «сломалась», «выдаёт "
        "ошибку», «отвалилось», «завис», «не грузится»); или \"2\" (Запрос) — просьба "
        "ЧТО-ТО СДЕЛАТЬ/ВЫДАТЬ/ПРЕДОСТАВИТЬ/РАЗРЕШИТЬ: выдача доступа, бейджа, "
        "логина/пароля, новое оборудование, предоставление прав, консультация, "
        "изменение, «нужно», «прошу», «требуется открыть/выдать/добавить». Если "
        "заявка — просьба предоставить/сделать что-то новое по желанию — это Запрос "
        "(type 2), даже если в тексте есть «не работает». Верни также \"type_confidence\" "
        "(0..1) — уверенность в выборе типа.\n"
        f"{build_fewshot_section(examples)}"
        f"Контекст заявки:\n{context}"
    )


@dataclass
class Prediction:
    category: str = ""
    confidence: float = 0.0
    alternatives: List[str] = field(default_factory=list)
    reason: str = ""
    ticket_type: str = ""          # '1' Инцидент | '2' Запрос ('' неизвестно)
    type_confidence: float = 0.0
    needs_review: bool = True
    error: str = ""
    # Этап 3 (ансамбль); у обычного predict_single остаются пустыми
    votes: List[str] = field(default_factory=list)        # категории всех ответов; "" — пусто/ошибка/выборка упала
    vote_confs: List[float] = field(default_factory=list)  # самоуверенность каждого ответа (0.0 у упавших)
    vote_alts: List[List[str]] = field(default_factory=list)  # alternatives каждого ответа ([] у упавших)
    voters: int = 0                                        # сколько ответов реально получено (основной + ответившие выборки)
    agreement: float = 0.0                                 # доля ответивших, совпавших с итоговой категорией
    ensemble: bool = False
    call_stats: List[Dict[str, Any]] = field(default_factory=list)  # по каждому вызову: роль, секунды, токены, ok


# Допустимые значения типа заявки (поле 14 GLPI): 1=Инцидент, 2=Запрос
TICKET_TYPE_MAP = {"1": "Инцидент", "2": "Запрос"}


def _extract_json(text: str) -> Optional[Dict[str, Any]]:
    if not text:
        return None
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```(?:json)?\s*", "", stripped, flags=re.I)
        stripped = re.sub(r"\s*```$", "", stripped)
    try:
        obj = json.loads(stripped)
        if isinstance(obj, dict):
            return obj
        return None
    except (ValueError, TypeError):
        pass
    m = re.search(r"\{.*\}", stripped, re.S)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except (ValueError, TypeError):
        return None


def _match_category(name: str, category_list: List[str]) -> Optional[str]:
    if name in category_list:
        return name
    folded = name.casefold().strip()
    for c in category_list:
        if c.casefold() == folded:
            return c
    for c in category_list:
        if folded in c.casefold() or c.casefold() in folded:
            return c
    return None


def parse_llm_response(
    raw_text: str,
    category_list: List[str],
    threshold: float = 0.7,
    parent_categories: Optional[Set[str]] = None,
) -> Prediction:
    """Парсит ответ модели: валидация закрытого списка, пороги, правило родителя.

    Родительская категория отклоняется всегда (в GLPI нужен лист) → ручная проверка.
    """
    obj = _extract_json(raw_text)
    if obj is None:
        return Prediction(error="ответ модели не содержит корректный JSON")

    raw_category = str(obj.get("category") or "").strip()
    try:
        confidence = max(0.0, min(1.0, float(obj.get("confidence", 0.0))))
    except (TypeError, ValueError):
        confidence = 0.0

    raw_type = str(obj.get("type") or "").strip().lower()
    ticket_type = ""
    if raw_type in ("1", "incident", "инцидент"):
        ticket_type = "1"
    elif raw_type in ("2", "request", "запрос"):
        ticket_type = "2"
    try:
        type_confidence = max(0.0, min(1.0, float(obj.get("type_confidence", 0.0))))
    except (TypeError, ValueError):
        type_confidence = 0.0

    matched = _match_category(raw_category, category_list) if raw_category else None
    is_parent = bool(matched and parent_categories and matched in parent_categories)
    if is_parent:
        matched = None

    alternatives: List[str] = []
    raw_alts = obj.get("alternatives") or []
    if isinstance(raw_alts, list):
        for a in raw_alts:
            m = _match_category(str(a), category_list) if isinstance(a, str) else None
            if m and m != matched and m not in alternatives and (not parent_categories or m not in parent_categories):
                alternatives.append(m)
            if len(alternatives) >= 3:
                break

    category = matched if matched else ("" if is_parent else raw_category)

    needs_review = matched is None or confidence < threshold

    error = ""
    if is_parent:
        error = "родительская категория запрещена"
    elif matched is None and raw_category:
        error = "категория вне закрытого списка"

    return Prediction(
        category=category,
        confidence=confidence,
        alternatives=alternatives,
        reason=str(obj.get("reason") or "").strip(),
        ticket_type=ticket_type,
        type_confidence=type_confidence,
        needs_review=bool(needs_review),
        error=error,
    )
