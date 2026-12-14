"""SAR viewer serving: OHIF files, SPA fallback, traversal refused, APIs win."""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "assets/dicomweb/gateway"))
testclient = pytest.importorskip("fastapi.testclient")


@pytest.fixture()
def client(tmp_path, monkeypatch):
    (tmp_path / "index.html").write_text("<div id=root></div>")
    (tmp_path / "app-config.js").write_text("window.config={}")
    (tmp_path / "a.wasm").write_bytes(b"\0asm")
    (tmp_path.parent / "secret.txt").write_text("nope")
    monkeypatch.setenv("SNOWDICOM_VIEWER_DIR", str(tmp_path))
    from snowdicom import app as appmod
    appmod = importlib.reload(appmod)
    return testclient.TestClient(appmod.app)


def test_index_and_spa_fallback_are_no_store(client):
    for path in ("/", "/viewer?StudyInstanceUIDs=1.2.3"):
        r = client.get(path)
        assert r.status_code == 200 and "root" in r.text
        assert r.headers["cache-control"] == "no-store"


def test_wasm_mime_and_cache(client):
    r = client.get("/a.wasm")
    assert r.headers["content-type"] == "application/wasm"
    assert r.headers["cache-control"].startswith("public")


def test_traversal_falls_back_to_index(client):
    r = client.get("/..%2Fsecret.txt")
    assert "nope" not in r.text


def test_api_routes_still_win(client):
    assert client.get("/healthz").text == "ok"
    assert client.get("/dicom-web/studies").status_code == 401  # no caller headers


def test_no_viewer_redirects_root_to_selftest(tmp_path, monkeypatch):
    monkeypatch.setenv("SNOWDICOM_VIEWER_DIR", str(tmp_path / "missing"))
    from snowdicom import app as appmod
    appmod = importlib.reload(appmod)
    r = testclient.TestClient(appmod.app).get("/", follow_redirects=False)
    assert r.status_code == 307 and r.headers["location"] == "/selftest"
