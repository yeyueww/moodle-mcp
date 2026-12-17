"""Save assignment drafts and hand assignments in for grading."""

import hashlib
import hmac
import html
import json
from pathlib import Path
import re
import secrets

from typing_extensions import TypedDict

from . import api, files as files_mod, moodle
from .files import FileReadError
from .logger import logger
from .moodle import APIFunction, MoodleAPIError, get_moodle_api_data
from .timeutil import now_ts
from .utils import getenv

UPLOAD_DIR_ENV = "MOODLE_MCP_UPLOAD_DIR"
# Set to True by serve_http.build_app so remote HTTP callers cannot read arbitrary server files.
UPLOAD_DIR_REQUIRED = False
MAX_KEPT_TOTAL_BYTES = 100 * 1024 * 1024
_UNKNOWN_REMOVE_FN_CODES = {
    "invalidfunction",
    "unknownfunction",
    "dml_missing_record_exception",
    "invalidrecord",
    "accessexception",
    "webservice_access_exception",
}

class SubmittedFile(TypedDict):
    filename: str
    filesize: int


class DraftResult(TypedDict):
    assignment: str
    course: str
    status: str | None
    files: list[SubmittedFile]
    online_text_words: int
    handed_in: bool
    next_step: str


class SubmitResult(TypedDict):
    assignment: str
    course: str
    status: str | None
    files: list[SubmittedFile]
    online_text_words: int
    duedate: int
    cutoffdate: int
    late: bool
    statement: str | None
    confirmation: str | None
    submitted: bool
    changed: bool
    note: str


class RemoveResult(TypedDict):
    assignment: str
    course: str
    status: str | None
    files: list[SubmittedFile]
    online_text_words: int
    confirmation: str | None
    removed: bool
    note: str


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _assignment(assignid: int) -> tuple[dict, str]:
    """Raw assignment dict from mod_assign_get_assignments and its course fullname."""
    data = get_moodle_api_data(APIFunction.mod_assign_get_assignments, use_original_data=True)
    for course in (data or {}).get("courses") or []:
        course_name = api._name(course.get("fullname", ""))
        for assign in course.get("assignments") or []:
            if assign.get("id") == assignid:
                return assign, course_name
    raise MoodleAPIError(
        "assignment_not_found",
        f"Assignment {assignid} was not found in your enrolled courses.",
        APIFunction.mod_assign_get_assignments.value,
    )


def _config(assignment: dict, plugin: str, name: str) -> str | None:
    """Look up an assignsubmission plugin setting in assignment['configs']."""
    for cfg in assignment.get("configs") or []:
        if (
            cfg.get("subtype") == "assignsubmission"
            and cfg.get("plugin") == plugin
            and cfg.get("name") == name
        ):
            value = cfg.get("value")
            return None if value is None else str(value)
    return None


def _config_bool(assignment: dict, plugin: str, name: str) -> bool:
    return _config(assignment, plugin, name) == "1"


def _config_int(assignment: dict, plugin: str, name: str) -> int:
    raw = _config(assignment, plugin, name)
    if raw is None or raw == "":
        return 0
    try:
        return int(raw)
    except ValueError:
        return 0


def _file_submissions_enabled(assignment: dict) -> bool:
    return _config_bool(assignment, "file", "enabled")


def _onlinetext_enabled(assignment: dict) -> bool:
    return _config_bool(assignment, "onlinetext", "enabled")


def _status(assignid: int) -> dict:
    """Fresh raw mod_assign_get_submission_status (forgetting any cached entry first)."""
    params = {"assignid": str(assignid)}
    moodle.forget(APIFunction.mod_assign_get_submission_status, params)
    return get_moodle_api_data(
        APIFunction.mod_assign_get_submission_status,
        params=params,
        use_original_data=True,
    )


def _submission(status_data: dict) -> dict:
    lastattempt = (status_data or {}).get("lastattempt") or {}
    return lastattempt.get("teamsubmission") or lastattempt.get("submission") or {}


def _normalize_filepath(filepath: str | None) -> str:
    """Normalise a Moodle file's filepath, defaulting to '/'."""
    return filepath if filepath else "/"


def _full_path(filepath: str, filename: str) -> str:
    """Full path inside the submission file area, e.g. '/report.pdf' or '/code/main.py'."""
    fp = _normalize_filepath(filepath)
    if not fp.startswith("/"):
        fp = "/" + fp
    if not fp.endswith("/"):
        fp = fp + "/"
    return f"{fp}{filename}"


def _display_name(filepath: str, filename: str) -> str:
    """Plain filename for root files ('report.pdf'); full path for subfolder files ('/code/main.py')."""
    fp = _normalize_filepath(filepath)
    return filename if fp == "/" else _full_path(fp, filename)


def _submitted_files(files_raw: list[dict]) -> list[SubmittedFile]:
    return [
        {"filename": _display_name(f["filepath"], f["filename"]), "filesize": f["filesize"]}
        for f in files_raw
    ]


