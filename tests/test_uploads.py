"""Tests for single-use assignment upload links (uploads.py, submissions.py, server.py, serve_http.py)."""

import asyncio
import copy
import hashlib
import logging
import stat
from urllib.parse import urlsplit

import anyio
from mcp.server.mcpserver.exceptions import ToolError
import pytest
from starlette.testclient import TestClient

from fake_submission_moodle import ASSIGN_ID, REST_URL, FakeSubmissionMoodle
from moodle_mcp import api, files, moodle, serve_http, server, submissions, uploads
from moodle_mcp.files import FileReadError
from moodle_mcp.moodle import MoodleAPIError

BASE_URL = "https://moodle-mcp.example.com"


def _token_from_url(url: str) -> str:
    path = urlsplit(url).path
    assert path.startswith("/upload/")
    return path[len("/upload/"):]


def _http_scope(path: str, method: str = "PUT", headers: list[tuple[bytes, bytes]] | None = None) -> dict:
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "https",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": headers or [],
    }


async def _collect_asgi(scope: dict, receive) -> tuple[int | None, dict[bytes, bytes], bytes]:
    status: int | None = None
    resp_headers: dict[bytes, bytes] = {}
    body_parts: list[bytes] = []

    async def send(message):
        nonlocal status
        if message["type"] == "http.response.start":
            status = message["status"]
            resp_headers.update({k.lower(): v for k, v in message.get("headers", [])})
        elif message["type"] == "http.response.body":
            body_parts.append(message.get("body", b""))

    await uploads.upload_app(scope, receive, send)
    return status, resp_headers, b"".join(body_parts)


@pytest.fixture
def fake_moodle(monkeypatch):
    fake = FakeSubmissionMoodle()
    monkeypatch.setattr(moodle, "MOODLE_URL", REST_URL)
    monkeypatch.setattr(moodle, "get_token", lambda: fake.token)
    monkeypatch.setattr(files, "MOODLE_URL", REST_URL)
    monkeypatch.setattr(files, "get_token", lambda: fake.token)
    monkeypatch.setattr(moodle.requests, "post", fake.post)
    monkeypatch.delenv(submissions.UPLOAD_DIR_ENV, raising=False)
    monkeypatch.setattr(api, "to_json_file", lambda *a, **k: None)
    monkeypatch.setattr(api, "_get_user_id", lambda: 101)
    return fake


@pytest.fixture
def restore_mcp_tools():
    http_tools = ("download_course_file", "request_upload_link")
    had_tools = {name: server.mcp._tool_manager.get_tool(name) is not None for name in http_tools}
    yield
    for name, had in had_tools.items():
        if not had and server.mcp._tool_manager.get_tool(name) is not None:
            server.mcp.remove_tool(name)


# ---------------------------------------------------------------------------
# issue()
# ---------------------------------------------------------------------------


def test_issue_returns_https_link_distinct_id_and_assignment_max_bytes(fake_moodle):
    link = uploads.issue(ASSIGN_ID, "report.pdf", base_url=BASE_URL)
    token = _token_from_url(link["upload_url"])

    assert link["upload_url"] == f"{BASE_URL}/upload/{token}"
    assert link["upload_id"]
    assert link["upload_id"] != token
    assert token not in link["upload_id"]
    assert link["filename"] == "report.pdf"
    assert link["max_bytes"] == 1048576  # lowered from 25 MiB to assignment limit
    assert link["expires_in"] == uploads.UPLOAD_LIFETIME
    assert link["single_use"] is True
    assert "curl -sS --fail-with-body -T" in link["how_to"]
    assert "curl -fsS" not in link["how_to"]
    assert link["upload_url"] in link["how_to"]
    assert link["upload_id"] in link["how_to"]

    # Assignment limit 0 (unset) or larger than 25 MiB uses MAX_UPLOAD_BYTES.
    fake_moodle.set_config(ASSIGN_ID, "file", "maxsubmissionsizebytes", "0")
    link2 = uploads.issue(ASSIGN_ID, "big.pdf", base_url=BASE_URL)
    assert link2["max_bytes"] == uploads.MAX_UPLOAD_BYTES

    fake_moodle.set_config(ASSIGN_ID, "file", "maxsubmissionsizebytes", str(uploads.MAX_UPLOAD_BYTES * 2))
    link3 = uploads.issue(ASSIGN_ID, "huge.pdf", base_url=BASE_URL)
    assert link3["max_bytes"] == uploads.MAX_UPLOAD_BYTES


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("../../etc/passwd", "passwd"),
        ("C:\\x\\作業5.pdf", "作業5.pdf"),
        ("nested/dir\\hw\x00\x07\x1f\x7f.pdf", "hw.pdf"),
        ("  ..report.pdf..  ", "report.pdf"),
    ],
)
def test_issue_sanitizes_filename(fake_moodle, raw, expected):
    link = uploads.issue(ASSIGN_ID, raw, base_url=BASE_URL)
    assert link["filename"] == expected


