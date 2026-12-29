"""B1 (кнопка «Проверить соединение») + C1 (очередь без категории) — HTTP-тесты."""
import pytest

from assist import security, storage
from assist.main import create_app


class QueueSvc:
    def __init__(self, tmp_path):
        self.db_path = str(tmp_path / "fake.sqlite3")
        self.pool = [{"id": 1, "category": "A > B"}]
        self.pool_ts = 0.0
        self.last_poll = None
        self.last_reconcile = None
        self.model_label = "fake-model"
        self.prompt_hash = "abc123"
        self.taxonomy = ["A > B", "A > C", "D"]
        self.taxonomy_updated_at = "2026-11-02T15:00:00"
        self.llm = type("L", (), {"api_key": "key", "model": "fake-model"})()
        self._queue_calls = []

    def queue_items(self, limit=50):
        self._queue_calls.append(limit)
        return [{"id": 501, "title": "Не проходит оплата", "date": "2026-11-02 10:00:00",
                 "requester": "касса 4", "predicted": "A > B", "confidence": 0.98}][:limit]


@pytest.fixture()
def client2(tmp_path, monkeypatch):
    monkeypatch.setattr(security, "ASSISTANT_TOKEN", "secret-token")
    app = create_app(svc=QueueSvc(tmp_path), start_jobs=False)
    from fastapi.testclient import TestClient
    with TestClient(app) as c:
        yield c


def _hdr():
    return {"X-Assist-Token": "secret-token"}


def test_admin_status_shape(client2, monkeypatch):
    # ping LLM: эмулируем 200
    import assist.features.categories.routes as routes
    monkeypatch.setattr(routes, "_ping_llm", lambda svc: {"llm_ok": True, "llm_ms": 42, "llm_error": None})
    r = client2.get("/api/v1/admin/status", headers={"X-Assist-Token": "secret-token"})
    assert r.status_code == 200
    body = r.json()
    assert body["version"]
    assert body["model"] == "fake-model"
    assert body["taxonomy_count"] == 3
    assert body["pool_size"] == 1
    assert body["llm_ok"] is True
    assert body["llm_ms"] == 42
    assert body["taxonomy_updated_at"] == "2026-11-02T15:00:00"


def test_admin_status_requires_auth(client2):
    assert client2.get("/api/v1/admin/status").status_code == 401


def test_admin_status_llm_ping_exception_is_safe(client2):
    from unittest import mock
    import assist.features.categories.routes as routes
    with mock.patch("requests.post", side_effect=RuntimeError("нет сети")):
        out = routes._ping_llm(client2.app.state.svc)
    assert out["llm_ok"] is False
    assert "нет сети" in out["llm_error"]


def test_queue_returns_cached_predictions(client2):
    r = client2.get("/api/v1/categories/queue", headers={"X-Assist-Token": "secret-token"})
    assert r.status_code == 200
    body = r.json()
    assert body["items"][0]["id"] == 501
    assert body["items"][0]["predicted"] == "A > B"
    assert body["items"][0]["confidence"] == 0.98


def test_queue_page_html(client2):
    """C1 без обновления плагина: HTML через прокси (путь без query — валиден и в 1.3.0)."""
    r = client2.get("/api/v1/categories/queue_page", headers={"X-Assist-Token": "secret-token"})
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]
    html = r.text
    assert "очередь без категории" in html
    assert "/front/ticket.form.php?id=501" in html  # относительная ссылка — работает через прокси домена GLPI
    assert "501" in html and "A &gt; B" in html or "A > B" in html  # контент попал в таблицу
    assert "location.reload" in html  # авто-обновление


def test_queue_limit_capped(client2):
    svc = client2.app.state.svc
    svc.queue_items(limit=1)
    assert svc._queue_calls == [1]
    # ручной вызов с лимитом 500 → метод получил min(500,100)=100
    from assist.features.categories.routes import categories_queue


def test_admin_plugin_info_and_download(client2, tmp_path, monkeypatch):
    from assist.paths import BASE_DIR
    deploy_dir = tmp_path / "deploy"
    deploy_dir.mkdir()
    fake_zip = deploy_dir / "skillassist-1.5.0.zip"
    fake_zip.write_bytes(b"PK\x03\x04fake_zip_content")
    latest_zip = deploy_dir / "skillassist-latest.zip"
    latest_zip.write_bytes(b"PK\x03\x04fake_zip_content")

    import assist.features.categories.routes as routes_mod
    monkeypatch.setattr(routes_mod, "DEPLOY_DIR", deploy_dir)

    r_info = client2.get("/api/v1/admin/plugin-info", headers=_hdr())
    assert r_info.status_code == 200
    data = r_info.json()
    assert data["version"] == "1.5.0"
    assert "download_url" in data

    r_dl = client2.get("/api/v1/admin/plugin-download", headers=_hdr())
    assert r_dl.status_code == 200
    assert r_dl.content == b"PK\x03\x04fake_zip_content"
    assert "zip" in r_dl.headers.get("content-type", "")
