"""Инфраструктурные тесты ядра (п. 1.7 docs/TEST-PLAN.md + ASSIST_ENV_FILE + сессия _ping_llm)."""
from __future__ import annotations

import threading
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from assist import security, settings
from assist.glpi_client import GLPIClient
from assist.main import create_app


def _make_request(headers: dict) -> Request:
    raw_headers = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in headers.items()]
    return Request({"type": "http", "headers": raw_headers})


def test_glpi_client_is_strictly_get_only():
    """Жёсткое правило №1: в GLPIClient нет публичных write-методов."""
    forbidden_prefixes = ("create_", "update_", "delete_", "post_", "put_", "patch_", "write_", "set_")
    public_methods = [
        name for name in dir(GLPIClient)
        if not name.startswith("_") and callable(getattr(GLPIClient, name))
    ]
    violating = [m for m in public_methods if m.startswith(forbidden_prefixes)]
    assert violating == [], f"Найдены запрещённые write-методы в GLPIClient: {violating}"


@pytest.mark.parametrize(
    "configured_token,headers,expect_ok",
    [
        ("my-secret", {"X-Assist-Token": "my-secret"}, True),
        ("my-secret", {"X-Pilot-Token": "my-secret"}, True),
        ("my-secret", {"X-Assist-Token": "wrong"}, False),
        ("my-secret", {}, False),
        ("", {}, True),
    ],
)
def test_security_check_token_parameterized(monkeypatch, configured_token, headers, expect_ok):
    monkeypatch.setattr(security, "ASSISTANT_TOKEN", configured_token)
    monkeypatch.setattr(security, "_warned_empty_token", False)
    req = _make_request(headers)
    if expect_ok:
        security.check_token(req)
    else:
        with pytest.raises(HTTPException) as exc:
            security.check_token(req)
        assert exc.value.status_code == 401


def test_settings_defaults_and_env_file_resolution(tmp_path, monkeypatch):
    assert settings.PANEL_CONF_THRESHOLD == 0.95
    assert settings.PANEL_TOP_N == 3
    custom_env = tmp_path / ".env.custom"
    custom_env.write_text("ASSIST_PORT=9999\n", encoding="utf-8")
    monkeypatch.setenv("ASSIST_ENV_FILE", str(custom_env))
    assert settings.resolve_env_file() == Path(custom_env)
    monkeypatch.delenv("ASSIST_ENV_FILE", raising=False)
    assert settings.resolve_env_file() == settings.BASE_DIR / ".env"


def test_create_app_start_jobs_false_does_not_spawn_background_threads(fake_svc):
    before = {t.name for t in threading.enumerate() if t.name.startswith("assist-")}
    app = create_app(svc=fake_svc, start_jobs=False)
    with TestClient(app):
        during = {t.name for t in threading.enumerate() if t.name.startswith("assist-")}
    assert during - before == set()


def test_ping_llm_reuses_llm_session_when_available(fake_svc, monkeypatch):
    from assist.features.categories import routes

    calls = []

    class DummyResp:
        status_code = 200

    class DummySession:
        def post(self, url, **kwargs):
            calls.append((url, kwargs))
            return DummyResp()

    fake_svc.llm = type("L", (), {"api_key": "k", "model": "m", "_session": DummySession()})()
    monkeypatch.setattr("assist.settings.LLM_BASE_URL", "https://llm.example.com/v1")
    res = routes._ping_llm(fake_svc)
    assert res["llm_ok"] is True
    assert len(calls) == 1
    assert calls[0][0] == "https://llm.example.com/v1/chat/completions"


def test_bridge_manifest_trusted_ips_filter(client, monkeypatch):
    monkeypatch.setattr("assist.settings.TRUSTED_PROXY_IPS", {"192.0.2.11"})
    r_denied = client.get("/bridge-manifest.json")
    assert r_denied.status_code == 403

    monkeypatch.setattr("assist.settings.TRUSTED_PROXY_IPS", {"testclient", "127.0.0.1"})
    r_allowed = client.get("/bridge-manifest.json")
    assert r_allowed.status_code == 200
    assert r_allowed.json()["token"] == "secret-token"

