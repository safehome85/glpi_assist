"""Wave 13: «💡 Как решить» — поиск в БЗ GLPI, выжимка из похожих заявок и TG-алерт о пробелах БЗ."""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests

from assist import storage
from assist.settings import (
    EMBED_MODEL,
    EMBED_TIMEOUT,
    EMBED_URL,
    EMBED_WEIGHT,
    GLPI_URL,
    LOCAL_KB_EMBED_CACHE,
    LOCAL_KB_MODE,
    LOCAL_KB_PATH,
    SETRETAIL_RAG_TIMEOUT,
    SETRETAIL_RAG_URL,
)
from assist.text import clean_html_text

from .embeddings import OllamaEmbedder, VectorIndex, article_embed_text, glpi_kb_embed_text
from .entities import (
    extract_ticket_entities,
    format_entities_line,
    match_error_codes,
    merge_entities,
)
from .followups import fetch_followups, fetch_followups_batch, followups_to_text
from .guard import validate_solution_facts
from .local_kb import load_local_kb, match_local_kb
from .prompt import _extract_json
from .retrieval import score_examples, significant_tokens
from .solved_rag import SolvedTicketsIndex, refresh_from_glpi

logger = logging.getLogger("assist.categories.solutions")

_KB_LOCK = threading.Lock()
_KB_CACHE: Dict[str, Any] = {"ts": 0.0, "items": []}
KB_TTL_SEC = 120

_SOLVE_LOCK = threading.Lock()
_SOLVE_CACHE: Dict[int, Dict[str, Any]] = {}
SOLVE_TTL_SEC = 600

_COMPLETENESS_LOCK = threading.Lock()
_COMPLETENESS_CACHE: Dict[int, Dict[str, Any]] = {}

_BOILERPLATE_RE = re.compile(
    r"\b(работа выполнена|выполнено|сделано|ок|хорошо|принято|вложения пользователя|"
    r"добрый день|прошу проверить|спасибо)\b",
    re.IGNORECASE,
)
_KAZAKH_CHARS_RE = re.compile(r"[әғқңөүұһіӘҒҚҢӨҮҰҺІ]")


def has_kazakh(text: str) -> bool:
    """True, если в тексте есть специфические буквы казахского алфавита."""
    return bool(_KAZAKH_CHARS_RE.search(text or ""))


def translate_kz_to_ru(llm: Any, title: str, description: str) -> str:
    """Переводит казахский симптом заявки на русский для точного поиска по БЗ."""
    src = f"{title}\n{description[:600]}".strip()
    if not src:
        return ""
    prompt = (
        "Переведи суть ИТ-заявки с казахского языка на русский для поиска по базе знаний.\n"
        "Сохрани названия систем (Kaspi, Halyk, Set Centrum, 1С, КСО, ТСД), номера касс/магазинов и коды ошибок.\n"
        'Ответь ТОЛЬКО валидным JSON: {"ru": "<краткий и точный перевод на русском>"}\n\n'
        + src
    )
    try:
        raw = llm.complete([{"role": "user", "content": prompt}])
        parsed = _extract_json(raw) or {}
        if isinstance(parsed, dict) and parsed.get("ru"):
            return str(parsed["ru"]).strip()
    except Exception as e:
        logger.warning("translate_kz_to_ru error: %s", e)
    return ""


def clear_kb_cache() -> None:
    """Сбрасывает кэш статей Базы знаний и решений (для тестов и принудительного обновления)."""
    with _KB_LOCK:
        _KB_CACHE["ts"] = 0.0
        _KB_CACHE["items"] = []
    with _SOLVE_LOCK:
        _SOLVE_CACHE.clear()
    with _COMPLETENESS_LOCK:
        _COMPLETENESS_CACHE.clear()


def get_cached_solve(ticket_id: int) -> Optional[Dict[str, Any]]:
    """Возвращает закэшированное решение для ticket_id, если оно свежее."""
    now = time.time()
    with _SOLVE_LOCK:
        entry = _SOLVE_CACHE.get(int(ticket_id))
        if entry and (now - entry["ts"]) < SOLVE_TTL_SEC:
            return dict(entry["data"])
    return None


def get_cached_kb(client: Any) -> List[Dict[str, Any]]:
    """Возвращает статьи БЗ GLPI с кэшированием на KB_TTL_SEC секунд."""
    if not hasattr(client, "get_knowbase_items"):
        return []
    now = time.time()
    with _KB_LOCK:
        if _KB_CACHE["items"] and (now - _KB_CACHE["ts"]) < KB_TTL_SEC:
            return list(_KB_CACHE["items"])
    try:
        items = client.get_knowbase_items() or []
    except Exception as e:
        logger.warning("get_knowbase_items: %s", e)
        return []
    with _KB_LOCK:
        _KB_CACHE["ts"] = now
        _KB_CACHE["items"] = list(items)
    return list(items)


def match_kb_articles(
    title: str,
    description: str,
    kb_items: List[Dict[str, Any]],
    *,
    top_k: int = 2,
    vec_scores: Optional[Dict[str, float]] = None,
    embed_weight: float = 0.7,
) -> List[Dict[str, Any]]:
    """Подбирает наиболее релевантные статьи БЗ GLPI; раздел «Для ИИ» получает бонус."""
    q_tokens = significant_tokens(f"{title} {description}")
    has_vecs = bool(vec_scores)
    if (not q_tokens and not has_vecs) or not kb_items:
        return []
    scored = []
    w = max(0.0, min(1.0, float(embed_weight)))
    for item in kb_items:
        item_id = str(item.get("id") or "")
        v_score = float(vec_scores.get(item_id, 0.0)) if vec_scores else 0.0
        name = str(item.get("name") or "")
        answer = str(item.get("answer") or "")
        cat = str(item.get("category") or "")
        title_toks = significant_tokens(name)
        body_toks = significant_tokens(f"{name} {answer} {cat}")
        lex_score = 0.0
        if q_tokens and body_toks:
            overlap_body = len(q_tokens & body_toks)
            overlap_title = len(q_tokens & title_toks)
            title_cov = overlap_title / max(1, len(title_toks))
            body_cov = overlap_body / max(1, min(len(q_tokens), 8))
            if (overlap_body >= 2 or overlap_title >= 1) and (overlap_body >= 2 or title_cov >= 0.35):
                lex_score = 0.6 * title_cov + 0.4 * body_cov
        if lex_score == 0.0 and v_score < 0.40:
            continue
        score = (w * v_score + (1.0 - w) * lex_score) if has_vecs else lex_score
        if "для ии" in cat.lower():
            score *= 1.25
        if score >= 0.20 or v_score >= 0.45:
            scored.append((score, item))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [it for _, it in scored[:top_k]]


