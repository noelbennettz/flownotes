"""flownotes: a self-hosted, minimal note app.

Multi-user: every account owns data/notes/<username>/ and data/uploads/<username>/,
and the search index is isolated by owner. The filesystem stays the source of truth;
SQLite is only a rebuildable index.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager, suppress
from datetime import datetime
from functools import partial
from pathlib import Path

from anyio import open_file, to_thread
from fastapi import (
    APIRouter,
    Depends,
    FastAPI,
    File,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from itsdangerous import BadSignature, URLSafeTimedSerializer
from pydantic import BaseModel
from starlette.datastructures import Headers, MutableHeaders
from starlette.middleware.gzip import GZipMiddleware

from . import database, file_ops, settings, users, welcome

logger = logging.getLogger("flownotes")

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"
TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"
# Read once: the shell never changes while the process runs, and re-reading 21 kB on every
# page load showed up next to the SQLite work the same request already does.
_APP_SHELL = (TEMPLATE_DIR / "index.html").read_text(encoding="utf-8")

# Sync endpoints run in anyio's worker threads. The default limit is 40, and every scrypt
# verification inside one of them needs ~16 MiB, so a burst of sign-ins would multiply that;
# eight workers is more than a note server needs and bounds the worst case.
MAX_WORKER_THREADS = 8

# Optional: when set, /setup requires this token before creating the first administrator.
SETUP_TOKEN = os.environ.get("FLOWNOTES_SETUP_TOKEN", "").strip()
SESSION_COOKIE = "flownotes_session"
SESSION_MAX_AGE = 60 * 60 * 24 * 7

MAX_UPLOAD_BYTES = 20 * 1024 * 1024
# 0 (the default) means no per-account limit; images are shared by every note, so the only
# other cap is the disk itself.
MAX_UPLOAD_QUOTA_BYTES = int(os.environ.get("FLOWNOTES_UPLOAD_QUOTA_MB", "0") or 0) * 1024 * 1024
# Upper bound for a per-account setting (10 GB); the value is MB, 0 means unlimited.
MAX_QUOTA_MB = 10240
# Uploads are streamed in 1 MiB chunks so a 20 MB image never sits in RAM whole.
UPLOAD_CHUNK = 1024 * 1024
# SVG can carry scripts; serving it same-origin would be XSS, so it is excluded.
IMAGE_EXTENSIONS = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/avif": ".avif",
}
# The first bytes of each accepted format; a declared MIME type the bytes contradict is refused.
IMAGE_HEAD_BYTES = 512


def _matches_image_magic(header: bytes, extension: str) -> bool:
    """Check the file's leading bytes against the image format its extension names."""
    if extension == ".png":
        return header.startswith(b"\x89PNG\r\n\x1a\n")
    if extension == ".jpg":
        return header.startswith(b"\xff\xd8\xff")
    if extension == ".gif":
        return header.startswith((b"GIF87a", b"GIF89a"))
    if extension == ".webp":
        return len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP"
    if extension == ".avif":
        if len(header) < 12 or header[4:8] != b"ftyp":
            return False
        size = int.from_bytes(header[:4], "big")
        end = min(len(header), size) if size >= 16 else len(header)
        brands = [header[8:12]]
        brands.extend(header[offset : offset + 4] for offset in range(16, end - 3, 4))
        return any(brand in (b"avif", b"avis") for brand in brands)
    return False


def _load_trusted_proxies() -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    """Addresses whose X-Forwarded-For header is believed (the reverse proxy in front)."""
    networks = []
    for item in os.environ.get("FLOWNOTES_TRUSTED_PROXIES", "").split(","):
        item = item.strip()
        if not item:
            continue
        try:
            networks.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            continue
    return networks


TRUSTED_PROXIES = _load_trusted_proxies()

FAIL_WINDOW = 300
FAIL_LIMIT = 10  # failed sign-ins per (address, account) inside the window
FAIL_IP_LIMIT = 30  # failed sign-ins per address, so spraying account names does not bypass it
MAX_THROTTLE_KEYS = 2048  # rotating account names must not grow the map without bound
_failed_logins: dict[tuple[str, str], deque[float]] = defaultdict(deque)

# Accounts that made a request recently. The background sync only walks those folders, so an
# idle account does not cost a full tree walk every couple of seconds. A 5000-note account
# costs ~50 ms a walk, so scanning every open tab forever meant a few percent of a core with
# nobody typing; a minute of quiet is long enough that the tab is being read, not used, and
# the search path syncs on demand after that (see api_search).
SYNC_INTERVAL = 2.0
SYNC_ACTIVE_WINDOW = 60.0
_active_owners: dict[str, float] = {}

# Serialised trees, keyed by account: (directory stamp, body, ETag). A request that presents a
# matching ETag gets a 304 and the browser keeps the tree it already has, so a reload or a
# rename-then-refresh costs one cheap directory walk instead of a full serialisation. Both caps
# matter: a 5000-note tree is ~380 kB, so sixteen accounts would pin six megabytes of trees
# nobody is looking at, and a miss only costs one walk.
TREE_CACHE_MAX = 16
TREE_CACHE_MAX_BYTES = 2 * 1024 * 1024
_tree_cache: dict[str, tuple[str, bytes, str]] = {}


def _cached_tree_bytes() -> int:
    return sum(len(entry[1]) for entry in _tree_cache.values())


def _tree_body(owner: str) -> tuple[bytes, str]:
    """The account's tree as JSON plus its ETag, reusing the last body while it still matches."""
    root = file_ops.user_root(owner)
    # Stamp first, tree second: a change landing between the two makes the cached body newer
    # than its stamp, so the next request rebuilds instead of hiding the change.
    stamp = file_ops.tree_stamp(root)
    cached = _tree_cache.get(owner)
    if cached is not None and cached[0] == stamp:
        return cached[1], cached[2]
    body = json.dumps({"tree": file_ops.get_tree(root)}, separators=(",", ":")).encode("utf-8")
    etag = f'"{hashlib.sha256(body).hexdigest()[:32]}"'
    while _tree_cache and (
        len(_tree_cache) >= TREE_CACHE_MAX
        or _cached_tree_bytes() + len(body) > TREE_CACHE_MAX_BYTES
    ):
        del _tree_cache[next(iter(_tree_cache))]
    _tree_cache[owner] = (stamp, body, etag)
    return body, etag


def _load_secret_key() -> str:
    """Signing key: environment first, otherwise a random key persisted under data/.

    If it cannot be read or written we fall back to an in-process key. Losing sessions on
    restart is better than refusing to start.
    """
    from_env = os.environ.get("FLOWNOTES_SECRET_KEY")
    if from_env:
        return from_env
    secret_path = file_ops.DATA_DIR / ".session-secret"
    if secret_path.exists():
        try:
            existing = secret_path.read_text(encoding="utf-8").strip()
            if existing:
                return existing
        except OSError:
            pass
    generated = secrets.token_urlsafe(48)
    try:
        secret_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        secret_path.write_text(generated, encoding="utf-8")
        os.chmod(secret_path, 0o600)
    except OSError:
        pass
    return generated


try:
    file_ops.ensure_dirs()
except OSError as exc:  # noqa: BLE001
    raise RuntimeError(
        f"Cannot create the data directory {file_ops.DATA_DIR}: {exc}. "
        "The mounted data/ is not writable by the user this process runs as. "
        "Start the container without `user:` so the entrypoint can chown it to "
        "FLOWNOTES_UID/FLOWNOTES_GID, or fix the ownership on the host."
    ) from exc

_serializer = URLSafeTimedSerializer(_load_secret_key(), salt="flownotes-session")


# Hidden marker in every account's notes folder recording that the welcome note was already
# offered. An empty folder alone cannot tell a new account from one whose owner deleted every
# note, so without the marker the seed note came back on the next sign-in. The scanners skip
# dot files, so the marker never shows up in the tree and is never indexed as a note.
WELCOME_MARKER = ".welcome-seeded"


