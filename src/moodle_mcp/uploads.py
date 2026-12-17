"""Single-use, short-lived upload links for assignment submissions (HTTP server only).

Remote MCP clients such as Claude's code sandbox cannot send the MCP bearer token
or access local server paths. Instead, ``request_upload_link`` issues an opaque,
single-use HTTPS URL valid for 10 minutes; the sandbox PUTs (or POSTs) the raw
file bytes to it, and ``save_assignment_draft`` then submits the staged upload by
its ``upload_id``.
"""

import atexit
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import secrets
import shutil
import tempfile
import threading
import time

from mcp.types import ToolAnnotations
from starlette.responses import JSONResponse, Response
from typing_extensions import TypedDict

from . import api, downloads, files, moodle, submissions
from .logger import logger
from .moodle import MoodleAPIError

UPLOAD_LIFETIME = 600
KEEP_AFTER_UPLOAD = 1800
TAKE_EXTEND_SECONDS = 600
STALLED_GRACE = 600  # how long past expiry an upload may still be arriving
MAX_OUTSTANDING = 16
MAX_UPLOAD_BYTES = files.MAX_FILE_BYTES
MAX_TOTAL_BYTES = 200 * 1024 * 1024

_LINK_GONE_MSG = "This upload link has expired or was already used; ask for a new one"
_ERROR_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
}
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")


class UploadLink(TypedDict):
    upload_id: str
    filename: str
    upload_url: str
    max_bytes: int
    expires_in: int
    single_use: bool
    how_to: str


@dataclass(frozen=True)
class UploadedFile:
    upload_id: str
    path: Path
    filename: str
    size: int


_lock = threading.Lock()
_grants: dict[str, dict] = {}
_by_id: dict[str, str] = {}
_upload_dir: Path | None = None


def _unlink_quiet(path: Path | None) -> None:
    if path is None:
        return
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        logger.warning("Failed to delete temporary upload file")


def _ensure_upload_dir() -> Path:
    global _upload_dir
    with _lock:
        if _upload_dir is None or not _upload_dir.is_dir():
            _upload_dir = Path(tempfile.mkdtemp(prefix="moodle-mcp-uploads-"))
        return _upload_dir


def _cleanup_upload_dir() -> None:
    global _upload_dir
    with _lock:
        upload_dir = _upload_dir
        _upload_dir = None
    if upload_dir is not None:
        shutil.rmtree(upload_dir, ignore_errors=True)


atexit.register(_cleanup_upload_dir)


def _open_upload_file():
    """Create a private 0600 file with a fresh random hex name inside the upload directory."""
    upload_dir = _ensure_upload_dir()
    for _ in range(8):
        candidate = upload_dir / secrets.token_hex(16)
        try:
            fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        try:
            return candidate, os.fdopen(fd, "wb")
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            _unlink_quiet(candidate)
            raise
    raise RuntimeError("Could not allocate temporary upload file")


def _prune(now: float) -> None:
    """Drop expired pending and uploaded grants (caller must hold _lock)."""
    expired: list[str] = []
    for token, grant in _grants.items():
        state = grant["state"]
        if state == "pending" and now >= grant["expires_at"]:
            expired.append(token)
        elif state == "uploaded" and now >= grant["keep_until"]:
            expired.append(token)
        elif state == "receiving" and now >= grant["expires_at"] + STALLED_GRACE:
            # A client that stalls without disconnecting would hold its slot and reservation forever;
            # the receiver's orphan check then deletes the partial file and answers 410.
            expired.append(token)
    for token in expired:
        grant = _grants.pop(token)
        _by_id.pop(grant["upload_id"], None)
        _unlink_quiet(grant.get("path"))


def _used_bytes() -> int:
    """Stored uploaded bytes plus reservations of in-flight uploads (caller must hold _lock)."""
    total = 0
    for grant in _grants.values():
        state = grant["state"]
        if state == "uploaded":
            total += grant["size"] or 0
        elif state == "receiving":
            total += grant["reserved_bytes"]
    return total


def _release_receiving(token: str, grant: dict) -> None:
    """Put a failed receiving grant back to pending unless it was cleared or replaced."""
    with _lock:
        if _grants.get(token) is grant and grant["state"] == "receiving":
            grant["state"] = "pending"
            grant["reserved_bytes"] = 0


def clear() -> None:
    """Empty the in-memory upload grant store and delete any stored files."""
    with _lock:
        paths = [g.get("path") for g in _grants.values()]
        _grants.clear()
        _by_id.clear()
    for path in paths:
        _unlink_quiet(path)


moodle.register_cache_clear(clear)


