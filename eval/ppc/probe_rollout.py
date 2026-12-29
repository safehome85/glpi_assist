"""Фаза 2 PPC: probe-роллауты кандидатов харнесса на той же когорте.

Варианты:
  A   INV-guard: тестовые заявки (тест/test/пробн/трениров) → сразу ручная проверка,
      минуя few-shot и LLM (аналог существующего LOW_CONTEXT_REASON-гарда).
  B   DOM-правило 8: «мусорная» механика/непрофильные запросы → «Прочее оборудование»
      или ручная проверка (rules-файл: eval/ppc/rules_dom_b.txt).
  AB  A + B вместе.

Каждый запуск — отдельный процесс (инкремент ASSIST_RULES_PATH работает только на
жизни процесса; модульные кэши правил не пересекаются).
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

SNAPSHOT_DEFAULT = Path("/Users/user/glpi-assistant/category_pool_7d.parquet")
OUT_DIR = ROOT / "eval" / "ppc" / "out"
RULES_B = ROOT / "eval" / "ppc" / "rules_dom_b.txt"

TEST_RE = re.compile(
    r"\b(?:тест(?!омес|ораскат)\w*|test\w*|пробн\w*|трениров\w*)\b|для ?наргизы",
    re.IGNORECASE,
)


def load_cohort(snapshot: Path, cohort_jsonl: Path) -> list[dict]:
    """Когорта = id из базового jsonl + полные записи из снэпшота."""
    base_ids = {json.loads(l)["id"] for l in cohort_jsonl.read_text(encoding="utf-8").splitlines()}
    df = pd.read_parquet(snapshot)
    recs = df.astype(object).to_dict("records")
    return [r for r in recs if int(r.get("id") or 0) in base_ids]


def is_test_ticket(rec: dict) -> bool:
    text = " ".join([str(rec.get("title") or ""), str(rec.get("description") or "")])
    return bool(TEST_RE.search(text))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--variant", choices=["A", "B", "AB"], default=None,
                    help="пресет: A=гард, B=правило 8, AB=оба (для совместимости)")
    ap.add_argument("--rules", default=None,
                    help="файл правил кандидата (переопределяет variant)")
    ap.add_argument("--guard", choices=["on", "off"], default=None,
                    help="тест-гард до LLM (по умолчанию: on для A/AB)")
    ap.add_argument("--snapshot", default=str(SNAPSHOT_DEFAULT))
    ap.add_argument("--cohort", default=str(OUT_DIR / "base.jsonl"))
    ap.add_argument("--tag", default=None, help="метка вывода; по умолчанию = variant")
    args = ap.parse_args()
    variant = args.variant or "X"
    SNAPSHOT = Path(args.snapshot)
    COHORT = Path(args.cohort)
    tag = args.tag or variant
    guard_on = (args.guard == "on") if args.guard else (variant in ("A", "AB"))
    rules_path = Path(args.rules) if args.rules else (RULES_B if variant in ("B", "AB") else None)

    if rules_path is not None:
        import os
        os.environ["ASSIST_RULES_PATH"] = str(rules_path)
        assert rules_path.exists(), f"нет rules-файла кандидата: {rules_path}"
        print(f"[{tag}] ASSIST_RULES_PATH -> {rules_path}")
    print(f"[{tag}] guard: {'on' if guard_on else 'off'}")

    from assist.settings import (
        CONFIDENCE_THRESHOLD, LLM_API_KEY, LLM_BASE_URL, LLM_MAX_RETRIES, LLM_MODEL,
        LLM_TEMPERATURE, LLM_TIMEOUT,
    )
    from assist.llm_client import LLMClient
    from assist.features.categories.taxonomy import load_taxonomy, parent_categories
    from assist.features.categories.corrections import overlay_truth
    from assist.features.categories.retrieval import build_examples
    from assist.features.categories.prompt import (
        TicketContext, build_prediction_prompt, parse_llm_response,
    )
    import assist.paths as paths

    cohort = load_cohort(SNAPSHOT, COHORT)
    cohort = overlay_truth(cohort, str(paths.CORRECTIONS_FILE))
    ids = {int(r["id"]) for r in cohort}
    pool = overlay_truth(
        [r for r in pd.read_parquet(SNAPSHOT).astype(object).to_dict("records")],
        str(paths.CORRECTIONS_FILE),
    )
    pool = [r for r in pool if int(r.get("id") or 0) not in ids]  # как в base (без self)

    taxonomy = load_taxonomy(str(paths.TAXONOMY_FILE))
    parents = parent_categories(taxonomy)
    llm = LLMClient(api_key=LLM_API_KEY, base_url=LLM_BASE_URL, model=LLM_MODEL,
                    temperature=LLM_TEMPERATURE, timeout=LLM_TIMEOUT,
                    max_retries=LLM_MAX_RETRIES, json_mode=True)

    out = []
    for i, rec in enumerate(sorted(cohort, key=lambda r: int(r.get("id") or 0)), 1):
        tid = int(rec["id"])
        truth = overlay_truth([dict(rec)], str(paths.CORRECTIONS_FILE))[0].get("category")
        ctx = TicketContext(
            ticket_id=tid,
            title=str(rec.get("title") or "").strip(),
            description=str(rec.get("description") or "").strip(),
            location=str(rec.get("location") or "").strip(),
            group=str(rec.get("group") or "").strip(),
            requester=str(rec.get("requester") or "").strip(),
            date_open=str(rec.get("date_open") or "").strip(),
        )
        if guard_on and is_test_ticket(rec):
            pred = parse_llm_response(
                json.dumps({"category": "", "confidence": 0, "alternatives": [],
                            "type": "", "type_confidence": 0, "reason": "тестовая заявка — ручная проверка"}),
                taxonomy, threshold=CONFIDENCE_THRESHOLD, parent_categories=parents)
            # parse_llm_response с категорией "" даёт needs_review=True? проверим: matched=None, raw пусто
            pred = type(pred)(
                category="", confidence=0.0, alternatives=[], reason="тестовая заявка",
                ticket_type="", type_confidence=0.0,
                needs_review=True, error="",
            )
            raw = "GUARD:test-ticket"
            guard_hit = True
        else:
            examples = build_examples(pool, ctx, k=4)
            prompt = build_prediction_prompt(ctx, taxonomy, examples=examples)
            raw = llm.complete([{"role": "user", "content": prompt}])
            pred = parse_llm_response(raw, taxonomy, threshold=CONFIDENCE_THRESHOLD,
                                      parent_categories=parents)
            guard_hit = False
        top1 = bool(pred.category and pred.category == truth)
        top3 = bool(truth and (pred.category == truth or truth in (pred.alternatives or [])))
        out.append({
            "id": tid, "truth": str(truth or ""), "variant": variant,
            "predicted": pred.category, "confidence": round(pred.confidence, 3),
            "top1": top1, "top3": top3, "needs_review": pred.needs_review,
            "guard_hit": guard_hit, "reason": pred.reason,
            "raw_len": len(raw),
        })
        print(f"[{i}/{len(cohort)}] #{tid} {truth.split('>')[-1].strip()} "
              f"-> {pred.category.split('>')[-1] if pred.category else '(manual)'} "
              f"conf={pred.confidence:.2f} {'GUARD' if guard_hit else ''}")

    path = OUT_DIR / f"probe_{tag}.jsonl"
    with path.open("w", encoding="utf-8") as f:
        for r in out:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    print("OK ->", path)


if __name__ == "__main__":
    main()