def _welcome_marker(root: Path) -> Path:
    return root / WELCOME_MARKER


def _mark_welcome_seeded(root: Path) -> None:
    """Record that this account has been seeded; idempotent and tolerant of a read-only data/."""
    marker = _welcome_marker(root)
    if marker.exists():
        return
    try:
        marker.touch(mode=0o600, exist_ok=True)
    except OSError:
        # The seed note itself already succeeded or there were notes, so a missing marker only
        # risks re-offering the welcome note later; it must not fail the sign-in.
        pass


def ensure_user_dir(username: str) -> None:
    """Create a user's notes folder if it is missing, without seeding anything.

    No marker is written here: an account made from Settings → Users should still get its
    welcome note on the first sign-in.
    """
    file_ops.user_root(username).mkdir(parents=True, exist_ok=True, mode=0o700)


def ensure_workspace(username: str, locale: str | None = None) -> None:
    """Make sure a user's notes folder exists; seed it with a welcome note on the first sign-in.

    The seed note follows the language the person signed in with, so a new account does not
    start in a language they may not read. WELCOME_MARKER makes this a once-per-account event:
    an account whose owner deleted every note stays empty instead of looking new again.
    """
    root = file_ops.user_root(username)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if _welcome_marker(root).exists():
        return
    # No marker yet: an account from before the marker, or a fresh one. Only a folder with no
    # notes gets the seed; either way the marker is written so this is the last time we look.
    if not file_ops.list_note_paths(root):
        name, body = welcome.note_for(locale)
        path, _version = file_ops.write_note(root, name, body)
        database.upsert_note_index(username, path, None, body)
    _mark_welcome_seeded(root)


def adopt_existing_accounts(accounts: list[users.User]) -> None:
    """Stamp the accounts that predate WELCOME_MARKER as already seeded, at startup.

    The marker arrived after the first release, so the first start that knows about it finds no
    account carrying one: every account present then is an existing account whose welcome note
    (if any) has long since been dealt with. Stamping them is what keeps an account whose notes
    were all deleted from getting the seed note back after the upgrade. Accounts created later
    are left alone and get their marker on their first sign-in.
    """
    if not accounts:
        return
    roots = [file_ops.user_root(user.username) for user in accounts]
    if any(_welcome_marker(root).exists() for root in roots):
        return
    for root in roots:
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        _mark_welcome_seeded(root)


def _request_locale(explicit: str, request: Request) -> str:
    """Prefer the language the page is showing, then the browser's Accept-Language header."""
    return welcome.normalise_locale(explicit or request.headers.get("accept-language"))


def migrate_legacy_into(username: str) -> int:
    """Move v1 data (sitting directly in data/notes/) into one account's folder; idempotent.

    Returns how many entries were moved. Only entries that are not an existing user
    directory are touched, so running it again is safe.
    """
    target_root = file_ops.user_root(username)
    target_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    moved = 0
    for entry in list(file_ops.NOTES_ROOT.iterdir()):
        if entry.name.startswith(".") or entry.is_symlink():
            continue
        if users.get_user(entry.name) is not None:
            continue
        target = target_root / entry.name
        if target.exists():
            continue
        shutil.move(str(entry), str(target))
        moved += 1

    uploads_root = file_ops.user_uploads(username)
    for entry in list(file_ops.UPLOADS_ROOT.iterdir()):
        if entry.name.startswith(".") or entry.is_symlink():
            continue
        if entry.is_dir() and users.get_user(entry.name) is not None:
            continue
        uploads_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        target = uploads_root / entry.name
        if target.exists():
            continue
        shutil.move(str(entry), str(target))
    return moved


def _first_admin() -> str | None:
    admins = sorted(
        (user for user in users.list_users() if user.is_admin), key=lambda user: user.created_at
    )
    return admins[0].username if admins else None


async def _sync_loop() -> None:
    """Walk the folders of accounts in use every couple of seconds, off the request path.

    The index has to notice edits made over SSH or by a sync tool, but doing that walk inside
    whichever request came first after the interval put a burst of filesystem work on a user's
    latency. So the walking happens here, and only for accounts somebody is using: after a
    minute without a request the folder is left alone, and the searches that follow sync it
    themselves (``sync_all_from_disk(max_age=…)`` in api_search). One open tab therefore costs
    a walk per tick while it is being used and nothing at all while it is only looked at.
    """
    while True:
        await asyncio.sleep(SYNC_INTERVAL)
        now = time.monotonic()
        for owner, seen in list(_active_owners.items()):
            if now - seen >= SYNC_ACTIVE_WINDOW:
                # Quiet account: drop it from the map and let the next request sync instead.
                _active_owners.pop(owner, None)
                continue
            try:
                # A search may have synced this account half a second ago; skip that duplicate
                # walk without letting the interval stretch past two seconds.
                await to_thread.run_sync(
                    partial(database.sync_all_from_disk, owner, max_age=SYNC_INTERVAL / 2)
                )
            except (OSError, RuntimeError):
                # A folder that vanished or a database hiccup: try again next tick.
                continue


TRASH_SWEEP_INTERVAL = 3600
_instance_lock = None


def _acquire_instance_lock() -> None:
    """Refuse a second process on the same data directory.

    The login throttle, the active-owner map, the tree cache and the sync loop all live in
    memory, so `uvicorn --workers 4` silently breaks them instead of failing loudly. The lock is
    an flock on data/.lock: only one process can hold it, and the second one exits with a
    message that names the cause. FLOWNOTES_ALLOW_MULTI=1 is the escape hatch for development.
    """
    global _instance_lock
    if os.environ.get("FLOWNOTES_ALLOW_MULTI") == "1":
        return
    try:
        import fcntl
    except ImportError:  # pragma: no cover - the image and the supported platforms are POSIX
        return
    path = file_ops.DATA_DIR / ".lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        raise RuntimeError(
            "Another Flow Notes process already uses this data directory. The app keeps state "
            "in memory and must run as one process: remove --workers (or set "
            "FLOWNOTES_ALLOW_MULTI=1 for a development instance)."
        ) from exc
    _instance_lock = handle


def _purge_trash_once() -> int:
    """Delete every account's trash folders past the retention period."""
    keep = settings.load()["trash_retention_days"]
    if keep <= 0:
        return 0
    removed = 0
    for account in users.list_users():
        try:
            removed += file_ops.purge_trash(file_ops.user_root(account.username), keep)
        except OSError:
            continue
    return removed


async def _trash_loop() -> None:
    """Hourly sweep, so a deleted note disappears for good without a cron job."""
    while True:
        await asyncio.sleep(TRASH_SWEEP_INTERVAL)
        try:
            await to_thread.run_sync(_purge_trash_once)
        except (OSError, RuntimeError):
            continue