def _is_substantive(text: str) -> bool:
    """True, если текст содержит суть решения, а не только шаблонную отписку."""
    stripped = _BOILERPLATE_RE.sub("", text or "")
    stripped = re.sub(r"[\W_]+", " ", stripped).strip()
    return len(stripped) >= 20


def _collect_similar_solutions(
    svc: Any,
    *,
    ticket_id: int,
    title: str,
    description: str,
) -> List[Dict[str, Any]]:
    """Собирает решения (ITILSolution + Followup) из топ-3 похожих исторических заявок."""
    pool = svc._pool_snapshot() if hasattr(svc, "_pool_snapshot") else []
    if not pool:
        return []
    ranked = score_examples(pool, f"{title} {description}")
    candidates = [r for r in ranked if int(r.get("id") or 0) not in (0, int(ticket_id))][:3]
    if not candidates:
        return []
    tids = [int(r["id"]) for r in candidates]
    fu_map = fetch_followups_batch(svc.client, tids, max_chars=700) if tids else {}
    out: List[Dict[str, Any]] = []
    for r in candidates:
        tid = int(r["id"])
        sol_txt = ""
        if hasattr(svc.client, "get_ticket_solutions"):
            sol_txt = svc.client.get_ticket_solutions(tid)
        fu_txt = fu_map.get(tid, "")
        combined = " | ".join(p for p in (sol_txt, fu_txt) if p)
        if not _is_substantive(combined):
            continue
        out.append({
            "id": tid,
            "title": str(r.get("title") or "")[:120],
            "category": str(r.get("category") or ""),
            "solution": sol_txt,
            "followups": fu_txt,
        })
    return out


def _kb_gap_already_sent(db_path: str, ticket_id: int) -> bool:
    try:
        with storage.connect(db_path) as con:
            row = con.execute(
                "SELECT 1 FROM events WHERE ticket_id=? AND type='tg_kb_gap' LIMIT 1",
                (int(ticket_id),),
            ).fetchone()
            return row is not None
    except Exception:
        return False


def _notify_kb_gap(
    db_path: str,
    *,
    ticket_id: int,
    title: str,
    category: str,
    summary: str,
    steps: List[str],
    local_kb_hits: Optional[List[Dict[str, Any]]] = None,
) -> None:
    """Шлёт TG-уведомление о пробеле в БЗ (не чаще 1 раза на ticket_id, безопасно при ошибках)."""
    token = (os.getenv("ASSIST_TG_BOT_TOKEN") or "").strip()
    chat_id = (os.getenv("ASSIST_TG_KB_CHAT_ID") or os.getenv("ASSIST_TG_CHAT_ID") or "").strip()
    if not token or not chat_id:
        return
    if _kb_gap_already_sent(db_path, ticket_id):
        return
    base = (GLPI_URL or "https://glpi.example.com").rstrip("/")
    label = (os.getenv("ASSIST_CONTOUR_LABEL") or "").strip()
    prefix = f"[{label}] " if label else ""
    lines = [
        f"📚 {prefix}Пробел в Базе знаний GLPI",
        f"Заявка #{ticket_id}: {title}",
    ]
    if category:
        lines.append(f"Категория: {category}")
    lines.append(f"Ссылка: {base}/front/ticket.form.php?id={ticket_id}")
    lines.append("")
    lines.append("В БЗ не найдена статья с решением этой проблемы. Рекомендуется создать статью с вариантами решения.")
    if local_kb_hits:
        titles = ", ".join(f"{a.get('title')} ({a.get('section_name') or a.get('id')})" for a in local_kb_hits[:2])
        lines.append(f"ℹ️ В черновиках kb_pilot уже есть статья: {titles}")
    if steps:
        lines.append("")
        lines.append("Возможные шаги (из похожих заявок):")
        for i, st in enumerate(steps[:4], 1):
            lines.append(f"{i}. {st}")
    elif summary:
        lines.append(f"Контекст: {summary}")
    lines.append("")
    lines.append(f"Создать статью: {base}/front/knowbaseitem.form.php")
    try:
        from .digest import send_telegram_message

        if send_telegram_message(token, chat_id, "\n".join(lines)):
            storage.log_event(db_path, int(ticket_id), "tg_kb_gap", {"title": title[:120]})
    except Exception as e:
        logger.warning("notify_kb_gap #%s: %s", ticket_id, e)


_SETRETAIL_RE = re.compile(
    r"(касс|ксо|пос\b|pos\b|set\s*retail|сет\s*ритейл|чек\w*|ценник|акци\w*|"
    r"лояльност|офд|фн\b|фискал|маркиров|весы|весов|сканер|астор|zebra|зебра|штрих)",
    re.IGNORECASE,
)


def _is_setretail_ticket(title: str, description: str, category: str = "") -> bool:
    """True, если заявка относится к кассам / SetRetail10 / КСО / торговому оборудованию."""
    blob = f"{category} {title} {description}"
    return bool(_SETRETAIL_RE.search(blob))


def query_setretail_rag(query: str, *, top_k: int = 4) -> List[Dict[str, Any]]:
    """Запрашивает релевантные фрагменты из внешнего сервиса setretail-rag (POST /api/search)."""
    url = (SETRETAIL_RAG_URL or "").strip().rstrip("/")
    if not url or not query.strip():
        return []
    try:
        r = requests.post(
            f"{url}/api/search",
            json={"query": query.strip()[:600], "top_k": int(top_k)},
            timeout=float(SETRETAIL_RAG_TIMEOUT or 6.0),
        )
        if r.status_code not in (200, 206):
            logger.warning("setretail-rag HTTP %s", r.status_code)
            return []
        raw_results = (r.json() or {}).get("results") or []
    except Exception as e:
        logger.warning("setretail-rag error: %s", e)
        return []
    out: List[Dict[str, Any]] = []
    for item in raw_results[:top_k]:
        if not isinstance(item, dict):
            continue
        meta = item.get("meta") if isinstance(item.get("meta"), dict) else {}
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        out.append({
            "title": str(item.get("title") or meta.get("title") or "Документация SetRetail10").strip(),
            "path": str(item.get("path") or meta.get("path") or "").strip(),
            "url": str(item.get("url") or meta.get("url") or "").strip(),
            "text": text[:1500],
            "score": float(item.get("score") or 0.0),
        })
    return out


