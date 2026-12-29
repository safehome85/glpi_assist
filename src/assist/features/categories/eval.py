"""Оценка качества категоризации (порт category_eval.py + eval_nightly.py).

Главная метрика — топ-3; истина перекрывается коррекциями (шум меток пула).
Эмбеддинги выключены (проверено eval-ами старой системы).
"""
from __future__ import annotations

import json
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional

from assist.settings import CONFIDENCE_THRESHOLD

from .orchestrator import SOFT_ERRORS, predict_single
from .prompt import Prediction, TicketContext, _match_category
from .retrieval import build_examples

logger = logging.getLogger("assist.categories.eval")


@dataclass
class EvalResult:
    total: int = 0
    top1: int = 0
    top3: int = 0
    auto: int = 0
    manual: int = 0
    error: int = 0
    rows: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def top1_rate(self) -> float:
        return (self.top1 / self.total) if self.total else 0.0

    @property
    def top3_rate(self) -> float:
        return (self.top3 / self.total) if self.total else 0.0

    @property
    def auto_rate(self) -> float:
        return (self.auto / self.total) if self.total else 0.0

    @property
    def error_rate(self) -> float:
        return (self.error / self.total) if self.total else 0.0


def truth_category(rec: Dict[str, Any], category_list: List[str]) -> str:
    raw = str(rec.get("category") or "").strip()
    return _match_category(raw, category_list) or "" if raw else ""


def _rec_to_ctx(rec: Dict[str, Any]) -> TicketContext:
    return TicketContext(
        ticket_id=int(rec.get("id") or 0),
        title=str(rec.get("title") or ""),
        description=str(rec.get("description") or ""),
        location=str(rec.get("location") or ""),
        group=str(rec.get("group") or ""),
        requester=str(rec.get("requester") or ""),
        source=str(rec.get("source") or ""),
    )


def flag_for(pred: Prediction) -> str:
    if pred.error and pred.error not in SOFT_ERRORS:
        return "Ошибка"
    if pred.error or pred.needs_review:
        return "Ручная проверка"
    return "Авто"


def run_eval(
    llm,
    category_list: List[str],
    labeled: List[Dict[str, Any]],
    *,
    threshold: float = CONFIDENCE_THRESHOLD,
    examples_provider: Optional[Callable[[TicketContext], Optional[List[Dict[str, Any]]]]] = None,
    context_enricher: Optional[Callable[[TicketContext], TicketContext]] = None,
    parent_categories: Optional[set] = None,
) -> EvalResult:
    result = EvalResult(total=len(labeled))
    for rec in labeled:
        ctx = _rec_to_ctx(rec)
        if context_enricher:
            ctx = context_enricher(ctx) or ctx
        examples = examples_provider(ctx) if examples_provider else None
        pred = predict_single(ctx, category_list, llm, threshold=threshold,
                              examples=examples, parent_categories=parent_categories)
        truth = truth_category(rec, category_list)
        flag = flag_for(pred)
        if flag == "Авто":
            result.auto += 1
        elif flag == "Ошибка":
            result.error += 1
        else:
            result.manual += 1
        if pred.category and pred.category == truth:
            result.top1 += 1
        if truth and (pred.category == truth or truth in pred.alternatives):
            result.top3 += 1
        result.rows.append({
            "id": ctx.ticket_id,
            "truth": truth,
            "predicted_category": pred.category,
            "confidence": pred.confidence,
            "alternatives": "; ".join(pred.alternatives),
            "flag": flag,
            "error": pred.error,
            "reason": pred.reason,
        })
    return result


def summary_text(result: EvalResult, label: str = "eval") -> str:
    return (
        f"{label}: n={result.total} | топ-1 {result.top1_rate:.1%} | "
        f"топ-3 {result.top3_rate:.1%} | "
        f"Авто {result.auto_rate:.1%} ({result.auto}) | "
        f"Ручная {result.manual} | Ошибка {result.error} ({result.error_rate:.1%})"
    )


# ---------------------------------------------------------------- ночной eval