def _current_files(submission: dict) -> list[dict]:
    """Files currently in the submission's 'file' plugin."""
    found: list[dict] = []
    for plugin in submission.get("plugins") or []:
        if plugin.get("type") != "file":
            continue
        for area in plugin.get("fileareas") or []:
            for f in area.get("files") or []:
                found.append(
                    {
                        "filename": f.get("filename") or "",
                        "filepath": _normalize_filepath(f.get("filepath")),
                        "filesize": int(f.get("filesize") or 0),
                        "timemodified": int(f.get("timemodified") or 0),
                        "fileurl": f.get("fileurl") or "",
                        "mimetype": f.get("mimetype") or "",
                    }
                )
    return found


def _current_text_field(submission: dict) -> tuple[str, int]:
    """(text, format) of the submission's 'onlinetext' plugin, or ('', 1)."""
    for plugin in submission.get("plugins") or []:
        if plugin.get("type") != "onlinetext":
            continue
        fields = plugin.get("editorfields") or []
        if fields:
            field = fields[0]
            text = field.get("text") or ""
            fmt = field.get("format")
            try:
                fmt_int = int(fmt) if fmt is not None else 1
            except (TypeError, ValueError):
                fmt_int = 1
            return text, fmt_int
    return "", 1


def _current_text(submission: dict) -> str:
    return _current_text_field(submission)[0]


def _plain_text(value: str | None) -> str | None:
    return api._text(value)


def _word_count(text: str | None, is_html: bool = True) -> int:
    """Words in an online text; Moodle stores and returns it as HTML."""
    if not text:
        return 0
    if is_html:
        text = _plain_text(text) or ""
    return len(text.split())


def _format_online_text(text: str, is_html: bool = False) -> str:
    """HTML as given when is_html; otherwise escape it and wrap blank-line paragraphs in <p> with <br>.

    Text is never sniffed for tags: code such as `#include <iostream>` or `vector<int>` must stay as written.
    """
    if is_html:
        return text
    paragraphs = re.split(r"\r?\n\s*\r?\n", text.strip())
    parts = []
    for para in paragraphs:
        escaped = "<br>".join(html.escape(line) for line in para.splitlines())
        parts.append(f"<p>{escaped}</p>")
    return "".join(parts)


def _allowed_extensions(filetypeslist: str) -> set[str] | None:
    """Return lower-case extensions when filetypeslist lists only plain extensions; else None."""
    raw = filetypeslist.strip()
    if not raw or raw == "*":
        return None
    entries = [e.lower() for e in re.split(r"[\s,;]+", raw) if e]
    if not entries or "*" in entries or not all(e.startswith(".") for e in entries):
        return None
    return set(entries)


def _extract_warnings(data) -> list[dict]:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        warnings = data.get("warnings")
        if isinstance(warnings, list):
            return warnings
    return []


def _format_warnings(warnings: list[dict]) -> str:
    parts: list[str] = []
    for w in warnings:
        if isinstance(w, dict):
            code = w.get("warningcode")
            msg = w.get("message") or str(w)
            parts.append(f"[{code}] {msg}" if code else msg)
        else:
            parts.append(str(w))
    return "; ".join(parts)


def _validate_local_files(file_paths: list[str]) -> list[tuple[Path, str, int]]:
    """Path checks for local `files` only; HTTP `uploads` skip these."""
    if not file_paths:
        return []

    upload_dir_raw = getenv(UPLOAD_DIR_ENV)
    if UPLOAD_DIR_REQUIRED and not upload_dir_raw:
        raise MoodleAPIError(
            "uploads_disabled",
            f"File uploads over HTTP are disabled because {UPLOAD_DIR_ENV} is not set; "
            f"over HTTP, file paths are only accepted inside {UPLOAD_DIR_ENV}.",
            "save_assignment_draft",
        )

    allowed_dir: Path | None = None
    if upload_dir_raw:
        try:
            allowed_dir = Path(upload_dir_raw).resolve(strict=True)
        except OSError:
            raise MoodleAPIError(
                "invalid_upload_dir",
                f"{UPLOAD_DIR_ENV} does not exist or cannot be accessed.",
                "save_assignment_draft",
            ) from None
        if not allowed_dir.is_dir():
            raise MoodleAPIError(
                "invalid_upload_dir",
                f"{UPLOAD_DIR_ENV} is not a directory.",
                "save_assignment_draft",
            )

    validated: list[tuple[Path, str, int]] = []
    for raw_path in file_paths:
        p = Path(raw_path)
        if not p.is_absolute():
            raise MoodleAPIError(
                "invalid_path",
                f"File path must be absolute: {raw_path}",
                "save_assignment_draft",
            )
        try:
            resolved = p.resolve(strict=True)
        except OSError:
            raise MoodleAPIError(
                "file_not_found",
                f"File does not exist: {raw_path}",
                "save_assignment_draft",
            ) from None
        if not resolved.is_file():
            raise MoodleAPIError(
                "invalid_file",
                f"Path is not a regular file: {raw_path}",
                "save_assignment_draft",
            )
        if allowed_dir is not None and not resolved.is_relative_to(allowed_dir):
            raise MoodleAPIError(
                "path_outside_upload_dir",
                f"File path is outside {UPLOAD_DIR_ENV}: {raw_path}",
                "save_assignment_draft",
            )
        size = resolved.stat().st_size
        validated.append((resolved, p.name, size))

    return validated


