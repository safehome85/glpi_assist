"""Фаза 1 PPC: base-роллауты текущего харнесса v2 на снэпшоте когорты «Прочее оборудование».

Снэпшот: ~/glpi-assistant/category_pool_7d.parquet (5780 размеченных заявок).
Когорта: истина = «Оборудование > Прочее оборудование» (все) + подвыборка
«Электрооборудование» (обратная сторона коллизии).
Для каждой заявки сохраняется ПОЛНЫЙ траекторный пакет:
вход, подобранные few-shot примеры (id+категория), промпт, сырой ответ LLM, parsed Prediction.
GLPI не трогаем — только снэпшот. Выход: eval/ppc/out/base.jsonl + summary.json
"""
from __future__ import annotations

import json
import random
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[2]          # корень glpi-assist
sys.path.insert(0, str(ROOT / "src"))

import assist.paths as paths  # noqa: E402
from assist.settings import (  # noqa: E402
    CONFIDENCE_THRESHOLD, LLM_API_KEY, LLM_BASE_URL, LLM_MAX_RETRIES,
    LLM_MODEL, LLM_TEMPERATURE, LLM_TIMEOUT,
)
from assist.llm_client import LLMClient  # noqa: E402
from assist.features.categories.taxonomy import load_taxonomy, parent_categories  # noqa: E402
from assist.features.categories.corrections import overlay_truth  # noqa: E402
from assist.features.categories.retrieval import build_examples  # noqa: E402
from assist.features.categories.prompt import (  # noqa: E402
    TicketContext, build_prediction_prompt, parse_llm_response,
)

SNAPSHOT_DEFAULT = Path("/Users/user/glpi-assistant/category_pool_7d.parquet")
OUT_DIR = ROOT / "eval" / "ppc" / "out"
TRUTH_CAT_DEFAULT = "Оборудование > Прочее оборудование"
FLIP_CAT_DEFAULT = "Оборудование > Инженерное оборудование > Электрооборудование"
ELECTRO_SAMPLE = 30
SEED = 7


def rec_to_ctx(rec: dict) -> TicketContext:
    return TicketContext(
        ticket_id=int(rec.get("id") or 0),
        title=str(rec.get("title") or "").strip(),
        description=str(rec.get("description") or "").strip(),
        location=str(rec.get("location") or "").strip(),
        group=str(rec.get("group") or "").strip(),
        requester=str(rec.get("requester") or "").strip(),
        date_open=str(rec.get("date_open") or "").strip(),
    )


