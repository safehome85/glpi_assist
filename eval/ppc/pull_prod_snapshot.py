"""Выгрузка свежего размеченного пула с ПРОДОВОГО GLPI — только GET.

Через /apirest.php/search/Ticket (criteria: date_open >= since), как ночной eval.
Ничего не пишет: initSession создаёт только токен сессии, чтение — GET.
Выход: eval/ppc/out/prod_pool_30d.parquet
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import assist.paths as paths  # noqa: E402
from assist.settings import (  # noqa: E402
    GLPI_URL, GLPI_APP_TOKEN, GLPI_USER_TOKEN, GLPI_LOGIN, GLPI_PASSWORD,
)
from assist.glpi_client import GLPIClient  # noqa: E402
from assist.features.categories.fewshot import fetch_pool, save_pool, load_pool  # noqa: E402


def main() -> None:
    days = 30
    since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    print(f"GLPI: {GLPI_URL} | окно: {days}д (с {since})")
    client = GLPIClient(base_url=GLPI_URL, app_token=GLPI_APP_TOKEN,
                        user_token=GLPI_USER_TOKEN or None,
                        login=GLPI_LOGIN or None, password=GLPI_PASSWORD or None,
                        persistent=True)
    client.init_session()
    try:
        pool = fetch_pool(client, since, limit=5000)
    finally:
        client.kill_session()
    print(f"Выгружено размеченных: {len(pool)}")
    out = ROOT / "eval" / "ppc" / "out" / "prod_pool_30d.parquet"
    save_pool(pool, str(out))
    # сводка категорий когорты
    from collections import Counter
    vc = Counter(str(r.get("category") or "") for r in pool)
    print("топ-15 категорий:")
    for cat, n in vc.most_common(15):
        print(f"  {n:5d}  {cat}")
    for tag in ("Оборудование > Прочее оборудование",
                "Оборудование > Инженерное оборудование > Электрооборудование",
                "Оборудование > Инженерное оборудование > ОВиК"):
        print(f"  [{tag}] = {vc[tag]}")
    print("OK ->", out)


if __name__ == "__main__":
    main()
