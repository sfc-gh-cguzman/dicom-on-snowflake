"""Where frame bytes come from: the stage volume (SPCS) or SQL (SAR serverless).

SNOWDICOM_FRAME_READER=pread  (default) os.pread against the mounted stage volume,
                          preferring the prefetcher's warm copy. Unchanged.
SNOWDICOM_FRAME_READER=sql    SNOWDICOM_READ_FRAMES(sop_uid, ranges) on the caller's
                          connection. The path is resolved inside SQL from the
                          policy-filtered DICOM_INSTANCE row, so this module never
                          passes a path and a caller who cannot see the instance
                          gets no rows.
"""

from __future__ import annotations

import json
import os

from . import frames

# One BINARY value per range. Larger reads are split and rejoined here.
MAX_RANGE_BYTES = 8 * 1024 * 1024


class NotVisible(LookupError):
    """SNOWDICOM_READ_FRAMES returned no rows: missing, or filtered by policy."""


def function_name() -> str:
    """SNOWDICOM_READ_FRAMES, qualified when it lives outside the session schema."""
    return os.environ.get("SNOWDICOM_FRAME_FUNCTION", "SNOWDICOM_READ_FRAMES")


def mode() -> str:
    m = os.environ.get("SNOWDICOM_FRAME_READER", "pread").strip().lower()
    if m not in ("pread", "sql"):
        raise RuntimeError(f"SNOWDICOM_FRAME_READER must be pread or sql, got {m!r}")
    return m


def split(offset: int, length: int, cap: int = MAX_RANGE_BYTES) -> list[tuple[int, int]]:
    """[offset, length) as consecutive pieces of at most cap bytes."""
    out = []
    end = offset + length
    while offset < end:
        n = min(cap, end - offset)
        out.append((offset, n))
        offset += n
    return out or [(offset, 0)]


def read_sql(conn, sop_uid: str, refs: list[frames.FrameRef]) -> list[bytes]:
    pieces: list[tuple[int, int]] = []
    owner: list[int] = []
    for i, r in enumerate(refs):
        for p in split(r.offset, r.length):
            pieces.append(p)
            owner.append(i)
    if not pieces:
        return []

    cur = conn.cursor()
    try:
        cur.execute(
            f"SELECT IDX, PAYLOAD FROM TABLE({function_name()}(%s, PARSE_JSON(%s)::ARRAY)) ORDER BY IDX",
            [sop_uid, json.dumps([list(p) for p in pieces])],
        )
        rows = cur.fetchall()
    finally:
        cur.close()
    if not rows:
        raise NotVisible(sop_uid)
    if len(rows) != len(pieces):
        raise RuntimeError(f"SNOWDICOM_READ_FRAMES returned {len(rows)} of {len(pieces)} ranges")

    out = [bytearray() for _ in refs]
    for idx, payload in rows:
        out[owner[int(idx)]] += bytes(payload or b"")
    return [bytes(b) for b in out]


def read(conn, sop_uid: str, rel_path: str, refs: list[frames.FrameRef]) -> list[bytes]:
    if mode() == "sql":
        return read_sql(conn, sop_uid, refs)
    return frames.read_frames_warm(rel_path, refs)


# ---------------------------------------------------------------------------
# Series warm-up (SQL mode)
#
# Every SNOWDICOM_READ_* call pays ~4-5 s of Python UDTF startup in the warehouse
# (measured 2026-12-14), so one query per frame cannot keep up with a viewer.
# The first frame request for a series reads the whole series in one
# SNOWDICOM_READ_SERIES query (117 frames / 61 MB in ~9 s) into a bounded
# in-process cache; the rest are served from memory.
#
# THE CACHE IS NOT AN AUTHORIZATION DECISION. Bytes are only looked up here
# after dicomweb._authorized_manifest has run this caller's own policy-filtered
# query for this instance. The warm-up itself runs as the requesting caller, so
# it can only ever read rows that caller may see.
# ---------------------------------------------------------------------------
import threading  # noqa: E402
from collections import OrderedDict  # noqa: E402

SERIES_BATCH_BYTES = 96 * 1024 * 1024
WARM_WAIT_SECONDS = float(os.environ.get("SNOWDICOM_WARM_WAIT_SECONDS", "45"))


def series_function_name() -> str:
    return os.environ.get("SNOWDICOM_SERIES_FUNCTION", "SNOWDICOM_READ_SERIES")