@pytest.mark.parametrize(
    "bad_name",
    [
        "",
        "   ",
        ".",
        "..",
        "...",
        "a/b/..",
        "a/b/.",
        "dir/",
        "dir\\",
        "\x00\x01\n\r\t\x7f",
        "a" * 256,
        "作" * 86,  # 258 UTF-8 bytes > 255
    ],
)
def test_issue_refuses_invalid_filenames(fake_moodle, bad_name):
    with pytest.raises(MoodleAPIError) as exc:
        uploads.issue(ASSIGN_ID, bad_name, base_url=BASE_URL)
    assert exc.value.error_code == "invalid_filename"


def test_issue_checks_assignment_rules(fake_moodle):
    fake_moodle.state[ASSIGN_ID]["canedit"] = False
    with pytest.raises(MoodleAPIError) as exc:
        uploads.issue(ASSIGN_ID, "hw.pdf", base_url=BASE_URL)
    assert exc.value.error_code == "cannot_edit"

    fake_moodle.state[ASSIGN_ID]["canedit"] = True
    fake_moodle.set_config(ASSIGN_ID, "file", "enabled", "0")
    with pytest.raises(MoodleAPIError) as exc:
        uploads.issue(ASSIGN_ID, "hw.pdf", base_url=BASE_URL)
    assert exc.value.error_code == "files_not_enabled"

    fake_moodle.set_config(ASSIGN_ID, "file", "enabled", "1")
    fake_moodle.set_config(ASSIGN_ID, "file", "filetypeslist", ".pdf, .docx")
    with pytest.raises(MoodleAPIError) as exc:
        uploads.issue(ASSIGN_ID, "notes.txt", base_url=BASE_URL)
    assert exc.value.error_code == "invalid_file_type"
    assert ".pdf" in str(exc.value) and ".docx" in str(exc.value)

    ok = uploads.issue(ASSIGN_ID, "HW5.PDF", base_url=BASE_URL)
    assert ok["filename"] == "HW5.PDF"


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://moodle-mcp.example.com",
        "http://localhost.evil.com",
        "http://127.0.0.1.evil.com",
        "ftp://moodle-mcp.example.com",
        "",
        "https://",
    ],
)
def test_issue_refuses_non_https_base_url(fake_moodle, bad_url):
    with pytest.raises(FileReadError):
        uploads.issue(ASSIGN_ID, "hw.pdf", base_url=bad_url)


@pytest.mark.parametrize(
    "good_url",
    [
        "https://moodle-mcp.example.com",
        "https://moodle-mcp.example.com/",
        "http://127.0.0.1:8000",
        "http://localhost:8000",
    ],
)
def test_issue_allows_valid_base_urls(fake_moodle, good_url):
    link = uploads.issue(ASSIGN_ID, "hw.pdf", base_url=good_url)
    assert link["upload_url"].startswith(good_url.rstrip("/") + "/upload/")