@asynccontextmanager
async def lifespan(_app: FastAPI):
    logging.basicConfig(
        level=os.environ.get("FLOWNOTES_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    _acquire_instance_lock()
    logger.info("starting; data=%s", file_ops.DATA_DIR)
    to_thread.current_default_thread_limiter().total_tokens = MAX_WORKER_THREADS
    file_ops.ensure_dirs()
    try:
        database.init_db()
    except sqlite3.OperationalError as exc:
        raise RuntimeError(
            f"Cannot write the index {database.DB_PATH}: {exc}. "
            "This usually means files under data/ belong to another uid; make the owner consistent."
        ) from exc
    users.ensure_schema()
    # The accounts live in this database, so a schema bump snapshots them before it stamps the
    # new version: that file is the difference between "re-import" and "start over".
    version = database.schema_version()
    if version < database.SCHEMA_VERSION:
        backup = users.snapshot()
        database.set_schema_version(database.SCHEMA_VERSION)
        logger.info(
            "index schema %s -> %s%s",
            version,
            database.SCHEMA_VERSION,
            f"; accounts backed up to {backup.name}" if backup else "",
        )

    # With no accounts we stop at /setup and create nothing automatically.
    if users.count_users() > 0:
        target = _first_admin()
        if target:
            migrate_legacy_into(target)
        accounts = users.list_users()
        # Stamps the accounts that existed before this release as already seeded, so the
        # upgrade does not re-offer the welcome note; accounts added later are stamped on
        # their first sign-in instead.
        adopt_existing_accounts(accounts)
        for user in accounts:
            ensure_user_dir(user.username)
            database.sync_all_from_disk(user.username)
    try:
        await to_thread.run_sync(_purge_trash_once)
    except OSError:
        pass
    syncer = asyncio.create_task(_sync_loop())
    sweeper = asyncio.create_task(_trash_loop())
    try:
        yield
    finally:
        syncer.cancel()
        sweeper.cancel()
        for task in (syncer, sweeper):
            with suppress(asyncio.CancelledError):
                await task
        if _instance_lock is not None:
            _instance_lock.close()
        logger.info("stopped")


app = FastAPI(
    title="flownotes",
    lifespan=lifespan,
    # Disable the interactive docs: the default UI loads assets from a CDN.
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

# Already-compressed payloads gain nothing from gzip, and re-encoding a 20 MB image would
# burn CPU for every download, so those paths bypass the middleware.
_NOT_WORTH_COMPRESSING = ("/uploads/", "/api/export")


class TextGZipMiddleware(GZipMiddleware):
    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"].startswith(_NOT_WORTH_COMPRESSING):
            await self.app(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


# A note is held in memory twice on the way in (JSON body and the decoded string), so a signed-in
# client could otherwise push a multi-gigabyte body into the process. Every /api/ body is bounded
# before FastAPI reads it: note bodies get 8 MB, ordinary JSON 64 KiB, and uploads stream through
# with a declared length under 20 MB plus multipart framing. Non-empty JSON requests must declare
# application/json, so a cross-site HTML form cannot reach a JSON handler with a simple request.
MAX_NOTE_BODY_BYTES = 8 * 1024 * 1024
MAX_JSON_BODY_BYTES = 64 * 1024
# Multipart framing (boundaries, headers) on top of the 20 MB file itself.
MAX_UPLOAD_REQUEST_BYTES = MAX_UPLOAD_BYTES + 1024 * 1024
_upload_locks: dict[str, asyncio.Lock] = {}


async def _reject_request(scope, receive, send, status_code: int, detail: str) -> None:
    response = JSONResponse({"detail": detail}, status_code=status_code)
    await response(scope, receive, send)


class BodyLimitMiddleware:
    """Bound every /api/ request body before FastAPI parses it.

    JSON and note bodies are buffered only up to their limit, then replayed to the app, so the
    check also covers a chunked request that declares no Content-Length. Uploads are the one
    body that stays streamed: their declared length is checked before Starlette spools the
    multipart form to disk, and a missing length is refused rather than buffered.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith("/api/"):
            await self.app(scope, receive, send)
            return

        path = scope["path"]
        headers = Headers(scope=scope)
        media_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
        declared = headers.get("content-length")

        if path == "/api/upload":
            if media_type != "multipart/form-data":
                await _reject_request(
                    scope, receive, send, 415, "Uploads must use multipart/form-data"
                )
                return
            if declared is None:
                await _reject_request(
                    scope, receive, send, 411, "Content-Length is required for uploads"
                )
                return
            try:
                length = int(declared)
            except ValueError:
                await _reject_request(scope, receive, send, 400, "Invalid Content-Length")
                return
            if length < 0:
                await _reject_request(scope, receive, send, 400, "Invalid Content-Length")
                return
            if length > MAX_UPLOAD_REQUEST_BYTES:
                await _reject_request(
                    scope,
                    receive,
                    send,
                    413,
                    f"Upload exceeds the {MAX_UPLOAD_BYTES // (1024 * 1024)} MB limit",
                )
                return
            await self.app(scope, receive, send)
            return

        limit = MAX_NOTE_BODY_BYTES if path == "/api/note" else MAX_JSON_BODY_BYTES
        if declared is not None:
            try:
                length = int(declared)
            except ValueError:
                length = None
            if length is not None and (length < 0 or length > limit):
                await _reject_request(scope, receive, send, 413, "Request body too large")
                return

        chunks = []
        total = 0
        while True:
            message = await receive()
            if message["type"] != "http.request":
                # Client went away before the body arrived; nothing to answer.
                return
            body = message.get("body", b"")
            total += len(body)
            if total > limit:
                await _reject_request(
                    scope,
                    receive,
                    send,
                    413,
                    f"Request body exceeds the {limit // 1024} KiB limit",
                )
                return
            chunks.append(body)
            if not message.get("more_body", False):
                break

        payload = b"".join(chunks)
        if payload and media_type != "application/json":
            await _reject_request(
                scope, receive, send, 415, "Content-Type must be application/json"
            )
            return
        replayed = False

        async def replay():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": payload, "more_body": False}
            return await receive()

        await self.app(scope, replay, send)


class SecurityHeadersMiddleware:
    """Set the security headers on every response.

    Pure ASGI rather than @app.middleware("http"): BaseHTTPMiddleware wraps every call in its
    own task and stream, which cost about a millisecond per request — as much as the handler.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        is_static = scope["path"].startswith("/static/")

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-Content-Type-Options"] = "nosniff"
                headers["X-Frame-Options"] = "DENY"
                headers["Referrer-Policy"] = "no-referrer"
                # Static files keep their ETag, so revalidation is cheap; but they must be
                # revalidated or an upgraded client would keep running the previous CSS/JS.
                if is_static:
                    headers["Cache-Control"] = "no-cache"
                # Make the browser enforce same-origin only: the last line of defence. Inline
                # scripts are allowed by hash (the theme bootstrap and the login/setup modules),
                # so no 'unsafe-inline' escape hatch exists for an injected script.
                headers["Content-Security-Policy"] = _CSP
            await send(message)

        await self.app(scope, receive, send_with_headers)


# The editor bundle alone is 743 kB and the shell (app.css, the scripts, the HTML) adds about
# 254 kB; the JSON API is text as well. Level 6 is the usual speed/ratio knee.
app.add_middleware(TextGZipMiddleware, minimum_size=500, compresslevel=6)
app.add_middleware(BodyLimitMiddleware)
# Added last, so it is the outermost layer: every response, compressed or not, carries these.
app.add_middleware(SecurityHeadersMiddleware)


def _current_user(request: Request) -> users.User | None:
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    try:
        payload = _serializer.loads(token, max_age=SESSION_MAX_AGE)
    except BadSignature:
        return None
    if not isinstance(payload, dict):
        return None
    user = users.get_user(str(payload.get("u") or ""))
    if user is None or user.disabled or user.token_version != int(payload.get("v") or 0):
        return None
    return user


def require_user(request: Request) -> users.User:
    user = _current_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="Please sign in")
    # Touched here rather than per endpoint: every signed-in request means somebody is looking
    # at this account, and that is what the background sync uses to decide whose folder to walk.
    _active_owners[user.username] = time.monotonic()
    return user


def require_admin(user: users.User = Depends(require_user)) -> users.User:
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="Administrator access required")
    return user


def _issue_session(response, user: users.User) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        _serializer.dumps({"u": user.username, "v": user.token_version}),
        max_age=SESSION_MAX_AGE,
        httponly=True,
        samesite="lax",
        # Internal setups often use plain HTTP; secure=True would stop the cookie being sent.
        secure=False,
        path="/",
    )


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, file_ops.PathError):
        return HTTPException(status_code=400, detail=str(exc) or "Invalid path")
    if isinstance(exc, file_ops.NoteConflict):
        # The client compares versions and offers to reload or overwrite.
        return HTTPException(
            status_code=409,
            detail="This note changed on another device",
            headers={"X-Note-Version": exc.current_version},
        )
    if isinstance(exc, users.UserError):
        return HTTPException(status_code=400, detail=str(exc) or "Account operation failed")
    if isinstance(exc, FileExistsError):
        # The message of an OS-level FileExistsError carries the server path; keep it out.
        return HTTPException(status_code=409, detail="Already exists")
    if isinstance(exc, FileNotFoundError):
        return HTTPException(status_code=404, detail="Not found")
    if isinstance(exc, OSError) and getattr(exc, "errno", None) == 36:
        return HTTPException(status_code=400, detail="File name or path too long")
    return HTTPException(status_code=500, detail="Operation failed")


