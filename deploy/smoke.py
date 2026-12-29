"""Smoke-тест реального контура v2: GLPI (GET) + LLM + SQLite, без фоновых потоков.

Поднимает приложение с боевыми компонентами (но без poller/reconcile), проверяет
/health, /bridge-manifest.json и один реальный /api/v1/categories/suggest.
Запуск:  env -u PYTHONPATH .venv/bin/python deploy/smoke.py [ticket_id]
"""
import json
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import uvicorn

from assist import storage
from assist.main import create_app
from assist.paths import DB_PATH


def wait_health(port: int, timeout: float = 30.0) -> bool:
    import urllib.request

    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=3) as r:
                return r.status == 200
        except Exception:
            time.sleep(0.5)
    return False


def main() -> None:
    ticket_id = int(sys.argv[1]) if len(sys.argv) > 1 else 0
    from assist.security import ASSISTANT_TOKEN  # noqa
    from assist.settings import ASSISTANT_TOKEN as TOKEN

    app = create_app(start_jobs=False)  # боевые компоненты, но без фоновых потоков

    config = uvicorn.Config(app, host="127.0.0.1", port=8777, log_level="warning")
    server = uvicorn.Server(config)
    t = threading.Thread(target=server.run, daemon=True)
    t.start()

    import urllib.request

    assert wait_health(8777), "сервер не поднялся"
    with urllib.request.urlopen("http://127.0.0.1:8777/health") as r:
        health = json.load(r)
    print("HEALTH:", json.dumps(health, ensure_ascii=False))

    with urllib.request.urlopen("http://127.0.0.1:8777/bridge-manifest.json") as r:
        m = json.load(r)
    print("MANIFEST: version=%s features=%s api_base=%s token=%s..." % (
        m.get("version"), [f["name"] for f in m.get("features", [])],
        m.get("api_base"), (m.get("token") or "")[:6]))

    if ticket_id:
        req = urllib.request.Request(
            f"http://127.0.0.1:8777/api/v1/categories/suggest",
            data=json.dumps({"ticket_id": ticket_id}).encode(),
            headers={"Content-Type": "application/json", "X-Assist-Token": TOKEN},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=120) as r:
            res = json.load(r)
        print(f"SUGGEST #{ticket_id}:", json.dumps(res, ensure_ascii=False)[:600])
        cached = storage.get_cached(str(DB_PATH), ticket_id)
        print("CACHED:", json.dumps(cached, ensure_ascii=False)[:400] if cached else None)

    server.should_exit = True
    t.join(timeout=10)
    print("SMOKE OK")


if __name__ == "__main__":
    main()