def test_issue_enforces_max_outstanding_and_prunes_expired(fake_moodle, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(uploads.time, "monotonic", lambda: clock[0])

    for i in range(uploads.MAX_OUTSTANDING):
        uploads.issue(ASSIGN_ID, f"hw{i}.pdf", base_url=BASE_URL)

    with pytest.raises(MoodleAPIError) as exc:
        uploads.issue(ASSIGN_ID, "one_too_many.pdf", base_url=BASE_URL)
    assert exc.value.error_code == "too_many_uploads"

    # Once links expire, new links can be issued again.
    clock[0] += uploads.UPLOAD_LIFETIME + 1.0
    fresh = uploads.issue(ASSIGN_ID, "fresh.pdf", base_url=BASE_URL)
    assert fresh["filename"] == "fresh.pdf"


# ---------------------------------------------------------------------------
# upload_app route: PUT, POST, permissions, methods, paths, multipart, limits
# ---------------------------------------------------------------------------


def test_put_raw_bytes_stores_privately_and_is_single_use(fake_moodle):
    payload = b"%PDF-1.4\x00binary-homework-bytes"
    link = uploads.issue(ASSIGN_ID, "作業5.pdf", base_url=BASE_URL)
    token = _token_from_url(link["upload_url"])
    client = TestClient(uploads.upload_app)

    resp = client.put(f"/upload/{token}", content=payload)
    assert resp.status_code == 201
    assert resp.headers["cache-control"] == "no-store"
    assert token not in resp.text
    body = resp.json()
    assert body["upload_id"] == link["upload_id"]
    assert body["filename"] == "作業5.pdf"
    assert body["size_bytes"] == len(payload)
    assert body["sha256"] == hashlib.sha256(payload).hexdigest()
    assert link["upload_id"] in body["next_step"]
    assert "save_assignment_draft" in body["next_step"]

    # Stored file has mode 0600 in a 0700 directory and does not use the user's filename.
    [staged] = uploads.take([link["upload_id"]], ASSIGN_ID)
    assert staged.path.read_bytes() == payload
    assert staged.path.name != "作業5.pdf"
    assert "作業" not in staged.path.name
    assert stat.S_IMODE(staged.path.stat().st_mode) == 0o600
    assert stat.S_IMODE(staged.path.parent.stat().st_mode) == 0o700

    # Second PUT after success -> 410 without leaking token.
    second = client.put(f"/upload/{token}", content=payload)
    assert second.status_code == 410
    assert second.json() == {
        "error": "This upload link has expired or was already used; ask for a new one"
    }
    assert token not in second.text


def test_post_raw_body_also_accepted(fake_moodle):
    payload = b"raw-post-bytes"
    link = uploads.issue(ASSIGN_ID, "code.py", base_url=BASE_URL)
    token = _token_from_url(link["upload_url"])
    client = TestClient(uploads.upload_app)

    resp = client.post(f"/upload/{token}", content=payload)
    assert resp.status_code == 201
    assert resp.json()["size_bytes"] == len(payload)
    assert resp.json()["sha256"] == hashlib.sha256(payload).hexdigest()


def test_expired_and_unknown_tokens_return_410(fake_moodle, monkeypatch):
    clock = [2000.0]
    monkeypatch.setattr(uploads.time, "monotonic", lambda: clock[0])

    link = uploads.issue(ASSIGN_ID, "hw.pdf", base_url=BASE_URL)
    token = _token_from_url(link["upload_url"])
    client = TestClient(uploads.upload_app)

    unknown = client.put("/upload/no-such-token", content=b"abc")
    assert unknown.status_code == 410
    assert "no-such-token" not in unknown.text

    clock[0] += uploads.UPLOAD_LIFETIME + 1.0
    expired = client.put(f"/upload/{token}", content=b"abc")
    assert expired.status_code == 410
    assert token not in expired.text


def test_methods_paths_and_multipart_refused(fake_moodle):
    link = uploads.issue(ASSIGN_ID, "hw.pdf", base_url=BASE_URL)
    token = _token_from_url(link["upload_url"])
    client = TestClient(uploads.upload_app)

    for method in ("GET", "HEAD", "DELETE"):
        resp = client.request(method, f"/upload/{token}")
        assert resp.status_code == 405
        assert resp.headers["allow"] == "PUT, POST"
        assert token not in resp.text
        if method == "HEAD":
            assert resp.content == b""

    assert client.put("/upload/", content=b"x").status_code == 404
    extra = client.put(f"/upload/{token}/extra", content=b"x")
    assert extra.status_code == 404
    assert token not in extra.text
    assert client.put("/other", content=b"x").status_code == 404

    # Multipart upload refused with 415 without storing anything; raw retry then succeeds.
    before = set(uploads._upload_dir.iterdir()) if uploads._upload_dir and uploads._upload_dir.exists() else set()
    mp = client.post(f"/upload/{token}", files={"file": ("hw.pdf", b"pdf-bytes", "application/pdf")})
    assert mp.status_code == 415
    assert "curl" in mp.json()["error"]
    assert token not in mp.text
    after = set(uploads._upload_dir.iterdir()) if uploads._upload_dir and uploads._upload_dir.exists() else set()
    assert after == before

    ok = client.put(f"/upload/{token}", content=b"pdf-bytes")
    assert ok.status_code == 201


def test_content_length_chunked_limit_empty_body_and_retries(fake_moodle):
    fake_moodle.set_config(ASSIGN_ID, "file", "maxsubmissionsizebytes", "100")
    link = uploads.issue(ASSIGN_ID, "hw.pdf", base_url=BASE_URL)
    token = _token_from_url(link["upload_url"])
    client = TestClient(uploads.upload_app)

    # Content-Length over limit -> 413 without storing.
    before = set(uploads._upload_dir.iterdir()) if uploads._upload_dir and uploads._upload_dir.exists() else set()
    big = client.put(f"/upload/{token}", content=b"x" * 101)
    assert big.status_code == 413
    assert token not in big.text
    after = set(uploads._upload_dir.iterdir()) if uploads._upload_dir and uploads._upload_dir.exists() else set()
    assert after == before

    # Chunked body (multi-chunk ASGI stream without Content-Length) that grows over limit -> 413,
    # partial file deleted, and link stays retryable.
    async def run_chunked_overflow():
        step = 0
        saw_partial_file = False

        async def receive():
            nonlocal step, saw_partial_file
            step += 1
            if step == 1:
                return {"type": "http.request", "body": b"a" * 60, "more_body": True}
            assert uploads._upload_dir is not None
            saw_partial_file = len(list(uploads._upload_dir.iterdir())) > len(before)
            return {"type": "http.request", "body": b"b" * 60, "more_body": False}

        status, _, body = await _collect_asgi(_http_scope(f"/upload/{token}"), receive)
        return status, body, saw_partial_file

    status, body, saw_partial = asyncio.run(run_chunked_overflow())
    assert status == 413
    assert saw_partial is True
    assert token.encode() not in body
    assert set(uploads._upload_dir.iterdir()) == before

    # Empty body -> 400 empty_upload, retry still works.
    empty = client.put(f"/upload/{token}", content=b"")
    assert empty.status_code == 400
    assert "empty_upload" in empty.text
    assert token not in empty.text

    # Disconnect mid-stream -> partial file deleted, retry still works.
    async def run_disconnect():
        step = 0

        async def receive():
            nonlocal step
            step += 1
            if step == 1:
                return {"type": "http.request", "body": b"part", "more_body": True}
            return {"type": "http.disconnect"}

        return await _collect_asgi(_http_scope(f"/upload/{token}"), receive)

    disc_status, _, _ = asyncio.run(run_disconnect())
    assert disc_status is None
    assert set(uploads._upload_dir.iterdir()) == before

    # Now retry the same link with a valid smaller file -> 201!
    ok = client.put(f"/upload/{token}", content=b"small ok")
    assert ok.status_code == 201
    assert ok.json()["size_bytes"] == 8


def test_max_total_bytes_enforced_including_concurrent_reservations(fake_moodle, monkeypatch):
    fake_moodle.set_config(ASSIGN_ID, "file", "maxsubmissionsizebytes", "100")
    monkeypatch.setattr(uploads, "MAX_TOTAL_BYTES", 150)

    link1 = uploads.issue(ASSIGN_ID, "a.pdf", base_url=BASE_URL)
    link2 = uploads.issue(ASSIGN_ID, "b.pdf", base_url=BASE_URL)
    link3 = uploads.issue(ASSIGN_ID, "c.pdf", base_url=BASE_URL)
    token1 = _token_from_url(link1["upload_url"])
    token2 = _token_from_url(link2["upload_url"])
    token3 = _token_from_url(link3["upload_url"])

    async def run_concurrent():
        started = asyncio.Event()
        proceed = asyncio.Event()

        async def receive1():
            if not started.is_set():
                started.set()
                return {"type": "http.request", "body": b"a" * 30, "more_body": True}
            await proceed.wait()
            return {"type": "http.request", "body": b"b" * 10, "more_body": False}

        task1 = asyncio.create_task(_collect_asgi(_http_scope(f"/upload/{token1}"), receive1))
        await started.wait()

        # While link1 is receiving (100 bytes reserved out of 150), link2 (needs 100) gets 413 without reading.
        read_called = False

        async def receive2():
            nonlocal read_called
            read_called = True
            return {"type": "http.request", "body": b"x" * 20, "more_body": False}

        status2, _, body2 = await _collect_asgi(_http_scope(f"/upload/{token2}"), receive2)
        assert status2 == 413
        assert read_called is False
        assert token2.encode() not in body2

        # Once link1 finishes with 40 real bytes, reservation drops from 100 to 40, so link2 (40+100<=150) fits.
        proceed.set()
        status1, _, _ = await task1
        assert status1 == 201

        status2_retry, _, _ = await _collect_asgi(_http_scope(f"/upload/{token2}"), receive2)
        assert status2_retry == 201
        assert read_called is True

        # Stored is now 60; link3 needs 100 reservation (60+100>150) -> 413 without reading.
        read3 = False

        async def receive3():
            nonlocal read3
            read3 = True
            return {"type": "http.request", "body": b"y", "more_body": False}

        status3, _, _ = await _collect_asgi(_http_scope(f"/upload/{token3}"), receive3)
        assert status3 == 413
        assert read3 is False

    asyncio.run(run_concurrent())

    # Also verify a failed receiving upload releases its reservation so another upload fits.
    uploads.clear()
    fail_link = uploads.issue(ASSIGN_ID, "fail.pdf", base_url=BASE_URL)
    other_link = uploads.issue(ASSIGN_ID, "other.pdf", base_url=BASE_URL)
    fail_tok = _token_from_url(fail_link["upload_url"])
    other_tok = _token_from_url(other_link["upload_url"])

    async def run_release_on_failure():
        started = asyncio.Event()
        abort = asyncio.Event()

        async def receive_fail():
            if not started.is_set():
                started.set()
                return {"type": "http.request", "body": b"partial", "more_body": True}
            await abort.wait()
            return {"type": "http.disconnect"}

        task_fail = asyncio.create_task(_collect_asgi(_http_scope(f"/upload/{fail_tok}"), receive_fail))
        await started.wait()

        async def receive_other():
            return {"type": "http.request", "body": b"ok", "more_body": False}

        blocked_status, _, _ = await _collect_asgi(_http_scope(f"/upload/{other_tok}"), receive_other)
        assert blocked_status == 413

        abort.set()
        await task_fail

        ok_status, _, _ = await _collect_asgi(_http_scope(f"/upload/{other_tok}"), receive_other)
        assert ok_status == 201

    asyncio.run(run_release_on_failure())


def test_clear_during_streaming_deletes_orphaned_file_and_returns_410(fake_moodle):
    link = uploads.issue(ASSIGN_ID, "hw.pdf", base_url=BASE_URL)
    token = _token_from_url(link["upload_url"])

    async def run():
        step = 0
        before = set(uploads._upload_dir.iterdir()) if uploads._upload_dir and uploads._upload_dir.exists() else set()

        async def receive():
            nonlocal step
            step += 1
            if step == 1:
                return {"type": "http.request", "body": b"first-part", "more_body": True}
            assert uploads._upload_dir is not None
            assert len(list(uploads._upload_dir.iterdir())) > len(before)
            uploads.clear()
            return {"type": "http.request", "body": b"second-part", "more_body": False}

        status, _, body = await _collect_asgi(_http_scope(f"/upload/{token}"), receive)
        assert status == 410
        assert token.encode() not in body
        assert set(uploads._upload_dir.iterdir()) == before

    asyncio.run(run())


def test_cleanup_upload_dir_removes_directory_and_recreates_lazily(fake_moodle):
    link = uploads.issue(ASSIGN_ID, "hw.pdf", base_url=BASE_URL)
    token = _token_from_url(link["upload_url"])
    client = TestClient(uploads.upload_app)
    assert client.put(f"/upload/{token}", content=b"data").status_code == 201

    upload_dir = uploads._upload_dir
    assert upload_dir is not None and upload_dir.is_dir()

    uploads._cleanup_upload_dir()
    assert not upload_dir.exists()
    assert uploads._upload_dir is None

    # A new upload lazily creates a fresh 0700 directory.
    uploads.clear()
    link2 = uploads.issue(ASSIGN_ID, "hw2.pdf", base_url=BASE_URL)
    token2 = _token_from_url(link2["upload_url"])
    assert client.put(f"/upload/{token2}", content=b"data2").status_code == 201
    assert uploads._upload_dir is not None and uploads._upload_dir.is_dir()
    assert stat.S_IMODE(uploads._upload_dir.stat().st_mode) == 0o700


# ---------------------------------------------------------------------------
# save_assignment_draft integration
# ---------------------------------------------------------------------------


def test_save_draft_with_upload_sends_bytes_chinese_name_discards_and_bypasses_upload_dir(
    fake_moodle, monkeypatch
):
    monkeypatch.setattr(submissions, "UPLOAD_DIR_REQUIRED", True)
    payload = b"%PDF-1.7 chinese assignment content"
    link = uploads.issue(ASSIGN_ID, "作業5.pdf", base_url=BASE_URL)
    token = _token_from_url(link["upload_url"])
    client = TestClient(uploads.upload_app)
    assert client.put(f"/upload/{token}", content=payload).status_code == 201

    [staged] = uploads.take([link["upload_id"]], ASSIGN_ID)
    stored_path = staged.path
    assert stored_path.exists()

    result = submissions.save_assignment_draft(ASSIGN_ID, uploads=[link["upload_id"]])

    assert len(fake_moodle.uploads) == 1
    assert fake_moodle.uploads[0]["filename"] == "作業5.pdf"
    assert fake_moodle.uploads[0]["content"] == payload
    assert result["files"] == [{"filename": "作業5.pdf", "filesize": len(payload)}]
    assert result["status"] == "draft"

    # Upload was discarded: stored file deleted and upload_id is now unknown.
    assert not stored_path.exists()
    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, uploads=[link["upload_id"]], replace_existing_files=True)
    assert exc.value.error_code == "unknown_upload"


