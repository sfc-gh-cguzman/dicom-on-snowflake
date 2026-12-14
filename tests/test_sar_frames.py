"""SAR serverless frame path: SNOWDICOM_READ_FRAMES via the caller's connection."""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "assets/dicomweb/gateway"))
from snowdicom import frame_reader, frames  # noqa: E402

MiB = 1024 * 1024


class FakeConn:
    """Serves SNOWDICOM_READ_FRAMES from an in-memory file; [] when not visible."""

    def __init__(self, data: bytes | None):
        self.data, self.calls = data, []

    def cursor(self):
        conn = self

        class Cur:
            def execute(self, sql, binds):
                conn.calls.append((sql, binds))
                sop, ranges = binds[0], json.loads(binds[1])
                self.rows = [] if conn.data is None else [
                    (i, conn.data[o:o + n]) for i, (o, n) in enumerate(ranges)]

            def fetchall(self):
                return self.rows

            def close(self):
                pass

        return Cur()


def test_mode_defaults_to_pread_and_rejects_unknown(monkeypatch):
    monkeypatch.delenv("SNOWDICOM_FRAME_READER", raising=False)
    assert frame_reader.mode() == "pread"
    monkeypatch.setenv("SNOWDICOM_FRAME_READER", "mount")
    with pytest.raises(RuntimeError):
        frame_reader.mode()


def test_split_caps_pieces():
    assert frame_reader.split(10, 0) == [(10, 0)]
    assert frame_reader.split(0, 20 * MiB) == [(0, 8 * MiB), (8 * MiB, 8 * MiB), (16 * MiB, 4 * MiB)]


def test_sql_read_returns_exact_bytes_and_never_sends_a_path(monkeypatch):
    monkeypatch.setenv("SNOWDICOM_FRAME_READER", "sql")
    data = bytes(range(256)) * (40 * 4096)  # 40 MiB
    conn = FakeConn(data)
    refs = [frames.FrameRef(5, 100), frames.FrameRef(1 * MiB, 17 * MiB)]
    out = frame_reader.read(conn, "1.2.3", "secret/path.dcm", refs)
    assert out == [data[5:105], data[MiB:18 * MiB]]
    sql, binds = conn.calls[0]
    assert "SNOWDICOM_READ_FRAMES" in sql and binds[0] == "1.2.3"
    assert "secret/path.dcm" not in json.dumps(binds)
    assert len(conn.calls) == 1  # one round trip for the whole request


def test_sql_read_no_rows_is_not_visible(monkeypatch):
    monkeypatch.setenv("SNOWDICOM_FRAME_READER", "sql")
    with pytest.raises(frame_reader.NotVisible):
        frame_reader.read(FakeConn(None), "1.2.3", "p", [frames.FrameRef(0, 10)])


def test_pread_mode_does_not_touch_sql(monkeypatch):
    monkeypatch.setenv("SNOWDICOM_FRAME_READER", "pread")
    monkeypatch.setattr(frames, "read_frames_warm", lambda p, r: [b"x"] * len(r))
    conn = FakeConn(b"")
    assert frame_reader.read(conn, "1.2.3", "p", [frames.FrameRef(0, 1)]) == [b"x"]
    assert conn.calls == []


# --- series warm-up cache --------------------------------------------------
class SeriesConn:
    """Serves SNOWDICOM_READ_SERIES and SNOWDICOM_READ_FRAMES from {sop: bytes}."""

    def __init__(self, files, fail_series=False):
        self.files, self.fail_series, self.calls, self.closed = files, fail_series, [], 0

    def close(self):
        self.closed += 1

    def cursor(self):
        conn = self

        class Cur:
            def execute(self, sql, binds):
                conn.calls.append(sql.split("TABLE(")[1].split("(")[0])
                if "SERIES" in sql:
                    if conn.fail_series:
                        raise RuntimeError("boom")
                    plan = json.loads(binds[1])
                    self.rows = [(sop, i, conn.files[sop][o:o + n])
                                 for sop, rs in plan.items() for i, (o, n) in enumerate(rs)]
                else:
                    sop, rs = binds[0], json.loads(binds[1])
                    self.rows = [(i, conn.files[sop][o:o + n]) for i, (o, n) in enumerate(rs)]

            def __iter__(self):
                return iter(self.rows)

            def fetchall(self):
                return self.rows

            def close(self):
                pass

        return Cur()


def _manifest(files):
    m = frames.SeriesManifest("1.2.series")
    for sop in files:
        m.add_arithmetic(sop, f"{sop}.dcm", "1.2.840.10008.1.2.1", 10, 4, 4, 16, 1, 2)
    return m


@pytest.fixture()
def fresh_cache(monkeypatch):
    monkeypatch.setattr(frame_reader, "cache", frame_reader.FrameCache(10 * MiB))


def test_first_request_warms_series_then_serves_from_cache(fresh_cache):
    files = {f"sop{i}": bytes(range(256)) for i in range(3)}
    m = _manifest(files)
    warm_conn = SeriesConn(files)
    req_conn = SeriesConn(files)
    ref = m.frame("sop1", 2)
    out, how = frame_reader.read_cached(req_conn, lambda: warm_conn, m, "sop1", [ref])
    assert out == [files["sop1"][ref.offset:ref.offset + ref.length]] and how == "sql"
    assert req_conn.calls == ["SNOWDICOM_READ_FRAMES"]  # first frame not blocked on the series
    for _ in range(100):  # background warm-up
        if warm_conn.closed:
            break
        time.sleep(0.01)
    assert warm_conn.calls == ["SNOWDICOM_READ_SERIES"] and warm_conn.closed == 1
    out2, how2 = frame_reader.read_cached(req_conn, lambda: warm_conn, m, "sop2", [m.frame("sop2", 1)])
    assert how2 == "sql-cache" and req_conn.calls == ["SNOWDICOM_READ_FRAMES"] and len(warm_conn.calls) == 1


def test_failed_warm_falls_back_to_direct_read(fresh_cache):
    files = {"sop0": bytes(range(256))}
    m = _manifest(files)
    req_conn = SeriesConn(files)
    ref = m.frame("sop0", 1)
    out, how = frame_reader.read_cached(req_conn, lambda: SeriesConn(files, fail_series=True), m, "sop0", [ref])
    assert how == "sql" and req_conn.calls == ["SNOWDICOM_READ_FRAMES"]
    assert out == [files["sop0"][ref.offset:ref.offset + ref.length]]


def test_frame_cache_evicts_lru_by_bytes():
    c = frame_reader.FrameCache(10)
    c.put(("a", 0, 6), b"x" * 6)
    c.put(("b", 0, 6), b"y" * 6)
    assert c.get(("a", 0, 6)) is None and c.get(("b", 0, 6)) == b"y" * 6
    assert c.stats()["bytes"] == 6
