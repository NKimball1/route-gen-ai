"""Single-process web API. Session state and route history live in storage.

Run with one Uvicorn worker; the in-memory job registry deliberately does not
pretend to coordinate multiple processes. CLI and web use the same service.
"""
import hmac
import os
import re
import sys
import threading
import time
import traceback
import unicodedata
import uuid
from contextlib import contextmanager, ExitStack
from dataclasses import dataclass
from io import StringIO
from typing import Any, Iterator, Literal, TypedDict

from dotenv import load_dotenv
load_dotenv()

from fastapi import Depends, FastAPI, File, Header, HTTPException, Request, UploadFile
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from routes import limits, storage
from routes.execution import Cancellation, JobCancelled
from routes.service import ServiceResult, _route_row, undo_request
from routes.spec import METERS_PER_FOOT, METERS_PER_MILE

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
os.chdir(ROOT)
app = FastAPI(title="Route Gen AI")
# Without Cache-Control browsers guess freshness from file age and kept
# running an old app.js after it changed (live 10-23). "no-cache" makes them
# check every load; an unchanged file costs a 304 with no body.
REVALIDATE: dict[str, str] = {"Cache-Control": "no-cache"}


class RevalidatedFiles(StaticFiles):
    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        response.headers.update(REVALIDATE)
        return response


# No response said a browser mustn't frame it, so any site could load the
# app in a hidden frame and steer a rider's clicks (clickjacking). Nothing
# here is meant to be embedded. nosniff: take the type sent, never guess.
SECURITY_HEADERS: dict[str, str] = {
    "X-Frame-Options": "DENY",                          # older browsers
    "Content-Security-Policy": "frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
}


class SecurityHeaders:
    """Plain ASGI rather than @app.middleware, which re-streams every
    response body through an extra task just to add three headers."""
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in SECURITY_HEADERS.items():
                    headers[name] = value
            await send(message)

        await self.app(scope, receive, send_with_headers)


app.add_middleware(SecurityHeaders)
app.mount("/assets", RevalidatedFiles(directory="static"), name="assets")
INVITE_CODE: str | None = os.environ.get("ROUTEGEN_INVITE_CODE")
JOBS: dict[str, "Job"] = {}
RUNNING: dict[str, str] = {}
LOCK = threading.RLock()
JOB_TTL_S = limits.HOUR_S
SESSIONS_ROOT = os.path.join("output", "sessions")
SID_RE = re.compile(r"^[A-Za-z0-9-]{8,64}$")
UPLOAD_MAX_MB = 8
UPLOAD_MAX_BYTES = UPLOAD_MAX_MB * 1024 * 1024
ADDRESS_MAX_CHARS = 200
ASK_MAX_CHARS = 600


def _readable(error: dict[str, Any]) -> str:
    """One sentence a rider can act on, for the first thing wrong."""
    field = error.get("loc", ())[-1] if error.get("loc") else ""
    kind = error.get("type", "")
    if field == "text" and kind == "string_too_long":
        return f"Keep the request under {ASK_MAX_CHARS} characters."
    if field == "text" and kind in ("string_too_short", "missing"):
        return "Type a request first."
    if field == "start" and kind == "string_too_long":
        return f"The start address can be up to {ADDRESS_MAX_CHARS} characters."
    return f"That request couldn't be read ({field}: {error.get('msg', 'invalid')})."


@app.exception_handler(RequestValidationError)
async def readable_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    # FastAPI's own 422 is a list under "detail" that repeats the input; the
    # page shows `error`, and saw only "Request failed (422)."
    errors = exc.errors()
    return JSONResponse({"error": _readable(errors[0]) if errors else "That request couldn't be read."},
                        status_code=422)
# Opt-in: delete web sessions nothing has written to for this many days.
# Unset or 0 keeps every session (riders' browsers keep their id forever).
SESSION_MAX_AGE_S: float = float(os.environ.get("ROUTEGEN_SESSION_DAYS", 0)) * limits.DAY_S
_LAST_PRUNE: float = 0.0


def client_ip(request: Request) -> str:
    # Uvicorn may resolve trusted proxy headers when explicitly configured.
    # Never trust an arbitrary forwarding header supplied by a client.
    return request.client.host if request.client else "unknown"


def session_dir(sid: str | None) -> str | None:
    if not sid or not SID_RE.fullmatch(sid):
        return None
    return os.path.join(SESSIONS_ROOT, sid)


@dataclass(frozen=True)
class Session:
    sid: str
    workdir: str