def test_mixed_files_and_uploads_enforce_count_and_duplicate_names(fake_moodle, tmp_path):
    client = TestClient(uploads.upload_app)

    # Duplicate name across files and uploads -> duplicate_filename, upload kept.
    local_dup = tmp_path / "hw.pdf"
    local_dup.write_bytes(b"local")
    link1 = uploads.issue(ASSIGN_ID, "hw.pdf", base_url=BASE_URL)
    assert client.put(f"/upload/{_token_from_url(link1['upload_url'])}", content=b"remote").status_code == 201

    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, files=[str(local_dup)], uploads=[link1["upload_id"]])
    assert exc.value.error_code == "duplicate_filename"
    assert fake_moodle.uploads == []

    # Combined count exceeds maxfilesubmissions -> too_many_files.
    fake_moodle.set_config(ASSIGN_ID, "file", "maxfilesubmissions", "2")
    local_a = tmp_path / "a.pdf"
    local_b = tmp_path / "b.pdf"
    local_a.write_bytes(b"a")
    local_b.write_bytes(b"b")

    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(
            ASSIGN_ID,
            files=[str(local_a), str(local_b)],
            uploads=[link1["upload_id"]],
        )
    assert exc.value.error_code == "too_many_files"
    assert fake_moodle.uploads == []

    # Combined within limit succeeds: both uploaded, temp file deleted, local file preserved.
    [staged] = uploads.take([link1["upload_id"]], ASSIGN_ID)
    stored_path = staged.path
    res = submissions.save_assignment_draft(
        ASSIGN_ID,
        files=[str(local_a)],
        uploads=[link1["upload_id"]],
    )
    assert [f["filename"] for f in res["files"]] == ["a.pdf", "hw.pdf"]
    assert local_a.exists()
    assert not stored_path.exists()