def _validate_assignment_files(
    assignment: dict,
    candidates: list[tuple[Path, str, int, bool]],
) -> list[tuple[Path, str, bool]]:
    """Assignment-level file checks shared by local `files` and HTTP `uploads`."""
    max_files = _config_int(assignment, "file", "maxfilesubmissions")
    if max_files > 0 and len(candidates) > max_files:
        raise MoodleAPIError(
            "too_many_files",
            f"Too many files ({len(candidates)}); this assignment allows at most {max_files}.",
            "save_assignment_draft",
        )

    max_bytes = _config_int(assignment, "file", "maxsubmissionsizebytes")
    allowed_exts = _allowed_extensions(_config(assignment, "file", "filetypeslist") or "")

    validated: list[tuple[Path, str, bool]] = []
    seen_names: set[str] = set()
    for resolved, name, size, is_upload in candidates:
        if name in seen_names:
            raise MoodleAPIError(
                "duplicate_filename",
                f"Duplicate filename in submission: {name}",
                "save_assignment_draft",
            )
        seen_names.add(name)

        if max_bytes > 0 and size > max_bytes:
            raise MoodleAPIError(
                "file_too_large",
                f"File '{name}' is {size} bytes, exceeding the {max_bytes}-byte limit.",
                "save_assignment_draft",
            )

        if allowed_exts is not None:
            suffix = Path(name).suffix.lower()
            if suffix not in allowed_exts:
                allowed_str = ", ".join(sorted(allowed_exts))
                raise MoodleAPIError(
                    "invalid_file_type",
                    f"File '{name}' has unsupported type '{suffix or '(none)'}'. "
                    f"Allowed types: {allowed_str}.",
                    "save_assignment_draft",
                )

        validated.append((resolved, name, is_upload))

    return validated


def _fingerprint(
    assignid: int,
    submission: dict,
    files_raw: list[dict],
    text: str,
    purpose: str = "submit",
) -> str:
    """Stateless 12-hex-char fingerprint of the current submission state, scoped by action purpose."""
    text_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    file_tuples = sorted(
        [f["filename"], f["filesize"], f["timemodified"]]
        if _normalize_filepath(f.get("filepath")) == "/"
        else [f["filename"], f["filesize"], f["timemodified"], _normalize_filepath(f.get("filepath"))]
        for f in files_raw
    )
    payload = [
        purpose,
        assignid,
        submission.get("id"),
        submission.get("timemodified"),
        file_tuples,
        text_hash,
    ]
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:12]


def _resolve_remove_targets(existing_files: list[dict], remove_list: list[str]) -> set[tuple[str, str]]:
    """Resolve remove_files entries to (filepath, filename) keys against existing submission files."""
    removed_keys: set[tuple[str, str]] = set()
    for target in remove_list:
        if target.startswith("/"):
            matches = [ef for ef in existing_files if _full_path(ef["filepath"], ef["filename"]) == target]
        else:
            matches = [ef for ef in existing_files if ef["filename"] == target]
        if not matches:
            if existing_files:
                current = ", ".join(_full_path(ef["filepath"], ef["filename"]) for ef in existing_files)
                detail = f"Current files: {current}."
            else:
                detail = "The submission currently has no files."
            raise MoodleAPIError(
                "file_not_in_submission",
                f"File '{target}' is not in the current submission. {detail}",
                "save_assignment_draft",
            )
        if len(matches) > 1:
            paths = ", ".join(sorted(_full_path(ef["filepath"], ef["filename"]) for ef in matches))
            raise MoodleAPIError(
                "ambiguous_filename",
                f"Multiple files named '{target}' exist in the submission: {paths}. "
                "Specify the full path to remove (for example, '/code/main.py').",
                "save_assignment_draft",
            )
        removed_keys.add((matches[0]["filepath"], matches[0]["filename"]))
    return removed_keys


def _check_kept_files(kept_files: list[dict]) -> None:
    """Validate kept files before downloading: non-empty, within per-file limit, valid path, total cap."""
    total_bytes = 0
    for ef in kept_files:
        label = _display_name(ef["filepath"], ef["filename"])
        size = ef["filesize"]
        if size <= 0:
            raise MoodleAPIError(
                "existing_file_unavailable",
                f"Existing file '{label}' is empty (0 bytes) and cannot be kept automatically; "
                "remove it with remove_files or re-send it in files/uploads.",
                "save_assignment_draft",
            )
        if size > files_mod.MAX_FILE_BYTES:
            limit_mib = files_mod.MAX_FILE_BYTES // (1024 * 1024)
            raise MoodleAPIError(
                "existing_file_unavailable",
                f"Existing file '{label}' is {size} bytes, exceeding the {limit_mib} MiB "
                "download limit and cannot be kept automatically. Update the submission in the browser "
                "or replace files instead.",
                "save_assignment_draft",
            )
        moodle._validate_filepath(ef["filepath"])
        total_bytes += size
    if total_bytes > MAX_KEPT_TOTAL_BYTES:
        cap_mib = MAX_KEPT_TOTAL_BYTES // (1024 * 1024)
        raise MoodleAPIError(
            "too_much_to_keep",
            f"Kept files total {total_bytes} bytes, exceeding the {cap_mib} MiB memory limit. "
            "Update the submission in the browser or keep fewer files.",
            "save_assignment_draft",
        )