def check_invite(code: str | None, ip: str) -> None:
    """Raise unless the invite code is right. Wrong codes count against
    the IP; past the cap nothing from it is checked until the hour turns,
    so the code can't be guessed at network speed. No code at all is a
    first visit, not a guess."""
    if not INVITE_CODE:
        return
    misses = ("invite_miss", ip)
    if limits.exhausted(misses, limits.Limits.INVITE_MISSES_PER_IP_HOUR, limits.HOUR_S):
        raise HTTPException(429, "too many wrong invite codes - try again in an hour")
    if code is not None and hmac.compare_digest(code.encode(), INVITE_CODE.encode()):
        return
    if code:
        limits.allow(misses, limits.Limits.INVITE_MISSES_PER_IP_HOUR, limits.HOUR_S)
        limits.log_event("invite_refused", ip=ip)
    raise HTTPException(401, "invite code required")


def authorized_session(request: Request,
                       x_session_id: str | None = Header(default=None),
                       x_invite_code: str | None = Header(default=None)) -> Session:
    workdir = session_dir(x_session_id)
    if workdir is None or x_session_id is None:
        raise HTTPException(400, "missing or invalid session id")
    check_invite(x_invite_code, client_ip(request))
    return Session(x_session_id, workdir)


@contextmanager
def session_mutation(session: Session) -> Iterator[None]:
    with ExitStack() as stack:
        with LOCK:
            if session.sid in RUNNING:
                raise HTTPException(409, "A request is running. Wait for cancellation or completion first.")
            try:
                stack.enter_context(storage.transaction(session.workdir, blocking=False))
            except storage.SessionBusy as error:
                raise HTTPException(409, str(error)) from error
        yield


class JobLog(StringIO):
    def __init__(self) -> None:
        super().__init__()
        self.cancellation = Cancellation()

    @property
    def cancelled(self) -> bool:
        return self.cancellation.cancelled

    @cancelled.setter
    def cancelled(self, value: bool) -> None:
        if value:
            self.cancellation.cancel()

    def write(self, s: str) -> int:
        self.cancellation.check()
        return super().write(s)


class Job(TypedDict):
    status: str
    buf: JobLog
    result: ServiceResult | None
    sid: str
    ts: float


class Ask(BaseModel):
    # Trimmed before the length checks: a request of spaces is empty, not
    # a request -- it would spend an hourly ask and a Claude call on nothing.
    model_config = ConfigDict(str_strip_whitespace=True)
    text: str = Field(min_length=1, max_length=ASK_MAX_CHARS)
    start: str | None = Field(default=None, max_length=ADDRESS_MAX_CHARS)
    intent: Literal["auto", "route", "edit_route", "interval_spot"] = "auto"

    @field_validator("start")
    @classmethod
    def blank_start_is_no_start(cls, start: str | None) -> str | None:
        return start or None


def _run(job_id: str, text: str, start: str | None, workdir: str,
         intent: str = "auto") -> None:
    from routes.service import handle_request
    job = JOBS[job_id]
    t0 = time.time()
    outcome: dict[str, Any] = {}
    try:
        path = storage.current_route(workdir)
        seen: set[str] = set()
        while path and path not in seen:
            if not storage.owned_path(path, workdir):
                raise ValueError("This legacy route references files outside the session. Upload the route to continue.")
            seen.add(path)
            path = storage.predecessor(path)
        result = handle_request(text, log_sink=job["buf"], default_address=start,
                                workdir=workdir, cancellation=job["buf"].cancellation,
                                intent=intent)
        job["buf"].cancellation.check()
        with LOCK:
            job["result"], job["status"] = result, "done"
        # "done" covers a rejected API key and a clarify bounce as well as
        # routes delivered; the row says which. The summary stays out: it
        # quotes the rider's places.
        outcome = {"kind": result.get("kind"), "ok": result.get("ok"),
                   "routes": len(result.get("candidates") or [])}
    except JobCancelled:
        job["status"] = "cancelled"
    except Exception as error:
        # Error reporting must never raise another cancellation and strand a
        # job in 'running'. Unexpected failures are recorded, not committed.
        StringIO.write(job["buf"], f"\nERROR: {type(error).__name__}: {error}\n")
        job["status"] = "cancelled" if job["buf"].cancelled else "error"
        if job["status"] == "error":
            # The log above is the rider's and expires with the job; the
            # operator keeps the traceback (stderr) and the error type.
            traceback.print_exc()
            outcome = {"error": type(error).__name__}
    finally:
        with LOCK:
            if RUNNING.get(job["sid"]) == job_id:
                del RUNNING[job["sid"]]
        limits.log_event("ask_" + job["status"], sid=job["sid"],
                         seconds=round(time.time() - t0, 1), **outcome)