def test_refusal_keeps_upload_for_retry(fake_moodle):
    fake_moodle.state[ASSIGN_ID]["files"] = [
        {"filename": "existing.pdf", "filepath": "/", "filesize": 12, "timemodified": fake_moodle.now}
    ]
    link = uploads.issue(ASSIGN_ID, "replacement.pdf", base_url=BASE_URL)
    token = _token_from_url(link["upload_url"])
    client = TestClient(uploads.upload_app)
    assert client.put(f"/upload/{token}", content=b"new-pdf").status_code == 201

    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, uploads=[link["upload_id"]])
    assert exc.value.error_code == "would_replace_files"
    assert fake_moodle.uploads == []

    # Same upload_id works on retry with replace_existing_files=True.
    # First simulate a save warning -> still keeps the upload!
    fake_moodle.save_warnings = [{"warningcode": "err", "message": "temporary error"}]
    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(
            ASSIGN_ID,
            uploads=[link["upload_id"]],
            replace_existing_files=True,
        )
    assert exc.value.error_code == "save_failed"

    fake_moodle.save_warnings = []
    saved = submissions.save_assignment_draft(
        ASSIGN_ID,
        uploads=[link["upload_id"]],
        replace_existing_files=True,
    )
    assert saved["files"] == [{"filename": "replacement.pdf", "filesize": len(b"new-pdf")}]