def _download_kept_files(kept_files: list[dict]) -> list[tuple[dict, bytes]]:
    """Download every kept file into memory before any upload begins."""
    downloaded: list[tuple[dict, bytes]] = []
    total_actual = 0
    for ef in kept_files:
        label = _display_name(ef["filepath"], ef["filename"])
        metadata = {
            "filename": ef["filename"],
            "filesize": ef["filesize"],
            "timemodified": ef["timemodified"],
            "mimetype": ef["mimetype"],
        }
        try:
            data = files_mod._fetch(metadata, ef["fileurl"])
        except FileReadError as exc:
            raise MoodleAPIError(
                "existing_file_unavailable",
                f"Could not download existing file '{label}' from Moodle: {exc}",
                "save_assignment_draft",
            ) from None
        total_actual += len(data)
        if total_actual > MAX_KEPT_TOTAL_BYTES:
            cap_mib = MAX_KEPT_TOTAL_BYTES // (1024 * 1024)
            raise MoodleAPIError(
                "too_much_to_keep",
                f"Kept files exceed the {cap_mib} MiB memory limit. "
                "Update the submission in the browser or keep fewer files.",
                "save_assignment_draft",
            )
        downloaded.append((ef, data))
    return downloaded


def _get_unused_draft_itemid() -> int:
    """Get an empty draft area itemid from Moodle, falling back to a random Moodle-range id."""
    try:
        data = get_moodle_api_data(
            APIFunction.core_files_get_unused_draft_itemid,
            use_original_data=True,
        )
        itemid = int((data or {}).get("itemid") or 0) if isinstance(data, dict) else 0
        if itemid > 0:
            return itemid
        logger.warning(
            "core_files_get_unused_draft_itemid did not return a valid itemid; "
            "falling back to random draft itemid"
        )
    except MoodleAPIError as exc:
        logger.warning(
            f"core_files_get_unused_draft_itemid failed ([{exc.error_code}] {exc.message}); "
            "falling back to random draft itemid"
        )
    return secrets.randbelow(999_999_999) + 1


# ---------------------------------------------------------------------------
# Tool 1: save_assignment_draft
# ---------------------------------------------------------------------------