LOGIN_HTML = """<!DOCTYPE html>
<html lang="en" dir="ltr" data-theme="light">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>Sign in · Flow Notes</title>
<script>
  // Paint the stored theme before the stylesheet is parsed; the module at the end of the body
  // only runs after the first paint. Keep in sync with applyTheme() in ui.js.
  (() => {
    const root = document.documentElement;
    let choice = "system";
    try {
      const stored = localStorage.getItem("flownotes:theme");
      if (stored === "light" || stored === "dark" || stored === "system") choice = stored;
    } catch (error) {
      /* Storage may be blocked; the system preference is still a sane default. */
    }
    const systemDark = window.matchMedia("(prefers-color-scheme: dark)").matches;
    const resolved = choice === "system" ? (systemDark ? "dark" : "light") : choice;
    root.dataset.theme = resolved;
    root.style.colorScheme = resolved;
    try {
      const tone = localStorage.getItem("flownotes:tone");
      if (["neutral", "blue", "pink", "red", "yellow", "cyan"].includes(tone)) {
        root.dataset.tone = tone;
      }
    } catch (error) {
      /* Same as above; the neutral scheme is the default anyway. */
    }
  })();
</script>
<link rel="icon" href="/static/favicon.svg" type="image/svg+xml">
<link rel="stylesheet" href="/static/vendor/app.css">
</head>
<body class="auth-body">
<div class="auth-controls">
  <button class="lang-button" id="lang-button" type="button" data-i18n-title="sidebar.language" title="Language">
    <svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true"><circle cx="12" cy="12" r="8.4" fill="none" stroke="currentColor" stroke-width="1.7"/><path d="M3.8 12h16.4M12 3.6c2.4 2.3 3.7 5.2 3.7 8.4S14.4 18.1 12 20.4C9.6 18.1 8.3 15.2 8.3 12S9.6 5.9 12 3.6z" fill="none" stroke="currentColor" stroke-width="1.5"/></svg>
    <span data-lang-label>English</span>
  </button>
  <button class="icon-btn" id="theme-toggle" type="button" data-i18n-aria-label="sidebar.theme" aria-label="Toggle theme">
    <svg class="icon-sun" viewBox="0 0 24 24" width="20" height="20" aria-hidden="true"><circle cx="12" cy="12" r="4.2" fill="none" stroke="currentColor" stroke-width="1.7"/><path d="M12 2.8v2M12 19.2v2M2.8 12h2M19.2 12h2M5.5 5.5l1.4 1.4M17.1 17.1l1.4 1.4M18.5 5.5l-1.4 1.4M6.9 17.1l-1.4 1.4" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"/></svg>
    <svg class="icon-moon" viewBox="0 0 24 24" width="20" height="20" aria-hidden="true"><path d="M20 14.2A8.2 8.2 0 0 1 9.8 4a8.4 8.4 0 1 0 10.2 10.2z" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round"/></svg>
  </button>
</div>
<main class="auth-card">
  <div class="auth-brand">
    <svg viewBox="0 0 24 24" width="28" height="28" aria-hidden="true">
      <path d="M5 6.5h14M5 12h14M5 17.5h8" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>
    </svg>
    <h1 data-i18n="app.name">Flow Notes</h1>
  </div>
  <p class="auth-sub" data-i18n="auth.loginSubtitle">Sign in to start writing.</p>
  <form id="login-form" class="auth-form" novalidate>
    <label class="m3-field" for="username">
      <span class="m3-field__label" data-i18n="auth.username">Account</span>
      <input id="username" name="username" type="text" autocomplete="username" autofocus required>
    </label>
    <label class="m3-field" for="password">
      <span class="m3-field__label" data-i18n="auth.password">Password</span>
      <input id="password" name="password" type="password" autocomplete="current-password" required>
    </label>
    <p class="auth-error" id="error" role="alert"></p>
    <button class="m3-btn m3-btn--filled auth-submit" type="submit" id="submit" data-i18n="auth.signIn">Sign in</button>
  </form>
</main>
<script type="module">
  import { initI18n, localeInfo, LOCALES, getLocale, setLocale, t } from "/static/i18n.js";
  import { applyTheme, applyTone, showMenu, storedTheme, storedTone, toggleExplicitTheme } from "/static/ui.js";

  initI18n();
  applyTheme(storedTheme());
  applyTone(storedTone());
  const langLabel = document.querySelector("[data-lang-label]");
  if (langLabel) langLabel.textContent = localeInfo().name;

  document.getElementById("theme-toggle").addEventListener("click", () => toggleExplicitTheme());
  document.getElementById("lang-button").addEventListener("click", async () => {
    const choice = await showMenu(
      document.getElementById("lang-button"),
      LOCALES.map((locale) => ({ value: locale.code, label: locale.name, selected: locale.code === getLocale() })),
    );
    if (!choice) return;
    setLocale(choice);
    if (langLabel) langLabel.textContent = localeInfo().name;
  });

  const form = document.getElementById("login-form");
  const errorBox = document.getElementById("error");
  const submit = document.getElementById("submit");
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    errorBox.textContent = "";
    submit.disabled = true;
    try {
      const response = await fetch("/api/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          username: document.getElementById("username").value.trim(),
          password: document.getElementById("password").value,
          // The seed note and any first-run text follow the language on screen.
          lang: getLocale(),
        }),
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(response.status === 401 ? t("auth.loginFailed") : data.detail || t("auth.loginFailed"));
      window.location.href = "/";
    } catch (err) {
      errorBox.textContent = err.message || t("auth.loginFailed");
      submit.disabled = false;
    }
  });
</script>
</body>
</html>
"""


