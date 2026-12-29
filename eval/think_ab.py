"""A/B: модель с «рассуждением» и без (LLM_DISABLE_THINKING) на одних и тех же заявках.

Офлайн, GLPI не трогает: берёт кэш пула прода (parquet), последние N размеченных заявок —
тестовый набор, остальное — пул few-shot (тест исключён из пула, как будто заявка новая).
Истина перекрывается коррекциями (как в ночном eval). Оба плеча получают один и тот же
промпт; отличается только chat_template_kwargs.enable_thinking.

Запуск (вечером — днём шлюз под нагрузкой), данные прода только на чтение:
    docker run --rm --env-file .env-prod \
      -v $PWD/src:/app/src:ro -v $PWD/eval:/app/eval:ro \
      -v $PWD/data-prod:/app/data:ro -v $PWD/data/rules:/app/data/rules:ro \
      -v /path/to/out:/out deploy-assist-prod \
      python eval/think_ab.py --limit 300 --out /out/think_ab.json
"""
import argparse
import json
import logging
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from assist.paths import CORRECTIONS_FILE, POOL_FILE, TAXONOMY_FILE  # noqa: E402
from assist.settings import (  # noqa: E402
    CONFIDENCE_THRESHOLD, EMBEDDING_WEIGHT, LLM_API_KEY, LLM_BASE_URL, LLM_MODEL, LLM_TEMPERATURE,
    MIN_CONTEXT_TOKENS,
)
from assist.llm_client import LLMClient  # noqa: E402
from assist.features.categories.corrections import apply_corrections_to_pool, overlay_truth  # noqa: E402
from assist.features.categories.eval import _rec_to_ctx, flag_for, truth_category  # noqa: E402
from assist.features.categories.fewshot import dedupe_labeled, load_pool  # noqa: E402
from assist.features.categories.orchestrator import predict_single  # noqa: E402
from assist.features.categories.retrieval import PoolIndex, build_examples  # noqa: E402
from assist.features.categories.taxonomy import load_taxonomy, parent_categories  # noqa: E402

logger = logging.getLogger("assist.eval.think_ab")


def _pct(xs, q):
    if not xs:
        return None
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(q * len(xs)))], 1)


