"""Snow DICOM gateway -- FastAPI application.

Runs on localhost:8080 inside the Snow DICOM service. NOT exposed as an SPCS endpoint;
the nginx router is the only container on the public port. See
dicomweb_spec_yaml.j2 for why exactly one public endpoint exists.
"""
from __future__ import annotations

import logging
import os
import sys
import threading
import time
from queue import Queue

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse

from . import frame_reader
from .auth import SessionCache, owner_session
from .dicomweb import router as dicomweb_router
from .dicomweb import _manifests
from . import frames, queries

logging.basicConfig(
    stream=sys.stdout,
    level=os.environ.get("SNOWDICOM_LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
log = logging.getLogger("snowdicom.app")

app = FastAPI(title="Snow DICOM", docs_url=None, redoc_url=None)
app.include_router(dicomweb_router, prefix="/dicom-web")


# ---------------------------------------------------------------------------
# Prefetch hinting
#
# The gateway does not prefetch inline -- that would put stage-volume I/O on the
# request path for a benefit the current request never sees. It drops a hint on a
# bounded queue that the prefetch sidecar drains.
#
# Bounded and non-blocking on purpose: if the prefetcher falls behind, hints are
# DROPPED rather than backing up into the request path. A slow prefetcher must
# make things cold, never slow.
# ---------------------------------------------------------------------------
_hints: "Queue[tuple[str, list[str]]]" = Queue(maxsize=256)
_hinted: set[str] = set()
_hint_lock = threading.Lock()


def prefetch_hint(series_uid: str, paths: list[str]) -> None:
    """Tell the prefetch sidecar that a series was just opened.

    THE HINT MUST CROSS A CONTAINER BOUNDARY. prefetch.py is a separate
    container in the same service, so an in-process queue.Queue cannot reach
    it -- putting hints only on the queue means the sidecar starves and every
    read is served cold from the stage volume. That was the original bug here,
    and it was invisible from the outside: nothing errors, the viewer works,
    and X-Snow DICOM-Served-From just reads "stage" forever.

    The shared channel is the memory volume both containers mount. The sidecar
    tails $HOTRING/_hints, so appending one path per line is the whole
    protocol. O_APPEND with a single write() keeps concurrent appends from
    interleaving mid-line, which matters because the reader splits on newlines.

    Never raises. A prefetcher is an optimization and a frame request must not
    fail because a hint could not be recorded.
    """
    with _hint_lock:
        if series_uid in _hinted:
            return
        _hinted.add(series_uid)
        if len(_hinted) > 4096:
            _hinted.clear()

    # Reported by /readyz as prefetch_hints.depth. The queue is NOT the transport
    # -- the file below is -- but a nonzero depth that never drains is the signal
    # that hints are being produced while the sidecar is not consuming them, which
    # is the failure that shipped once and produced no error anywhere.
    try:
        _hints.put_nowait((series_uid, paths))
    except Exception:  # noqa: BLE001 - queue full is expected and fine
        pass

    payload = "".join(f"{p}\n" for p in paths).encode()
    if not payload:
        return
    try:
        os.makedirs(frames.HOTRING, exist_ok=True)
        fd = os.open(os.path.join(frames.HOTRING, "_hints"),
                     os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            os.write(fd, payload)
        finally:
            os.close(fd)
    except OSError as exc:
        log.warning("could not record prefetch hint (continuing): %s", exc)


@app.middleware("http")
async def _close_request_connections(request: Request, call_next):
    """Close per-request caller connections (SNOWDICOM_SESSION_TTL=0).

    Frame payloads are read before the StreamingResponse is returned, so no
    route touches its connection after call_next comes back.
    """
    try:
        return await call_next(request)
    finally:
        for conn in getattr(request.state, "snowdicom_conns", []):
            SessionCache._close(conn)


app.state.sessions = SessionCache(
    ttl_seconds=int(os.environ.get("SNOWDICOM_SESSION_TTL", "60"))
)
app.state.prefetch_hint = prefetch_hint
app.state.started_at = time.time()


# ---------------------------------------------------------------------------
# Health
#
# /healthz and /readyz are deliberately DIFFERENT, and the difference is
# load-bearing.
#
# /healthz  process liveness. Wired to the SPCS readinessProbe.
# /readyz   per-dependency detail for a human.
#
# /readyz RETURNS 200 EVEN WHEN A DEPENDENCY IS DEGRADED. If it returned non-200,
# SPCS would cycle the container on a transient stage-volume or warehouse hiccup
# and turn a degradation into an outage. Degradation is reported in the BODY; only
# a genuinely unservable process is unhealthy.
# ---------------------------------------------------------------------------
@app.get("/healthz", response_class=PlainTextResponse)
def healthz() -> str:
    return "ok"


@app.get("/readyz")
def readyz():
    checks: dict[str, dict] = {}
    checks["frame_reader"] = {"state": "OK", "mode": frame_reader.mode(),
                              "frame_cache": frame_reader.cache.stats()}

    # Stage volume. The frame path is a POSIX read against this mount, so if it is
    # missing nothing can be served -- but the catalog is still queryable, so this
    # is degraded rather than dead.
    sql_frames = frame_reader.mode() == "sql"
    mount_ok = sql_frames or os.path.isdir(frames.MOUNT)
    n_entries = None
    if mount_ok and not sql_frames:
        try:
            with os.scandir(frames.MOUNT) as it:
                n_entries = sum(1 for _ in zip(it, range(64)))
        except OSError as exc:
            mount_ok = False
            n_entries = f"unreadable: {exc}"
    checks["stage_volume"] = {
        "state": "OK" if mount_ok else "DEGRADED",
        "mount": frames.MOUNT,
        "sample_entries": n_entries,
        "note": "frames cannot be served without this; catalog queries still work",
    }

    # Shared memory volume for warmed frames. Absent is fine -- reads fall back to
    # the stage volume, which is slower and correct.
    hot_ok = sql_frames or os.path.isdir(frames.HOTRING)
    checks["hotring"] = {
        "state": "OK" if hot_ok else "DEGRADED",
        "path": frames.HOTRING,
        "note": "optional; absence makes series cold, not broken",
    }

    # Catalog reachability, via the ONE owner-rights session in the codebase.
    # Deliberately not a caller session: /readyz must work before any user arrives.
    try:
        conn = owner_session()
        try:
            who = queries.whoami(conn)
            checks["catalog"] = {
                "state": "OK",
                "as_user": who.get("USR"),
                "database": who.get("DB"),
                "note": "owner-rights probe. Request paths use caller's rights.",
            }
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - report, never raise
        checks["catalog"] = {"state": "DEGRADED", "error": str(exc)[:300]}

    checks["manifest_cache"] = {"state": "OK", **_manifests.stats()}

    # Hint-queue depth. Not the transport -- $HOTRING/_hints is -- but it is the
    # cheapest available signal that the producer side is alive. Pair it with
    # X-Snow DICOM-Served-From on a frame response: hints being produced while every
    # response still reads "stage" is the sidecar-starvation failure.
    checks["prefetch_hints"] = {
        "state": "OK",
        "depth": _hints.qsize(),
        "series_hinted": len(_hinted),
        "hint_file": os.path.join(frames.HOTRING, "_hints"),
    }
    checks["uptime_seconds"] = round(time.time() - app.state.started_at, 1)

    worst = "OK"
    for v in checks.values():
        if isinstance(v, dict) and v.get("state") == "DEGRADED":
            worst = "DEGRADED"

    # Always 200. See the header note.
    return JSONResponse(status_code=200, content={"state": worst, "checks": checks})


@app.get("/whoami")
def whoami_route(request: Request):
    """Identity assertion probe.

    This is what the deploy verification calls with two differently-entitled
    users. If it reports the SERVICE OWNER rather than the calling user, the
    nginx router is not forwarding Sf-Context-* and every row access policy is
    silently passing.

    Kept as a first-class route rather than a debug flag precisely because that
    failure is invisible any other way.
    """
    from .dicomweb import _conn

    conn, caller = _conn(request)
    who = queries.whoami(conn)
    session_user = str(who.get("USR") or "")
    return {
        "header_user": caller.username,
        "session_user": session_user,
        "session_role": who.get("ROLE"),
        "identity_ok": bool(session_user)
        and session_user.upper() == caller.username.upper(),
        "note": "identity_ok must be true. False means caller identity is not "
                "reaching the gateway and queries are running as the service owner.",
    }


@app.on_event("shutdown")
def _shutdown() -> None:
    """Release both pools of OS-level handles on the way out.

    Sessions were always purged; open file descriptors were not, so
    FileHandles.close_all() existed and was never called. On a clean shutdown the
    kernel reclaims them anyway, which is why nothing ever surfaced -- but an
    unreleased descriptor against a stage volume is a mount the platform cannot
    tear down promptly, and "the OS will handle it" is not a reason to leave a
    written cleanup path unwired.
    """
    app.state.sessions.purge()
    frames.close_handles()


@app.get("/selftest", response_class=HTMLResponse)
def selftest(request: Request):
    """End-to-end self-test as the signed-in caller.

    identity -> catalog -> one servable instance -> one frame through the
    configured frame reader. Each step is timed, shown, and logged as one JSON
    line so the result is readable from the service logs too.
    """
    import html
    import json as _json

    from . import dicomweb

    steps: list[dict] = []

    def step(name, fn):
        t0 = time.perf_counter()
        try:
            detail = fn()
            ok = True
        except Exception as exc:  # noqa: BLE001 - reported, never raised
            detail, ok = f"{type(exc).__name__}: {exc}"[:400], False
        steps.append({"step": name, "ok": ok, "ms": round((time.perf_counter() - t0) * 1000, 1),
                      "detail": detail})
        return ok, detail

    state: dict = {}

    def _identity():
        conn, caller = dicomweb._conn(request)
        state["conn"] = conn
        who = queries.whoami(conn)
        ok = str(who.get("USR") or "").upper() == caller.username.upper()
        if not ok:
            raise RuntimeError(f"session user {who.get('USR')} != header user {caller.username}")
        return f"user={who.get('USR')} role={who.get('ROLE')} wh={who.get('WH')}"

    def _catalog():
        cur = state["conn"].cursor()
        try:
            cur.execute(
                f"SELECT i.STUDY_INSTANCE_UID, i.SERIES_INSTANCE_UID, i.SOP_INSTANCE_UID "
                f"FROM {queries.T_INSTANCE} i JOIN {queries.V_COVERAGE} c "
                f"ON c.SOP_INSTANCE_UID = i.SOP_INSTANCE_UID "
                f"WHERE c.IS_SERVABLE AND NOT c.IS_STALE LIMIT 1")
            row = cur.fetchone()
        finally:
            cur.close()
        if not row:
            raise LookupError("no servable instance visible to this caller")
        state["study"], state["series"], state["sop"] = row
        return f"sop={row[2]}"

    def _frame():
        manifest = dicomweb._authorized_manifest(state["conn"], state["series"], state["sop"])
        ref = manifest.frame(state["sop"], 1)
        payload = frame_reader.read(state["conn"], state["sop"], manifest.path(state["sop"]), [ref])[0]
        if len(payload) != ref.length:
            raise RuntimeError(f"got {len(payload)} bytes, expected {ref.length}")
        state["frame_url"] = (f"/dicom-web/studies/{state['study']}/series/{state['series']}"
                              f"/instances/{state['sop']}/frames/1")
        return f"{len(payload)} bytes via {frame_reader.mode()}"

    if step("identity", _identity)[0] and step("catalog", _catalog)[0]:
        step("frame", _frame)

    ok = all(s["ok"] for s in steps) and len(steps) == 3
    log.info("SELFTEST %s", _json.dumps({"ok": ok, "steps": steps}))

    rows = "".join(
        f"<tr><td>{s['step']}</td><td><span class='pill {'ok' if s['ok'] else 'bad'}'>"
        f"{'PASS' if s['ok'] else 'FAIL'}</span></td>"
        f"<td class='num'>{s['ms']:.0f} ms</td><td class='detail'>{html.escape(str(s['detail']))}</td></tr>"
        for s in steps)
    link = (f'<a class="btn" href="{html.escape(state["frame_url"])}">Fetch that frame over WADO-RS</a>'
            if "frame_url" in state else "")
    return (
        "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
        "<title>Snow DICOM · self-test</title><link rel=icon href='/snow-dicom-icon.svg'>"
        "<style>"
        ":root{--bg:#070d18;--card:#0f1b2d;--line:#1d3047;--fg:#e8f6fd;--mute:#8aa3b8;--blue:#29b5e8;--star:#71d3dc}"
        "*{box-sizing:border-box}body{margin:0;min-height:100vh;color:var(--fg);"
        "font:14px/1.5 Inter,-apple-system,BlinkMacSystemFont,'Segoe UI',system-ui,sans-serif;"
        "background:radial-gradient(900px 500px at 90% -10%,#29b5e81f,transparent 60%),"
        "radial-gradient(700px 400px at -10% 110%,#71d3dc14,transparent 60%),var(--bg)}"
        "body:before{content:'';position:fixed;inset:0 0 auto;height:2px;"
        "background:linear-gradient(90deg,#11567f,#29b5e8 35%,#71d3dc 65%,#11567f)}"
        "main{max-width:880px;margin:0 auto;padding:56px 24px}"
        ".brand{display:flex;align-items:center;gap:12px;margin-bottom:28px}"
        ".brand img{width:30px;height:30px;filter:drop-shadow(0 0 8px #29b5e88c)}"
        ".brand b{font-size:17px}.brand b span{color:var(--blue)}"
        ".brand small{display:block;color:var(--mute);font-size:11px;letter-spacing:.08em;text-transform:uppercase}"
        "h1{font-size:28px;font-weight:650;margin:0 0 6px}h1 .ok{color:#4ade80}h1 .bad{color:#f87171}"
        "p.sub{color:var(--mute);margin:0 0 24px}"
        ".card{background:linear-gradient(180deg,#12233a,#0f1b2d);border:1px solid var(--line);"
        "border-radius:16px;overflow:hidden;box-shadow:0 20px 50px -20px #000c}"
        "table{width:100%;border-collapse:collapse}th,td{padding:14px 18px;text-align:left}"
        "th{color:var(--mute);font-weight:500;font-size:12px;letter-spacing:.06em;text-transform:uppercase;"
        "border-bottom:1px solid var(--line)}tr+tr td{border-top:1px solid #16273c}"
        "td.num{font-variant-numeric:tabular-nums;color:var(--mute);white-space:nowrap}"
        "td.detail{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12.5px;color:#b9d3e3;word-break:break-all}"
        ".pill{display:inline-block;padding:2px 10px;border-radius:999px;font-size:12px;font-weight:600}"
        ".pill.ok{background:#4ade801f;color:#4ade80}.pill.bad{background:#f871711f;color:#f87171}"
        ".actions{display:flex;flex-wrap:wrap;gap:10px;margin-top:22px}"
        "a{color:var(--star);text-decoration:none}a:hover{color:#fff}"
        ".btn{padding:9px 16px;border-radius:10px;border:1px solid var(--line);background:#0f1b2d}"
        ".btn.primary{background:var(--blue);border-color:var(--blue);color:#06121f;font-weight:600}"
        ".btn:hover{border-color:var(--blue)}"
        "</style><main>"
        "<div class=brand><img src='/snow-dicom-icon.svg' alt=''><div><b>Snow <span>DICOM</span></b>"
        "<small>Imaging on Snowflake</small></div></div>"
        f"<h1>Self-test: <span class='{'ok' if ok else 'bad'}'>{'PASS' if ok else 'FAIL'}</span></h1>"
        "<p class=sub>Identity, catalog and one frame, run as you, through the same path the viewer uses.</p>"
        f"<div class=card><table><tr><th>Step</th><th>Result</th><th>Time</th><th>Detail</th></tr>{rows}</table></div>"
        "<div class=actions><a class='btn primary' href='/'>Open the viewer</a>"
        f"{link}<a class=btn href='/whoami'>/whoami</a><a class=btn href='/readyz'>/readyz</a>"
        "<a class=btn href='/dicom-web/studies?limit=5'>/dicom-web/studies</a></div></main>")


# ---------------------------------------------------------------------------
# OHIF viewer (SAR). Replaces the nginx router container: same files, same
# Cache-Control rules as dicomweb_nginx_conf.j2. Registered LAST so every API
# route above wins; anything else is a viewer file or the SPA's index.html.
# Absent viewer_dist (SPCS image, local dev) -> / redirects to /selftest.
# ---------------------------------------------------------------------------
import mimetypes  # noqa: E402
from pathlib import Path  # noqa: E402

from fastapi.responses import FileResponse, RedirectResponse  # noqa: E402

VIEWER_DIR = Path(os.environ.get("SNOWDICOM_VIEWER_DIR",
                                 Path(frames.__file__).resolve().parents[1] / "viewer_dist")).resolve()
mimetypes.add_type("application/wasm", ".wasm")
mimetypes.add_type("text/javascript", ".js")
_ASSET_SUFFIXES = {".js", ".css", ".wasm", ".woff", ".woff2", ".png", ".svg", ".ico"}


def _viewer_cache(path: Path) -> str:
    if path.name in ("index.html", "app-config.js"):
        return "no-store"
    if path.suffix in _ASSET_SUFFIXES:
        return "public, max-age=3600, must-revalidate"
    return "no-cache"


@app.get("/{rel:path}", include_in_schema=False)
def viewer(rel: str):
    if not (VIEWER_DIR / "index.html").is_file():
        if rel in ("", "index.html"):
            return RedirectResponse("/selftest")
        return PlainTextResponse("not found", status_code=404)
    target = (VIEWER_DIR / rel).resolve()
    # Containment check: never serve outside VIEWER_DIR (../ traversal).
    if not target.is_relative_to(VIEWER_DIR) or not target.is_file():
        target = VIEWER_DIR / "index.html"
    return FileResponse(target, headers={"Cache-Control": _viewer_cache(target)})
