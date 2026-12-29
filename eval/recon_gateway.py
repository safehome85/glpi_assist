"""Этап 3.0: разведка шлюза (GET /models + 5 лёгких вызовов на каждую конфигурацию). Ключ не печатается.

  docker run --rm --env-file .env-prod -v $PWD/src:/app/src:ro -v $PWD/eval:/app/eval:ro \
    -v $PWD/data-prod:/app/data:ro -v $PWD/data/rules:/app/data/rules:ro deploy-assist-prod \
    python eval/recon_gateway.py [--ds-model <id>]
"""
import argparse
import json
import logging
import sys
import time
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from assist.paths import TAXONOMY_FILE  # noqa: E402
from assist.settings import LLM_API_KEY, LLM_BASE_URL, LLM_MODEL  # noqa: E402
from assist.llm_client import LLMClient  # noqa: E402
from assist.features.categories.eval import _rec_to_ctx  # noqa: E402
from assist.features.categories.prompt import build_prediction_prompt, parse_llm_response  # noqa: E402
from assist.features.categories.retrieval import PoolIndex, build_examples  # noqa: E402
from assist.features.categories.taxonomy import load_taxonomy, parent_categories  # noqa: E402
from silver_eval import build_pool  # noqa: E402


class Capture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.msgs = []

    def emit(self, record):
        self.msgs.append(record.getMessage())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ds-model", default="")
    ap.add_argument("--n", type=int, default=5)
    args = ap.parse_args()

    r = requests.get(f"{LLM_BASE_URL}/models", headers={"Authorization": f"Bearer {LLM_API_KEY}"}, timeout=30)
    ids = [m.get("id") for m in r.json().get("data", [])]
    print("HTTP", r.status_code, "модели шлюза:", ids)
    ds = args.ds_model or next((i for i in ids if "deepseek" in str(i).lower()), "")
    print("deepseek-модель:", ds or "НЕ НАЙДЕНА")

    cands = json.load(open(Path(__file__).resolve().parent / "silver" / "candidates.json", encoding="utf-8"))["candidates"]
    recs = cands[: args.n]
    taxonomy = load_taxonomy(str(TAXONOMY_FILE))
    parents = parent_categories(taxonomy)
    silver = json.load(open(Path(__file__).resolve().parent / "silver" / "silver_v1.json", encoding="utf-8"))
    pool, _ = build_pool(silver["records"])
    index = PoolIndex(pool)
    cap = Capture()
    logging.getLogger("assist.llm").addHandler(cap)
    logging.getLogger("assist.llm").setLevel(logging.INFO)

    configs = [("glm-think", LLM_MODEL, False), ("glm-nothink", LLM_MODEL, True)]
    if ds:
        configs += [("deepseek", ds, False), ("deepseek+nothink-flag", ds, True)]
    for name, model, nothink in configs:
        llm = LLMClient(api_key=LLM_API_KEY, base_url=LLM_BASE_URL, model=model, temperature=0.0,
                        timeout=120, max_retries=2, json_mode=True, disable_thinking=nothink)
        secs, ptok, ctok, ok, correct, errs = [], [], [], 0, 0, []
        cap.msgs.clear()
        for rec in recs:
            ctx = _rec_to_ctx(rec)
            ex = build_examples(pool, ctx, k=10, embedder=None, w_emb=0.6, w_lex=0.4, index=index, diverse=True)
            prompt = build_prediction_prompt(ctx, taxonomy, ex, parents)
            t0 = time.monotonic()
            try:
                raw = llm.complete([{"role": "user", "content": prompt}])
            except Exception as e:  # noqa: BLE001
                errs.append(str(e)[:150])
                continue
            u = llm.last_usage
            secs.append(round(time.monotonic() - t0, 1))
            ptok.append(u.get("prompt_tokens"))
            ctok.append(u.get("completion_tokens"))
            try:
                json.loads(raw)
                pure_json = True
            except ValueError:
                pure_json = False
            pred = parse_llm_response(raw, taxonomy, 0.7, parent_categories=parents)
            ok += 1 if (pure_json and pred.category) else 0
            correct += 1 if pred.category == rec["category"] else 0
        rej = [m for m in cap.msgs if "rejected" in m]
        print(f"[{name}] model={model} n={len(recs)} чистый JSON+категория={ok} верно={correct} ошибки={errs} "
              f"секунды={secs} prompt_tok={ptok} completion_tok={ctok} отказы шлюза={[m[:110] for m in rej]}")


if __name__ == "__main__":
    main()