def save_assignment_draft(
    assignid: int,
    files: list[str] | None = None,
    online_text: str | None = None,
    uploads: list[str] | None = None,
    replace_existing_files: bool = False,
    allow_immediate_submission: bool = False,
    online_text_is_html: bool = False,
    keep_existing_files: bool = False,
    remove_files: list[str] | None = None,
) -> DraftResult:
    """Save files and/or online text as a draft submission (all checks before uploading)."""
    file_paths = list(files) if files else []
    upload_ids = list(uploads) if uploads else []
    remove_list = list(remove_files) if remove_files else []
    has_new_files = bool(file_paths or upload_ids)
    has_remove = bool(remove_list)
    has_text = bool(online_text and online_text.strip())
    if not has_new_files and not has_text and not has_remove:
        raise MoodleAPIError(
            "nothing_to_save",
            "Provide at least one file, upload id, remove_files entry, or non-empty online_text to save.",
            "save_assignment_draft",
        )

    touches_files = has_new_files or has_remove
    keep_mode = bool(keep_existing_files or has_remove)

    assignment, course_name = _assignment(assignid)
    status_data = _status(assignid)
    lastattempt = status_data.get("lastattempt") or {}
    submission = _submission(status_data)

    if not lastattempt.get("canedit"):
        raise MoodleAPIError(
            "cannot_edit",
            "This assignment cannot be edited right now: it may be past the cut-off date, locked, graded, "
            "or already handed in (then a teacher must revert it to draft).",
            "save_assignment_draft",
        )

    file_enabled = _file_submissions_enabled(assignment)
    text_enabled = _onlinetext_enabled(assignment)
    if touches_files and not file_enabled:
        raise MoodleAPIError(
            "files_not_enabled",
            "File submissions are not enabled for this assignment.",
            "save_assignment_draft",
        )
    if has_text and not text_enabled:
        raise MoodleAPIError(
            "onlinetext_not_enabled",
            "Online text submissions are not enabled for this assignment.",
            "save_assignment_draft",
        )

    if not assignment.get("submissiondrafts") and not allow_immediate_submission:
        statement = ""
        if assignment.get("requiresubmissionstatement"):
            # The web service does not ask for the statement on this path, so the user must see it here.
            text = _plain_text(assignment.get("submissionstatement"))
            statement = (f" Saving also means agreeing to the submission statement: {text}" if text else
                         " The assignment requires agreeing to a submission statement, whose text Moodle did not give.")
        raise MoodleAPIError(
            "no_draft_stage",
            "This assignment has no draft stage: saving immediately hands it in (though it can still "
            "be changed until the deadline)." + statement + " Re-call with allow_immediate_submission=True "
            "only if the user wants to hand it in now.",
            "save_assignment_draft",
        )

    uploads_mod = None
    validated_files: list[tuple[Path, str, bool]] = []
    if has_new_files:
        local_candidates = _validate_local_files(file_paths)
        combined: list[tuple[Path, str, int, bool]] = [
            (resolved, name, size, False) for resolved, name, size in local_candidates
        ]
        if upload_ids:
            from . import uploads as uploads_mod

            for uf in uploads_mod.take(upload_ids, assignid):
                try:
                    actual_size = uf.path.stat().st_size
                except OSError:
                    raise MoodleAPIError(
                        "unknown_upload",
                        f"Uploaded file '{uf.filename}' is no longer available; "
                        "call request_upload_link for a new link.",
                        "save_assignment_draft",
                    ) from None
                combined.append((uf.path, uf.filename, actual_size, True))
        validated_files = _validate_assignment_files(assignment, combined)

    if has_text and _config_bool(assignment, "onlinetext", "wordlimitenabled"):
        word_limit = _config_int(assignment, "onlinetext", "wordlimit")
        if word_limit > 0:
            words = _word_count(online_text, online_text_is_html)
            if words > word_limit:
                raise MoodleAPIError(
                    "word_limit_exceeded",
                    f"Online text has {words} words, exceeding the {word_limit}-word limit.",
                    "save_assignment_draft",
                )

    existing_files = _current_files(submission)
    kept_files: list[dict] = []
    if touches_files:
        if keep_mode:
            removed_keys = _resolve_remove_targets(existing_files, remove_list) if has_remove else set()
            remaining = [ef for ef in existing_files if (ef["filepath"], ef["filename"]) not in removed_keys]
            new_root_names = {name for _, name, _ in validated_files}
            colliding = [
                ef for ef in remaining if ef["filepath"] == "/" and ef["filename"] in new_root_names
            ]
            if colliding and not replace_existing_files:
                names = ", ".join(_display_name(f["filepath"], f["filename"]) for f in colliding)
                raise MoodleAPIError(
                    "would_replace_files",
                    f"New file(s) would overwrite existing file(s) in the submission: {names}. "
                    "Pass replace_existing_files=True to replace those file(s) while keeping the other existing files.",
                    "save_assignment_draft",
                )
            colliding_keys = {(f["filepath"], f["filename"]) for f in colliding}
            kept_files = [ef for ef in remaining if (ef["filepath"], ef["filename"]) not in colliding_keys]

            max_files = _config_int(assignment, "file", "maxfilesubmissions")
            final_count = len(kept_files) + len(validated_files)
            if max_files > 0 and final_count > max_files:
                raise MoodleAPIError(
                    "too_many_files",
                    f"Too many files ({final_count} total: {len(kept_files)} kept + {len(validated_files)} new); "
                    f"this assignment allows at most {max_files}.",
                    "save_assignment_draft",
                )
        elif existing_files and not replace_existing_files:
            names = ", ".join(_display_name(f["filepath"], f["filename"]) for f in existing_files)
            raise MoodleAPIError(
                "would_replace_files",
                f"The submission already has file(s): {names}. "
                "Pass keep_existing_files=True to keep the files already on Moodle and add the new ones, "
                "or pass replace_existing_files=True to replace all existing files with the new ones.",
                "save_assignment_draft",
            )

    existing_text, existing_text_format = _current_text_field(submission)
    # Moodle runs every enabled plugin's save(): online text left out is saved as empty, so a
    # files-touching save sends the current text back (an empty editor when there is none).
    resend_existing_text = touches_files and not has_text and text_enabled
    if resend_existing_text and "pluginfile.php" in existing_text:
        raise MoodleAPIError(
            "would_change_text",
            "The existing online text contains embedded files (pluginfile.php URLs) that could be "
            "altered if resent automatically. Pass online_text explicitly or update the files in the browser.",
            "save_assignment_draft",
        )

    final_files_empty = touches_files and not kept_files and not validated_files
    if final_files_empty:
        has_text_after = has_text or (text_enabled and _word_count(existing_text) > 0)
        if not has_text_after:
            raise MoodleAPIError(
                "would_empty_submission",
                "Removing all files would leave the submission empty (no files and no online text), "
                "which Moodle refuses. Use remove_assignment_submission to remove the whole submission instead.",
                "save_assignment_draft",
            )

    if kept_files:
        _check_kept_files(kept_files)

    # All checks passed: download kept files first, then upload to draft area, then save.
    draft_itemid = 0
    expected_files: set[tuple[str, str]] = set()
    if touches_files:
        if final_files_empty:
            draft_itemid = _get_unused_draft_itemid()
        else:
            kept_blobs = _download_kept_files(kept_files) if kept_files else []
            for ef, data in kept_blobs:
                record = moodle.upload_draft_file(
                    filename=ef["filename"],
                    itemid=draft_itemid,
                    content=data,
                    filepath=ef["filepath"],
                )
                if draft_itemid == 0:
                    draft_itemid = int(record.get("itemid") or 0)
                    if not draft_itemid:
                        raise MoodleAPIError(
                            "upload_error",
                            "Moodle file upload did not return a draft itemid.",
                            "webservice/upload.php",
                        )
                returned_fp = _normalize_filepath(record.get("filepath") or ef["filepath"])
                returned_name = record.get("filename") or ef["filename"]
                expected_files.add((returned_fp, returned_name))

            for resolved, name, is_upload in validated_files:
                try:
                    record = moodle.upload_draft_file(resolved, name, itemid=draft_itemid)
                except OSError:
                    if is_upload:
                        raise MoodleAPIError(
                            "unknown_upload",
                            f"Uploaded file '{name}' is no longer available; "
                            "call request_upload_link for a new link.",
                            "save_assignment_draft",
                        ) from None
                    raise
                if draft_itemid == 0:
                    draft_itemid = int(record.get("itemid") or 0)
                    if not draft_itemid:
                        raise MoodleAPIError(
                            "upload_error",
                            "Moodle file upload did not return a draft itemid.",
                            "webservice/upload.php",
                        )
                returned_fp = _normalize_filepath(record.get("filepath") or "/")
                returned_name = record.get("filename") or name
                expected_files.add((returned_fp, returned_name))

    params: dict[str, str] = {"assignmentid": str(assignid)}
    if touches_files:
        params["plugindata[files_filemanager]"] = str(draft_itemid)
    if has_text:
        params["plugindata[onlinetext_editor][text]"] = _format_online_text(online_text, online_text_is_html)
        params["plugindata[onlinetext_editor][format]"] = "1"
        params["plugindata[onlinetext_editor][itemid]"] = "0"
    elif resend_existing_text:
        params["plugindata[onlinetext_editor][text]"] = existing_text
        params["plugindata[onlinetext_editor][format]"] = str(existing_text_format)
        params["plugindata[onlinetext_editor][itemid]"] = "0"

    logger.info(f"Saving submission draft for assignment {assignid}")
    resp = get_moodle_api_data(
        APIFunction.mod_assign_save_submission,
        params=params,
        use_original_data=True,
    )
    moodle.forget(APIFunction.mod_assign_get_submission_status, {"assignid": str(assignid)})

    warnings = _extract_warnings(resp)
    if warnings:
        raise MoodleAPIError(
            "save_failed",
            _format_warnings(warnings),
            APIFunction.mod_assign_save_submission.value,
        )

    new_status_data = _status(assignid)
    new_submission = _submission(new_status_data)
    new_files_raw = _current_files(new_submission)
    new_files = _submitted_files(new_files_raw)

    if touches_files:
        actual_files = {(f["filepath"], f["filename"]) for f in new_files_raw}
        if actual_files != expected_files:
            missing = sorted(_display_name(fp, n) for fp, n in expected_files - actual_files)
            unexpected = sorted(_display_name(fp, n) for fp, n in actual_files - expected_files)
            details: list[str] = []
            if missing:
                details.append(f"missing expected file(s): {', '.join(missing)}")
            if unexpected:
                details.append(f"unexpected file(s) present: {', '.join(unexpected)}")
            raise MoodleAPIError(
                "save_unverified",
                f"The save call went through, but the submission files afterwards do not match what was saved "
                f"({'; '.join(details)}). Check the assignment on Moodle.",
                "save_assignment_draft",
            )

    if upload_ids and uploads_mod is not None:
        uploads_mod.discard(upload_ids)

    new_text = _current_text(new_submission)
    status_str = new_submission.get("status")
    handed_in = status_str == "submitted"
    if handed_in:
        next_step = (
            "This assignment has no draft stage, so your submission is already handed in; "
            "you can still change it until the deadline."
        )
    else:
        next_step = (
            "Saved as a draft (not handed in yet). Call submit_assignment_for_grading to hand it in "
            "after the user confirms."
        )
    if kept_files:
        next_step += (
            " Note: kept files were re-uploaded, so teachers will see their modification time as now."
        )

    return {
        "assignment": api._name(assignment.get("name", "")),
        "course": course_name,
        "status": status_str,
        "files": new_files,
        "online_text_words": _word_count(new_text),
        "handed_in": handed_in,
        "next_step": next_step,
    }