def _rerank_candidates_with_llm(
    llm: Any,
    *,
    title: str,
    description: str,
    category: str,
    kb_cands: List[Dict[str, Any]],
    lkb_cands: List[Dict[str, Any]],
    rag_cands: List[Dict[str, Any]],
) -> Optional[List[str]]:
    """Быстрый LLM-отбор релевантных источников из гибридного списка кандидатов.

    Возвращает:
      - список выбранных ID (например ['lkb:kassy-18'] или [] при отклонении всех);
      - None, если LLM не вернул поле 'selected' (мягкий fallback на лексический порядок).
    """
    items_txt: List[str] = []
    for a in kb_cands[:3]:
        prev = clean_html_text(a.get("answer") or "")[:180]
        items_txt.append(f"- kb:{a['id']} | [БЗ GLPI] {a.get('name', '')} — {prev}")
    for a in lkb_cands[:4]:
        prev = (a.get("short") or a.get("when_to_use") or "")[:180]
        items_txt.append(f"- lkb:{a['id']} | [kb_pilot: {a.get('section_name', '')}] {a.get('title', '')} — {prev}")
    for idx, d in enumerate(rag_cands[:3]):
        prev = (d.get("text") or "")[:180]
        items_txt.append(f"- rag:{idx} | [SetRetail10] {d.get('title', '')} — {prev}")

    if not items_txt:
        return []

    prompt = (
        "Ты отбираешь статьи базы знаний для решения заявки ИТ-поддержки.\n"
        f"Заявка: {title}\n"
        f"Категория: {category}\n"
        f"Описание: {description[:600]}\n\n"
        "Кандидаты:\n" + "\n".join(items_txt) + "\n\n"
        "Выбери до 2 ID кандидатов, которые ДЕЙСТВИТЕЛЬНО описывают решение этой проблемы.\n"
        "Если совпали только общие слова (например, «товар», «касса», «ошибка»), а суть статьи другая — "
        "НЕ выбирай её, верни пустой список.\n"
        'Ответь ТОЛЬКО валидным JSON: {"selected": ["id1", ...]}'
    )
    try:
        raw = llm.complete([{"role": "user", "content": prompt}])
        parsed = _extract_json(raw) or {}
    except Exception as e:
        logger.warning("rerank error: %s", e)
        return None
    if not isinstance(parsed, dict) or not isinstance(parsed.get("selected"), list):
        return None
    return [str(x).strip() for x in parsed["selected"] if str(x).strip()][:2]


def _build_synth_content(prompt_text: str, images: Optional[List[Dict[str, str]]]) -> Any:
    """Формирует text или multimodal content (если в заявке есть изображения)."""
    imgs = [img for img in (images or []) if img.get("b64")]
    if not imgs:
        return prompt_text
    content: List[Dict[str, Any]] = [{"type": "text", "text": prompt_text}]
    for img in imgs[:2]:
        mime = img.get("mime") or "image/png"
        content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{img['b64']}"}})
    return content


_DEFAULT_CLARIFY_CHECKLIST = (
    "1. Магазин и номер кассы/устройства.\n"
    "2. Текст или фото/скриншот ошибки.\n"
    "3. Что уже проверялось и контакт/AnyDesk при необходимости."
)


def _extract_clarify_gaps(
    llm: Any,
    *,
    title: str,
    description: str,
    followups: str,
    clarify_text: str,
    images: Optional[List[Dict[str, str]]] = None,
    entities_line: str = "",
    out_entities: Optional[Dict[str, str]] = None,
) -> Tuple[List[str], List[str]]:
    """Определяет по тексту, переписке и фото, что уже известно (known) и чего не хватает (missing)."""
    if not clarify_text.strip():
        return [], []
    parts = [f"Тема: {title}"]
    if entities_line:
        parts.append(f"Извлечённые реквизиты: {entities_line}")
    if description:
        parts.append(f"Описание: {description[:1200]}")
    if followups:
        parts.append(f"Переписка:\n{followups[:1000]}")
    parts.append(f"\nСписок необходимых уточнений:\n{clarify_text[:1000]}")
    prompt = (
        "Определи, какие данные уже есть в тексте заявки, переписке и на приложенных фото (`known`), "
        "а каких из списка уточнений действительно не хватает (`missing`).\n"
        "Если данные уже указаны в теме, описании, переписке или видны на фото (номер магазина, кассы, "
        "штрихкод, фото ошибки), обязательно включи их в `known` и НЕ включай в `missing`.\n"
        "Если на фото/скрине видны реквизиты (штрихкод, номер кассы, IP, имя терминала, магазин), укажи их в `entities`.\n"
        'Ответь ТОЛЬКО валидным JSON: {"known": ["..."], "missing": ["..."], '
        '"entities": {"store": "", "kassa": "", "terminal": "", "ip": "", "barcode": "", "anydesk": ""}}\n\n'
        + "\n".join(parts)
    )
    try:
        try:
            raw = llm.complete([{"role": "user", "content": _build_synth_content(prompt, images)}])
        except Exception:
            if not images:
                raise
            raw = llm.complete([{"role": "user", "content": prompt}])
        parsed = _extract_json(raw) or {}
    except Exception as e:
        logger.warning("clarify_gaps error: %s", e)
        return [], []
    if not isinstance(parsed, dict) or (
        not isinstance(parsed.get("known"), list) and not isinstance(parsed.get("missing"), list)
    ):
        return [], []
    if out_entities is not None and isinstance(parsed.get("entities"), dict):
        for k, v in parsed["entities"].items():
            if v and str(v).strip():
                out_entities[str(k)] = str(v).strip()
    known = [str(x).strip() for x in (parsed.get("known") or []) if str(x).strip()][:8]
    missing = [str(x).strip() for x in (parsed.get("missing") or []) if str(x).strip()][:6]
    return known, missing