def run_nightly(
    client,
    llm,
    taxonomy: List[str],
    parent_set: set,
    corrections_path: str,
    trend_path: str,
    *,
    limit: int = 300,
    days: int = 2,
    workers: int = 4,
) -> Dict[str, Any]:
    """Свежие размеченные заявки за 48ч → топ-1/топ-3 → тренд JSON."""
    from .corrections import overlay_truth
    from .fewshot import fetch_pool
    from .followups import fetch_followups_batch

    since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    pool = fetch_pool(client, since)
    pool = sorted(pool, key=lambda r: str(r.get("date_open") or ""), reverse=True)[:limit]
    if len(pool) < 30:
        return {"skipped": True, "reason": f"Слишком мало свежих размеченных заявок за {days*24}ч: {len(pool)}"}

    records = overlay_truth([dict(r) for r in pool], corrections_path)
    ids = [r["id"] for r in records]
    try:
        fu_map = fetch_followups_batch(client, ids)
    except Exception:
        fu_map = {}

    w_emb, w_lex = 0.6, 0.4

    def provider(ctx):
        return build_examples(records, ctx, embedder=None, w_emb=w_emb, w_lex=w_lex)

    def shard_eval(chunk):
        res = EvalResult(total=len(chunk))
        for rec in chunk:
            ctx = _rec_to_ctx(rec)
            try:
                if fu_map.get(ctx.ticket_id):
                    ctx.followups = fu_map[ctx.ticket_id]
                pred = predict_single(ctx, taxonomy, llm, threshold=CONFIDENCE_THRESHOLD,
                                      examples=provider(ctx), parent_categories=parent_set)
                truth = truth_category(rec, taxonomy)
                if pred.category and pred.category == truth:
                    res.top1 += 1
                if truth and (pred.category == truth or truth in (pred.alternatives or [])):
                    res.top3 += 1
                res.rows.append({"id": ctx.ticket_id, "truth": truth, "predicted": pred.category,
                                 "confidence": pred.confidence})
            except Exception as e:
                # Одна «плохая» заявка (исчерпанные ретраи LLM и т.п.) не должна ронять
                # весь ночной прогон — раньше необработанное исключение всплывало через
                # ThreadPoolExecutor.map и обрывало run_nightly целиком, теряя результаты
                # по всем остальным заявкам шарда.
                logger.warning("nightly eval: заявка #%s пропущена: %s", ctx.ticket_id, e)
                res.error += 1
        return res

    chunks = [records[i::workers] for i in range(workers)]
    parts: List[EvalResult] = []
    with ThreadPoolExecutor(max_workers=workers) as pool_ex:
        for res in pool_ex.map(shard_eval, chunks):
            parts.append(res)
    merged = EvalResult(total=sum(r.total for r in parts))
    for r in parts:
        merged.top1 += r.top1
        merged.top3 += r.top3
        merged.error += r.error

    # top1/top3 — доля от РЕАЛЬНО оценённых заявок, а не от общего числа (включая
    # упавшие с ошибкой LLM): иначе серия сбоев API тихо занижает метрику качества,
    # маскируя настоящую причину (отказ LLM) под "ИИ стал хуже категоризировать".
    evaluated = merged.total - merged.error
    if evaluated > 0 and merged.error / merged.total > 0.1:
        logger.warning(
            "nightly eval: высокая доля ошибок (%s из %s заявок) — метрика посчитана по оставшимся %s",
            merged.error, merged.total, evaluated,
        )

    entry = {
        "date": datetime.now().isoformat(timespec="seconds"),
        "n": merged.total,
        "top1_pct": round(100 * merged.top1 / evaluated, 1) if evaluated else 0.0,
        "top3_pct": round(100 * merged.top3 / evaluated, 1) if evaluated else 0.0,
        "model": getattr(llm, "model", "") or "по умолчанию",
        "errors": merged.error,
    }
    trend: List[Dict[str, Any]] = []
    if os.path.exists(trend_path):
        try:
            trend = json.load(open(trend_path, encoding="utf-8"))
        except Exception:
            trend = []
    # Один замер в день: повторный ручной/cron-запуск в тот же день обновляет
    # сегодняшнюю точку вместо того, чтобы задваивать её на графике тренда.
    today = entry["date"][:10]
    trend = [t for t in trend if str(t.get("date") or "")[:10] != today]
    trend.append(entry)
    trend = trend[-90:]
    os.makedirs(os.path.dirname(trend_path), exist_ok=True)
    tmp_path = trend_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(trend, f, ensure_ascii=False, indent=1)
    os.replace(tmp_path, trend_path)

    logger.info("🌙 Ночной eval (%s): n=%s, топ-1 %s%%, топ-3 %s%%, модель %s",
                entry["date"][:10], entry["n"], entry["top1_pct"], entry["top3_pct"], entry["model"])
    return entry