def _sanitize_filename(filename: str) -> str:
    if not isinstance(filename, str):
        raise MoodleAPIError(
            "invalid_filename",
            "Filename must be a non-empty string.",
            "request_upload_link",
        )
    part = re.split(r"[/\\]", filename)[-1]
    clean = _CONTROL_CHARS_RE.sub("", part).strip(" .")
    if not clean or clean in {".", ".."}:
        raise MoodleAPIError(
            "invalid_filename",
            "Filename must not be empty, '.', or '..'.",
            "request_upload_link",
        )
    if len(clean.encode("utf-8")) > 255:
        raise MoodleAPIError(
            "invalid_filename",
            "Filename must be at most 255 UTF-8 bytes.",
            "request_upload_link",
        )
    return clean


def issue(assignid: int, filename: str, *, base_url: str) -> UploadLink:
    """Issue a single-use, 10-minute upload link for one assignment submission file."""
    base = downloads._validate_base_url(base_url)
    clean_name = _sanitize_filename(filename)

    assignment, _ = submissions._assignment(assignid)
    status_data = submissions._status(assignid)
    lastattempt = status_data.get("lastattempt") or {}
    if not lastattempt.get("canedit"):
        raise MoodleAPIError(
            "cannot_edit",
            "This assignment cannot be edited right now: it may be past the cut-off date, locked, graded, "
            "or already handed in (then a teacher must revert it to draft).",
            "request_upload_link",
        )
    if not submissions._file_submissions_enabled(assignment):
        raise MoodleAPIError(
            "files_not_enabled",
            "File submissions are not enabled for this assignment.",
            "request_upload_link",
        )

    allowed_exts = submissions._allowed_extensions(submissions._config(assignment, "file", "filetypeslist") or "")
    if allowed_exts is not None:
        suffix = Path(clean_name).suffix.lower()
        if suffix not in allowed_exts:
            allowed_str = ", ".join(sorted(allowed_exts))
            raise MoodleAPIError(
                "invalid_file_type",
                f"File '{clean_name}' has unsupported type '{suffix or '(none)'}'. "
                f"Allowed types: {allowed_str}.",
                "request_upload_link",
            )

    assign_max = submissions._config_int(assignment, "file", "maxsubmissionsizebytes")
    max_bytes = min(MAX_UPLOAD_BYTES, assign_max) if assign_max > 0 else MAX_UPLOAD_BYTES
    userid = api._get_user_id()

    now = time.monotonic()
    with _lock:
        _prune(now)
        if len(_grants) >= MAX_OUTSTANDING:
            raise MoodleAPIError(
                "too_many_uploads",
                "Too many outstanding upload links or pending uploads; use, save, or let some expire.",
                "request_upload_link",
            )
        token = secrets.token_urlsafe(32)
        while token in _grants:
            token = secrets.token_urlsafe(32)
        upload_id = secrets.token_urlsafe(16)
        while upload_id in _by_id or upload_id == token:
            upload_id = secrets.token_urlsafe(16)
        _grants[token] = {
            "upload_id": upload_id,
            "assignid": assignid,
            "filename": clean_name,
            "userid": userid,
            "max_bytes": max_bytes,
            "state": "pending",
            "reserved_bytes": 0,
            "expires_at": now + UPLOAD_LIFETIME,
            "uploaded_at": None,
            "keep_until": None,
            "path": None,
            "size": None,
            "sha256": None,
        }
        _by_id[upload_id] = token

    upload_url = f"{base}/upload/{token}"
    safe_name = clean_name.replace('"', "")
    return {
        "upload_id": upload_id,
        "filename": clean_name,
        "upload_url": upload_url,
        "max_bytes": max_bytes,
        "expires_in": UPLOAD_LIFETIME,
        "single_use": True,
        "how_to": (
            f'Upload it with `curl -sS --fail-with-body -T "{safe_name}" "{upload_url}"` '
            f'from the code sandbox within 10 minutes (one file per link), then call '
            f'save_assignment_draft with uploads=["{upload_id}"]; do not share the link.'
        ),
    }


def _parse_content_length(raw_headers: list[tuple[bytes, bytes]]) -> tuple[int | None, bool]:
    """Return (content_length, valid) from ASGI headers."""
    values: list[int] = []
    for key, val in raw_headers:
        if key.lower() != b"content-length":
            continue
        try:
            parsed = int(val.decode("latin-1").strip())
        except ValueError:
            return None, False
        if parsed < 0:
            return None, False
        values.append(parsed)
    if not values:
        return None, True
    if len(set(values)) > 1:
        return None, False
    return values[0], True