def test_take_errors_unknown_not_received_other_assignment_user_changed_and_duplicate(
    fake_moodle, monkeypatch
):
    other_id = ASSIGN_ID + 1
    fake_moodle.assignments[other_id] = copy.deepcopy(fake_moodle.assignments[ASSIGN_ID])
    fake_moodle.assignments[other_id]["id"] = other_id
    fake_moodle.state[other_id] = copy.deepcopy(fake_moodle.state[ASSIGN_ID])

    client = TestClient(uploads.upload_app)

    # Unknown id.
    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, uploads=["nonexistent-id"])
    assert exc.value.error_code == "unknown_upload"

    # Not yet received.
    pending = uploads.issue(ASSIGN_ID, "pending.pdf", base_url=BASE_URL)
    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, uploads=[pending["upload_id"]])
    assert exc.value.error_code == "upload_not_received"
    assert "curl -sS --fail-with-body -T" in str(exc.value)

    # Upload it so the remaining checks test an uploaded grant.
    assert client.put(f"/upload/{_token_from_url(pending['upload_url'])}", content=b"bytes").status_code == 201

    # Duplicate ids.
    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, uploads=[pending["upload_id"], pending["upload_id"]])
    assert exc.value.error_code == "duplicate_upload_id"

    # Other assignment.
    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(other_id, uploads=[pending["upload_id"]])
    assert exc.value.error_code == "upload_for_other_assignment"

    # User changed.
    monkeypatch.setattr(api, "_get_user_id", lambda: 202)
    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, uploads=[pending["upload_id"]])
    assert exc.value.error_code == "upload_user_changed"


