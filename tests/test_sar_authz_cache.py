"""Per-caller authorization cache (SNOWDICOM_AUTHZ_TTL): fewer queries, same answers."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "assets/dicomweb/gateway"))
dicomweb = pytest.importorskip("snowdicom.dicomweb", reason="fastapi/connector not installed")
from snowdicom.auth import Caller  # noqa: E402

VISIBLE = {"tok-a": {"s1", "s2"}, "tok-b": set()}


@pytest.fixture()
def calls(monkeypatch):
    seen = []

    def visible(conn, series):
        seen.append(conn)
        return frozenset(VISIBLE[conn])

    monkeypatch.setattr(dicomweb.queries, "visible_instances", visible)
    monkeypatch.setattr(dicomweb.queries, "instance_frame_access",
                        lambda conn, se, sop: sop in VISIBLE[conn])
    monkeypatch.setattr(dicomweb, "_AUTHZ", {})
    return seen


def test_off_by_default_uses_point_lookup(monkeypatch, calls):
    monkeypatch.delenv("SNOWDICOM_AUTHZ_TTL", raising=False)
    assert dicomweb._caller_may_see("tok-a", Caller("A", "tok-a"), "se", "s1")
    assert calls == []


def test_one_query_per_caller_and_series(monkeypatch, calls):
    monkeypatch.setenv("SNOWDICOM_AUTHZ_TTL", "30")
    a = Caller("A", "tok-a")
    assert all(dicomweb._caller_may_see("tok-a", a, "se", s) for s in ("s1", "s2", "s1"))
    assert calls == ["tok-a"]


def test_never_shared_across_callers(monkeypatch, calls):
    monkeypatch.setenv("SNOWDICOM_AUTHZ_TTL", "30")
    assert dicomweb._caller_may_see("tok-a", Caller("A", "tok-a"), "se", "s1")
    # B asks for the same series right after A: B gets B's own policy answer.
    assert not dicomweb._caller_may_see("tok-b", Caller("B", "tok-b"), "se", "s1")
    assert calls == ["tok-a", "tok-b"]


def test_expires(monkeypatch, calls):
    monkeypatch.setenv("SNOWDICOM_AUTHZ_TTL", "30")
    a = Caller("A", "tok-a")
    dicomweb._caller_may_see("tok-a", a, "se", "s1")
    key = ("tok-a", "se")
    dicomweb._AUTHZ[key] = (dicomweb._AUTHZ[key][0] - 31, dicomweb._AUTHZ[key][1])
    dicomweb._caller_may_see("tok-a", a, "se", "s1")
    assert calls == ["tok-a", "tok-a"]