async def upload_app(scope, receive, send) -> None:
    """ASGI app serving PUT and POST requests on /upload/{token}."""
    scope_type = scope["type"]
    if scope_type == "lifespan":
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                await send({"type": "lifespan.shutdown.complete"})
                return
    if scope_type != "http":
        return

    path = scope.get("path", "")
    prefix = "/upload/"
    token = path[len(prefix):] if path.startswith(prefix) else ""
    if not token or "/" in token:
        response: Response = JSONResponse({"error": "Not found"}, status_code=404, headers=_ERROR_HEADERS)
        if scope.get("method", "").upper() == "HEAD":
            response.body = b""
        await response(scope, receive, send)
        return

    method = scope.get("method", "").upper()
    if method not in {"PUT", "POST"}:
        response = JSONResponse(
            {"error": "Method not allowed"},
            status_code=405,
            headers={**_ERROR_HEADERS, "Allow": "PUT, POST"},
        )
        if method == "HEAD":
            response.body = b""
        await response(scope, receive, send)
        return

    raw_headers = list(scope.get("headers") or [])
    headers = {k.lower(): v for k, v in raw_headers}
    content_type = headers.get(b"content-type", b"").decode("latin-1").strip().lower()
    if content_type.startswith("multipart/form-data"):
        response = JSONResponse(
            {
                "error": (
                    "Send the raw file as the request body, not multipart/form-data "
                    '(for example: curl -sS --fail-with-body -T "<file>" "<upload_url>")'
                )
            },
            status_code=415,
            headers=_ERROR_HEADERS,
        )
        await response(scope, receive, send)
        return

    content_length, valid_length = _parse_content_length(raw_headers)
    if not valid_length:
        response = JSONResponse(
            {"error": "Invalid Content-Length header"},
            status_code=400,
            headers=_ERROR_HEADERS,
        )
        await response(scope, receive, send)
        return

    claimed = False
    grant: dict | None = None
    file_path: Path | None = None
    fh = None
    try:
        now = time.monotonic()
        too_large_msg: str | None = None
        max_bytes = 0
        with _lock:
            _prune(now)
            candidate = _grants.get(token)
            if candidate is None or candidate["state"] != "pending" or now >= candidate["expires_at"]:
                grant = None
            else:
                grant = candidate
                max_bytes = grant["max_bytes"]
                if content_length is not None and content_length > max_bytes:
                    too_large_msg = f"Upload exceeds the {max_bytes}-byte limit"
                elif _used_bytes() + max_bytes > MAX_TOTAL_BYTES:
                    too_large_msg = (
                        "Server upload storage limit reached; save pending uploads or wait for them to expire"
                    )
                else:
                    grant["state"] = "receiving"
                    grant["reserved_bytes"] = max_bytes
                    claimed = True

        if grant is None:
            response = JSONResponse({"error": _LINK_GONE_MSG}, status_code=410, headers=_ERROR_HEADERS)
        elif too_large_msg is not None:
            response = JSONResponse({"error": too_large_msg}, status_code=413, headers=_ERROR_HEADERS)
        else:
            hasher = hashlib.sha256()
            total_bytes = 0
            disconnected = False
            too_large = False
            try:
                while True:
                    message = await receive()
                    msg_type = message["type"]
                    if msg_type == "http.disconnect":
                        disconnected = True
                        break
                    if msg_type != "http.request":
                        continue
                    chunk = message.get("body", b"")
                    if chunk:
                        if total_bytes + len(chunk) > max_bytes:
                            too_large = True
                            break
                        if fh is None:
                            file_path, fh = _open_upload_file()
                        fh.write(chunk)
                        hasher.update(chunk)
                        total_bytes += len(chunk)
                    if not message.get("more_body", False):
                        break
            finally:
                if fh is not None:
                    fh.close()
                    fh = None

            if disconnected:
                _unlink_quiet(file_path)
                _release_receiving(token, grant)
                claimed = False
                return

            if too_large:
                _unlink_quiet(file_path)
                _release_receiving(token, grant)
                claimed = False
                response = JSONResponse(
                    {"error": f"Upload exceeds the {max_bytes}-byte limit"},
                    status_code=413,
                    headers=_ERROR_HEADERS,
                )
            elif total_bytes == 0:
                _unlink_quiet(file_path)
                _release_receiving(token, grant)
                claimed = False
                response = JSONResponse(
                    {
                        "error": "Empty upload: send the file bytes in the request body",
                        "code": "empty_upload",
                    },
                    status_code=400,
                    headers=_ERROR_HEADERS,
                )
            else:
                digest = hasher.hexdigest()
                uploaded_at = time.monotonic()
                with _lock:
                    if _grants.get(token) is not grant or grant["state"] != "receiving":
                        orphaned = True
                    else:
                        orphaned = False
                        grant["state"] = "uploaded"
                        grant["reserved_bytes"] = 0
                        grant["path"] = file_path
                        grant["size"] = total_bytes
                        grant["sha256"] = digest
                        grant["uploaded_at"] = uploaded_at
                        grant["keep_until"] = uploaded_at + KEEP_AFTER_UPLOAD
                        upload_id = grant["upload_id"]
                        filename = grant["filename"]
                    claimed = False

                if orphaned:
                    _unlink_quiet(file_path)
                    response = JSONResponse({"error": _LINK_GONE_MSG}, status_code=410, headers=_ERROR_HEADERS)
                else:
                    response = JSONResponse(
                        {
                            "upload_id": upload_id,
                            "filename": filename,
                            "size_bytes": total_bytes,
                            "sha256": digest,
                            "next_step": f'Call save_assignment_draft with uploads=["{upload_id}"]',
                        },
                        status_code=201,
                        headers=_ERROR_HEADERS,
                    )
    except Exception as exc:
        if fh is not None:
            try:
                fh.close()
            except OSError:
                pass
        _unlink_quiet(file_path)
        if claimed and grant is not None:
            _release_receiving(token, grant)
        logger.error("Upload failed: %s", type(exc).__name__)
        response = JSONResponse({"error": "Upload failed"}, status_code=500, headers=_ERROR_HEADERS)

    await response(scope, receive, send)