def _prune_sessions(now: float) -> None:
    """At most hourly, under LOCK so no job starts mid-sweep; sessions with a
    job registered are spared even before it takes the session lock."""
    global _LAST_PRUNE
    if SESSION_MAX_AGE_S <= 0 or now - _LAST_PRUNE < limits.HOUR_S:
        return
    _LAST_PRUNE = now
    removed = storage.prune_sessions(SESSIONS_ROOT, SESSION_MAX_AGE_S, now=now, keep=set(RUNNING))
    if removed:
        limits.log_event("sessions_pruned", count=len(removed))


def _refused(event: str, request: Request, reason: str, **fields: Any) -> JSONResponse:
    """A 429 that leaves a row in the usage log: without one, a full daily
    cap or one abuser hammering the limits turned riders away unseen."""
    limits.log_event(event + "_refused", ip=client_ip(request), reason=reason, **fields)
    return JSONResponse({"error": reason}, status_code=429)


@app.post("/api/ask", response_model=None)
def ask(body: Ask, request: Request, session: Session = Depends(authorized_session)) -> dict[str, str] | JSONResponse:
    job_id = uuid.uuid4().hex
    with LOCK:
        cutoff = time.time() - JOB_TTL_S
        for key in [key for key, value in JOBS.items()
                    if value["status"] != "running" and value["ts"] < cutoff]:
            del JOBS[key]
        _prune_sessions(time.time())
        refusal: str | None
        if session.sid in RUNNING:
            refusal = "A request is already running for this session."
        elif sum(j["status"] == "running" for j in JOBS.values()) >= limits.Limits.JOBS_CONCURRENT:
            refusal = "The server is busy - try again shortly."
        else:
            refusal = limits.check_ask(session.sid, client_ip(request))
        if refusal is None:
            RUNNING[session.sid] = job_id
            JOBS[job_id] = {"status": "running", "buf": JobLog(), "result": None,
                            "sid": session.sid, "ts": time.time()}
    if refusal is not None:
        return _refused("ask", request, refusal, sid=session.sid)
    limits.log_event("ask", sid=session.sid, ip=client_ip(request), text=body.text, start=body.start)
    threading.Thread(target=_run, args=(job_id, body.text, body.start, session.workdir, body.intent),
                     daemon=True).start()
    return {"job": job_id}


@app.post("/api/cancel", response_model=None)
def cancel(session: Session = Depends(authorized_session)) -> dict[str, str] | JSONResponse:
    with LOCK:
        job_id = RUNNING.get(session.sid)
        job = JOBS.get(job_id) if job_id else None
        if not job_id or not job or job["status"] != "running":
            return JSONResponse({"error": "nothing is running for this session"}, status_code=404)
        if not job["buf"].cancellation.cancel():
            return JSONResponse({"error": "The request has already committed its result."}, status_code=409)
    # The session remains reserved until the worker actually exits.
    return {"cancelled": job_id}


# The name the rider gave the route -- in the list, and the course name on
# their next Garmin import. It used to be the filename squeezed to
# [A-Za-z0-9_-]: "Tuesday Night Worlds" in COURSE_8812.gpx became
# "COURSE_8812". Whitespace runs become one space; nothing unprintable.
ROUTE_NAME_MAX_CHARS = 80


def _route_name(raw: str) -> str:
    name = "".join(ch for ch in " ".join(raw.split()) if ch.isprintable())
    return name[:ROUTE_NAME_MAX_CHARS].strip() or "route"


def _disk_name(name: str) -> str:
    """The name on disk, which is also the download's: accents drop to their
    letters ("Montée" -> "Montee", not "Mont_e"), and a name with no Latin
    letters at all is "route", not "_"."""
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return re.sub(r"[^A-Za-z0-9_-]+", "_", ascii_name)[:40].strip("_") or "route"