def run_arm(name, llm, tests, pool, index, taxonomy, parents, workers):
    w_emb = EMBEDDING_WEIGHT

    def one(rec):
        ctx = _rec_to_ctx(rec)
        examples = build_examples(pool, ctx, embedder=None, w_emb=w_emb, w_lex=1.0 - w_emb, index=index)
        t0 = time.monotonic()
        try:
            pred = predict_single(ctx, taxonomy, llm, threshold=CONFIDENCE_THRESHOLD, examples=examples,
                                  parent_categories=parents, min_context_tokens=MIN_CONTEXT_TOKENS)
        except Exception as e:  # одна заявка не роняет прогон
            return {"id": ctx.ticket_id, "exc": str(e)[:200], "seconds": time.monotonic() - t0}
        usage = llm.last_usage
        truth = truth_category(rec, taxonomy)
        return {
            "id": ctx.ticket_id, "truth": truth, "pred": pred.category, "alts": pred.alternatives,
            "conf": pred.confidence, "flag": flag_for(pred), "error": pred.error,
            "top1": bool(pred.category and pred.category == truth),
            "top3": bool(truth and (pred.category == truth or truth in (pred.alternatives or []))),
            "seconds": round(time.monotonic() - t0, 2),
            "completion_tokens": usage.get("completion_tokens"),
            "prompt_tokens": usage.get("prompt_tokens"),
        }

    t0 = time.monotonic()
    with ThreadPoolExecutor(max_workers=workers) as ex:
        rows = list(ex.map(one, tests))
    wall = time.monotonic() - t0
    ok = [r for r in rows if "exc" not in r and r.get("flag") != "Ошибка"]
    sec = [r["seconds"] for r in rows if "exc" not in r]
    tok = [r["completion_tokens"] for r in ok if r.get("completion_tokens") is not None]
    n = len(ok)
    summary = {
        "arm": name, "n": len(rows), "evaluated": n,
        "errors": len(rows) - n,
        "top1_pct": round(100 * sum(r["top1"] for r in ok) / n, 1) if n else 0.0,
        "top3_pct": round(100 * sum(r["top3"] for r in ok) / n, 1) if n else 0.0,
        "auto_pct": round(100 * sum(r["flag"] == "Авто" for r in ok) / n, 1) if n else 0.0,
        "auto_precision_pct": (round(100 * sum(r["top1"] for r in ok if r["flag"] == "Авто")
                                     / max(1, sum(r["flag"] == "Авто" for r in ok)), 1)),
        "sec_p50": _pct(sec, 0.5), "sec_p90": _pct(sec, 0.9), "sec_max": _pct(sec, 1.0),
        "tok_p50": _pct(tok, 0.5), "tok_p90": _pct(tok, 0.9), "tok_max": _pct(tok, 1.0),
        "tok_avg": round(statistics.mean(tok), 1) if tok else None,
        "wall_sec": round(wall, 1),
    }
    return summary, rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=300)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--timeout", type=int, default=120)
    ap.add_argument("--arms", default="think,nothink", help="порядок плеч, через запятую")
    ap.add_argument("--out", default="")
    args = ap.parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    taxonomy = load_taxonomy(str(TAXONOMY_FILE))
    parents = parent_categories(taxonomy)
    raw = dedupe_labeled(load_pool(str(POOL_FILE)))
    raw = sorted(raw, key=lambda r: str(r.get("date_open") or ""), reverse=True)
    tests = overlay_truth([dict(r) for r in raw[:args.limit]], str(CORRECTIONS_FILE))
    tests = [r for r in tests if truth_category(r, taxonomy)]
    test_ids = {int(r.get("id") or 0) for r in tests}
    pool = apply_corrections_to_pool([r for r in raw if int(r.get("id") or 0) not in test_ids],
                                     str(CORRECTIONS_FILE))
    index = PoolIndex(pool)
    print(f"пул {len(pool)}, тест {len(tests)}, таксономия {len(taxonomy)}, модель {LLM_MODEL}", flush=True)

    result = {"model": LLM_MODEL, "pool": len(pool), "tests": len(tests), "arms": {}}
    for arm in [a.strip() for a in args.arms.split(",") if a.strip()]:
        llm = LLMClient(api_key=LLM_API_KEY, base_url=LLM_BASE_URL, model=LLM_MODEL,
                        temperature=LLM_TEMPERATURE, timeout=args.timeout, max_retries=2,
                        json_mode=True, disable_thinking=(arm == "nothink"))
        summary, rows = run_arm(arm, llm, tests, pool, index, taxonomy, parents, args.workers)
        result["arms"][arm] = {"summary": summary, "rows": rows}
        print(json.dumps(summary, ensure_ascii=False), flush=True)

    arms = result["arms"]
    if "think" in arms and "nothink" in arms:
        a = {r["id"]: r for r in arms["think"]["rows"] if "exc" not in r}
        b = {r["id"]: r for r in arms["nothink"]["rows"] if "exc" not in r}
        common = a.keys() & b.keys()
        result["paired"] = {
            "n": len(common),
            "top1_only_think": sum(a[i]["top1"] and not b[i]["top1"] for i in common),
            "top1_only_nothink": sum(b[i]["top1"] and not a[i]["top1"] for i in common),
            "top3_only_think": sum(a[i]["top3"] and not b[i]["top3"] for i in common),
            "top3_only_nothink": sum(b[i]["top3"] and not a[i]["top3"] for i in common),
            "same_pred": sum(a[i]["pred"] == b[i]["pred"] for i in common),
        }
        print("paired:", json.dumps(result["paired"], ensure_ascii=False), flush=True)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