def take(upload_ids: list[str], assignid: int) -> list[UploadedFile]:
    """Validate staged uploads for an assignment and extend their retention without consuming them."""
    if not upload_ids:
        return []

    seen: set[str] = set()
    for uid in upload_ids:
        if uid in seen:
            raise MoodleAPIError(
                "duplicate_upload_id",
                f"Duplicate upload id in uploads: {uid}",
                "save_assignment_draft",
            )
        seen.add(uid)

    current_userid = api._get_user_id()
    now = time.monotonic()
    with _lock:
        _prune(now)
        grants: list[dict] = []
        for uid in upload_ids:
            token = _by_id.get(uid)
            grant = _grants.get(token) if token is not None else None
            if grant is None:
                raise MoodleAPIError(
                    "unknown_upload",
                    f"Upload '{uid}' is unknown or has expired; call request_upload_link for a new link.",
                    "save_assignment_draft",
                )
            if grant["userid"] != current_userid:
                raise MoodleAPIError(
                    "upload_user_changed",
                    "The Moodle user changed since this upload link was issued; "
                    "call request_upload_link for a new link.",
                    "save_assignment_draft",
                )
            if grant["assignid"] != assignid:
                raise MoodleAPIError(
                    "upload_for_other_assignment",
                    f"Upload '{uid}' was issued for assignment {grant['assignid']}, not {assignid}.",
                    "save_assignment_draft",
                )
            if grant["state"] != "uploaded":
                raise MoodleAPIError(
                    "upload_not_received",
                    f"Upload '{uid}' has not been received yet. Send the file first with "
                    '`curl -sS --fail-with-body -T "<file>" "<upload_url>"` before calling save_assignment_draft.',
                    "save_assignment_draft",
                )
            grants.append(grant)

        result: list[UploadedFile] = []
        for grant in grants:
            grant["keep_until"] = max(grant["keep_until"], now + TAKE_EXTEND_SECONDS)
            result.append(
                UploadedFile(
                    upload_id=grant["upload_id"],
                    path=grant["path"],
                    filename=grant["filename"],
                    size=grant["size"],
                )
            )
        return result


def discard(upload_ids: list[str]) -> None:
    """Remove staged upload grants and delete their temporary files."""
    if not upload_ids:
        return
    paths: list[Path | None] = []
    with _lock:
        for uid in upload_ids:
            token = _by_id.pop(uid, None)
            if token is None:
                continue
            grant = _grants.pop(token, None)
            if grant is not None:
                paths.append(grant.get("path"))
    for path in paths:
        _unlink_quiet(path)


def register(mcp, base_url: str) -> None:
    """Register the request_upload_link tool on an MCPServer instance (idempotent)."""
    tool_manager = getattr(mcp, "_tool_manager", None)
    existing = tool_manager.get_tool("request_upload_link") if tool_manager is not None else None
    if existing is not None:
        base_ref = getattr(existing.fn, "_upload_base_url_ref", None)
        if base_ref is not None:
            base_ref[0] = base_url
        return

    base_ref = [base_url]

    @mcp.tool(
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=False,
            open_world_hint=True,
        )
    )
    def request_upload_link(assignid: int, filename: str) -> UploadLink:
        """Get a single-use URL to send one file from the code sandbox for an assignment submission. \
PUT the raw file with `curl -sS --fail-with-body -T "<file>" "<upload_url>"` within 10 minutes, \
then call save_assignment_draft with uploads=[upload_id]. Nothing is saved to Moodle until \
save_assignment_draft is called. Keep the link private. Limit 25 MiB or the assignment's limit."""
        return issue(assignid, filename, base_url=base_ref[0])

    request_upload_link._upload_base_url_ref = base_ref