def _synthesize_with_llm(
    llm: Any,
    *,
    ticket_id: int,
    title: str,
    description: str,
    followups: str,
    kb_hits: List[Dict[str, Any]],
    history_hits: List[Dict[str, Any]],
    rag_hits: Optional[List[Dict[str, Any]]] = None,
    local_kb_hits: Optional[List[Dict[str, Any]]] = None,
    local_kb_procs: Optional[List[Dict[str, str]]] = None,
    images: Optional[List[Dict[str, str]]] = None,
    is_kazakh: bool = False,
    ru_translation: str = "",
    known_info: Optional[List[str]] = None,
    missing_info: Optional[List[str]] = None,
    entities_line: str = "",
    dialog_stage: str = "initial",
) -> Dict[str, Any]:
    """Формирует пошаговые рекомендации, эскалацию и черновик ответа через LLM."""
    parts = [f"Заявка #{ticket_id}", f"Тема: {title}"]
    if entities_line:
        parts.append(f"Реквизиты заявки: {entities_line}")
    if ru_translation:
        parts.append(f"Перевод сути на русский: {ru_translation}")
    if description:
        parts.append(f"Описание: {description[:1500]}")
    if followups:
        parts.append(
            "Переписка по заявке (УЧТИ: шаги, которые специалист уже выполнил или описал в переписке, "
            f"НЕ повторяй — предлагай только СЛЕДУЮЩИЕ шаги и эскалацию):\n{followups[:1200]}"
        )

    if kb_hits:
        parts.append("\nСтатьи из Базы знаний GLPI:")
        for a in kb_hits:
            parts.append(f"- [БЗ #{a['id']}] {a['name']} ({a.get('category') or 'БЗ'}): {a['answer'][:1500]}")
    if local_kb_hits:
        parts.append("\nСтатьи из локальной базы знаний (черновик kb_pilot):")
        for a in local_kb_hits:
            sec = a.get("section_name") or a.get("section_slug") or "БЗ ИТ"
            chunks = [f"- [{a.get('id')}] {a.get('title')} (Раздел: {sec})"]
            if a.get("short"):
                chunks.append(f"  Коротко: {a['short'][:400]}")
            if a.get("clarify"):
                chunks.append(f"  Уточнить у пользователя:\n{a['clarify'][:700]}")
            if a.get("steps"):
                chunks.append(f"  Порядок действий:\n{a['steps'][:1400]}")
            if a.get("causes"):
                chunks.append(f"  Причины и решения:\n{a['causes'][:1000]}")
            if a.get("escalation"):
                chunks.append(f"  Эскалация:\n{a['escalation'][:500]}")
            if a.get("reply_template"):
                chunks.append(f"  Шаблон закрытия:\n{a['reply_template'][:500]}")
            parts.append("\n".join(chunks))
        if local_kb_procs:
            parts.append("\nСвязанные общие процедуры (П-NN):")
            for p in local_kb_procs[:4]:
                parts.append(f"- [{p['code']}] {p.get('title', '')}:\n{p['text'][:1000]}")
    if rag_hits and not kb_hits and not local_kb_hits:
        parts.append("\nФрагменты из документации SetRetail10:")
        for d in rag_hits:
            parts.append(f"- [{d['title']}] ({d.get('path') or 'SetRetail10'}): {d['text'][:1200]}")
    if history_hits and not kb_hits and not local_kb_hits and not rag_hits:
        parts.append("\nРешения из похожих закрытых заявок:")
        for h in history_hits:
            sol = f"Решение: {h['solution']}; " if h.get("solution") else ""
            fu = f"Переписка: {h['followups']}" if h.get("followups") else ""
            parts.append(f"- [Заявка #{h['id']}] {h['title']}: {sol}{fu}")
    if not kb_hits and not local_kb_hits and not rag_hits and not history_hits:
        parts.append("\nНи в БЗ, ни в документации SetRetail10, ни в похожих заявках готового решения не найдено.")
    if known_info:
        parts.append(
            "\nУже известно в заявке (НЕ запрашивай повторно у клиента): "
            + "; ".join(known_info)
        )
    if missing_info:
        parts.append(
            "\nНе хватает в заявке (уточни у клиента при необходимости): "
            + "; ".join(missing_info)
        )

    lang_rule = (
        "1. Заявка на казахском языке: шаги `steps` и блок `escalation` пиши строго на РУССКОМ языке (для специалиста), "
        "а `draft_reply` пиши вежливо на КАЗАХСКОМ языке (для клиента). "
        if is_kazakh
        else "1. Если в источниках есть конкретные шаги решения — сформулируй 1–4 чётких СЛЕДУЮЩИХ шага в `steps` "
        "(не повторяя то, что уже сделано в переписке) и вежливый готовый черновик ответа клиенту в `draft_reply` "
        "(на языке обращения: русском или казахском). "
    )
    prompt = (
        "Ты — ассистент специалиста ИТ-поддержки. Помоги специалисту быстро и качественно отработать заявку.\n"
        "Правила:\n"
        + lang_rule
        + "Не пересказывай старые ответы специалиста в прошедшем времени.\n"
        "2. Если на приложенном изображении видна ошибка/скриншот — обязательно учти это в шагах.\n"
        "3. Если в источнике указана эскалация — заполни `escalation`: куда передать (`group`) и что приложить (`attach`).\n"
        "4. Не выдумывай несуществующие шаги, пароли и команды. Если готового решения нет — поставь `has_solution`: false, "
        "`steps`: [], а в `draft_reply` напиши короткий вежливый шаблон уточняющих вопросов клиенту "
        "(например: номер кассы/IP, фото ошибки, AnyDesk).\n"
        + (
            "5. ЭТО ПОВТОРНЫЙ ОТВЕТ В ДИАЛОГЕ (специалист уже отвечал ранее): НЕ начинай `draft_reply` со "
            "«Здравствуйте!» / «Добрый день!» и НЕ задавай повторно вопросы, на которые клиент уже ответил.\n"
            if dialog_stage == "followup"
            else ""
        )
        + "Ответь ТОЛЬКО валидным JSON:\n"
        '{"has_solution": true|false, "steps": ["шаг 1", ...], '
        '"escalation": {"group": "<группа или пусто>", "attach": "<что приложить или пусто>"}, '
        '"draft_reply": "<готовый черновик ответа/уточнения клиенту>", '
        '"summary": "<кратко 1 строка для заметки в БЗ>"}\n\n'
        + "\n".join(parts)
    )
    try:
        raw = llm.complete([{"role": "user", "content": _build_synth_content(prompt, images)}])
    except Exception:
        if not images:
            raise
        raw = llm.complete([{"role": "user", "content": prompt}])
    parsed = _extract_json(raw) or {}
    steps = [str(s).strip() for s in (parsed.get("steps") or []) if str(s).strip()][:5]
    esc_raw = parsed.get("escalation") if isinstance(parsed.get("escalation"), dict) else {}
    esc_group = str(esc_raw.get("group") or "").strip()
    esc_attach = str(esc_raw.get("attach") or "").strip()
    escalation = {"group": esc_group, "attach": esc_attach} if (esc_group or esc_attach) else None
    return {
        "has_solution": bool(parsed.get("has_solution")) and bool(steps),
        "steps": steps,
        "escalation": escalation,
        "draft_reply": str(parsed.get("draft_reply") or "").strip(),
        "summary": str(parsed.get("summary") or "").strip(),
    }


_LKB_VEC_LOCK = threading.Lock()
_LKB_VEC_INDEX: Optional[VectorIndex] = None
_KB_VEC_INDEX = VectorIndex()
_SOLVED_RAG_LOCK = threading.Lock()
_SOLVED_RAG_INDEX: Optional[SolvedTicketsIndex] = None


