"""Локальный индекс базы знаний kb_pilot (kb_index.json) для «💡 Как решить»."""
from __future__ import annotations

import json
import logging
import os
import threading
from typing import Any, Dict, List, Tuple

from .retrieval import significant_tokens

logger = logging.getLogger("assist.categories.local_kb")

_LKB_LOCK = threading.Lock()
_LKB_CACHE: Dict[str, Any] = {
    "path": "", "mtime": 0.0, "data": {"articles": [], "procedures": {}, "escalation_groups": []},
}


def clear_local_kb_cache() -> None:
    """Сбрасывает кэш локального индекса БЗ (для тестов)."""
    with _LKB_LOCK:
        _LKB_CACHE["path"] = ""
        _LKB_CACHE["mtime"] = 0.0
        _LKB_CACHE["data"] = {"articles": [], "procedures": {}, "escalation_groups": []}


def load_local_kb(path: str) -> Dict[str, Any]:
    """Загружает kb_index.json с кэшированием по mtime; при ошибке возвращает пустой индекс."""
    empty: Dict[str, Any] = {"articles": [], "procedures": {}, "escalation_groups": []}
    clean_path = (path or "").strip()
    if not clean_path or not os.path.exists(clean_path):
        return empty
    try:
        mtime = os.path.getmtime(clean_path)
    except OSError:
        return empty

    with _LKB_LOCK:
        if _LKB_CACHE["path"] == clean_path and _LKB_CACHE["mtime"] == mtime:
            return _LKB_CACHE["data"]

    try:
        with open(clean_path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            return empty
        data = {
            "articles": raw.get("articles") if isinstance(raw.get("articles"), list) else [],
            "procedures": raw.get("procedures") if isinstance(raw.get("procedures"), dict) else {},
            "escalation_groups": raw.get("escalation_groups") if isinstance(raw.get("escalation_groups"), list) else [],
        }
    except Exception as e:
        logger.warning("load_local_kb(%s): %s", clean_path, e)
        return empty

    with _LKB_LOCK:
        _LKB_CACHE["path"] = clean_path
        _LKB_CACHE["mtime"] = mtime
        _LKB_CACHE["data"] = data
    return data


def match_local_kb(
    title: str,
    description: str,
    category: str,
    index: Dict[str, Any],
    *,
    top_k: int = 2,
    vec_scores: Optional[Dict[str, float]] = None,
    embed_weight: float = 0.7,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, str]]]:
    """Подбирает топ-K релевантных статей из kb_index.json и связанные процедуры П-NN."""
    articles = index.get("articles") or []
    procedures_map = index.get("procedures") or {}
    q_tokens = significant_tokens(f"{title} {description}")
    has_vecs = bool(vec_scores)
    if (not q_tokens and not has_vecs) or not articles:
        return [], []

    cat_tokens = significant_tokens(category or "")
    scored: List[Tuple[float, Dict[str, Any]]] = []
    w = max(0.0, min(1.0, float(embed_weight)))

    for art in articles:
        art_id = str(art.get("id") or "")
        v_score = float(vec_scores.get(art_id, 0.0)) if vec_scores else 0.0

        art_title = str(art.get("title") or "")
        when = str(art.get("when_to_use") or "")
        short = str(art.get("short") or "")
        steps = str(art.get("steps") or "")
        causes = str(art.get("causes") or "")

        title_toks = significant_tokens(art_title)
        lead_toks = significant_tokens(f"{art_title} {short} {when}")
        body_toks = lead_toks | significant_tokens(f"{steps} {causes}")

        lex_score = 0.0
        if q_tokens and body_toks:
            overlap_title = len(q_tokens & title_toks)
            overlap_lead = len(q_tokens & lead_toks)
            overlap_body = len(q_tokens & body_toks)

            title_cov = overlap_title / max(1, min(len(title_toks), 6))
            lead_cov = overlap_lead / max(1, min(len(q_tokens), 8))
            body_cov = overlap_body / max(1, min(len(q_tokens), 10))
            if (overlap_body >= 2 or overlap_title >= 1) and (overlap_body >= 2 or title_cov >= 0.35):
                lex_score = 0.45 * title_cov + 0.35 * lead_cov + 0.20 * body_cov

        if lex_score == 0.0 and v_score < 0.40:
            continue

        score = (w * v_score + (1.0 - w) * lex_score) if has_vecs else lex_score

        if cat_tokens:
            art_cat_toks = significant_tokens(
                f"{art.get('section_name') or ''} {' '.join(art.get('glpi_categories') or [])}"
            )
            if cat_tokens & art_cat_toks:
                score *= 1.20

        if score >= 0.22 or v_score >= 0.45:
            scored.append((score, art))

    scored.sort(key=lambda x: x[0], reverse=True)
    hits = [art for _, art in scored[:top_k]]

    seen_procs: set[str] = set()
    procs: List[Dict[str, str]] = []
    for art in hits:
        for code in art.get("procedures") or []:
            if code in seen_procs:
                continue
            proc = procedures_map.get(code)
            if isinstance(proc, dict) and proc.get("text"):
                seen_procs.add(code)
                procs.append(proc)

    return hits, procs
