"""Anti-regression: the SAR manifest must keep the serverless contract.

Each setting below was a real failure on SAR (2026-12-13/14), and each has an
SPCS default that silently breaks serverless:
  * joined caller token        -> no caller session on serverless
  * caller-connection TTL is a deliberate choice (60 s, keyed by token); it
    must stay bounded, never unlimited
  * pread frame reader         -> no stage volume on serverless: every frame fails
  * unqualified frame function -> resolves in SNOWDICOM_DB.IMAGING, not SNOWDICOM_APP_DB.APP
And the serving code must never reach the stage-volume path in SQL mode.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

GATEWAY = Path(__file__).resolve().parents[1] / "assets/dicomweb/gateway"
MANIFEST = yaml.safe_load((GATEWAY / "app.yml").read_text())
ENV = {e["name"]: str(e["value"]) for e in MANIFEST.get("environment_variables", [])}


def test_manifest_is_v2_serverless_python():
    assert MANIFEST["version"] == 2
    assert MANIFEST["compute_resource"] == "SERVERLESS"
    assert MANIFEST["runtime"] == "python"


@pytest.mark.parametrize("name,value", [
    ("SNOWDICOM_CALLER_TOKEN_MODE", "alone"),
    ("SNOWDICOM_FRAME_READER", "sql"),
])
def test_serverless_settings(name, value):
    assert ENV.get(name) == value, f"{name} must be {value!r} on SAR"


@pytest.mark.parametrize("name", ["SNOWDICOM_FRAME_FUNCTION", "SNOWDICOM_SERIES_FUNCTION"])
def test_frame_functions_are_fully_qualified(name):
    assert ENV.get(name, "").count(".") == 2, f"{name} must be DB.SCHEMA.NAME"


def test_wado_routes_gate_stage_volume_reads_on_mode():
    """Every frames.MOUNT / read_frames_warm use in dicomweb.py sits behind a mode check."""
    src = (GATEWAY / "snowdicom/dicomweb.py").read_text()
    tree = ast.parse(src)
    offenders = []
    for fn in [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]:
        body = ast.get_source_segment(src, fn) or ""
        touches = "frames.MOUNT" in body or "read_frames_warm" in body or "os.pread" in body
        if touches and "frame_reader.mode()" not in body and fn.name not in ("_is_warm",):
            offenders.append(fn.name)
    assert not offenders, f"stage-volume reads without a frame_reader.mode() gate: {offenders}"


def test_session_ttl_is_bounded():
    ttl = int(ENV.get("SNOWDICOM_SESSION_TTL", "-1"))
    assert 0 <= ttl <= 300, "caller connections must expire within 5 minutes"


def test_authz_ttl_is_bounded():
    ttl = float(ENV.get("SNOWDICOM_AUTHZ_TTL", "0"))
    assert 0 <= ttl <= 60, "cached authorization must expire within 60 s"


def test_tile_metadata_and_icon():
    # v2 applies the manifest declaratively: a field left out is cleared on the
    # service at the next deploy, so the Snowsight tile loses its image/label.
    for key in ("label", "description", "icon"):
        assert MANIFEST.get(key), f"app.yml must set {key}"
    icon = GATEWAY / MANIFEST["icon"]
    assert icon.is_file(), f"{icon} missing"
    svg = icon.read_text()
    assert svg.lstrip().startswith("<svg"), "icon must start with <svg"
    # A bounding-box gradient on a straight vertical stroke has zero width and
    # renders nothing; the snowflake's stems disappeared that way.
    if "linearGradient" in svg:
        assert 'gradientUnits="userSpaceOnUse"' in svg