# ---------------------------------------------------------------------------
# Tool 2: submit_assignment_for_grading
# ---------------------------------------------------------------------------


def submit_assignment_for_grading(
    assignid: int,
    confirmation: str | None = None,
    accept_statement: bool = False,
) -> SubmitResult:
    """Preview a saved draft (no confirmation) or hand it in for grading (with confirmation)."""
    assignment, course_name = _assignment(assignid)
    status_data = _status(assignid)
    lastattempt = status_data.get("lastattempt") or {}
    submission = _submission(status_data)
    status_str = submission.get("status")

    if not assignment.get("submissiondrafts"):
        raise MoodleAPIError(
            "no_draft_stage",
            "This assignment has no draft stage: nothing needs to be handed in separately because "
            "save_assignment_draft already hands it in. Use get_assignment_status to verify.",
            "submit_assignment_for_grading",
        )

    current_files_raw = _current_files(submission)
    current_files = _submitted_files(current_files_raw)
    current_text = _current_text(submission)
    text_words = _word_count(current_text)

    duedate = int(assignment.get("duedate") or 0)
    cutoffdate = int(assignment.get("cutoffdate") or 0)
    extensionduedate = int(lastattempt.get("extensionduedate") or 0)
    effective_due = extensionduedate if extensionduedate > 0 else duedate
    now = now_ts()

    requires_statement = bool(assignment.get("requiresubmissionstatement"))
    if requires_statement:
        statement = _plain_text(assignment.get("submissionstatement")) or (
            "A submission statement must be accepted before handing in (Moodle did not provide its text)."
        )
    else:
        statement = None

    assign_name = api._name(assignment.get("name", ""))

    if status_str == "submitted":
        submitted_at = int(submission.get("timemodified") or 0)
        late = bool(lastattempt.get("late")) or (
            effective_due > 0 and (submitted_at or now) > effective_due
        )
        return {
            "assignment": assign_name,
            "course": course_name,
            "status": status_str,
            "files": current_files,
            "online_text_words": text_words,
            "duedate": duedate,
            "cutoffdate": cutoffdate,
            "late": late,
            "statement": statement,
            "confirmation": None,
            "submitted": True,
            "changed": False,
            "note": "This assignment has already been handed in for grading; no changes were made.",
        }

    if not current_files and not text_words:
        raise MoodleAPIError(
            "empty_draft",
            "There is no draft to hand in (no files and no online text). Save a draft first with save_assignment_draft.",
            "submit_assignment_for_grading",
        )

    if not lastattempt.get("cansubmit"):
        raise MoodleAPIError(
            "cannot_submit",
            "This assignment cannot be handed in right now (it may be past the cut-off date, locked, or already submitted).",
            "submit_assignment_for_grading",
        )

    late = effective_due > 0 and now > effective_due
    code = _fingerprint(assignid, submission, current_files_raw, current_text, purpose="submit")

    if not confirmation or not confirmation.strip():
        note_parts = [
            "Preview only — nothing has been handed in yet. Show these details to the user and ask for confirmation."
        ]
        if late:
            note_parts.append("Handing in now will be marked late.")
        if requires_statement:
            note_parts.append(
                f"After the user confirms and accepts the submission statement, call submit_assignment_for_grading "
                f"again with confirmation='{code}' and accept_statement=True."
            )
        else:
            note_parts.append(
                f"After the user confirms, call submit_assignment_for_grading again with confirmation='{code}'."
            )
        return {
            "assignment": assign_name,
            "course": course_name,
            "status": status_str,
            "files": current_files,
            "online_text_words": text_words,
            "duedate": duedate,
            "cutoffdate": cutoffdate,
            "late": late,
            "statement": statement,
            "confirmation": code,
            "submitted": False,
            "changed": False,
            "note": " ".join(note_parts),
        }

    if not hmac.compare_digest(confirmation.strip(), code):
        raise MoodleAPIError(
            "confirmation_mismatch",
            "The draft changed since the preview, or the confirmation code is wrong: "
            "call submit_assignment_for_grading again without confirmation and show the user the new preview.",
            "submit_assignment_for_grading",
        )

    if requires_statement and not accept_statement:
        raise MoodleAPIError(
            "statement_not_accepted",
            f"This assignment requires accepting the submission statement before handing in: {statement} "
            "Show it to the user and re-call with accept_statement=True once they accept.",
            "submit_assignment_for_grading",
        )

    logger.info(f"Submitting assignment {assignid} for grading")
    resp = get_moodle_api_data(
        APIFunction.mod_assign_submit_for_grading,
        params={
            "assignmentid": str(assignid),
            "acceptsubmissionstatement": "1" if accept_statement else "0",
        },
        use_original_data=True,
    )
    moodle.forget(APIFunction.mod_assign_get_submission_status, {"assignid": str(assignid)})

    warnings = _extract_warnings(resp)
    if warnings:
        raise MoodleAPIError(
            "submit_failed",
            _format_warnings(warnings),
            APIFunction.mod_assign_submit_for_grading.value,
        )

    new_status_data = _status(assignid)
    new_lastattempt = new_status_data.get("lastattempt") or {}
    new_submission = _submission(new_status_data)
    new_status = new_submission.get("status")
    new_files_raw = _current_files(new_submission)
    new_files = _submitted_files(new_files_raw)
    new_text = _current_text(new_submission)
    new_words = _word_count(new_text)
    new_ext = int(new_lastattempt.get("extensionduedate") or 0)
    new_effective_due = new_ext if new_ext > 0 else duedate
    submitted_at = int(new_submission.get("timemodified") or 0)
    new_late = bool(new_lastattempt.get("late")) or (
        new_effective_due > 0 and (submitted_at or now_ts()) > new_effective_due
    )
    new_submitted = new_status == "submitted"

    if new_submitted:
        note = "Handed in for grading."
    elif assignment.get("teamsubmission") and assignment.get("requireallteammemberssubmit"):
        note = (
            "Your submission was recorded, but this team assignment requires all team members to submit; "
            "the status stays 'draft' until every member submits."
        )
    else:
        note = (
            f"Submit call completed and Moodle reports status '{new_status}'. "
            "Check the assignment on Moodle to verify."
        )

    return {
        "assignment": assign_name,
        "course": course_name,
        "status": new_status,
        "files": new_files,
        "online_text_words": new_words,
        "duedate": duedate,
        "cutoffdate": cutoffdate,
        "late": new_late,
        "statement": statement,
        "confirmation": None,
        "submitted": new_submitted,
        "changed": True,
        "note": note,
    }


