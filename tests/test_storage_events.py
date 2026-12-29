"""Тесты телеметрии и хранилища событий (основа отчётов применимости).

Критичный путь после фикса CSRF (02.11.2026): POST-события моста долго падали
403 и телеметрия не писалась — эти тесты держат /events и storage на замке.
"""
import json
from contextlib import closing
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from assist import security, storage
from assist.main import create_app


@pytest.fixture()
def db(tmp_path):
    path = str(tmp_path / "storage.sqlite3")
    storage.init_db(path)
    return path


def test_log_event_roundtrip(db):
    storage.log_event(db, 7, "shown", {"category": "A > B", "confidence": 0.9})
    with closing(storage.connect(db)) as conn, conn:
        row = conn.execute(
            "SELECT ticket_id, type, payload FROM events WHERE ticket_id=7"
        ).fetchone()
    assert row["ticket_id"] == 7
    assert row["type"] == "shown"
    assert json.loads(row["payload"])["category"] == "A > B"


def test_recent_event_ticket_ids_filters_types_and_days(db):
    storage.log_event(db, 1, "shown", {})
    storage.log_event(db, 2, "applied", {})
    storage.log_event(db, 3, "undo", {})
    got = storage.recent_event_ticket_ids(db, ["shown", "applied"], days=7, limit=10)
    assert sorted(got) == [1, 2]
    got2 = storage.recent_event_ticket_ids(db, ["applied"], days=7, limit=10)
    assert got2 == [2]


def test_recent_event_ticket_ids_respects_limit(db):
    for i in range(5):
        storage.log_event(db, i + 1, "shown", {})
    got = storage.recent_event_ticket_ids(db, ["shown"], days=7, limit=3)
    assert len(got) == 3


def test_event_type_counts(db):
    storage.log_event(db, 1, "shown", {})
    storage.log_event(db, 2, "shown", {})
    storage.log_event(db, 3, "applied", {})
    counts = storage.event_type_counts(db, days=7)
    assert counts["shown"] == 2
    assert counts["applied"] == 1
    assert counts.get("undo", 0) == 0


def test_cache_prediction_roundtrip(db):
    result = {"found": True, "category": "A > B", "confidence": 0.95,
              "alternatives": ["C"], "reason": "r"}
    storage.cache_prediction(db, 5, "hash1", result)
    cached = storage.get_cached(db, 5)
    assert cached is not None
    assert cached["category"] == "A > B"
    assert cached["confidence"] == 0.95
    assert storage.get_cached(db, 5, prompt_hash="hash1") is not None
    assert storage.get_cached(db, 5, prompt_hash="hash2") is None


def test_get_cached_bulk_single_query(db):
    storage.cache_prediction(db, 10, "h1", {"category": "Cat10", "confidence": 0.91})
    storage.cache_prediction(db, 20, "h1", {"category": "Cat20", "confidence": 0.82})
    storage.cache_prediction(db, 30, "old_h", {"category": "Cat30", "confidence": 0.99})
    bulk = storage.get_cached_bulk(db, [10, 20, 30, 40], prompt_hash="h1")
    assert set(bulk.keys()) == {10, 20}
    assert bulk[10]["category"] == "Cat10"
    assert bulk[20]["category"] == "Cat20"
    assert storage.get_cached_bulk(db, [], prompt_hash="h1") == {}


def test_has_fresh_prediction_window(db):
    result = {"found": True, "category": "A", "confidence": 0.9,
              "alternatives": [], "reason": "r"}
    storage.cache_prediction(db, 9, "hashX", result)
    now = datetime.now()
    assert storage.has_fresh_prediction(db, 9, "hashX", (now - timedelta(hours=1)).isoformat())
    assert not storage.has_fresh_prediction(db, 9, "hashX", (now + timedelta(hours=1)).isoformat())
    assert not storage.has_fresh_prediction(db, 9, "other", (now - timedelta(hours=1)).isoformat())


def test_cleanup_old_predictions(db):
    result = {"found": True, "category": "A", "confidence": 0.9,
              "alternatives": [], "reason": "r"}
    storage.cache_prediction(db, 1, "h", result)
    storage.cache_prediction(db, 2, "h", result)
    # подсунем старую дату второй записи
    with closing(storage.connect(db)) as conn, conn:
        conn.execute("UPDATE predictions SET created_at='2000-01-01T00:00:00' WHERE ticket_id=2")
    deleted = storage.cleanup_old_predictions(db, days=30)
    assert deleted == 1
    assert storage.get_cached(db, 1) is not None
    assert storage.get_cached(db, 2) is None


class FakeSvc:
    def __init__(self, db):
        self.db_path = db


@pytest.fixture()
def client(db):
    monkey = pytest.MonkeyPatch()
    monkey.setattr(security, "ASSISTANT_TOKEN", "secret-token")
    monkey.setattr("assist.settings.ASSISTANT_TOKEN", "secret-token")
    app = create_app(svc=FakeSvc(db), start_jobs=False)
    with TestClient(app) as c:
        yield c
    monkey.undo()


def _post_event(client, payload):
    return client.post("/api/v1/events", json=payload,
                       headers={"X-Assist-Token": "secret-token"})


def test_events_route_writes_event(client, db):
    r = _post_event(client, {"ticket_id": 3, "type": "shown",
                             "category": "A > B", "confidence": 0.9})
    assert r.status_code == 200
    assert r.json() == {"ok": True}
    counts = storage.event_type_counts(db, days=1)
    assert counts["shown"] == 1


def test_events_route_rejects_non_dict(client):
    r = client.post("/api/v1/events", content=b'"string"',
                    headers={"X-Assist-Token": "secret-token",
                             "Content-Type": "application/json"})
    assert r.status_code == 400


def test_events_route_missing_type_defaults_unknown(client, db):
    r = _post_event(client, {"ticket_id": 5})
    assert r.status_code == 200
    counts = storage.event_type_counts(db, days=1)
    assert counts["unknown"] == 1


def test_events_route_requires_auth(client):
    assert client.post("/api/v1/events", json={"ticket_id": 1, "type": "shown"}).status_code == 401
