"""Общие фикстуры тестов."""
import os
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
os.environ.setdefault("ASSIST_DB_PATH", "")  # не мешать

import sys

sys.path.insert(0, str(SRC))

from fastapi.testclient import TestClient  # noqa: E402

from assist import security  # noqa: E402
from assist.main import create_app  # noqa: E402


class FakeSvc:
    """Минимальный фейк сервиса для HTTP-тестов (ядро без LLM/GLPI)."""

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
def fake_svc(tmp_path):
    return FakeSvc(tmp_path)


@pytest.fixture()
def client(fake_svc, monkeypatch):
    """Общий TestClient (test_api.py имеет свою копию — она приоритетнее для своих тестов)."""
    monkeypatch.setattr(security, "ASSISTANT_TOKEN", "secret-token")
    monkeypatch.setattr("assist.settings.ASSISTANT_TOKEN", "secret-token")
    app = create_app(svc=fake_svc, start_jobs=False)
    with TestClient(app) as c:  # контекст запускает lifespan → app.state.svc
        yield c