def _get_solved_rag_index() -> SolvedTicketsIndex:
    global _SOLVED_RAG_INDEX
    with _SOLVED_RAG_LOCK:
        if _SOLVED_RAG_INDEX is None:
            base_dir = Path(LOCAL_KB_EMBED_CACHE).parent if LOCAL_KB_EMBED_CACHE else Path(__file__).resolve().parents[4] / "data"
            idx = SolvedTicketsIndex(
                vec_path=str(base_dir / "solved_embeddings.npz"),
                meta_path=str(base_dir / "solved_meta.json"),
            )
            idx.load()
            _SOLVED_RAG_INDEX = idx
        return _SOLVED_RAG_INDEX


def refresh_solved_rag_index(client: Any, limit: int = 200) -> Dict[str, Any]:
    embedder = _get_embedder()
    res = refresh_from_glpi(client, embedder, limit=limit)
    if not res.get("ok"):
        return res
    idx = _get_solved_rag_index()
    added = idx.sync_records(res.get("records") or [], embedder)
    idx.save()
    return {"ok": True, "indexed": added, "total": len(idx.meta)}


def calibrate_confidence(
    source: str,
    best_vec_score: Optional[float],
    reranked_count: int,
    has_solution: bool,
) -> Dict[str, str]:
    """Калибрует уверенность решения (high | medium | low) и подсказку для специалиста."""
    if not has_solution or source in ("none", "clarify"):
        return {
            "confidence_level": "low",
            "uncertain_hint": "Точной инструкции в БЗ не найдено — уточните детали или проверьте похожие заявки.",
        }
    if source in ("history", "solved_rag"):
        return {
            "confidence_level": "medium",
            "uncertain_hint": "Решение взято из прошлых заявок — проверьте шаги перед отправкой клиенту.",
        }
    if reranked_count > 0 and (best_vec_score is None or best_vec_score >= 0.45):
        return {"confidence_level": "high", "uncertain_hint": ""}
    if best_vec_score is not None and best_vec_score < 0.35 and reranked_count == 0:
        return {
            "confidence_level": "low",
            "uncertain_hint": "Точной инструкции в БЗ не найдено — уточните детали или проверьте похожие заявки.",
        }
    return {
        "confidence_level": "medium",
        "uncertain_hint": "Возможный вариант — проверьте шаги перед отправкой клиенту.",
    }


def detect_dialog_stage(followups: str, title: str = "", description: str = "") -> Dict[str, str]:
    """Определяет этап диалога (initial | followup) и язык последнего сообщения клиента (ru | kz)."""
    stage = "initial"
    last_client_msg = ""
    if followups:
        for line in followups.splitlines():
            s = line.strip()
            if s.startswith("[Специалист"):
                stage = "followup"
            elif s.startswith("[Клиент"):
                last_client_msg = s
    probe = last_client_msg or f"{title} {description}"
    lang = "kz" if has_kazakh(probe) else "ru"
    return {"stage": stage, "last_client_lang": lang}


def _get_embedder() -> OllamaEmbedder:
    return OllamaEmbedder(EMBED_URL, EMBED_MODEL, timeout=EMBED_TIMEOUT)


def _get_lkb_vec_index() -> VectorIndex:
    global _LKB_VEC_INDEX
    with _LKB_VEC_LOCK:
        if _LKB_VEC_INDEX is None:
            cache = LOCAL_KB_EMBED_CACHE or (
                str(os.path.join(os.path.dirname(LOCAL_KB_PATH), "kb_embeddings.npz")) if LOCAL_KB_PATH else ""
            )
            _LKB_VEC_INDEX = VectorIndex(cache_path=cache)
        return _LKB_VEC_INDEX


def warmup_local_kb_embeddings() -> None:
    """Фоновый прогрев векторов kb_pilot при старте сервиса."""
    mode = (LOCAL_KB_MODE or "off").strip().lower()
    if not EMBED_URL or not LOCAL_KB_PATH or mode not in ("fallback", "primary"):
        return
    emb = OllamaEmbedder(EMBED_URL, EMBED_MODEL, timeout=max(EMBED_TIMEOUT, 20.0))
    idx = load_local_kb(LOCAL_KB_PATH)
    arts = idx.get("articles") or []
    if not arts:
        return
    docs = [(str(a["id"]), article_embed_text(a)) for a in arts if a.get("id")]
    v_idx = _get_lkb_vec_index()
    v_idx.sync(docs, emb, batch_size=8)
    logger.info("прогрев векторов kb_pilot завершён (%d/%d статей)", len(v_idx._ids), len(docs))


def check_ticket_completeness(svc: Any, ticket_id: int) -> Dict[str, Any]:
    """Оценивает полноту данных в заявке до начала работы и готовит шаблон запроса недостающего."""
    tid = int(ticket_id)
    now = time.time()
    with _COMPLETENESS_LOCK:
        entry = _COMPLETENESS_CACHE.get(tid)
        if entry and (now - entry["ts"]) < SOLVE_TTL_SEC:
            return dict(entry["data"])

    with ThreadPoolExecutor(max_workers=3) as io_pool:
        fut_t = io_pool.submit(svc.client.get_ticket, tid)
        fut_fu = io_pool.submit(fetch_followups, svc.client, tid)
        fut_img = io_pool.submit(_safe_get_images, svc.client, tid)
        t = fut_t.result()
        if not t:
            return {"found": False, "error": "заявка не найдена", "status": 404}
        requester_id = t.get("users_id_recipient") or t.get("users_id_requester")
        followups = followups_to_text(fut_fu.result(), max_chars=1000, requester_id=requester_id)
        images = fut_img.result()

    title = clean_html_text(t.get("name"))
    description = clean_html_text(t.get("content"))
    location = str(t.get("locations_id") or "")
    entities = extract_ticket_entities(
        title=title, description=description, followups=followups, location=location,
    )
    entities_line = format_entities_line(entities)

    parts = [f"Заявка #{tid}", f"Тема: {title}"]
    if entities_line:
        parts.append(f"Извлечённые реквизиты: {entities_line}")
    if description:
        parts.append(f"Описание: {description[:1200]}")
    if followups:
        parts.append(f"Переписка:\n{followups[:1000]}")
    if images:
        parts.append(f"Приложено изображений: {len(images)} (см. вложения)")

    prompt = (
        "Ты — ассистент 1-й линии ИТ-поддержки. Оцени, достаточно ли данных в заявке (текст, переписка, фото), "
        "чтобы специалист сразу начал диагностику/выполнение, или не хватает критичных реквизитов "
        "(например: номера магазина, номера кассы/устройства, текста/фото ошибки, логина, штрихкода).\n"
        "Правила:\n"
        "1. Если данные уже есть в теме, описании, реквизитах, переписке или на фото — НЕ включай их в `missing`.\n"
        "2. Для типовых запросов без ошибки (например, доступ/сброс пароля, где логин и магазин указаны) ставь `complete: true`.\n"
        "3. Если чего-то критично не хватает — перечисли короткие пункты в `missing` (2–5 слов на пункт) "
        "и напиши вежливый короткий `draft_request` клиенту на языке обращения (русском или казахском).\n"
        'Ответь ТОЛЬКО валидным JSON: {"complete": true|false, "missing": ["..."], "draft_request": "..."}\n\n'
        + "\n".join(parts)
    )
    llm_active = getattr(svc, "llm_interactive", None) or svc.llm
    try:
        try:
            raw = llm_active.complete([{"role": "user", "content": _build_synth_content(prompt, images)}])
        except Exception:
            if not images:
                raise
            raw = llm_active.complete([{"role": "user", "content": prompt}])
        parsed = _extract_json(raw) or {}
    except Exception as e:
        logger.warning("completeness #%s: %s", tid, e)
        return {"found": True, "ticket_id": tid, "complete": True, "missing": [], "draft_request": ""}

    missing = [str(x).strip() for x in (parsed.get("missing") or []) if str(x).strip()][:5]
    complete = bool(parsed.get("complete")) if not missing else False
    draft = str(parsed.get("draft_request") or "").strip() if missing else ""
    out = {
        "found": True,
        "ticket_id": tid,
        "complete": complete,
        "missing": missing,
        "draft_request": draft,
    }
    with _COMPLETENESS_LOCK:
        _COMPLETENESS_CACHE[tid] = {"ts": time.time(), "data": dict(out)}
    return out