def test_take_extends_keep_until_and_missing_file_becomes_unknown_upload(fake_moodle, monkeypatch):
    clock = [5000.0]
    monkeypatch.setattr(uploads.time, "monotonic", lambda: clock[0])

    link = uploads.issue(ASSIGN_ID, "late_save.pdf", base_url=BASE_URL)
    token = _token_from_url(link["upload_url"])
    client = TestClient(uploads.upload_app)
    assert client.put(f"/upload/{token}", content=b"homework").status_code == 201

    # Near the end of KEEP_AFTER_UPLOAD (50 s left), take() extends retention by at least 10 minutes.
    clock[0] += uploads.KEEP_AFTER_UPLOAD - 50.0
    [staged] = uploads.take([link["upload_id"]], ASSIGN_ID)
    stored_path = staged.path
    assert stored_path.exists()

    # Past original uploaded_at + KEEP_AFTER_UPLOAD, pruning must NOT delete it yet.
    clock[0] += 100.0
    uploads.issue(ASSIGN_ID, "trigger_prune.pdf", base_url=BASE_URL)
    assert stored_path.exists()

    # Deleting the stored file before save_assignment_draft becomes MoodleAPIError("unknown_upload").
    stored_path.unlink()
    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, uploads=[link["upload_id"]])
    assert exc.value.error_code == "unknown_upload"

    # Also when the file vanishes between validation and upload_draft_file opening it.
    link2 = uploads.issue(ASSIGN_ID, "vanishing.pdf", base_url=BASE_URL)
    assert client.put(f"/upload/{_token_from_url(link2['upload_url'])}", content=b"bye").status_code == 201
    real_upload = moodle.upload_draft_file

    def vanish_then_upload(path, filename, itemid=0, timeout=120):
        path.unlink(missing_ok=True)
        return real_upload(path, filename, itemid=itemid, timeout=timeout)

    monkeypatch.setattr(moodle, "upload_draft_file", vanish_then_upload)
    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, uploads=[link2["upload_id"]])
    assert exc.value.error_code == "unknown_upload"


def test_mcp_call_tool_save_assignment_draft_with_uploads_and_replace_flag(fake_moodle):
    fake_moodle.state[ASSIGN_ID]["files"] = [
        {"filename": "old.pdf", "filepath": "/", "filesize": 10, "timemodified": fake_moodle.now}
    ]
    link = uploads.issue(ASSIGN_ID, "new.pdf", base_url=BASE_URL)
    token = _token_from_url(link["upload_url"])
    client = TestClient(uploads.upload_app)
    assert client.put(f"/upload/{token}", content=b"%PDF-new").status_code == 201

    with pytest.raises(ToolError, match="would_replace_files"):
        asyncio.run(
            server.mcp.call_tool(
                "save_assignment_draft",
                {"assignid": ASSIGN_ID, "uploads": [link["upload_id"]]},
            )
        )

    result = asyncio.run(
        server.mcp.call_tool(
            "save_assignment_draft",
            {
                "assignid": ASSIGN_ID,
                "uploads": [link["upload_id"]],
                "replace_existing_files": True,
            },
        )
    )
    assert not getattr(result, "is_error", False), result
    assert result.structured_content["files"] == [
        {"filename": "new.pdf", "filesize": len(b"%PDF-new")}
    ]
    assert fake_moodle.uploads[0]["filename"] == "new.pdf"
    assert fake_moodle.uploads[0]["content"] == b"%PDF-new"


# ---------------------------------------------------------------------------
# Pruning, clear_cache, serve_http, and log safety
# ---------------------------------------------------------------------------


def test_expired_uploaded_files_are_pruned_and_clear_cache_deletes_files(fake_moodle, monkeypatch):
    clock = [3000.0]
    monkeypatch.setattr(uploads.time, "monotonic", lambda: clock[0])
    client = TestClient(uploads.upload_app)

    link1 = uploads.issue(ASSIGN_ID, "expire_me.pdf", base_url=BASE_URL)
    assert client.put(f"/upload/{_token_from_url(link1['upload_url'])}", content=b"old").status_code == 201
    [staged1] = uploads.take([link1["upload_id"]], ASSIGN_ID)
    path1 = staged1.path
    assert path1.exists()

    # Advance past KEEP_AFTER_UPLOAD -> pruning drops grant and deletes file.
    clock[0] += uploads.KEEP_AFTER_UPLOAD + 1.0
    with pytest.raises(MoodleAPIError) as exc:
        uploads.take([link1["upload_id"]], ASSIGN_ID)
    assert exc.value.error_code == "unknown_upload"
    assert not path1.exists()

    # moodle.clear_cache() deletes stored files too.
    link2 = uploads.issue(ASSIGN_ID, "clear_me.pdf", base_url=BASE_URL)
    assert client.put(f"/upload/{_token_from_url(link2['upload_url'])}", content=b"wipe").status_code == 201
    [staged2] = uploads.take([link2["upload_id"]], ASSIGN_ID)
    path2 = staged2.path
    assert path2.exists()

    moodle.clear_cache()
    assert not path2.exists()
    with pytest.raises(MoodleAPIError) as exc:
        uploads.take([link2["upload_id"]], ASSIGN_ID)
    assert exc.value.error_code == "unknown_upload"


