"""Тесты HTTP-слоя (TestClient, фейковый сервис)."""
import pytest
from fastapi.testclient import TestClient

from assist import security
from assist.main import create_app


class FakeSvc:
    def __init__(self, tmp_path):
        self.db_path = str(tmp_path / "fake.sqlite3")
        self.pool = []
        self.pool_ts = 0.0
        self.last_poll = None
        self.last_reconcile = None
        self.model_label = "fake-model"
        self.prompt_hash = "abc123"
        self.predict_and_cache_calls = []

    def suggest_by_id(self, ticket_id):
        if ticket_id == 1:
            return {"found": True, "ticket_id": 1, "category": "Cat > Leaf", "confidence": 0.9,
                    "alternatives": ["A"], "reason": "r", "needs_review": False, "model": "fake-model"}
        if ticket_id == 404:
            return {"found": False, "error": "заявка не найдена", "status": 404}
        return {"found": False, "error": "модель недоступна", "status": 502}

    def predict_ticket(self, **kw):
        return {"category": "Cat > Leaf", "confidence": 0.9, "alternatives": [],
                "reason": "r", "needs_review": False, "model": "fake-model"}

    def predict_and_cache(self, tid, result):
        self.predict_and_cache_calls.append(tid)

    def attach_ids(self, result):
        result.setdefault("alternative_ids", [None] * len(result.get("alternatives") or []))
        return result


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(security, "ASSISTANT_TOKEN", "secret-token")
    monkeypatch.setattr("assist.settings.ASSISTANT_TOKEN", "secret-token")  # для манифеста моста
    app = create_app(svc=FakeSvc(tmp_path), start_jobs=False)
    with TestClient(app) as c:  # контекст запускает lifespan → app.state.svc
        yield c


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["model"] == "fake-model"
    assert body["prompt_hash"] == "abc123"


def test_auth_required(client):
    assert client.post("/api/v1/events", json={"ticket_id": 1, "type": "shown"}).status_code == 401
    ok = client.post("/api/v1/events", json={"ticket_id": 1, "type": "shown"},
                     headers={"X-Assist-Token": "secret-token"})
    assert ok.status_code == 200
    # старый заголовок тоже принимается
    ok2 = client.post("/api/v1/events", json={"ticket_id": 1, "type": "shown"},
                      headers={"X-Pilot-Token": "secret-token"})
    assert ok2.status_code == 200


def test_suggest_found_and_status_mapping(client):
    r = client.post("/api/v1/categories/suggest", json={"ticket_id": 1},
                    headers={"X-Assist-Token": "secret-token"})
    assert r.status_code == 200
    assert r.json()["found"] is True and r.json()["category"] == "Cat > Leaf"

    r404 = client.post("/api/v1/categories/suggest", json={"ticket_id": 404},
                       headers={"X-Assist-Token": "secret-token"})
    assert r404.status_code == 404

    r502 = client.post("/api/v1/categories/suggest", json={"ticket_id": 999},
                       headers={"X-Assist-Token": "secret-token"})
    assert r502.status_code == 502


def test_suggest_tolerates_form_content_type(client):
    """Прокси api.php 1.3.0 пересылает POST без Content-Type (curl шлёт
    form-urlencoded) — ядро обязано распарсить JSON из тела, а не отдать 422."""
    r = client.post("/api/v1/categories/suggest", content=b'{"ticket_id": 1}',
                    headers={"X-Assist-Token": "secret-token",
                             "Content-Type": "application/x-www-form-urlencoded"})
    assert r.status_code == 200, r.text
    assert r.json()["found"] is True and r.json()["category"] == "Cat > Leaf"


def test_cached_endpoint(client):
    from assist import storage
    svc = client.app.state.svc
    storage.init_db(svc.db_path)
    storage.cache_prediction(svc.db_path, 5, svc.prompt_hash, {
        "category": "Cat > Leaf", "confidence": 0.9, "alternatives": [],
        "reason": "", "needs_review": False, "model": "m"})
    r = client.get("/api/v1/categories/cached/5", headers={"X-Assist-Token": "secret-token"})
    assert r.json()["found"] is True
    # протухший prompt_hash не должен отдаваться как актуальный кэш
    storage.cache_prediction(svc.db_path, 7, "stale-hash", {
        "category": "Cat > Old", "confidence": 0.9, "alternatives": [],
        "reason": "", "needs_review": False, "model": "m"})
    r_stale = client.get("/api/v1/categories/cached/7", headers={"X-Assist-Token": "secret-token"})
    assert r_stale.json()["found"] is False
    r2 = client.get("/api/v1/categories/cached/6", headers={"X-Assist-Token": "secret-token"})
    assert r2.json()["found"] is False


def test_predict_text_empty_rejected(client):
    r = client.post("/api/v1/categories/predict-text", json={"title": "", "description": ""},
                    headers={"X-Assist-Token": "secret-token"})
    assert r.status_code == 400


def test_predict_text_ok(client):
    r = client.post("/api/v1/categories/predict-text",
                    json={"title": "Не работает принтер", "description": "касса 4", "ticket_id": 12},
                    headers={"X-Assist-Token": "secret-token"})
    assert r.status_code == 200
    assert r.json()["found"] is True
    assert client.app.state.svc.predict_and_cache_calls == [12]


def test_feedback_writes_correction(client, tmp_path, monkeypatch):
    from assist.features.categories.corrections import CorrectionStore

    monkeypatch.setattr("assist.paths.CORRECTIONS_FILE", tmp_path / "corr.json")
    r = client.post("/api/v1/feedback",
                    json={"ticket_id": 3, "chosen": "Сервис > Прочее", "suggested": "Cat > Leaf"},
                    headers={"X-Assist-Token": "secret-token"})
    assert r.status_code == 200
    store = CorrectionStore(str(tmp_path / "corr.json"))
    assert store.contains(3)


def test_stats(client):
    from assist import storage
    svc = client.app.state.svc
    storage.init_db(svc.db_path)
    storage.log_event(svc.db_path, 1, "shown", {})
    storage.log_event(svc.db_path, 1, "applied", {})
    r = client.get("/api/v1/stats", headers={"X-Assist-Token": "secret-token"})
    body = r.json()
    assert body["week"]["shown"] >= 1
    assert body["week"]["applied"] >= 1


def test_bridge_manifest_and_js(client):
    m = client.get("/bridge-manifest.json")
    assert m.status_code == 200
    body = m.json()
    assert body["api_base"] == "/api/v1"
    assert body["token"] == "secret-token"
    assert body["panel"]["conf_threshold"] == 0.95
    js = client.get("/bridge.js")
    if js.status_code == 200:  # файл появится после порта панели
        assert "javascript" in js.headers["content-type"]
        assert js.headers.get("cache-control") == "no-cache"