def search_all_kb(svc: Any, query: str, *, limit: int = 6) -> List[Dict[str, Any]]:
    """Быстрый поиск по процедурам П-NN, kb_pilot и штатной БЗ GLPI (без LLM)."""
    q = (query or "").strip()
    if len(q) < 2:
        return []
    ql = q.lower()
    results: List[Dict[str, Any]] = []

    lkb_index = load_local_kb(LOCAL_KB_PATH) if LOCAL_KB_PATH else {"articles": [], "procedures": {}}
    procs_map = lkb_index.get("procedures") or {}
    q_tokens = significant_tokens(q)

    # 1. Процедуры П-01..П-14
    for code, p in procs_map.items():
        if not isinstance(p, dict):
            continue
        ptitle = str(p.get("title") or "")
        ptext = str(p.get("text") or "")
        if code.lower() in ql or (q_tokens and len(q_tokens & significant_tokens(f"{code} {ptitle}")) >= 1):
            results.append({
                "type": "proc",
                "id": code,
                "title": f"{code}. {ptitle}",
                "section": "Общие процедуры",
                "snippet": ptext[:140].replace("\n", " "),
                "content": ptext,
                "reply_template": "",
                "url": "",
            })

    embedder = _get_embedder()
    q_vec = embedder.embed_one(q) if embedder.enabled else None

    # 2. Локальная БЗ kb_pilot
    arts = lkb_index.get("articles") or []
    if arts:
        lkb_vec_scores: Dict[str, float] = {}
        if q_vec is not None:
            v_idx = _get_lkb_vec_index()
            v_idx.sync([(str(a["id"]), article_embed_text(a)) for a in arts if a.get("id")], embedder)
            lkb_vec_scores = v_idx.score(q_vec)
        lkb_hits, _ = match_local_kb(
            q, "", "", lkb_index, top_k=4, vec_scores=lkb_vec_scores, embed_weight=EMBED_WEIGHT,
        )
        seen_lkb = {str(a["id"]) for a in lkb_hits}
        for a in arts:
            if len(lkb_hits) >= 4:
                break
            if str(a.get("id")) not in seen_lkb and ql in str(a.get("title") or "").lower():
                lkb_hits.append(a)
                seen_lkb.add(str(a["id"]))
        for a in lkb_hits:
            content_parts = []
            if a.get("short"):
                content_parts.append(f"Коротко: {a['short']}")
            if a.get("steps"):
                content_parts.append(f"Порядок действий:\n{a['steps']}")
            if a.get("escalation"):
                content_parts.append(f"Эскалация:\n{a['escalation']}")
            results.append({
                "type": "local_kb",
                "id": str(a.get("id") or ""),
                "title": str(a.get("title") or ""),
                "section": str(a.get("section_name") or "kb_pilot"),
                "snippet": str(a.get("short") or a.get("when_to_use") or "")[:140],
                "content": "\n\n".join(content_parts),
                "reply_template": str(a.get("reply_template") or "").strip(),
                "url": "",
            })

    # 3. Штатная БЗ GLPI
    kb_items = get_cached_kb(svc.client) if hasattr(svc, "client") else []
    if kb_items:
        kb_vec_scores: Dict[str, float] = {}
        if q_vec is not None:
            _KB_VEC_INDEX.sync(
                [(str(it["id"]), glpi_kb_embed_text(it)) for it in kb_items if it.get("id")],
                OllamaEmbedder(EMBED_URL, EMBED_MODEL, timeout=max(EMBED_TIMEOUT, 10.0)),
                batch_size=8,
            )
            kb_vec_scores = _KB_VEC_INDEX.score(q_vec)
        kb_hits = match_kb_articles(q, "", kb_items, top_k=3, vec_scores=kb_vec_scores, embed_weight=EMBED_WEIGHT)
        seen_kb = {str(it["id"]) for it in kb_hits}
        for it in kb_items:
            if len(kb_hits) >= 3:
                break
            if str(it.get("id")) not in seen_kb and ql in str(it.get("name") or "").lower():
                kb_hits.append(it)
                seen_kb.add(str(it["id"]))
        for it in kb_hits:
            ans = clean_html_text(str(it.get("answer") or ""))
            results.append({
                "type": "glpi_kb",
                "id": str(it.get("id") or ""),
                "title": str(it.get("name") or ""),
                "section": str(it.get("category") or "БЗ GLPI"),
                "snippet": ans[:140],
                "content": ans[:2500],
                "reply_template": "",
                "url": f"/front/knowbaseitem.form.php?id={it.get('id')}",
            })

    return results[:limit]


