"""Eval на замороженном серебряном наборе (eval/silver/silver_v1.json) — критерий приёмки изменений.

Приёмка (план точности, Q12): top1 вырос, top3 и точность «Авто» не упали (допуск 0,5 п.п.).
Тип заявки не оценивается (в GLPI почти всегда «Инцидент» по умолчанию).

Без утечек: заявки набора и их почти-дубликаты (тот же нормализованный заголовок+описание)
исключаются и из пула few-shot, и из коррекций.

Запуск (ночью; данные прода только на чтение; GLPI не трогает):
  docker run --rm --env-file .env-prod -v $PWD/src:/app/src:ro -v $PWD/eval:/app/eval \
    -v $PWD/data-prod:/app/data:ro -v $PWD/data/rules:/app/data/rules:ro deploy-assist-prod \
    python eval/silver_eval.py --label baseline
Варианты конфигурации — флаги ниже (--k, --diverse, --corr-boost, --nothink, ...);
этапы 2–4 добавляют свои флаги сюда же, чтобы сравнение шло на одном наборе.
"""
import argparse
import json
import statistics
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from assist.paths import CORRECTIONS_FILE, POOL_FILE, TAXONOMY_FILE  # noqa: E402
from assist.settings import (  # noqa: E402
    CONFIDENCE_THRESHOLD, EMBEDDING_WEIGHT, LLM_API_KEY, LLM_BASE_URL, LLM_MODEL, LLM_TEMPERATURE,
    MIN_CONTEXT_TOKENS,
)
from assist.llm_client import LLMClient  # noqa: E402
from assist.features.categories.corrections import apply_corrections_to_pool  # noqa: E402
from assist.features.categories.eval import _rec_to_ctx, flag_for  # noqa: E402
from assist.features.categories.fewshot import dedupe_labeled, load_pool, resolve_contradictions  # noqa: E402
from assist.features.categories.ensemble import make_sampler_llm  # noqa: E402
from assist.features.categories.orchestrator import predict_ensemble, predict_single  # noqa: E402
from assist.features.categories.retrieval import PoolIndex, build_examples  # noqa: E402
from assist.features.categories.taxonomy import load_taxonomy, parent_categories  # noqa: E402
from build_silver import norm_key  # noqa: E402

SILVER = Path(__file__).resolve().parent / "silver" / "silver_v1.json"
RESULTS = Path(__file__).resolve().parent / "silver" / "results"


def _pct(xs, q):
    if not xs:
        return None
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(q * len(xs)))], 1)