def _save_upload(data: bytes, filename: str, session: Session) -> dict[str, Any]:
    from routes.elevation import track_ascent
    from routes.gpx_in import decode_gpx, never_moves, parse_gpx_text, track_name
    from routes.editing import _cum
    from routes.gpx_out import write_track
    with session_mutation(session):
        try:
            text = decode_gpx(data)
            points = parse_gpx_text(text, strict=True)
        except ValueError as error:
            raise HTTPException(400, str(error)) from error
        if len(points) < 2:
            raise HTTPException(400, "No usable track/route points found in that file.")
        if never_moves(points):
            raise HTTPException(400, "Every point in that GPX is in the same place, like an indoor "
                                     "ride's, so there's no route to edit. Upload one that goes somewhere.")
        name = _route_name(track_name(text) or os.path.splitext(filename)[0])
        safe = _disk_name(name)
        out = storage.artifact_path(session.workdir, f"upload_{safe}")
        miles = _cum(points)[-1] / METERS_PER_MILE
        ascent = track_ascent(points) / METERS_PER_FOOT
        missing_elevation = any(p[2] is None for p in points)
        warning = "Elevation is incomplete; climbing cannot be verified." if missing_elevation else ""
        # without elevation "0 ft" is a guess, not a measurement -- and so is
        # "at least 0 ft", when too few points have it to count any climbing
        climb = ("climbing unknown" if all(p[2] is None for p in points)
                 or (missing_elevation and round(ascent) == 0)
                 else f"at least {ascent:.0f} ft" if missing_elevation else f"{ascent:.0f} ft")
        write_track(points, name, f"{miles:.1f} mi, {climb} (uploaded)", out)
        storage.publish(out, session.workdir)
        # the row every other route gets, so a reload doesn't reword it
        return {"kind": "upload", "ok": "partial" if warning else True,
                "summary": "Uploaded - selected for editing." + (" " + warning if warning else ""),
                "candidates": [_route_row(out)]}


@app.post("/api/upload", response_model=None)
async def upload(request: Request, file: UploadFile = File(...),
                 session: Session = Depends(authorized_session)) -> dict[str, Any] | JSONResponse:
    if not limits.allow(("upload", client_ip(request)), limits.Limits.UPLOAD_PER_IP_HOUR, limits.HOUR_S):
        return _refused("upload", request, "too many uploads - slow down", sid=session.sid)
    # One usage row per upload, whatever became of it. The filename stays
    # out: it is the rider's (often a place name), like typed text.
    outcome: dict[str, Any] = {"outcome": "error", "bytes": 0}
    try:
        data = await file.read(UPLOAD_MAX_BYTES + 1)
        outcome["bytes"] = len(data)
        if len(data) > UPLOAD_MAX_BYTES:
            outcome["outcome"] = "too_large"
            return JSONResponse({"error": f"File too large ({UPLOAD_MAX_MB} MB max)."}, status_code=413)
        result = await run_in_threadpool(_save_upload, data, file.filename or "route", session)
        outcome["outcome"] = "ok"
        return result
    except HTTPException as error:
        outcome.update(outcome="rejected", reason=str(error.detail))
        raise
    except Exception as error:
        outcome["error"] = type(error).__name__
        raise
    finally:
        await file.close()
        limits.log_event("upload", sid=session.sid, ip=client_ip(request), **outcome)


@app.get("/api/running")
def running(session: Session = Depends(authorized_session)) -> dict[str, str | None]:
    """The job still running for this session, if any: a reloaded page
    picks it back up (log, Cancel, result) instead of losing track of it."""
    with LOCK:
        return {"job": RUNNING.get(session.sid)}


@app.get("/api/job/{job_id}", response_model=None)
def job(job_id: str, session: Session = Depends(authorized_session)) -> dict[str, Any] | JSONResponse:
    with LOCK:
        record = JOBS.get(job_id)
        if record is None or record["sid"] != session.sid:
            return JSONResponse({"error": "no such job"}, status_code=404)
        result: dict[str, Any] = {"status": record["status"],
                                  "log": _without_session_dir(record["buf"].getvalue(), session)}
        if record["status"] == "done":
            result["result"] = dict(record["result"] or {})
            result["result"].pop("log", None)
        return result


def _without_session_dir(log: str, session: Session) -> str:
    """The log names the files it writes, and a session's folder is named for
    its id -- the key to its routes, which a screenshot of the page would
    hand out. Keep just the file names."""
    for folder in (os.path.abspath(session.workdir), session.workdir):  # longest first
        for sep in ("\\", "/"):
            log = log.replace(folder.replace("\\", sep).replace("/", sep) + sep, "")
    return log.replace(session.sid, "<session>")


def download_name(path: str) -> str:
    """A rider's Downloads folder gets the ride's name, not storage ids."""
    return storage.without_ids(os.path.basename(path))


@app.get("/api/gpx", response_model=None)
def gpx(path: str, session: Session = Depends(authorized_session)) -> FileResponse | JSONResponse:
    if not storage.owned_path(path, session.workdir):
        return JSONResponse({"error": "bad path"}, status_code=400)
    if not os.path.isfile(path):
        return JSONResponse({"error": "not found"}, status_code=404)
    return FileResponse(path, media_type="application/gpx+xml", filename=download_name(path))


