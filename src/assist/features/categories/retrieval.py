"""Подбор похожих примеров для few-shot: лексика RU/KZ, Dice, бонусы.

Порт category_retrieval.py. Эмбеддинги выключены (проверено: прироста топ-1 не дают);
параметр embedder сохранён для совместимости сигнатуры.
"""
from __future__ import annotations

import os
import re
from functools import lru_cache
from typing import Any, Dict, List, Optional

from assist.text import clean_html_text  # noqa: F401

from .taxonomy import SEPARATOR

_TOKEN_RE = re.compile(r"[^\W\d_]+|\d+", re.UNICODE)

_DOMAIN_SYNONYMS = {
    "ккм": "касс", "касса": "касс", "кассы": "касс", "кассовый": "касс",
    "кассового": "касс", "кассовых": "касс", "пос": "pos",
    "весы": "вес", "весовое": "вес", "весового": "вес", "весовых": "вес",
    "мфу": "принтер", "турникет": "скуд", "биометрия": "скуд",
    "алақан": "kaspi", "алакан": "kaspi", "alaqan": "kaspi",
}

_RU_SUFFIXES = (
    "ами", "ями", "ого", "его", "ому", "ему", "ыми", "ими",
    "ать", "ять", "ить", "ий", "ый", "ая", "яя", "ое", "ее",
    "ые", "ие", "ов", "ев", "ей", "ам", "ям", "ах", "ях",
    "ом", "ем", "ой", "ую", "юю", "а", "я", "о", "е", "у", "ю", "ы", "и",
)


def _normalize_token(w: str) -> str:
    if w in _DOMAIN_SYNONYMS:
        return _DOMAIN_SYNONYMS[w]
    if len(w) >= 5 and any("а" <= c <= "я" or c == "ё" for c in w):
        for suf in _RU_SUFFIXES:
            if w.endswith(suf) and len(w) - len(suf) >= 4:
                return w[:-len(suf)]
    return w

STOPWORDS = {
    "в", "и", "на", "не", "что", "это", "как", "по", "с", "у", "к", "из", "за",
    "от", "о", "об", "до", "для", "при", "или", "а", "но", "же", "бы", "то",
    "где", "его", "её", "их", "все", "уже", "только", "можно", "нужно", "надо",
    "работы", "работа", "заявка", "заявки", "проблема", "проблемы", "вопрос",
    "пожалуйста", "очень", "есть", "было", "будет", "нет", "прошу",
    "almaty", "астане", "мен", "бар", "жок", "емес", "сен", "жоқ", "ал",
    "bolat", "de", "kaldy", "kejiretin", "otir", "ekende",
}


def tokenize(text: str) -> List[str]:
    if not text:
        return []
    return _TOKEN_RE.findall(text.lower())


@lru_cache(maxsize=8192)
def _significant_tokens_cached(text: str) -> frozenset:
    return frozenset(_normalize_token(t) for t in tokenize(text) if len(t) > 1 and t not in STOPWORDS)


def significant_tokens(text: str) -> set:
    """Токенизация+фильтр стоп-слов, с кэшем по тексту: кандидаты пула — один и
    тот же текст на каждом из множества запросов между обновлениями пула
    (раз в 12ч), пересчитывать регэксп+фильтр заново на каждый suggest() незачем."""
    return set(_significant_tokens_cached(text or ""))


def dice_coefficient(a: set, b: set) -> float:
    if not a or not b:
        return 0.0
    return 2.0 * len(a & b) / (len(a) + len(b))


def _query_text(ctx) -> str:
    return " ".join([getattr(ctx, "title", "") or "", getattr(ctx, "description", "") or "",
                     getattr(ctx, "location", "") or ""])


def query_text(ctx) -> str:
    return _query_text(ctx)


def _candidate_text(rec: Dict[str, Any]) -> str:
    return " ".join([
        str(rec.get("title") or ""),
        str(rec.get("description") or ""),
        str(rec.get("location") or ""),
    ])


