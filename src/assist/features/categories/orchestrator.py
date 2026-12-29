"""Оркестратор: контекст → (few-shot) → LLM → парсер.

Порт category_orchestrator.py (predict_single). Все зависимости (LLM, пул)
передаются параметрами — ядро тестируется без сети.
"""
from __future__ import annotations

import logging
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Set

from assist.llm_client import LLMError

from .prompt import (
    Prediction,
    TicketContext,
    build_prediction_prompt,
    has_meaningful_context,
    parse_llm_response,
)

logger = logging.getLogger("assist.categories.orchestrator")

NO_PARSE_ERROR = "ответ модели не содержит корректный JSON"
LOW_CONTEXT_REASON = "слишком мало информации в заявке для категоризации"
# Parse-ошибки — «ручная проверка», а не операционная ошибка.
SOFT_ERRORS = (NO_PARSE_ERROR, "категория вне закрытого списка")


def _build_content(ctx, category_list, examples, parent_categories, category_shortlist, images):
    """Промпт (или мультимодальный content) и итоговый список категорий — общий для одиночного и ансамбля."""
    if category_shortlist and isinstance(category_shortlist, (list, tuple, set)):
        category_list = list(category_shortlist)
    prompt = build_prediction_prompt(
        ctx, category_list, examples=examples, parent_categories=parent_categories
    )
    if images:
        prompt = (
            "К заявке приложены скриншоты/фото — внимательно изучи их "
            "(заголовок окна, название базы 1С, текст ошибки, фото оборудования) "
            "и используй эту информацию для точного выбора категории и типа.\n\n"
            + prompt
        )
        content: Any = [{"type": "text", "text": prompt}]
        for img in images:
            mime = img.get("mime") or "image/png"
            b64 = img.get("b64") or ""
            if b64:
                content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
    else:
        content = prompt
    return content, category_list


def predict_single(
    ctx: TicketContext,
    category_list: List[str],
    llm,
    threshold: float = 0.7,
    examples: Optional[List[Dict[str, Any]]] = None,
    parent_categories: Optional[Set[str]] = None,
    min_context_tokens: int = 2,
    category_shortlist: Optional[List[str]] = None,
    images: Optional[List[Dict[str, str]]] = None,
) -> Prediction:
    """Предсказание по тексту заявки (и опционально по приложенным изображениям)."""
    if not images and not has_meaningful_context(ctx, min_context_tokens):
        return Prediction(needs_review=True, reason=LOW_CONTEXT_REASON)
    content, category_list = _build_content(
        ctx, category_list, examples, parent_categories, category_shortlist, images)
    raw = llm.complete([{"role": "user", "content": content}])
    return parse_llm_response(raw, category_list, threshold, parent_categories=parent_categories)


ENSEMBLE_RULES = ("unanimous", "majority", "agreement_only")


def _vote_of(pred: Prediction) -> str:
    """Голос ответа: категория из закрытого списка, иначе пусто."""
    return pred.category if (pred.category and not pred.error) else ""


def tally_votes(votes: List[str], ok: List[bool]):
    """Итог голосования: (победившая категория, индексы согласных, доля согласных среди ответивших).

    Большинство голосов; при ничьей — голос основного вызова (индекс 0), иначе первый из лидеров.
    Используется и сервисом, и eval/calibrate.py (пересчёт правил офлайн)."""
    voter_idx = [i for i, f in enumerate(ok) if f]
    cnt = Counter(votes[i] for i in voter_idx if votes[i])
    top = max(cnt.values())
    tied = [c for c, k in cnt.items() if k == top]
    winner = votes[0] if votes[0] in tied else tied[0]
    agree_idx = [i for i in voter_idx if votes[i] == winner]
    return winner, agree_idx, len(agree_idx) / len(voter_idx)


def merge_alternatives(winner: str, votes: List[str], ok: List[bool], vote_alts: List[List[str]]) -> List[str]:
    """Остальные голоса (вес 2) и альтернативы ответов (вес 1) по убыванию упоминаний, без дублей, ≤3."""
    mentions: Counter = Counter()
    for i, f in enumerate(ok):
        if not f:
            continue
        if votes[i] and votes[i] != winner:
            mentions[votes[i]] += 2
        for a in vote_alts[i] or []:
            if a != winner:
                mentions[a] += 1
    return [c for c, _ in sorted(mentions.items(), key=lambda kv: -kv[1])][:3]


def ensemble_confidence(rule: str, agreement: float, agree_confs: List[float], main_conf: float,
                        unanimous: bool) -> float:
    """Итоговая confidence по правилу (см. docs/ACCURACY_STAGE3_TODO.md, 3.1)."""
    agg = sum(agree_confs) / len(agree_confs) if agree_confs else 0.0
    if rule == "agreement_only":
        return agreement
    if unanimous:  # unanimous и majority при полном согласии
        return agg if main_conf >= 0.7 else 0.5
    if rule == "majority":
        return agg * agreement
    return 0.5  # unanimous без полного согласия