@app.post("/api/current", response_model=None)
def set_current(body: Ask, session: Session = Depends(authorized_session)) -> dict[str, str]:
    if not storage.owned_path(body.text, session.workdir) or not os.path.isfile(body.text):
        raise HTTPException(400, "bad path")
    with session_mutation(session):
        storage.select_route(body.text, session.workdir)
        storage.note_outcome(session.workdir, False)
    return {"current": body.text}


@app.get("/api/current", response_model=None)
def get_current(session: Session = Depends(authorized_session)) -> dict[str, Any]:
    current = storage.current_route(session.workdir)
    candidates = []
    if current and storage.owned_path(current, session.workdir):
        candidates = [_route_row(current)]
    # the header shows the route's name: its path holds the session id
    return {"current": current if candidates else None, "candidates": candidates,
            "title": storage.route_title(current) if current and candidates else None}


@app.post("/api/undo", response_model=None)
def undo(session: Session = Depends(authorized_session)) -> ServiceResult:
    with session_mutation(session):
        result = undo_request(session.workdir)
        # Old sessions could select files from the shared CLI directory.
        # Do not expose those files through a web session after migration.
        if any(not storage.owned_path(c["gpx"], session.workdir) for c in result.get("candidates", [])):
            raise HTTPException(400, "The legacy parent belongs outside this session. Upload it to use it here.")
        return result


# HEAD as well as GET wherever a monitor or `curl -I` might probe: it
# used to get 405, which reads as "down" while the site served fine.
@app.api_route("/api/health", methods=["GET", "HEAD"])
def health() -> JSONResponse:
    from routes import nl
    from routes.providers import BRouterProvider, brouter_reachable
    up = brouter_reachable(BRouterProvider().base_url)
    # Plain-English requests are the app's main job: a rejected or missing
    # parser key makes the server unhealthy even with BRouter up.
    parser = nl.parser_status()
    ok = up and parser == "ok"
    with LOCK:
        running = sum(j["status"] == "running" for j in JOBS.values())
    return JSONResponse({"ok": ok, "brouter": "up" if up else "down", "parser": parser,
                         "jobs_running": running},
                        status_code=200 if ok else 503)


@app.get("/api/geocode", response_model=None)
def api_geocode(q: str, request: Request,
                session: Session = Depends(authorized_session)) -> dict[str, Any] | JSONResponse:
    if not q.strip() or len(q) > ADDRESS_MAX_CHARS:
        return JSONResponse({"error": f"Enter an address or place name of up to {ADDRESS_MAX_CHARS} characters."},
                            status_code=400)
    refusal = limits.check_geocode(client_ip(request))
    if refusal:
        return _refused("geocode", request, refusal, sid=session.sid)
    from routes.geocode import geocode_flexible, GeocodeNotFound, GeocodeUnavailable
    try:
        lat, lon, name = geocode_flexible(q)
        return {"lat": lat, "lon": lon, "name": name}
    except GeocodeNotFound:
        return JSONResponse({"error": "Could not find that place."}, status_code=404)
    except GeocodeUnavailable:
        return JSONResponse({"error": "Address lookup is temporarily unavailable."}, status_code=503)


@app.api_route("/", methods=["GET", "HEAD"])
def index() -> FileResponse:
    return FileResponse(os.path.join("static", "index.html"), headers=REVALIDATE)


# Text pages: every static/pages/<slug>.html is a real URL (/about, ...).
# Server-rendered static HTML with its own <title>/<meta> — what SEO wants.
# Adding a future page = dropping one file in that directory.
PAGES_DIR: str = os.path.join("static", "pages")
PAGE_RE: re.Pattern[str] = re.compile(r"^[a-z0-9-]{1,40}$")


@app.api_route("/{slug}", methods=["GET", "HEAD"])
def text_page(slug: str) -> FileResponse:
    if PAGE_RE.match(slug):
        path = os.path.join(PAGES_DIR, f"{slug}.html")
        if os.path.exists(path):
            return FileResponse(path, headers=REVALIDATE)
    raise HTTPException(404, "not found")


# A mistyped or stale link used to show raw JSON as the whole page, with
# nothing to click. Browsers get a page with a way back; the API and
# missing assets keep their plain answers.
NOT_FOUND_PAGE: str = os.path.join("static", "not-found.html")


@app.exception_handler(StarletteHTTPException)
async def not_found_page(request: Request, exc: StarletteHTTPException) -> Response:
    path = request.url.path
    if exc.status_code == 404 and not path.startswith(("/api/", "/assets/")):
        return FileResponse(NOT_FOUND_PAGE, status_code=404, headers=REVALIDATE)
    return await http_exception_handler(request, exc)