def main() -> None:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--snapshot", default=str(SNAPSHOT_DEFAULT))
    ap.add_argument("--tag", default="base")
    ap.add_argument("--truth-cat", default=TRUTH_CAT_DEFAULT, help="категория-истина когорты")
    ap.add_argument("--flip-cat", default=FLIP_CAT_DEFAULT, help="обратная сторона коллизии (выборка)")
    args = ap.parse_args()
    SNAPSHOT = Path(args.snapshot)
    TAG = args.tag
    TRUTH_CAT = args.truth_cat
    FLIP_CAT = args.flip_cat

    random.seed(SEED)
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    df = pd.read_parquet(SNAPSHOT)
    pool = overlay_truth(df.astype(object).to_dict("records"), str(paths.CORRECTIONS_FILE))
    print(f"снэпшот: {len(pool)} заявок; коррекций перекрыто: "
          f"{sum(1 for r in pool if r.get('_corrected')) if pool and '_corrected' in pool[0] else 'n/a'}")

    coh_proche = [r for r in pool if str(r.get("category") or "").strip() == TRUTH_CAT]
    flip = [r for r in pool if str(r.get("category") or "").strip() == FLIP_CAT]
    if len(flip) > ELECTRO_SAMPLE:
        flip = random.sample(flip, ELECTRO_SAMPLE)
    cohort = coh_proche + flip
    print(f"когорта: Прочее={len(coh_proche)}, Электро(выб.)={len(flip)}, итого={len(cohort)}")

    taxonomy = load_taxonomy(str(paths.TAXONOMY_FILE))
    parents = parent_categories(taxonomy)
    print(f"таксономия: {len(taxonomy)} шт; родительских: {len(parents)}")
    assert TRUTH_CAT in taxonomy and FLIP_CAT in taxonomy, "категория когорты не в таксономии"

    llm = LLMClient(api_key=LLM_API_KEY, base_url=LLM_BASE_URL, model=LLM_MODEL,
                    temperature=LLM_TEMPERATURE, timeout=LLM_TIMEOUT,
                    max_retries=LLM_MAX_RETRIES, json_mode=True)
    print(f"модель: {llm.model} | шлюз: {llm.base_url}")

    rows = []
    for i, rec in enumerate(cohort, 1):
        tid = int(rec.get("id") or 0)
        ctx = rec_to_ctx(rec)
        # few-shot из снэпшота исключая саму заявку (в проде пул исторический)
        ex_pool = [r for r in pool if int(r.get("id") or 0) != tid]
        examples = build_examples(ex_pool, ctx, k=4)
        prompt = build_prediction_prompt(ctx, taxonomy, examples=examples)
        try:
            raw = llm.complete([{"role": "user", "content": prompt}])
        except Exception as e:
            rows.append({"id": tid, "truth": rec.get("category"), "error": f"LLM: {e}"})
            print(f"[{i}/{len(cohort)}] #{tid} LLM-ошибка: {e}")
            continue
        pred = parse_llm_response(raw, taxonomy, threshold=CONFIDENCE_THRESHOLD,
                                  parent_categories=parents)
        truth = str(rec.get("category") or "").strip()
        top1 = bool(pred.category and pred.category == truth)
        top3 = bool(truth and (pred.category == truth or truth in (pred.alternatives or [])))
        row = {
            "id": tid,
            "truth": truth,
            "title": ctx.title[:160],
            "predicted": pred.category,
            "confidence": round(pred.confidence, 3),
            "alternatives": pred.alternatives,
            "needs_review": pred.needs_review,
            "error": pred.error or "",
            "top1": top1,
            "top3": top3,
            "examples": [{"id": int(e.get("id") or 0),
                          "category": str(e.get("category") or ""),
                          "title": str(e.get("title") or "")[:60]} for e in examples],
            "prompt_len": len(prompt),
            "raw": raw,
            "reason": pred.reason,
        }
        rows.append(row)
        mark = "OK " if (top1 or pred.needs_review) else "MISS"
        print(f"[{i}/{len(cohort)}] #{tid} truth={truth.split('>')[-1]} -> {pred.category or '(manual)'} "
              f"conf={pred.confidence:.2f} {mark}")

    out_jsonl = OUT_DIR / f"{TAG}.jsonl"
    with open(out_jsonl, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")

    # сводка путаниц
    from collections import Counter
    conf = Counter()
    for r in rows:
        if r.get("top1") is False and r.get("predicted") and r.get("error") != "LLM: категория вне закрытого списка":
            conf[(r.get("truth"), r.get("predicted"))] += 1

    summary = {
        "model": llm.model,
        "n_proche": len(coh_proche), "n_electro": len(flip),
        "base_truth": TRUTH_CAT,
        "confusions": [{"truth": a, "pred": b, "n": n}
                       for (a, b), n in conf.most_common(15)],
        "manual_proche": sum(1 for r in rows if r.get("predicted") in (None, "") and not r.get("error")),
        "written": str(out_jsonl),
    }
    with open(OUT_DIR / f"{TAG}_summary.json", "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=1)
    print("\n=== СВОДКА (топ-путаницы когорты) ===")
    for c in summary["confusions"]:
        print(f"  {c['truth'].split('>')[-1]} -> {c['pred'].split('>')[-1]}: {c['n']}")
    print("записано:", out_jsonl)
    print("summary:", OUT_DIR / f"{TAG}_summary.json")


if __name__ == "__main__":
    main()
