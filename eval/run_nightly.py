"""Ночной eval v2: свежие размеченные заявки за 48ч → тренд в data/eval/.

Запуск (вечером/ночью — шлюз днём под нагрузкой):
    .venv/bin/python eval/run_nightly.py [--limit 300] [--days 2]

Telegram-доставку старого cron можно направить на этот stdout.
"""
import argparse
import json
import logging
import os
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from assist import storage  # noqa: F401
from assist.logging_setup import setup_logging
from assist.paths import CORRECTIONS_FILE, EVAL_DIR, TAXONOMY_FILE
from assist.settings import LLM_DISABLE_THINKING, LLM_API_KEY, LLM_BASE_URL, LLM_MAX_RETRIES, LLM_MODEL, LLM_TEMPERATURE, LLM_TIMEOUT
from assist.glpi_client import GLPIClient
from assist.llm_client import LLMClient
from assist.features.categories.eval import run_nightly
from assist.features.categories.taxonomy import load_taxonomy, parent_categories


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=300)
    parser.add_argument("--days", type=int, default=2)
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()

    setup_logging()
    taxonomy = load_taxonomy(str(TAXONOMY_FILE))
    client = GLPIClient(persistent=True)
    client.init_session()
    llm = LLMClient(api_key=LLM_API_KEY, base_url=LLM_BASE_URL, model=LLM_MODEL,
                    temperature=LLM_TEMPERATURE, timeout=LLM_TIMEOUT,
                    max_retries=LLM_MAX_RETRIES, json_mode=True,
                    disable_thinking=LLM_DISABLE_THINKING)

    entry = run_nightly(
        client, llm, taxonomy, parent_categories(taxonomy),
        str(CORRECTIONS_FILE), str(EVAL_DIR / "eval_nightly_trend.json"),
        limit=args.limit, days=args.days, workers=args.workers,
    )
    if entry.get("skipped"):
        print("🌙 Ночной eval v2 пропущен:", entry.get("reason", ""))
        return
    trend_path = str(EVAL_DIR / "eval_nightly_trend.json")
    prev = None
    try:
        trend = json.load(open(trend_path, encoding="utf-8"))
        prev = trend[-2] if len(trend) >= 2 else None
    except Exception:
        pass
    print(f"🌙 Ночной eval v2 ({entry['date'][:10]}): свежих заявок {entry['n']}, "
          f"топ-1 {entry['top1_pct']}%, топ-3 {entry['top3_pct']}%, модель {entry['model']}")
    if prev:
        print(f"   предыдущий замер ({prev['date'][:10]}): топ-1 {prev['top1_pct']}%, топ-3 {prev['top3_pct']}%")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # Ненулевой exit-код — чтобы сбой ночного прогона (в отличие от "skipped")
        # был виден в логе cron'а/мониторинге, а не терялся молча.
        logging.getLogger("assist").exception("Ночной eval упал с необработанной ошибкой")
        sys.exit(1)