def collect_mentioned_procedures(
    steps: List[str],
    draft_reply: str,
    procedures_map: Dict[str, Any],
) -> List[Dict[str, str]]:
    """Возвращает упомянутые в шагах/черновике процедуры П-NN из kb_index.json."""
    if not procedures_map:
        return []
    blob = "\n".join(list(steps or []) + [draft_reply or ""])
    seen: set[str] = set()
    out: List[Dict[str, str]] = []
    for m in re.finditer(r"\bП-(\d{2})\b", blob):
        code = f"П-{m.group(1)}"
        if code in seen:
            continue
        proc = procedures_map.get(code)
        if isinstance(proc, dict) and proc.get("text"):
            seen.add(code)
            out.append({
                "code": code,
                "title": str(proc.get("title") or code),
                "text": str(proc.get("text") or ""),
            })
    return out


def build_escalation_note(
    *,
    ticket_id: int,
    title: str,
    escalation: Optional[Dict[str, Any]],
    entities_line: str = "",
    steps: Optional[List[str]] = None,
) -> str:
    """Формирует структурированную заметку для передачи на 2-ю линию (без лишнего вызова LLM)."""
    if not isinstance(escalation, dict):
        return ""
    group = str(escalation.get("group") or "2-я линия").strip()
    attach = str(escalation.get("attach") or "").strip()
    lines = [
        f"Куда: {group}",
        f"Заявка: #{int(ticket_id)} — {title}".strip(),
    ]
    if entities_line:
        lines.append(f"Реквизиты: {entities_line}")
    if steps:
        lines.append("Что проверено / шаги 1-й линии:")
        for st in steps[:5]:
            lines.append(f"- {st}")
    if attach:
        lines.append(f"Приложено: {attach}")
    return "\n".join(lines)


def _safe_get_images(client: Any, ticket_id: int) -> List[Dict[str, str]]:
    if not hasattr(client, "get_ticket_images"):
        return []
    try:
        return client.get_ticket_images(int(ticket_id), max_images=2) or []
    except Exception as e:
        logger.warning("solve images #%s: %s", ticket_id, e)
        return []