SETUP_HTML = """<!DOCTYPE html>
<html lang="en" dir="ltr" data-theme="light">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>Set up · Flow Notes</title>
<script>
  // Paint the stored theme before the stylesheet is parsed; the module at the end of the body
  // only runs after the first paint. Keep in sync with applyTheme() in ui.js.
  (() => {
    const root = document.documentElement;
    let choice = "system";
    try {
      const stored = localStorage.getItem("flownotes:theme");
      if (stored === "light" || stored === "dark" || stored === "system") choice = stored;
    } catch (error) {
      /* Storage may be blocked; the system preference is still a sane default. */
    }
    const systemDark = window.matchMedia("(prefers-color-scheme: dark)").matches;
    const resolved = choice === "system" ? (systemDark ? "dark" : "light") : choice;
    root.dataset.theme = resolved;
    root.style.colorScheme = resolved;
    try {
      const tone = localStorage.getItem("flownotes:tone");
      if (["neutral", "blue", "pink", "red", "yellow", "cyan"].includes(tone)) {
        root.dataset.tone = tone;
      }
    } catch (error) {
      /* Same as above; the neutral scheme is the default anyway. */
    }
  })();
</script>
<link rel="icon" href="/static/favicon.svg" type="image/svg+xml">
<link rel="stylesheet" href="/static/vendor/app.css">
</head>
<body class="auth-body">
<div class="auth-controls">
  <button class="lang-button" id="lang-button" type="button" data-i18n-title="sidebar.language" title="Language">
    <svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true"><circle cx="12" cy="12" r="8.4" fill="none" stroke="currentColor" stroke-width="1.7"/><path d="M3.8 12h16.4M12 3.6c2.4 2.3 3.7 5.2 3.7 8.4S14.4 18.1 12 20.4C9.6 18.1 8.3 15.2 8.3 12S9.6 5.9 12 3.6z" fill="none" stroke="currentColor" stroke-width="1.5"/></svg>
    <span data-lang-label>English</span>
  </button>
  <button class="icon-btn" id="theme-toggle" type="button" data-i18n-aria-label="sidebar.theme" aria-label="Toggle theme">
    <svg class="icon-sun" viewBox="0 0 24 24" width="20" height="20" aria-hidden="true"><circle cx="12" cy="12" r="4.2" fill="none" stroke="currentColor" stroke-width="1.7"/><path d="M12 2.8v2M12 19.2v2M2.8 12h2M19.2 12h2M5.5 5.5l1.4 1.4M17.1 17.1l1.4 1.4M18.5 5.5l-1.4 1.4M6.9 17.1l-1.4 1.4" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"/></svg>
    <svg class="icon-moon" viewBox="0 0 24 24" width="20" height="20" aria-hidden="true"><path d="M20 14.2A8.2 8.2 0 0 1 9.8 4a8.4 8.4 0 1 0 10.2 10.2z" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round"/></svg>
  </button>
</div>
<main class="auth-card">
  <div class="auth-brand">
    <svg viewBox="0 0 24 24" width="28" height="28" aria-hidden="true">
      <path d="M5 6.5h14M5 12h14M5 17.5h8" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>
    </svg>
    <h1 data-i18n="app.name">Flow Notes</h1>
  </div>
  <p class="auth-sub" data-i18n="auth.setupSubtitle">First run.</p>
  <form id="setup-form" class="auth-form" novalidate>
    <label class="m3-field" for="username">
      <span class="m3-field__label" data-i18n="auth.adminUsername">Administrator account</span>
      <input id="username" name="username" type="text" autocomplete="username" autofocus required>
    </label>
    <p class="m3-field__helper" data-i18n="auth.setupUsernameHelper">2–32 lowercase letters, digits, . _ -</p>
    <label class="m3-field" for="password">
      <span class="m3-field__label" data-i18n="auth.password">Password</span>
      <input id="password" name="password" type="password" autocomplete="new-password" required>
    </label>
    <label class="m3-field" for="confirm">
      <span class="m3-field__label" data-i18n="settings.confirmPassword">Confirm new password</span>
      <input id="confirm" name="confirm" type="password" autocomplete="new-password" required>
    </label>
    <label class="m3-field" id="token-field" for="token" hidden>
      <span class="m3-field__label" data-i18n="auth.setupToken">Setup token</span>
      <input id="token" name="token" type="password" autocomplete="off">
    </label>
    <p class="auth-error" id="error" role="alert"></p>
    <button class="m3-btn m3-btn--filled auth-submit" type="submit" id="submit" data-i18n="auth.setupSubmit">Create administrator</button>
  </form>
</main>
<script type="module">
  import { initI18n, localeInfo, LOCALES, getLocale, setLocale, t } from "/static/i18n.js";
  import { applyTheme, applyTone, showMenu, storedTheme, storedTone, toggleExplicitTheme } from "/static/ui.js";

  initI18n();
  applyTheme(storedTheme());
  applyTone(storedTone());
  const langLabel = document.querySelector("[data-lang-label]");
  if (langLabel) langLabel.textContent = localeInfo().name;

  document.getElementById("theme-toggle").addEventListener("click", () => toggleExplicitTheme());
  document.getElementById("lang-button").addEventListener("click", async () => {
    const choice = await showMenu(
      document.getElementById("lang-button"),
      LOCALES.map((locale) => ({ value: locale.code, label: locale.name, selected: locale.code === getLocale() })),
    );
    if (!choice) return;
    setLocale(choice);
    if (langLabel) langLabel.textContent = localeInfo().name;
  });

  fetch("/api/setup/status")
    .then((response) => response.json())
    .then((status) => {
      if (status.requires_token) document.getElementById("token-field").hidden = false;
      if (!status.needs_setup) window.location.href = "/login";
    })
    .catch(() => {});

  const form = document.getElementById("setup-form");
  const errorBox = document.getElementById("error");
  const submit = document.getElementById("submit");
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    errorBox.textContent = "";
    const password = document.getElementById("password").value;
    if (password.length < 8) {
      errorBox.textContent = t("auth.setupTooShort");
      return;
    }
    if (password !== document.getElementById("confirm").value) {
      errorBox.textContent = t("auth.setupMismatch");
      return;
    }
    submit.disabled = true;
    try {
      const response = await fetch("/api/setup", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          username: document.getElementById("username").value.trim(),
          password,
          token: document.getElementById("token").value,
          lang: getLocale(),
        }),
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.detail || t("auth.setupFailed"));
      window.location.href = "/";
    } catch (err) {
      errorBox.textContent = err.message || t("auth.setupFailed");
      submit.disabled = false;
    }
  });
</script>
</body>
</html>
"""


def _inline_script_hashes(*documents: str) -> list[str]:
    """CSP hashes of the inline script blocks in the server-rendered pages."""
    hashes: list[str] = []
    for document in documents:
        for match in re.finditer(
            r"<script\b([^>]*)>(.*?)</script>", document, re.DOTALL | re.IGNORECASE
        ):
            if re.search(r"\bsrc\s*=", match.group(1), re.IGNORECASE):
                continue
            digest = base64.b64encode(
                hashlib.sha256(match.group(2).encode("utf-8")).digest()
            ).decode("ascii")
            hashes.append(f"'sha256-{digest}'")
    return list(dict.fromkeys(hashes))


