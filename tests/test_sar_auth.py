"""SAR serverless auth: caller token alone, one connection per request."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "assets/dicomweb/gateway"))
auth = pytest.importorskip("snowdicom.auth", reason="snowflake-connector-python not installed")


def test_joined_is_default_and_prefixes_container_token(monkeypatch):
    monkeypatch.delenv("SNOWDICOM_CALLER_TOKEN_MODE", raising=False)
    monkeypatch.setattr(auth, "_read_container_token", lambda: "CT")
    assert auth.caller_login_token("U") == "CT.U"


def test_alone_uses_header_token_and_never_reads_container_token(monkeypatch):
    monkeypatch.setenv("SNOWDICOM_CALLER_TOKEN_MODE", "alone")

    def boom():
        raise AssertionError("container token must not be read in alone mode")

    monkeypatch.setattr(auth, "_read_container_token", boom)
    assert auth.caller_login_token("U") == "U"


def test_unknown_mode_fails_closed(monkeypatch):
    monkeypatch.setenv("SNOWDICOM_CALLER_TOKEN_MODE", "owner")
    with pytest.raises(RuntimeError):
        auth.caller_login_token("U")


def test_ttl_zero_never_reuses(monkeypatch):
    opened = []
    monkeypatch.setattr(auth, "caller_session", lambda c: opened.append(c) or object())
    cache = auth.SessionCache(ttl_seconds=0)
    caller = auth.Caller(username="A", token="T")
    a, b = cache.get(caller), cache.get(caller)
    assert not cache.reuses and a is not b and len(opened) == 2


def test_ttl_positive_still_reuses(monkeypatch):
    monkeypatch.setattr(auth, "caller_session", lambda c: object())
    cache = auth.SessionCache(ttl_seconds=60)
    caller = auth.Caller(username="A", token="T")
    assert cache.reuses and cache.get(caller) is cache.get(caller)


def test_middleware_closes_request_connections(monkeypatch):
    testclient = pytest.importorskip("fastapi.testclient")
    from snowdicom import app as appmod

    closed = []

    class Conn:
        def close(self):
            closed.append(self)

    monkeypatch.setattr(auth, "caller_session", lambda c: Conn())
    monkeypatch.setattr(appmod.queries, "whoami", lambda conn: {"USR": "A", "ROLE": "R"})
    appmod.app.state.sessions = auth.SessionCache(ttl_seconds=0)
    r = testclient.TestClient(appmod.app).get(
        "/whoami",
        headers={"Sf-Context-Current-User": "A", "Sf-Context-Current-User-Token": "T"},
    )
    assert r.status_code == 200 and r.json()["identity_ok"] is True
    assert len(closed) == 1