class FrameCache:
    """(sop_uid, offset, length) -> bytes, LRU, bounded by total bytes."""

    def __init__(self, max_bytes: int):
        self._max = max_bytes
        self._bytes = 0
        self._lock = threading.Lock()
        self._d: OrderedDict[tuple[str, int, int], bytes] = OrderedDict()

    def get(self, key):
        with self._lock:
            v = self._d.get(key)
            if v is not None:
                self._d.move_to_end(key)
            return v

    def put(self, key, value: bytes) -> None:
        if len(value) > self._max:
            return
        with self._lock:
            old = self._d.pop(key, None)
            if old is not None:
                self._bytes -= len(old)
            self._d[key] = value
            self._bytes += len(value)
            while self._bytes > self._max:
                _, v = self._d.popitem(last=False)
                self._bytes -= len(v)

    def stats(self) -> dict:
        with self._lock:
            return {"entries": len(self._d), "bytes": self._bytes, "max_bytes": self._max}


cache = FrameCache(int(os.environ.get("SNOWDICOM_FRAME_CACHE_MB", "1024")) * 1024 * 1024)
_inflight: dict[str, threading.Event] = {}
_inflight_lock = threading.Lock()


def _series_plan(manifest: frames.SeriesManifest) -> list[dict[str, list[list[int]]]]:
    """Every cacheable frame in the series, batched to SERIES_BATCH_BYTES."""
    batches: list[dict[str, list[list[int]]]] = [{}]
    size = 0
    for sop in manifest.instances():
        for n in range(1, manifest.frame_count(sop) + 1):
            ref = manifest.frame(sop, n)
            if ref is None or ref.length > MAX_RANGE_BYTES or cache.get((sop, ref.offset, ref.length)):
                continue
            if size + ref.length > SERIES_BATCH_BYTES and batches[-1]:
                batches.append({})
                size = 0
            batches[-1].setdefault(sop, []).append([ref.offset, ref.length])
            size += ref.length
    return [b for b in batches if b]


def warm_series(open_conn, manifest: frames.SeriesManifest) -> None:
    """Read the series into the cache on a connection from open_conn()."""
    conn = open_conn()
    try:
        for plan in _series_plan(manifest):
            cur = conn.cursor()
            try:
                cur.execute(
                    f"SELECT SOP_INSTANCE_UID, IDX, PAYLOAD FROM TABLE("
                    f"{series_function_name()}(%s, PARSE_JSON(%s)::OBJECT))",
                    [manifest.series_uid, json.dumps(plan)],
                )
                for sop, idx, payload in cur:
                    off, length = plan[sop][int(idx)]
                    cache.put((sop, off, length), bytes(payload or b""))
            finally:
                cur.close()
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def ensure_warm(open_conn, manifest: frames.SeriesManifest, wait: bool) -> None:
    """Start (or join) the warm-up for this series; optionally wait for it."""
    with _inflight_lock:
        ev = _inflight.get(manifest.series_uid)
        if ev is None:
            ev = threading.Event()
            _inflight[manifest.series_uid] = ev

            def run():
                try:
                    warm_series(open_conn, manifest)
                except Exception as exc:  # noqa: BLE001 - a cold series is slow, not broken
                    import logging
                    logging.getLogger("snowdicom.frame_reader").warning(
                        "series warm-up failed for %s: %s", manifest.series_uid, exc)
                finally:
                    with _inflight_lock:
                        _inflight.pop(manifest.series_uid, None)
                    ev.set()

            threading.Thread(target=run, name=f"warm-{manifest.series_uid[-8:]}", daemon=True).start()
    if wait:
        ev.wait(WARM_WAIT_SECONDS)


def read_cached(conn, open_conn, manifest: frames.SeriesManifest, sop_uid: str,
                refs: list[frames.FrameRef]) -> tuple[list[bytes], str]:
    """Frames for an ALREADY AUTHORIZED request: cache, else warm the series, else direct."""
    def lookup():
        return [cache.get((sop_uid, r.offset, r.length)) for r in refs]

    got = lookup()
    if all(g is not None for g in got):
        return got, "sql-cache"
    # Miss: start the series warm-up in the background and answer THIS request
    # with a direct read (~5 s) instead of waiting for the whole series (~10-15 s).
    # If a warm-up is already running, the direct read still wins on time.
    ensure_warm(open_conn, manifest, wait=False)
    return read_sql(conn, sop_uid, refs), "sql"