_CSP = (
    "default-src 'self'; img-src 'self' data: blob:; "
    "style-src 'self' 'unsafe-inline'; "
    + "script-src 'self' "
    + " ".join(_inline_script_hashes(_APP_SHELL, LOGIN_HTML, SETUP_HTML))
    + "; connect-src 'self'; font-src 'self'; object-src 'none'; "
    "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    if users.count_users() == 0:
        return RedirectResponse("/setup", status_code=303)
    if _current_user(request) is not None:
        return RedirectResponse("/", status_code=303)
    return HTMLResponse(LOGIN_HTML)


@app.get("/setup", response_class=HTMLResponse)
def setup_page():
    if users.count_users() > 0:
        return RedirectResponse("/login", status_code=303)
    return HTMLResponse(SETUP_HTML)


@app.get("/api/setup/status")
def api_setup_status():
    return {"needs_setup": users.count_users() == 0, "requires_token": bool(SETUP_TOKEN)}


class SetupPayload(BaseModel):
    username: str = ""
    password: str = ""
    token: str = ""
    lang: str = ""


@app.post("/api/setup")
def api_setup(payload: SetupPayload, request: Request):
    """Create the first administrator. Runs once; afterwards every attempt is a 409."""
    if users.count_users() > 0:
        raise HTTPException(status_code=409, detail="Already initialized, please sign in")
    if SETUP_TOKEN and not secrets.compare_digest(payload.token, SETUP_TOKEN):
        raise HTTPException(status_code=403, detail="Wrong setup token")

    try:
        created = users.create_first_admin(payload.username, payload.password)
    except Exception as exc:  # noqa: BLE001
        raise _http_error(exc) from exc

    # Move single-user data into this administrator's folder, then ensure the workspace.
    moved = migrate_legacy_into(created.username)
    ensure_workspace(created.username, _request_locale(payload.lang, request))
    database.sync_all_from_disk(created.username)

    response = JSONResponse({"ok": True, "user": created.as_dict(), "migrated": moved})
    _issue_session(response, created)
    return response


class LoginPayload(BaseModel):
    username: str = ""
    password: str = ""
    lang: str = ""


def _client_host(request: Request) -> str:
    """Client address used for throttling.

    ``X-Forwarded-For`` is only honoured when the direct peer is listed in
    FLOWNOTES_TRUSTED_PROXIES; otherwise a public client could spoof its address and dodge the
    per-address limit. Each proxy appends the address it saw, so the chain is read right to
    left and trusted proxy hops are skipped: the first untrusted address is the client, while
    anything further left was supplied by that client and must not be believed.
    """
    peer = request.client.host if request.client else ""
    if not peer:
        return "unknown"
    if not TRUSTED_PROXIES:
        return peer
    try:
        peer_address = ipaddress.ip_address(peer)
    except ValueError:
        return peer
    if not any(peer_address in network for network in TRUSTED_PROXIES):
        return peer
    entries = [
        entry.strip()
        for entry in request.headers.get("x-forwarded-for", "").split(",")
        if entry.strip()
    ]
    for entry in reversed(entries):
        try:
            address = ipaddress.ip_address(entry)
        except ValueError:
            # A malformed hop means the chain cannot be trusted; fall back to the peer.
            return peer
        if not any(address in network for network in TRUSTED_PROXIES):
            return str(address)
    return peer


def _throttle_key(request: Request, username: str) -> tuple[str, str]:
    return (_client_host(request), username.strip().lower())


def _prune_bucket(bucket: deque[float], now: float) -> None:
    while bucket and now - bucket[0] > FAIL_WINDOW:
        bucket.popleft()


def _prune_throttle(now: float) -> None:
    """Drop stale buckets; only runs once the map gets large, so the common path stays cheap."""
    if len(_failed_logins) <= MAX_THROTTLE_KEYS:
        return
    for key in list(_failed_logins):
        _prune_bucket(_failed_logins[key], now)
        if not _failed_logins[key]:
            _failed_logins.pop(key, None)


def _assert_not_throttled(key: tuple[str, str]) -> None:
    now = time.time()
    _prune_throttle(now)
    bucket = _failed_logins[key]
    _prune_bucket(bucket, now)
    address_bucket = _failed_logins[(key[0], "*")]
    _prune_bucket(address_bucket, now)
    if len(bucket) >= FAIL_LIMIT or len(address_bucket) >= FAIL_IP_LIMIT:
        logger.warning("sign-in throttled for %r from %s", key[1], key[0])
        raise HTTPException(
            status_code=429, detail="Too many failed sign-ins; try again in 5 minutes"
        )


def _record_failure(key: tuple[str, str]) -> None:
    now = time.time()
    _failed_logins[key].append(now)
    _failed_logins[(key[0], "*")].append(now)
    _prune_throttle(now)


@app.post("/api/login")
def login(payload: LoginPayload, request: Request):
    """Sync endpoint: scrypt verification is CPU-bound, so let the threadpool run it."""
    if users.count_users() == 0:
        raise HTTPException(
            status_code=409, detail="Not initialized yet; create the first administrator at /setup"
        )

    username = (payload.username or "").strip().lower()
    key = _throttle_key(request, username)
    _assert_not_throttled(key)

    user = users.authenticate(username, payload.password)
    if user is None:
        _record_failure(key)
        logger.warning("sign-in failed for %r from %s", username, key[0])
        raise HTTPException(status_code=401, detail="Wrong account or password")

    _failed_logins.pop(key, None)
    ensure_workspace(user.username, _request_locale(payload.lang, request))
    logger.info("signed in %s from %s", user.username, key[0])
    response = JSONResponse({"ok": True, "user": user.as_dict()})
    _issue_session(response, user)
    return response


@app.post("/api/logout")
def logout():
    response = JSONResponse({"ok": True})
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response


@app.get("/api/me")
def api_me(user: users.User = Depends(require_user)):
    return user.as_dict()


@app.post("/api/me/logout-all")
def logout_everywhere(user: users.User = Depends(require_user)):
    """Sign out every device: the account's token_version changes, so all cookies stop working."""
    try:
        users.sign_out_everywhere(user.username)
    except Exception as exc:  # noqa: BLE001
        raise _http_error(exc) from exc
    logger.info("signed out every device for %s", user.username)
    response = JSONResponse({"ok": True})
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response


class PasswordPayload(BaseModel):
    current_password: str = ""
    new_password: str = ""


@app.post("/api/me/password")
def change_password(payload: PasswordPayload, user: users.User = Depends(require_user)):
    if users.authenticate(user.username, payload.current_password) is None:
        raise HTTPException(status_code=400, detail="Current password is incorrect")
    if not payload.new_password:
        raise HTTPException(status_code=400, detail="The new password must not be empty")
    try:
        users.set_password(user.username, payload.new_password)
    except Exception as exc:  # noqa: BLE001
        raise _http_error(exc) from exc

    refreshed = users.get_user(user.username)
    logger.info("password changed for %s", user.username)
    response = JSONResponse({"ok": True})
    if refreshed is not None:
        # The old cookie is invalid now, so issue a fresh one and keep this tab signed in.
        _issue_session(response, refreshed)
    return response


def _app_html(view: str) -> str:
    """Serve the app shell with its initial view baked into <html>, so a deep link to /settings
    never paints the notes layout first. Both URLs share one document and one set of scripts."""
    return _APP_SHELL.replace('data-view="notes"', f'data-view="{view}"', 1)


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    if users.count_users() == 0:
        return RedirectResponse("/setup", status_code=303)
    if _current_user(request) is None:
        return RedirectResponse("/login", status_code=303)
    return HTMLResponse(_app_html("notes"))


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request):
    if users.count_users() == 0:
        return RedirectResponse("/setup", status_code=303)
    if _current_user(request) is None:
        return RedirectResponse("/login", status_code=303)
    return HTMLResponse(_app_html("settings"))


@app.get("/healthz")
def healthz():
    """Liveness for the container: the index answers and the notes root is writable.

    Unauthenticated on purpose (docker healthchecks have no session) and it says nothing about
    the data, only whether this process can serve it.
    """
    try:
        with database.connect() as conn:
            conn.execute("SELECT 1").fetchone()
    except sqlite3.Error:
        return JSONResponse({"ok": False, "index": "unavailable"}, status_code=503)
    if not os.access(file_ops.NOTES_ROOT, os.W_OK):
        return JSONResponse({"ok": False, "notes": "not writable"}, status_code=503)
    return {"ok": True}


admin_api = APIRouter(prefix="/api/admin", dependencies=[Depends(require_admin)])


class NewUserPayload(BaseModel):
    username: str = ""
    password: str = ""
    is_admin: bool = False


class UpdateUserPayload(BaseModel):
    password: str | None = None
    is_admin: bool | None = None
    disabled: bool | None = None
    # `None` with the field present means "inherit the environment default"; 0 is unlimited.
    quota_mb: int | None = None


def _upload_quota_bytes(user: users.User) -> int:
    """Per-account cap in bytes: the account's own setting, or the environment default."""
    if user.quota_mb is not None:
        return max(0, user.quota_mb) * 1024 * 1024
    return MAX_UPLOAD_QUOTA_BYTES


@admin_api.get("/users")
def admin_list_users():
    default_mb = MAX_UPLOAD_QUOTA_BYTES // (1024 * 1024)
    return {
        "default_quota_mb": default_mb,
        "users": [
            {
                **user.as_dict(),
                "usage_bytes": file_ops.uploads_bytes(user.username),
                "effective_quota_mb": (user.quota_mb if user.quota_mb is not None else default_mb),
            }
            for user in users.list_users()
        ],
    }


@admin_api.post("/users")
def admin_create_user(payload: NewUserPayload):
    try:
        created = users.create_user(payload.username, payload.password, is_admin=payload.is_admin)
        ensure_user_dir(created.username)
    except Exception as exc:  # noqa: BLE001
        raise _http_error(exc) from exc
    logger.info("administrator created account %s", created.username)
    return {"ok": True, "user": created.as_dict()}