def predict_ensemble(
    ctx: TicketContext,
    category_list: List[str],
    llm_main,
    samples: int = 2,
    sample_llm=None,
    sample_temp: float = 0.7,
    rule: str = "unanimous",
    threshold: float = 0.7,
    examples: Optional[List[Dict[str, Any]]] = None,
    parent_categories: Optional[Set[str]] = None,
    min_context_tokens: int = 2,
    category_shortlist: Optional[List[str]] = None,
    images: Optional[List[Dict[str, str]]] = None,
) -> Prediction:
    """Основной ответ (T=0) + `samples` выборок (T=sample_temp, параллельно, клиент sample_llm).

    Уверенность строится из согласия (rule). Выборка, которая упала или вернула не-JSON, не голосует;
    если не ответила ни одна — возвращается результат основного вызова как есть (ensemble=False).
    Упавший основной вызов поднимает исключение, как у predict_single.
    """
    if rule not in ENSEMBLE_RULES:
        raise ValueError(f"unknown ensemble rule: {rule}")
    if not images and not has_meaningful_context(ctx, min_context_tokens):
        return Prediction(needs_review=True, reason=LOW_CONTEXT_REASON)
    content, category_list = _build_content(
        ctx, category_list, examples, parent_categories, category_shortlist, images)
    messages = [{"role": "user", "content": content}]
    sample_llm = sample_llm or llm_main

    def call(role, client, temperature):
        t0 = time.monotonic()
        raw = client.complete(messages, temperature=temperature)
        u = {}
        try:
            u = client.last_usage  # thread-local: читаем в том же потоке
        except Exception:  # noqa: BLE001 — у поддельных клиентов может не быть
            u = {}
        stat = {"role": role, "seconds": round(time.monotonic() - t0, 2),
                "prompt_tokens": u.get("prompt_tokens"), "completion_tokens": u.get("completion_tokens")}
        return raw, stat

    n = max(0, int(samples))
    if n == 0:
        return predict_single(ctx, category_list, llm_main, threshold, examples, parent_categories,
                              min_context_tokens, None, images)
    with ThreadPoolExecutor(max_workers=n + 1) as ex:
        f_main = ex.submit(call, "main", llm_main, 0.0)
        f_samples = [ex.submit(call, f"sample{i + 1}", sample_llm, sample_temp) for i in range(n)]
        raw_main, stat_main = f_main.result()  # исключение основного вызова — наружу (как у predict_single)
        outs = []
        for i, f in enumerate(f_samples):
            try:
                outs.append(f.result())
            except Exception as e:  # noqa: BLE001 — упавшая выборка просто не голосует
                logger.warning("ensemble: выборка %s упала: %s", i + 1, e)
                outs.append(None)

    main = parse_llm_response(raw_main, category_list, threshold, parent_categories=parent_categories)
    stats = [{**stat_main, "ok": True}]
    preds = [main]                 # ответившие (основной первым)
    valts = [list(main.alternatives or [])]
    votes = [_vote_of(main)]
    confs = [main.confidence]
    for i, out in enumerate(outs):
        if out is None:
            stats.append({"role": f"sample{i + 1}", "ok": False})
            votes.append("")
            confs.append(0.0)
            valts.append([])
            continue
        raw, st = out
        p = parse_llm_response(raw, category_list, threshold, parent_categories=parent_categories)
        if p.error == NO_PARSE_ERROR:  # не-JSON = упала
            stats.append({**st, "ok": False})
            votes.append("")
            confs.append(0.0)
            valts.append([])
            continue
        stats.append({**st, "ok": True})
        preds.append(p)
        votes.append(_vote_of(p))
        confs.append(p.confidence)
        valts.append(list(p.alternatives or []))

    main.votes, main.vote_confs, main.call_stats, main.vote_alts = votes, confs, stats, valts
    main.voters = len(preds)
    if len(preds) == 1 or not votes[0]:
        # ни одна выборка не ответила, либо основной ответ невалиден — как до этапа (ничего не ухудшаем)
        main.ensemble = False
        main.agreement = 1.0 if votes[0] else 0.0
        return main

    voter_idx = [i for i, st in enumerate(stats) if st.get("ok")]
    winner, agree_idx, agreement = tally_votes(votes, [bool(st.get("ok")) for st in stats])
    n_voters = len(voter_idx)

    # базовый Prediction — от первого ответа с победившей категорией (основной, если он победил)
    pred_by_idx = dict(zip(voter_idx, preds))
    base = pred_by_idx[agree_idx[0]]
    alts = merge_alternatives(winner, votes, [bool(st.get("ok")) for st in stats], valts)

    unanimous = agreement == 1.0
    conf = ensemble_confidence(rule, agreement, [confs[i] for i in agree_idx], main.confidence, unanimous)
    res = Prediction(
        category=winner, confidence=round(conf, 4), alternatives=alts, reason=base.reason,
        ticket_type=base.ticket_type, type_confidence=base.type_confidence,
        needs_review=bool(conf < threshold), error="",
        votes=votes, vote_confs=confs, vote_alts=valts, voters=n_voters, agreement=round(agreement, 4),
        ensemble=True, call_stats=stats,
    )
    return res
