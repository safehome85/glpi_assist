import os
#!/usr/bin/env python3
"""Одноразовый засев локального (docker) GLPI категориями боевой таксономии.

Пишет категории плоским списком: имя = полный путь («Родитель > Ребёнок»).
Нужен только для dev-контура (боевой GLPI не трогаем — правило проекта).
Запуск: env -u PYTHONPATH .venv/bin/python deploy/dev/seed_taxonomy.py
"""
import json
import sys
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from assist.paths import TAXONOMY_FILE  # noqa: E402

BASE = "http://localhost:8081"
APP_TOKEN = os.getenv("GLPI_APP_TOKEN", "")


def main() -> None:
    cats = [c for c in json.load(open(TAXONOMY_FILE, encoding="utf-8"))["categories"] if c]
    s = requests.Session()
    r = s.get(f"{BASE}/apirest.php/initSession", params={"login": "glpi", "password": "glpi"},
              headers={"App-Token": APP_TOKEN}, timeout=20)
    tok = r.json()["session_token"]
    h = {"Session-Token": tok, "App-Token": APP_TOKEN, "Content-Type": "application/json"}

    ok = skip = fail = 0
    for name in cats:
        # дедуп по точному имени (комплит name в плоском засеве = полное имя)
        chk = s.get(f"{BASE}/apirest.php/search/ITILCategory",
                    params={"criteria[0][field]": "1", "criteria[0][searchtype]": "equals",
                            "criteria[0][value]": name, "forcedisplay[0]": "1"},
                    headers=h, timeout=20)
        if chk.status_code == 200 and chk.json().get("totalcount", 0) > 0:
            skip += 1
            continue
        r2 = s.post(f"{BASE}/apirest.php/ITILCategory",
                    json={"input": {"name": name, "is_active": 1, "entities_id": 0, "is_recursive": 1}},
                    headers=h, timeout=20)
        if r2.status_code in (200, 201):
            ok += 1
        else:
            fail += 1
            if fail <= 3:
                print("FAIL", name, r2.status_code, r2.text[:120])
    print(f"created={ok} skipped={skip} failed={fail}")


if __name__ == "__main__":
    main()