@admin_api.patch("/users/{username}")
def admin_update_user(
    username: str, payload: UpdateUserPayload, admin: users.User = Depends(require_admin)
):
    try:
        # Validate every guard before writing, so a rejected multi-field request cannot
        # leave an earlier field (a demotion or a password reset) half applied.
        target = users.get_user(username)
        if target is None:
            raise users.UserError("User not found")
        if payload.disabled and target.username == admin.username:
            raise users.UserError("You cannot disable your own account")
        if payload.is_admin is False and target.is_admin and users.admin_count() <= 1:
            raise users.UserError("At least one administrator must remain")
        if (
            payload.disabled is True
            and not target.disabled
            and target.is_admin
            and users.admin_count() <= 1
        ):
            raise users.UserError("At least one active administrator must remain")
        if "quota_mb" in payload.model_fields_set and payload.quota_mb is not None:
            if payload.quota_mb < 0 or payload.quota_mb > MAX_QUOTA_MB:
                raise users.UserError(f"The storage limit must be 0 to {MAX_QUOTA_MB} MB")
        if payload.password and len(payload.password) < users.MIN_PASSWORD:
            raise users.UserError(f"Password must be at least {users.MIN_PASSWORD} characters")

        if payload.password:
            users.set_password(username, payload.password)
        if payload.is_admin is not None:
            users.set_admin(username, payload.is_admin)
        if payload.disabled is not None:
            users.set_disabled(username, payload.disabled)
        if "quota_mb" in payload.model_fields_set:
            users.set_quota(username, payload.quota_mb)
    except Exception as exc:  # noqa: BLE001
        raise _http_error(exc) from exc
    updated = users.get_user(username)
    changed = [
        name
        for name in ("password", "is_admin", "disabled", "quota_mb")
        if name in payload.model_fields_set
    ]
    logger.info("administrator changed %s: %s", username, ", ".join(changed) or "nothing")
    return {"ok": True, "user": updated.as_dict() if updated else None}


@admin_api.delete("/users/{username}")
def admin_delete_user(username: str, admin: users.User = Depends(require_admin)):
    if username.strip().lower() == admin.username:
        raise HTTPException(status_code=400, detail="You cannot delete your own account")
    try:
        trash = users.delete_user(username)
    except Exception as exc:  # noqa: BLE001
        raise _http_error(exc) from exc
    _active_owners.pop(username.strip().lower(), None)
    _tree_cache.pop(username.strip().lower(), None)
    logger.info("administrator deleted account %s (files in %s)", username, trash)
    return {"ok": True, "trash": trash}


@admin_api.get("/settings")
def admin_get_settings():
    return settings.load()


@admin_api.patch("/settings")
def admin_update_settings(payload: SettingsPayload):
    changes: dict[str, int] = {}
    if payload.trash_retention_days is not None:
        days = payload.trash_retention_days
        if not 0 <= days <= settings.MAX_TRASH_RETENTION_DAYS:
            raise HTTPException(
                status_code=400,
                detail="Keep deleted notes for 0 to "
                f"{settings.MAX_TRASH_RETENTION_DAYS} days (0 keeps them forever)",
            )
        changes["trash_retention_days"] = days
    return settings.update(**changes)


api = APIRouter(prefix="/api", dependencies=[Depends(require_user)])


class NotePayload(BaseModel):
    path: str = ""
    content: str = ""
    # The version the client read; omit to force the write (explicit "keep mine").
    base_version: str | None = None
    # The text that went with base_version. When present, a version mismatch is merged instead
    # of refused, so edits made on two devices both survive.
    base_content: str | None = None


class FolderPayload(BaseModel):
    path: str = ""


class RenamePayload(BaseModel):
    old_path: str = ""
    new_path: str = ""


class TrashRestorePayload(BaseModel):
    stamp: str = ""
    path: str = ""


class SettingsPayload(BaseModel):
    # None means "leave it alone"; the range check lives in the route so a bad value is a 400.
    trash_retention_days: int | None = None


@api.get("/tree")
def api_tree(request: Request, user: users.User = Depends(require_user)):
    """The whole tree, cached until its directory stamp changes, and revalidatable by ETag."""
    body, etag = _tree_body(user.username)
    headers = {"ETag": etag, "Cache-Control": "no-cache"}
    if request.headers.get("if-none-match") == etag:
        # The browser keeps the tree it has: no body, no JSON parsing, no DOM work.
        return Response(status_code=304, headers=headers)
    return Response(body, media_type="application/json", headers=headers)


@api.get("/note")
def api_read_note(
    path: str = Query(..., min_length=1, max_length=1024), user: users.User = Depends(require_user)
):
    try:
        content, version = file_ops.read_note(file_ops.user_root(user.username), path)
    except Exception as exc:  # noqa: BLE001
        raise _http_error(exc) from exc
    return {"path": path, "content": content, "version": version}


@api.get("/note/meta")
def api_note_meta(
    path: str = Query(..., min_length=1, max_length=1024), user: users.User = Depends(require_user)
):
    """Version of a note without its body, for “did another device change this?” checks."""
    try:
        meta = file_ops.note_meta(file_ops.user_root(user.username), path)
    except Exception as exc:  # noqa: BLE001
        raise _http_error(exc) from exc
    return {"path": path, **meta}


@api.post("/note")
def api_create_note(payload: NotePayload, user: users.User = Depends(require_user)):
    root = file_ops.user_root(user.username)
    try:
        saved, version = file_ops.write_note(root, payload.path, payload.content, create_only=True)
    except Exception as exc:  # noqa: BLE001
        raise _http_error(exc) from exc
    database.upsert_note_index(user.username, saved, None, payload.content)
    return {"ok": True, "path": saved, "version": version}


@api.put("/note")
def api_update_note(payload: NotePayload, user: users.User = Depends(require_user)):
    root = file_ops.user_root(user.username)
    try:
        if payload.base_version is not None and payload.base_content is not None:
            # Concurrent edits: merge both sides instead of letting the last save win.
            result = file_ops.merge_save(
                root,
                payload.path,
                payload.content,
                base_version=payload.base_version,
                base_content=payload.base_content,
            )
        else:
            # Older clients, API callers and the tab-close keepalive (which cannot carry a
            # second copy of the text because of the 64 KiB keepalive limit) use the plain
            # optimistic check and keep the conflict response.
            saved, version = file_ops.write_note(
                root,
                payload.path,
                payload.content,
                base_version=payload.base_version,
                must_exist=True,
            )
            result = {
                "path": saved,
                "version": version,
                "content": payload.content,
                "merged": False,
                "missing": False,
            }
    except Exception as exc:  # noqa: BLE001
        raise _http_error(exc) from exc

    if result.get("missing"):
        # The note is gone (renamed or deleted elsewhere); the text lives on in the copy.
        database.delete_note_index(user.username, result["path"])
    else:
        database.upsert_note_index(user.username, result["path"], None, result["content"])
    if result.get("conflict_copy"):
        database.upsert_note_index(user.username, result["conflict_copy"], None, payload.content)

    response = {"ok": True, "path": result["path"], "version": result["version"]}
    response["merged"] = result["merged"]
    # The hash of the content this request carried. A client that kept typing while the save
    # was in flight quotes it as base_version next time, so those keystrokes merge on top of
    # whatever the server now holds instead of overwriting it.
    response["sent_version"] = hashlib.sha256(payload.content.encode("utf-8")).hexdigest()
    if result.get("missing"):
        response["missing"] = True
    if result.get("conflict_copy"):
        response["conflict_copy"] = result["conflict_copy"]
        response["conflict_copy_version"] = result["conflict_copy_version"]
    if result["merged"] or result.get("missing") or result.get("conflict_copy"):
        # The editor has to show the merged text, the server's version kept in the original,
        # or move to the kept copy; a plain save already knows its own content.
        response["content"] = result["content"]
    return response


@api.delete("/note")
def api_delete_note(
    path: str = Query(..., min_length=1, max_length=1024), user: users.User = Depends(require_user)
):
    root = file_ops.user_root(user.username)
    try:
        moved = file_ops.delete_path(root, path)
    except Exception as exc:  # noqa: BLE001
        raise _http_error(exc) from exc
    database.delete_note_index(user.username, moved["path"])
    logger.info("moved to trash: %s/%s (stamp %s)", user.username, moved["path"], moved["stamp"])
    # The stamp is what the snackbar needs to offer "Undo".
    return {"ok": True, "path": moved["path"], "trash": moved["stamp"]}


@api.get("/trash")
def api_trash(user: users.User = Depends(require_user)):
    return {
        "entries": file_ops.list_trash(file_ops.user_root(user.username)),
        "retention_days": settings.load()["trash_retention_days"],
    }