def test_serve_http_upload_route_auth_bypass_and_tool_registration(fake_moodle, restore_mcp_tools):
    before_names = [t.name for t in anyio.run(server.mcp.list_tools)]
    assert "request_upload_link" not in before_names

    bearer = "b" * 32
    app = serve_http.build_app(bearer, "moodle-mcp.example.com", 8000)
    app2 = serve_http.build_app(bearer, "moodle-mcp.example.com", 8000)

    tools = anyio.run(server.mcp.list_tools)
    matching = [t for t in tools if t.name == "request_upload_link"]
    assert len(matching) == 1
    ann = matching[0].annotations
    assert ann is not None
    assert ann.read_only_hint is False
    assert ann.destructive_hint is False
    assert ann.idempotent_hint is False
    assert ann.open_world_hint is True

    with TestClient(app) as client:
        # /mcp requires bearer auth.
        assert client.get("/mcp").status_code == 401
        assert client.post("/mcp").status_code == 401

        # /upload/<bad> bypasses bearer auth and reaches upload_app (410).
        bad = client.put("/upload/not-a-real-token", content=b"hi")
        assert bad.status_code == 410
        assert "not-a-real-token" not in bad.text

        # Similar or traversal-like paths still require bearer auth (401).
        assert client.put("/uploadx", content=b"hi").status_code == 401
        assert client.put("/upload", content=b"hi").status_code == 401
        assert client.put("/mcp/../upload", content=b"hi").status_code == 401
        assert client.put("/mcp/..%2Fupload/bad", content=b"hi").status_code == 401

        # End-to-end: request_upload_link (through MCP schema validation) -> PUT without bearer
        # -> save_assignment_draft works even with UPLOAD_DIR_REQUIRED=True and no MOODLE_MCP_UPLOAD_DIR.
        assert submissions.UPLOAD_DIR_REQUIRED is True
        tool_result = asyncio.run(
            server.mcp.call_tool("request_upload_link", {"assignid": ASSIGN_ID, "filename": "作業5.pdf"})
        )
        assert not getattr(tool_result, "is_error", False), tool_result
        link = tool_result.structured_content
        assert link["upload_url"].startswith("https://moodle-mcp.example.com/upload/")
        token = _token_from_url(link["upload_url"])

        put_resp = client.put(f"/upload/{token}", content=b"%PDF-sandbox")
        assert put_resp.status_code == 201
        assert put_resp.json()["upload_id"] == link["upload_id"]

        saved = submissions.save_assignment_draft(ASSIGN_ID, uploads=[link["upload_id"]])
        assert saved["files"] == [{"filename": "作業5.pdf", "filesize": len(b"%PDF-sandbox")}]
        assert fake_moodle.uploads[0]["filename"] == "作業5.pdf"
        assert fake_moodle.uploads[0]["content"] == b"%PDF-sandbox"

    with TestClient(app2) as client2:
        assert client2.get("/mcp").status_code == 401
        assert client2.put("/upload/still-bad", content=b"hi").status_code == 410


def test_unexpected_exception_returns_500_without_leaking_token_and_allows_retry(
    fake_moodle, monkeypatch, caplog
):
    link = uploads.issue(ASSIGN_ID, "hw.pdf", base_url=BASE_URL)
    token = _token_from_url(link["upload_url"])
    real_open = uploads._open_upload_file

    def boom():
        raise RuntimeError(f"disk full for {token}")

    monkeypatch.setattr(uploads, "_open_upload_file", boom)
    client = TestClient(uploads.upload_app)

    with caplog.at_level(logging.ERROR, logger="moodle-mcp"):
        resp = client.put(f"/upload/{token}", content=b"hello")

    assert resp.status_code == 500
    assert resp.json() == {"error": "Upload failed"}
    assert token not in resp.text
    assert token not in caplog.text
    assert any("Upload failed: RuntimeError" in rec.message for rec in caplog.records)

    # Grant was reverted to pending, so retry succeeds once the error clears.
    monkeypatch.setattr(uploads, "_open_upload_file", real_open)
    ok = client.put(f"/upload/{token}", content=b"hello")
    assert ok.status_code == 201


def test_stalled_receiving_grant_is_pruned_after_grace(fake_moodle, monkeypatch):
    link = uploads.issue(ASSIGN_ID, "hw.pdf", base_url=BASE_URL)
    token = _token_from_url(link["upload_url"])
    with uploads._lock:
        grant = uploads._grants[token]
        grant["state"] = "receiving"
        grant["reserved_bytes"] = grant["max_bytes"]
        expires_at = grant["expires_at"]
        uploads._prune(expires_at + uploads.STALLED_GRACE - 1)
        assert token in uploads._grants
        uploads._prune(expires_at + uploads.STALLED_GRACE)
        assert token not in uploads._grants
        assert uploads._used_bytes() == 0