def build_pool(silver_recs):
    ids = {int(r["id"]) for r in silver_recs}
    keys = {norm_key(r) for r in silver_recs}

    def leak(r):
        return int(r.get("id") or 0) in ids or norm_key(r) in keys

    raw = [r for r in dedupe_labeled(load_pool(str(POOL_FILE))) if not leak(r)]
    merged = apply_corrections_to_pool(raw, str(CORRECTIONS_FILE))
    pool = [r for r in merged if not leak(r)]  # коррекции тоже могут нести заявки набора
    return pool, len(merged) - len(pool)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", required=True, help="имя прогона (baseline, k8, ...)")
    ap.add_argument("--limit", type=int, default=0, help="0 = весь набор")
    ap.add_argument("--workers", type=int, default=None,
                    help="параллельных заявок; по умолчанию 4, при ансамбле 4//(1+N), чтобы одновременных вызовов было ≤4")
    ap.add_argument("--timeout", type=int, default=120)
    ap.add_argument("--nothink", action="store_true", help="модель без рассуждения")
    ap.add_argument("--k", type=int, default=4, help="число few-shot примеров")
    ap.add_argument("--diverse", action="store_true", help="разнообразие примеров (≤2 на категорию)")
    ap.add_argument("--corr-boost", type=float, default=0.5, help="буст коррекций в подборе примеров")
    ap.add_argument("--resolve", action="store_true", help="чистка противоречий в пуле (2.1)")
    ap.add_argument("--resolve-share", type=float, default=0.6, help="порог доли мажоритарной категории")
    ap.add_argument("--ensemble", type=int, default=0, help="число ДОПОЛНИТЕЛЬНЫХ выборок (этап 3); 0 = один вызов")
    ap.add_argument("--sampler", default="glm_think", choices=["glm_think", "glm_nothink", "deepseek"])
    ap.add_argument("--sample-temp", type=float, default=0.7)
    ap.add_argument("--rule", default="unanimous", choices=["unanimous", "majority", "agreement_only"])
    ap.add_argument("--sampler-model", default="vllm/deepseek-v4.1-flash", help="id модели для --sampler deepseek")
    ap.add_argument("--threshold", type=float, default=CONFIDENCE_THRESHOLD)
    ap.add_argument("--silver", default=str(SILVER), help="файл набора (по умолчанию silver_v1.json)")
    args = ap.parse_args()

    if args.workers is None:
        args.workers = max(1, 4 // (1 + max(0, args.ensemble)))
    silver = json.load(open(args.silver, encoding="utf-8"))
    recs = silver["records"][: args.limit or None]
    taxonomy = load_taxonomy(str(TAXONOMY_FILE))
    parents = parent_categories(taxonomy)
    pool, leaked = build_pool(silver["records"])
    if args.resolve:
        pool, rstats = resolve_contradictions(pool, args.resolve_share)
        print(f"[resolve] {json.dumps(rstats, ensure_ascii=False)}", flush=True)
    index = PoolIndex(pool)
    llm = LLMClient(api_key=LLM_API_KEY, base_url=LLM_BASE_URL, model=LLM_MODEL,
                    temperature=LLM_TEMPERATURE, timeout=args.timeout, max_retries=2,
                    json_mode=True, disable_thinking=args.nothink)
    sampler_llm = (make_sampler_llm(args.sampler, LLM_API_KEY, LLM_BASE_URL, LLM_MODEL, args.sampler_model,
                                    timeout=args.timeout, max_retries=2) if args.ensemble > 0 else None)
    print(f"[{args.label}] набор {len(recs)} ({silver['version']}), пул {len(pool)} "
          f"(убрано утечек из коррекций {leaked}), модель {LLM_MODEL}", flush=True)

    def one(rec):
        ctx = _rec_to_ctx(rec)
        examples = build_examples(pool, ctx, k=args.k, embedder=None, w_emb=EMBEDDING_WEIGHT,
                                  w_lex=1.0 - EMBEDDING_WEIGHT, index=index,
                                  corrected_boost=args.corr_boost, diverse=args.diverse)
        t0 = time.monotonic()
        try:
            if args.ensemble > 0:
                pred = predict_ensemble(ctx, taxonomy, llm, samples=args.ensemble, sample_llm=sampler_llm,
                                        sample_temp=args.sample_temp, rule=args.rule, threshold=args.threshold,
                                        examples=examples, parent_categories=parents,
                                        min_context_tokens=MIN_CONTEXT_TOKENS)
            else:
                pred = predict_single(ctx, taxonomy, llm, threshold=args.threshold, examples=examples,
                                      parent_categories=parents, min_context_tokens=MIN_CONTEXT_TOKENS)
        except Exception as e:
            return {"id": ctx.ticket_id, "truth": rec["category"], "exc": str(e)[:200]}
        truth = rec["category"]
        row = {
            "id": ctx.ticket_id, "truth": truth, "pred": pred.category, "alts": pred.alternatives,
            "conf": pred.confidence, "flag": flag_for(pred), "error": pred.error,
            "top1": pred.category == truth,
            "top3": pred.category == truth or truth in (pred.alternatives or []),
            "examples_have_truth": any(str(x.get("category") or "") == truth for x in examples or []),
            "seconds": round(time.monotonic() - t0, 2),
        }
        if args.ensemble > 0:
            # сырые голоса — чтобы eval/calibrate.py пересчитывал правила без новых вызовов LLM
            st = pred.call_stats or []
            row.update({
                "votes": pred.votes, "vote_confs": pred.vote_confs, "voters": pred.voters,
                "agreement": pred.agreement, "ensemble": pred.ensemble,
                "vote_ok": [bool(x.get("ok")) for x in st],
                "vote_alts": pred.vote_alts,
                "calls": len(st), "prompt_tokens": sum(x.get("prompt_tokens") or 0 for x in st),
                "completion_tokens": sum(x.get("completion_tokens") or 0 for x in st),
            })
        else:
            u = llm.last_usage
            row.update({"completion_tokens": u.get("completion_tokens"), "prompt_tokens": u.get("prompt_tokens"),
                        "calls": 1})
        return row

    t0 = time.monotonic()
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        rows = list(ex.map(one, recs))
    ok = [r for r in rows if "exc" not in r and r.get("flag") != "Ошибка"]
    n = len(ok)
    auto = [r for r in ok if r["flag"] == "Авто"]
    sec = [r["seconds"] for r in ok]
    per_cat = defaultdict(lambda: [0, 0, 0])
    for r in ok:
        c = per_cat[r["truth"]]
        c[0] += 1
        c[1] += r["top1"]
        c[2] += r["top3"]
    confusions = Counter((r["pred"], r["truth"]) for r in ok if not r["top1"])
    summary = {
        "label": args.label, "date": datetime.now().isoformat(timespec="seconds"),
        "config": {k: v for k, v in vars(args).items() if k not in ("workers", "timeout", "silver")},
        "n": len(rows), "evaluated": n, "errors": len(rows) - n,
        "top1_pct": round(100 * sum(r["top1"] for r in ok) / n, 1) if n else 0.0,
        "top3_pct": round(100 * sum(r["top3"] for r in ok) / n, 1) if n else 0.0,
        "auto_pct": round(100 * len(auto) / n, 1) if n else 0.0,
        "auto_precision_pct": round(100 * sum(r["top1"] for r in auto) / len(auto), 1) if auto else 0.0,
        "examples_have_truth_pct": round(100 * sum(r["examples_have_truth"] for r in ok) / n, 1) if n else 0.0,
        "sec_p50": _pct(sec, 0.5), "sec_p90": _pct(sec, 0.9),
        "tok_avg": round(statistics.mean([r["completion_tokens"] for r in ok if r.get("completion_tokens")]), 1)
        if any(r.get("completion_tokens") for r in ok) else None,
        "wall_sec": round(time.monotonic() - t0, 1),
        "calls_avg": round(statistics.mean([r.get("calls") or 1 for r in ok]), 2) if ok else None,
        "prompt_tok_avg": round(statistics.mean([r["prompt_tokens"] for r in ok if r.get("prompt_tokens")]), 0)
        if any(r.get("prompt_tokens") for r in ok) else None,
        "ensemble_fallback": sum(1 for r in ok if args.ensemble > 0 and not r.get("ensemble")),
    }
    print(json.dumps(summary, ensure_ascii=False), flush=True)
    print("\nкатегория | n | top1 | top3  (худшие по top1, n≥3)")
    worst = sorted(((c, v) for c, v in per_cat.items() if v[0] >= 3), key=lambda kv: kv[1][1] / kv[1][0])[:15]
    for c, (cn, t1, t3) in worst:
        print(f"  {c} | {cn} | {round(100 * t1 / cn)}% | {round(100 * t3 / cn)}%")
    print("\nчастые ошибки (предсказано → истина):")
    for (p, t), cnt in confusions.most_common(10):
        print(f"  {cnt} × {p} → {t}")
    RESULTS.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    json.dump({"summary": summary, "per_category": {c: v for c, v in per_cat.items()}, "rows": rows},
              open(RESULTS / f"{stamp}-{args.label}.json", "w", encoding="utf-8"), ensure_ascii=False, indent=0)
    with open(RESULTS / "trend.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(summary, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