class PoolIndex:
    """Инвертированный индекс пула для быстрого подбора few-shot (без эмбеддера).

    Результат `score()` совпадает с `score_examples()` (те же записи, те же скоры, тот же
    порядок): вне кандидатов остаются только записи, у которых скор заведомо ≤ 0 — без общих
    слов с запросом, не из той же локации и не коррекции.
    """

    def __init__(self, pool: List[Dict[str, Any]]):
        self.pool = pool
        self.tokens: List[frozenset] = []
        self.postings: Dict[str, List[int]] = {}
        self.loc_postings: Dict[str, List[int]] = {}
        self.corr_idx: List[int] = []
        self.empty: set = set()
        for i, rec in enumerate(pool):
            toks = frozenset(
                _normalize_token(t) for t in tokenize(_candidate_text(rec))
                if len(t) > 1 and t not in STOPWORDS
            )
            self.tokens.append(toks)
            for t in toks:
                self.postings.setdefault(t, []).append(i)
            loc = str(rec.get("location") or "").strip().casefold()
            if loc:
                self.loc_postings.setdefault(loc, []).append(i)
            if str(rec.get("source") or "") == "correction":
                self.corr_idx.append(i)
            if not str(rec.get("title") or "").strip() and not str(rec.get("description") or "").strip():
                self.empty.add(i)

    def __len__(self) -> int:
        return len(self.pool)

    def score(
        self,
        query: str,
        query_location: str = "",
        same_store_boost: float = 0.3,
        corrected_boost: float = 0.5,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Ранжированный список; `limit` — отдать только топ-N (словари копируются лишь для них)."""
        q_tokens = significant_tokens(query)
        q_loc = (query_location or "").strip().casefold()
        cand: set = set(self.corr_idx)
        for t in q_tokens:
            cand.update(self.postings.get(t, ()))
        if q_loc:
            cand.update(self.loc_postings.get(q_loc, ()))
        cand -= self.empty
        scored: List[tuple] = []
        for i in sorted(cand):  # порядок исходного пула → одинаковый порядок при равных скорах
            rec = self.pool[i]
            is_corr = str(rec.get("source") or "") == "correction"
            s = dice_coefficient(q_tokens, self.tokens[i])
            if q_loc:
                cand_loc = str(rec.get("location") or "").strip().casefold()
                if cand_loc and cand_loc == q_loc:
                    s += same_store_boost
            if is_corr:
                s += corrected_boost
            cat_str = str(rec.get("category") or "")
            if not is_corr and (SEPARATOR not in cat_str or "прочее" in cat_str.casefold()):
                s -= 0.03
            if s > 0 or is_corr:
                scored.append((s, i))
        scored.sort(key=lambda p: p[0], reverse=True)  # стабильно: равные скоры — в порядке пула
        if limit is not None:
            scored = scored[:limit]
        out: List[Dict[str, Any]] = []
        for s, i in scored:
            sc = dict(self.pool[i])
            sc["_score"] = s
            out.append(sc)
        return out


def score_examples(
    pool: List[Dict[str, Any]],
    query: str,
    query_location: str = "",
    same_store_boost: float = 0.3,
    corrected_boost: float = 0.5,
    embedder: Optional[Any] = None,
    w_emb: float = 0.6,
    w_lex: float = 0.4,
    index: Optional[PoolIndex] = None,
    limit: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Ранжирует пул по близости к `query`; коррекции получают буст и всегда в топе.

    С `index` (построенным по этому же пулу) и без эмбеддера — быстрый путь через индекс.
    """
    if index is not None and not callable(getattr(embedder, "similarity_text", None)):
        return index.score(query, query_location, same_store_boost, corrected_boost, limit=limit)
    q_tokens = significant_tokens(query)
    q_loc = (query_location or "").strip().casefold()

    emb_scores = None
    similar_text = getattr(embedder, "similarity_text", None)
    if callable(similar_text):
        try:
            emb_list: Any = similar_text(query)
            if emb_list and len(list(emb_list)) == len(pool):
                emb_scores = list(emb_list)
        except Exception:
            emb_scores = None
    emb_by_id: Dict[int, float] = {}
    if emb_scores:
        emb_by_id = {int(rec.get("id") or 0): s for rec, s in zip(pool, emb_scores)}

    scored: List[Dict[str, Any]] = []
    for rec in pool:
        if not str(rec.get("title") or "").strip() and not str(rec.get("description") or "").strip():
            continue
        is_corr = str(rec.get("source") or "") == "correction"
        s_lex = dice_coefficient(q_tokens, significant_tokens(_candidate_text(rec)))
        s = s_lex
        if q_loc:
            cand_loc = str(rec.get("location") or "").strip().casefold()
            if cand_loc and cand_loc == q_loc:
                rec = dict(rec)
                s += same_store_boost
        emb = emb_by_id.get(int(rec.get("id") or 0)) if emb_by_id else None
        if is_corr:
            rec = dict(rec)
            s += corrected_boost
        if emb is not None:
            rec = dict(rec)
            rec["_emb_score"] = emb
            loc_boost = same_store_boost if q_loc and str(rec.get("location") or "").strip().casefold() == q_loc else 0
            corr_boost = corrected_boost if is_corr else 0
            s = w_emb * emb + w_lex * s_lex + loc_boost + corr_boost
        # Мягкий тай-брейкер: при равном скоре листовые категории выше общих/«Прочее»
        cat_str = str(rec.get("category") or "")
        if not is_corr and (SEPARATOR not in cat_str or "прочее" in cat_str.casefold()):
            s -= 0.03
        if s > 0 or is_corr or (emb is not None and emb > 0):
            sc = dict(rec)
            sc["_score"] = s
            scored.append(sc)
    scored.sort(key=lambda r: r["_score"], reverse=True)
    return scored


def _text_key(rec: Dict[str, Any]) -> tuple:
    return (" ".join(str(rec.get("title") or "").casefold().split()),
            " ".join(str(rec.get("description") or "").casefold().split()))


def fewshot_diverse_enabled() -> bool:
    return os.getenv("CATEGORY_FEWSHOT_DIVERSE", "").strip() in ("1", "true", "True", "yes")


def _pick_diverse(candidates: List[Dict[str, Any]], k: int, max_per_category: int = 2) -> List[Dict[str, Any]]:
    """Top-k без дублей текста и не более max_per_category примеров одной категории,
    пока есть другие кандидаты со скором ≥ 0.5×top (коррекции из лимита исключены)."""
    if not candidates:
        return []
    top = float(candidates[0].get("_score") or 0.0)
    picked: List[Dict[str, Any]] = []
    seen_text: set = set()
    per_cat: Dict[str, int] = {}
    used: set = set()
    for pass_no in (1, 2):
        for n, cand in enumerate(candidates):
            if len(picked) >= k:
                break
            if n in used:
                continue
            tk = _text_key(cand)
            if tk in seen_text and any(tk):
                continue
            cat = str(cand.get("category") or "").strip()
            is_corr = str(cand.get("source") or "") == "correction"
            if pass_no == 1:
                if float(cand.get("_score") or 0.0) < 0.5 * top:
                    continue
                if not is_corr and per_cat.get(cat, 0) >= max_per_category:
                    continue
            picked.append(cand)
            used.add(n)
            seen_text.add(tk)
            per_cat[cat] = per_cat.get(cat, 0) + 1
    picked.sort(key=lambda r: r.get("_score", 0.0), reverse=True)  # стабильно
    return picked


def build_examples(
    pool: List[Dict[str, Any]],
    ctx,
    k: int = 4,
    same_store_boost: float = 0.3,
    corrected_boost: float = 0.5,
    embedder: Optional[Any] = None,
    w_emb: float = 0.6,
    w_lex: float = 0.4,
    with_negative: bool = False,
    index: Optional[PoolIndex] = None,
    diverse: Optional[bool] = None,
) -> List[Dict[str, Any]]:
    """Топ-k похожих примеров из пула (с опциональным негативным примером)."""
    if not pool:
        return []
    use_diverse = fewshot_diverse_enabled() if diverse is None else bool(diverse)
    candidates = score_examples(
        pool, _query_text(ctx), getattr(ctx, "location", "") or "",
        same_store_boost, corrected_boost, embedder=embedder, w_emb=w_emb, w_lex=w_lex,
        index=index, limit=None if (with_negative or use_diverse) else k,
    )
    examples = _pick_diverse(candidates, k) if use_diverse else candidates[:k]
    if with_negative and len(candidates) > k:
        main_cat = str(examples[0].get("category") or "").strip() if examples else ""
        for cand in candidates[k:]:
            ccat = str(cand.get("category") or "").strip()
            if ccat and ccat != main_cat:
                neg = dict(cand)
                neg["not_category"] = main_cat
                examples.append(neg)
                break
    return examples