def suggest_solution(svc: Any, ticket_id: int) -> Dict[str, Any]:
    """Подбирает рекомендации по решению заявки: гибридный подбор + rerank -> history -> TG-алерт."""
    cached = get_cached_solve(int(ticket_id))
    if cached and cached.get("found"):
        return cached
    with ThreadPoolExecutor(max_workers=4) as io_pool:
        fut_t = io_pool.submit(svc.client.get_ticket, int(ticket_id))
        fut_fu = io_pool.submit(fetch_followups, svc.client, int(ticket_id))
        fut_kb = io_pool.submit(get_cached_kb, svc.client)
        fut_img = io_pool.submit(_safe_get_images, svc.client, int(ticket_id))
        t = fut_t.result()
        if not t:
            return {"found": False, "error": "заявка не найдена", "status": 404}
        requester_id = t.get("users_id_recipient") or t.get("users_id_requester")
        followups = followups_to_text(fut_fu.result(), max_chars=1200, requester_id=requester_id)
        kb_items = fut_kb.result()
        images = fut_img.result()
    title = clean_html_text(t.get("name"))
    description = clean_html_text(t.get("content"))
    category = str(t.get("itilcategories_id") or "").strip()

    llm_active = getattr(svc, "llm_interactive", None) or svc.llm
    mode = (LOCAL_KB_MODE or "off").strip().lower()
    use_local = bool(LOCAL_KB_PATH) and mode in ("fallback", "primary")

    is_kz = has_kazakh(f"{title} {description}")
    ru_trans = translate_kz_to_ru(llm_active, title, description) if is_kz else ""
    err_hits = match_error_codes(f"{title} {description} {followups}", limit=2)
    err_queries = " ".join(str(e.get("kb_query") or "") for e in err_hits if e.get("kb_query")).strip()
    search_title = f"{title} {ru_trans}".strip() if ru_trans else title
    search_desc = " ".join(p for p in (description, ru_trans, err_queries) if p).strip()

    embedder = _get_embedder()
    q_vec = embedder.embed_one(f"{search_title}\n{search_desc[:800]}") if embedder.enabled else None

    kb_vec_scores: Dict[str, float] = {}
    if q_vec is not None and kb_items:
        _KB_VEC_INDEX.sync(
            [(str(it["id"]), glpi_kb_embed_text(it)) for it in kb_items if it.get("id")],
            OllamaEmbedder(EMBED_URL, EMBED_MODEL, timeout=max(EMBED_TIMEOUT, 10.0)),
            batch_size=8,
        )
        kb_vec_scores = _KB_VEC_INDEX.score(q_vec)

    kb_cands = match_kb_articles(
        search_title, search_desc, kb_items, top_k=3, vec_scores=kb_vec_scores, embed_weight=EMBED_WEIGHT,
    )
    lkb_cands: List[Dict[str, Any]] = []
    lkb_index: Dict[str, Any] = {"articles": [], "procedures": {}}
    lkb_vec_scores: Dict[str, float] = {}
    if use_local:
        lkb_index = load_local_kb(LOCAL_KB_PATH)
        if q_vec is not None and lkb_index.get("articles"):
            v_idx = _get_lkb_vec_index()
            v_idx.sync(
                [(str(a["id"]), article_embed_text(a)) for a in lkb_index["articles"] if a.get("id")],
                embedder,
            )
            lkb_vec_scores = v_idx.score(q_vec)
        lkb_cands, _ = match_local_kb(
            search_title, search_desc, category, lkb_index, top_k=4,
            vec_scores=lkb_vec_scores, embed_weight=EMBED_WEIGHT,
        )
    rag_cands: List[Dict[str, Any]] = []
    if _is_setretail_ticket(search_title, search_desc, category):
        rag_cands = query_setretail_rag(f"{search_title} {search_desc}", top_k=3)

    kb_hits: List[Dict[str, Any]] = []
    local_kb_hits: List[Dict[str, Any]] = []
    local_kb_procs: List[Dict[str, str]] = []
    rag_hits: List[Dict[str, Any]] = []
    history_hits: List[Dict[str, Any]] = []
    source = "none"

    reranked_count = 0
    if kb_cands or lkb_cands or rag_cands:
        selected = _rerank_candidates_with_llm(
            llm_active,
            title=search_title,
            description=search_desc,
            category=category,
            kb_cands=kb_cands,
            lkb_cands=lkb_cands,
            rag_cands=rag_cands,
        )
        if selected is not None:
            sel_set = set(selected)
            reranked_count = len(sel_set)
            kb_hits = [a for a in kb_cands if f"kb:{a['id']}" in sel_set]
            local_kb_hits = [a for a in lkb_cands if f"lkb:{a['id']}" in sel_set]
            rag_hits = [d for idx, d in enumerate(rag_cands) if f"rag:{idx}" in sel_set]
            if kb_hits:
                source = "kb"
            elif local_kb_hits:
                source = "local_kb"
            elif rag_hits:
                source = "setretail_rag"
        else:
            # Мягкий fallback на лексический порядок при отсутствии/сбое rerank
            if mode == "primary" and lkb_cands:
                local_kb_hits = lkb_cands[:2]
                source = "local_kb"
            elif kb_cands:
                kb_hits = kb_cands[:2]
                source = "kb"
            elif use_local and lkb_cands:
                local_kb_hits = lkb_cands[:2]
                source = "local_kb"
            elif rag_cands:
                rag_hits = rag_cands[:4]
                source = "setretail_rag"

    if local_kb_hits:
        procs_map = lkb_index.get("procedures") or {}
        seen_p: set[str] = set()
        for a in local_kb_hits:
            for code in a.get("procedures") or []:
                if code not in seen_p and isinstance(procs_map.get(code), dict):
                    seen_p.add(code)
                    local_kb_procs.append(procs_map[code])

    if not kb_hits and not local_kb_hits and not rag_hits:
        solved_hits = _get_solved_rag_index().search(q_vec, top_k=3, min_score=0.45) if q_vec is not None else []
        if solved_hits:
            history_hits = solved_hits
            source = "solved_rag"
        else:
            history_hits = _collect_similar_solutions(
                svc, ticket_id=int(ticket_id), title=search_title, description=search_desc,
            )
            if history_hits:
                source = "history"

    entities = extract_ticket_entities(
        title=title,
        description=description,
        followups=followups,
        location=str(t.get("locations_id") or ""),
    )
    entities_line = format_entities_line(entities)

    clarify_text = "\n".join(
        str(a.get("clarify") or "").strip() for a in local_kb_hits if a.get("clarify")
    ).strip()
    known_info: List[str] = []
    missing_info: List[str] = []
    photo_entities: Dict[str, str] = {}
    if clarify_text or not (kb_hits or local_kb_hits or rag_hits):
        known_info, missing_info = _extract_clarify_gaps(
            llm_active,
            title=title,
            description=description,
            followups=followups,
            clarify_text=clarify_text or _DEFAULT_CLARIFY_CHECKLIST,
            images=images,
            entities_line=entities_line,
            out_entities=photo_entities,
        )
    entities = merge_entities(entities, photo_entities)
    entities_line = format_entities_line(entities)

    dialog_info = detect_dialog_stage(followups, title=title, description=description)
    synth_is_kz = is_kz or (dialog_info["last_client_lang"] == "kz")
    synth = _synthesize_with_llm(
        llm_active,
        ticket_id=int(ticket_id),
        title=title,
        description=description,
        followups=followups,
        kb_hits=kb_hits,
        history_hits=history_hits,
        rag_hits=rag_hits,
        local_kb_hits=local_kb_hits,
        local_kb_procs=local_kb_procs,
        images=images,
        is_kazakh=synth_is_kz,
        ru_translation=ru_trans,
        known_info=known_info,
        missing_info=missing_info,
        entities_line=entities_line,
        dialog_stage=dialog_info["stage"],
    )

    valid_procs = set((lkb_index.get("procedures") or {}).keys())
    valid_groups = set(lkb_index.get("escalation_groups") or [])
    guarded = validate_solution_facts(
        steps=synth["steps"],
        draft_reply=synth["draft_reply"],
        escalation=synth.get("escalation"),
        ticket_id=int(ticket_id),
        valid_procedures=valid_procs,
        valid_groups=valid_groups,
        allowed_ticket_ids={int(h["id"]) for h in history_hits if h.get("id")},
        allowed_kb_ids={int(a["id"]) for a in kb_hits if a.get("id")},
    )
    if guarded["warnings"]:
        logger.warning("guard #%s: %s", ticket_id, guarded["warnings"])
        try:
            storage.log_event(svc.db_path, int(ticket_id), "solve_guard_warning", {"warnings": guarded["warnings"]})
        except Exception as e:
            logger.warning("guard log_event #%s: %s", ticket_id, e)

    if not kb_hits:
        _notify_kb_gap(
            svc.db_path,
            ticket_id=int(ticket_id),
            title=title,
            category=category,
            summary=synth.get("summary") or "",
            steps=guarded["steps"],
            local_kb_hits=local_kb_hits,
        )

    esc_out = guarded["escalation"]
    if isinstance(esc_out, dict):
        esc_out["note"] = build_escalation_note(
            ticket_id=int(ticket_id),
            title=title,
            escalation=esc_out,
            entities_line=entities_line,
            steps=guarded["steps"],
        )

    mentioned_procs = collect_mentioned_procedures(
        guarded["steps"], guarded["draft_reply"], lkb_index.get("procedures") or {},
    )

    best_vec_score: Optional[float] = None
    if lkb_vec_scores:
        best_vec_score = max(lkb_vec_scores.values())
    elif kb_vec_scores:
        best_vec_score = max(kb_vec_scores.values())
    calib = calibrate_confidence(
        source=source,
        best_vec_score=best_vec_score,
        reranked_count=reranked_count,
        has_solution=bool(synth["has_solution"]) and bool(guarded["steps"]),
    )
    final_steps = guarded["steps"]
    final_has_solution = bool(synth["has_solution"]) and bool(final_steps)
    final_source = source
    if calib["confidence_level"] == "low" and source not in ("history", "solved_rag"):
        final_steps = []
        final_has_solution = False
        final_source = "clarify"

    out = {
        "found": True,
        "ticket_id": int(ticket_id),
        "source": final_source,
        "has_solution": final_has_solution,
        "confidence_level": calib["confidence_level"],
        "uncertain_hint": calib["uncertain_hint"],
        "dialog_stage": dialog_info["stage"],
        "steps": final_steps,
        "procedures": mentioned_procs,
        "entities": {k: v for k, v in entities.items() if v},
        "missing_info": missing_info,
        "escalation": esc_out,
        "guard_warnings": guarded["warnings"],
        "draft_reply": guarded["draft_reply"],
        "kb_articles": [
            {"id": a["id"], "title": a["name"], "category": a.get("category") or ""}
            for a in kb_hits
        ],
        "local_kb_articles": [
            {
                "id": a["id"],
                "title": a["title"],
                "section": a.get("section_name") or "",
                "status": "draft",
            }
            for a in local_kb_hits
        ],
        "rag_docs": [
            {"title": d["title"], "url": d.get("url") or "", "path": d.get("path") or ""}
            for d in rag_hits
        ],
        "similar_tickets": [
            {"id": h["id"], "title": h["title"], "category": h.get("category") or ""}
            for h in history_hits
        ],
    }
    with _SOLVE_LOCK:
        _SOLVE_CACHE[int(ticket_id)] = {"ts": time.time(), "data": dict(out)}
    return out