# ---------------------------------------------------------------------------
# Tool 3: remove_assignment_submission
# ---------------------------------------------------------------------------


def remove_assignment_submission(
    assignid: int,
    confirmation: str | None = None,
) -> RemoveResult:
    """Preview removing a submission (no confirmation) or permanently remove it (with confirmation)."""
    assignment, course_name = _assignment(assignid)
    assign_name = api._name(assignment.get("name", ""))
    status_data = _status(assignid)
    lastattempt = status_data.get("lastattempt") or {}
    submission = _submission(status_data)
    status_str = submission.get("status")

    current_files_raw = _current_files(submission)
    current_files = _submitted_files(current_files_raw)
    current_text = _current_text(submission)
    text_words = _word_count(current_text)

    if not submission or (status_str in {"new", "reopened"} and not current_files and not text_words):
        return {
            "assignment": assign_name,
            "course": course_name,
            "status": status_str,
            "files": current_files,
            "online_text_words": text_words,
            "confirmation": None,
            "removed": False,
            "note": "Nothing to remove: this assignment currently has no submission files or online text.",
        }

    if not lastattempt.get("canedit"):
        raise MoodleAPIError(
            "cannot_edit",
            "This assignment cannot be edited right now: it may be past the cut-off date, locked, graded, "
            "or already handed in (then a teacher must revert it to draft).",
            "remove_assignment_submission",
        )

    is_team = bool(assignment.get("teamsubmission")) or bool(lastattempt.get("teamsubmission"))
    code = _fingerprint(assignid, submission, current_files_raw, current_text, purpose="remove")

    if not confirmation or not confirmation.strip():
        if current_files:
            file_names = ", ".join(f["filename"] for f in current_files)
            files_desc = f"{len(current_files)} file(s) ({file_names})"
        else:
            files_desc = "no files"
        text_desc = f"online text ({text_words} word(s))" if text_words else "no online text"

        note_parts = [
            f"Preview only — nothing has been removed yet. This will permanently delete {files_desc} "
            f"and {text_desc}, returning the submission to 'not submitted'. This cannot be undone "
            "(the files will be gone from Moodle)."
        ]
        if status_str == "submitted":
            note_parts.append(
                "This assignment is currently handed in: removing the submission means it is no longer handed in."
            )
        if is_team:
            note_parts.append(
                "This is a team assignment: removing it removes the group's submission, and Moodle may refuse "
                "the request via web services."
            )
        note_parts.append(
            f"Show these details to the user, and only after they confirm call remove_assignment_submission "
            f"again with confirmation='{code}'."
        )
        return {
            "assignment": assign_name,
            "course": course_name,
            "status": status_str,
            "files": current_files,
            "online_text_words": text_words,
            "confirmation": code,
            "removed": False,
            "note": " ".join(note_parts),
        }

    if not hmac.compare_digest(confirmation.strip(), code):
        raise MoodleAPIError(
            "confirmation_mismatch",
            "The submission changed since the preview, or the confirmation code is wrong: "
            "call remove_assignment_submission again without confirmation and show the user the new preview.",
            "remove_assignment_submission",
        )

    userid = api._get_user_id()
    logger.info(f"Removing submission for assignment {assignid}")
    try:
        resp = get_moodle_api_data(
            APIFunction.mod_assign_remove_submission,
            params={"userid": str(userid), "assignid": str(assignid)},
            use_original_data=True,
        )
    except MoodleAPIError as exc:
        if (
            exc.error_code in _UNKNOWN_REMOVE_FN_CODES
            or "external function" in exc.message.lower()
            or "external_functions" in exc.message.lower()
        ):
            raise MoodleAPIError(
                exc.error_code,
                f"{exc.message} (This Moodle site may be too old to support mod_assign_remove_submission, "
                "or the web service may not allow it.)",
                exc.function,
            ) from None
        raise
    moodle.forget(APIFunction.mod_assign_get_submission_status, {"assignid": str(assignid)})

    ok = isinstance(resp, dict) and bool(resp.get("status"))
    warnings = _extract_warnings(resp)
    if not ok or warnings:
        warning_codes = {w.get("warningcode") for w in warnings if isinstance(w, dict)}
        msg = _format_warnings(warnings) if warnings else "Moodle reported status=false without details."
        if is_team and "submissionnotfoundtoremove" in warning_codes:
            msg += (
                " For team assignments, Moodle's mod_assign_remove_submission checks only your individual "
                "submission record and may answer 'not found' even when the group has a submission; "
                "remove the group submission in the browser instead."
            )
        raise MoodleAPIError(
            "remove_failed",
            msg,
            APIFunction.mod_assign_remove_submission.value,
        )

    new_status_data = _status(assignid)
    new_submission = _submission(new_status_data)
    new_status = new_submission.get("status")
    new_files_raw = _current_files(new_submission)
    new_files = _submitted_files(new_files_raw)
    new_text = _current_text(new_submission)
    new_words = _word_count(new_text)

    still_has_content = bool(new_files_raw or new_words)
    bad_status = bool(new_submission) and new_status not in {"new", "reopened"}
    if still_has_content or bad_status:
        raise MoodleAPIError(
            "remove_unverified",
            f"The remove call went through, but Moodle still shows submission content or status "
            f"'{new_status}' ({len(new_files)} file(s), {new_words} word(s)). Check the assignment on Moodle.",
            "remove_assignment_submission",
        )

    return {
        "assignment": assign_name,
        "course": course_name,
        "status": new_status,
        "files": new_files,
        "online_text_words": new_words,
        "confirmation": None,
        "removed": True,
        "note": "Submission removed. All files and online text have been deleted from Moodle.",
    }