@api.post("/trash/restore")
def api_trash_restore(payload: TrashRestorePayload, user: users.User = Depends(require_user)):
    try:
        restored = file_ops.restore_from_trash(
            file_ops.user_root(user.username), payload.stamp, payload.path
        )
    except Exception as exc:  # noqa: BLE001
        raise _http_error(exc) from exc
    # The note is back on disk; one scan is cheaper than tracking every parent folder.
    database.sync_all_from_disk(user.username)
    logger.info("restored %s/%s", user.username, restored)
    return {"ok": True, "path": restored}


@api.delete("/trash")
def api_trash_delete(
    stamp: str = Query(default="", max_length=32),
    path: str = Query(default="", max_length=1024),
    user: users.User = Depends(require_user),
):
    root = file_ops.user_root(user.username)
    try:
        if stamp:
            file_ops.delete_trash_entry(root, stamp, path or None)
            logger.info("deleted from trash: %s/%s (stamp %s)", user.username, path, stamp)
            return {"ok": True, "emptied": 0}
        emptied = file_ops.empty_trash(root)
        logger.info("emptied trash: %s (%s folders)", user.username, emptied)
        return {"ok": True, "emptied": emptied}
    except Exception as exc:  # noqa: BLE001
        raise _http_error(exc) from exc


@api.post("/folder")
def api_create_folder(payload: FolderPayload, user: users.User = Depends(require_user)):
    try:
        created = file_ops.create_folder(file_ops.user_root(user.username), payload.path)
    except Exception as exc:  # noqa: BLE001
        raise _http_error(exc) from exc
    return {"ok": True, "path": created}


@api.post("/rename")
def api_rename(payload: RenamePayload, user: users.User = Depends(require_user)):
    root = file_ops.user_root(user.username)
    try:
        old_rel, new_rel = file_ops.rename_path(root, payload.old_path, payload.new_path)
    except Exception as exc:  # noqa: BLE001
        raise _http_error(exc) from exc
    database.rename_path_index(user.username, old_rel, new_rel)
    return {"ok": True, "old_path": old_rel, "new_path": new_rel}


@api.post("/upload")
async def api_upload(file: UploadFile = File(...), user: users.User = Depends(require_user)):
    extension = IMAGE_EXTENSIONS.get((file.content_type or "").lower())
    if extension is None:
        raise HTTPException(
            status_code=415, detail="Only PNG, JPEG, GIF, WebP and AVIF images are accepted"
        )

    name = f"{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(4)}{extension}"
    root = file_ops.user_uploads(user.username)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = root / name
    # Serialize an account's uploads so two parallel requests cannot both pass a quota check
    # against the same pre-write usage and overshoot the cap.
    lock = _upload_locks.setdefault(user.username, asyncio.Lock())
    async with lock:
        quota = _upload_quota_bytes(user)
        used = file_ops.uploads_bytes(user.username) if quota else 0
        if quota and used >= quota:
            raise HTTPException(
                status_code=413,
                detail=f"Upload quota reached ({quota // (1024 * 1024)} MB per account)",
            )
        total = 0
        head = b""
        try:
            async with await open_file(target, "wb") as handle:
                while chunk := await file.read(UPLOAD_CHUNK):
                    total += len(chunk)
                    if total > MAX_UPLOAD_BYTES:
                        raise HTTPException(status_code=413, detail="Image exceeds the 20 MB limit")
                    if quota and used + total > quota:
                        raise HTTPException(
                            status_code=413,
                            detail=f"Upload quota reached ({quota // (1024 * 1024)} MB per account)",
                        )
                    if len(head) < IMAGE_HEAD_BYTES:
                        head += chunk[: IMAGE_HEAD_BYTES - len(head)]
                    await handle.write(chunk)
        except BaseException:
            target.unlink(missing_ok=True)
            raise
        if total == 0:
            target.unlink(missing_ok=True)
            raise HTTPException(status_code=400, detail="The file is empty")
        if not _matches_image_magic(head, extension):
            target.unlink(missing_ok=True)
            raise HTTPException(
                status_code=415, detail="File content does not match the declared image type"
            )
    return {"url": f"/uploads/{user.username}/{name}", "filename": name}


@api.get("/search")
def api_search(
    q: str = Query(default="", max_length=200),
    offset: int = Query(default=0, ge=0, le=100000),
    user: users.User = Depends(require_user),
):
    # The background loop stops walking an account a minute after its last request, so the
    # index this query would read can be older than the two seconds a search is meant to
    # reflect. Syncing here — only when the last walk is that old — keeps an edit made over
    # SSH visible on the next search without putting a walk on every keystroke.
    try:
        database.sync_all_from_disk(user.username, max_age=SYNC_INTERVAL)
    except (OSError, sqlite3.Error):
        # A folder that vanished must not turn a search into a 500; answer from the index.
        logger.warning("index sync before search failed for %s", user.username)
    page = database.search_notes(user.username, q, offset=offset)
    return {"query": q, "results": page["results"], "has_more": page["has_more"]}


@api.post("/resync")
def api_resync(user: users.User = Depends(require_user)):
    started = time.perf_counter()
    try:
        stats = database.sync_all_from_disk(user.username)
    except Exception as exc:  # noqa: BLE001
        raise _http_error(exc) from exc
    logger.info(
        "index rebuilt for %s: updated=%s removed=%s in %.2fs",
        user.username,
        stats.get("updated"),
        stats.get("removed"),
        time.perf_counter() - started,
    )
    return {"ok": True, **stats}


@api.get("/export")
def api_export(user: users.User = Depends(require_user)):
    """Zip the caller's notes folder; write a temp file first and then stream it."""
    import zipfile

    root = file_ops.user_root(user.username)
    spool = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024)
    try:
        with zipfile.ZipFile(spool, "w", zipfile.ZIP_DEFLATED) as archive:
            for rel_path in file_ops.list_note_paths(root):
                archive.write(
                    file_ops.resolve_safe_path(rel_path, root=root, must_exist=True),
                    arcname=rel_path,
                )
        spool.seek(0)
    except Exception as exc:  # noqa: BLE001
        spool.close()
        raise _http_error(exc) from exc

    def iter_chunks():
        try:
            while True:
                chunk = spool.read(64 * 1024)
                if not chunk:
                    break
                yield chunk
        finally:
            spool.close()

    filename = f"flownotes-{user.username}-{datetime.now():%Y%m%d-%H%M%S}.zip"
    return StreamingResponse(
        iter_chunks(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _upload_target(root: Path, filename: str) -> Path:
    """Resolve an upload name safely: a single path component that stays inside root."""
    if not filename or filename != Path(filename).name or filename.startswith("."):
        raise HTTPException(status_code=404, detail="Not found")
    resolved_root = root.resolve()
    target = (resolved_root / filename).resolve()
    if resolved_root not in target.parents or not target.is_file():
        raise HTTPException(status_code=404, detail="Not found")
    return target


@app.get("/uploads/{owner}/{filename}")
def serve_user_upload(owner: str, filename: str, user: users.User = Depends(require_user)):
    if owner != user.username and not user.is_admin:
        raise HTTPException(status_code=403, detail="You cannot access this file")
    try:
        root = file_ops.user_uploads(owner)
    except file_ops.PathError as exc:
        raise HTTPException(status_code=404, detail="Not found") from exc
    return FileResponse(_upload_target(root, filename))


@app.get("/uploads/{filename}")
def serve_legacy_upload(filename: str, user: users.User = Depends(require_admin)):
    """v1 uploads have no owner folder and stay in the uploads root.

    That layout predates accounts, so the first administrator owns them; any leftover global
    file must not be readable by every signed-in account.
    """
    candidates = [file_ops.user_uploads(user.username), file_ops.UPLOADS_ROOT]
    for root in candidates:
        try:
            return FileResponse(_upload_target(root, filename))
        except HTTPException:
            continue
    raise HTTPException(status_code=404, detail="Not found")


app.include_router(api)
app.include_router(admin_api)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host="0.0.0.0", port=8000, reload=False)
