"""Tests for keeping/removing submission files, emptying the file area, and removing a submission."""

import asyncio
import logging
from urllib.parse import urlsplit

import pytest
from starlette.testclient import TestClient

from fake_submission_moodle import (
    ASSIGN_ID,
    REST_URL,
    FakeFileResponse,
    FakeResponse,
    FakeSubmissionMoodle,
)
from moodle_mcp import api, files, moodle, server, submissions, uploads
from moodle_mcp.moodle import MoodleAPIError

BASE_URL = "https://moodle-mcp.example.com"


def _token_from_url(url: str) -> str:
    path = urlsplit(url).path
    assert path.startswith("/upload/")
    return path[len("/upload/"):]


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
    monkeypatch.setattr(api, "_user_id_cache", None)
    return fake


# ---------------------------------------------------------------------------
# Keep mode: adding files while preserving existing files and subfolders
# ---------------------------------------------------------------------------


def test_keep_mode_adds_file_and_preserves_existing_bytes_and_subfolders(fake_moodle, tmp_path):
    report_bytes = b"%PDF-1.4\x00original-report"
    main_bytes = b"def main():\n    return 42\n"
    notes_bytes = b"new notes\n"

    report_entry = fake_moodle.make_file("report.pdf", report_bytes, "/", mimetype="application/pdf")
    main_entry = fake_moodle.make_file("main.py", main_bytes, "/code/", mimetype="text/x-python")
    fake_moodle.state[ASSIGN_ID]["status"] = "draft"
    fake_moodle.state[ASSIGN_ID]["files"] = [report_entry, main_entry]

    new_file = tmp_path / "notes.txt"
    new_file.write_bytes(notes_bytes)

    result = submissions.save_assignment_draft(
        ASSIGN_ID, files=[str(new_file)], keep_existing_files=True
    )

    # Downloads used the exact fileurls with token in POST body, never in the URL.
    assert len(fake_moodle.downloads) == 2
    assert [d["url"] for d in fake_moodle.downloads] == [
        report_entry["fileurl"],
        main_entry["fileurl"],
    ]
    for dl in fake_moodle.downloads:
        assert dl["data"] == {"token": fake_moodle.token}
        assert dl["params"] is None
        assert dl["allow_redirects"] is False
        assert fake_moodle.token not in dl["url"]

    # All three files were uploaded into the same draft itemid with unchanged bytes and filepaths.
    assert len(fake_moodle.uploads) == 3
    itemid = fake_moodle.saves[0]["plugindata[files_filemanager]"]
    assert fake_moodle.uploads[0]["data"]["itemid"] == "0"
    assert fake_moodle.uploads[1]["data"]["itemid"] == itemid
    assert fake_moodle.uploads[2]["data"]["itemid"] == itemid
    assert [(u["filepath"], u["filename"], u["content"]) for u in fake_moodle.uploads] == [
        ("/", "report.pdf", report_bytes),
        ("/code/", "main.py", main_bytes),
        ("/", "notes.txt", notes_bytes),
    ]

    assert result["files"] == [
        {"filename": "report.pdf", "filesize": len(report_bytes)},
        {"filename": "/code/main.py", "filesize": len(main_bytes)},
        {"filename": "notes.txt", "filesize": len(notes_bytes)},
    ]
    assert "modification time" in result["next_step"].lower()
    assert "teachers" in result["next_step"].lower()


def test_keep_mode_with_uploads_from_upload_link(fake_moodle):
    lib_bytes = b"VALUE = 1\n"
    added_bytes = b"%PDF-1.7 sandbox upload"
    fake_moodle.state[ASSIGN_ID]["status"] = "draft"
    fake_moodle.state[ASSIGN_ID]["files"] = [
        fake_moodle.make_file("lib.py", lib_bytes, "/code/", mimetype="text/x-python")
    ]

    link = uploads.issue(ASSIGN_ID, "added.pdf", base_url=BASE_URL)
    token = _token_from_url(link["upload_url"])
    client = TestClient(uploads.upload_app)
    assert client.put(f"/upload/{token}", content=added_bytes).status_code == 201
    [staged] = uploads.take([link["upload_id"]], ASSIGN_ID)
    stored_path = staged.path
    assert stored_path.exists()

    result = submissions.save_assignment_draft(
        ASSIGN_ID, uploads=[link["upload_id"]], keep_existing_files=True
    )

    assert len(fake_moodle.downloads) == 1
    assert len(fake_moodle.uploads) == 2
    itemid = fake_moodle.saves[0]["plugindata[files_filemanager]"]
    assert fake_moodle.uploads[0]["data"]["itemid"] == "0"
    assert fake_moodle.uploads[1]["data"]["itemid"] == itemid
    assert fake_moodle.uploads[0]["filepath"] == "/code/"
    assert fake_moodle.uploads[0]["content"] == lib_bytes
    assert fake_moodle.uploads[1]["filepath"] == "/"
    assert fake_moodle.uploads[1]["content"] == added_bytes
    assert result["files"] == [
        {"filename": "/code/lib.py", "filesize": len(lib_bytes)},
        {"filename": "added.pdf", "filesize": len(added_bytes)},
    ]
    assert not stored_path.exists()


# ---------------------------------------------------------------------------
# Removing specific files, ambiguous names, missing names
# ---------------------------------------------------------------------------


def test_remove_files_by_name_full_path_ambiguous_and_missing(fake_moodle):
    fake_moodle.state[ASSIGN_ID]["status"] = "draft"
    fake_moodle.state[ASSIGN_ID]["files"] = [
        fake_moodle.make_file("readme.txt", b"readme", "/"),
        fake_moodle.make_file("main.py", b"root-main", "/"),
        fake_moodle.make_file("main.py", b"sub-main", "/code/"),
    ]

    # Unknown name -> file_not_in_submission listing current full paths; nothing written.
    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, remove_files=["nope.pdf"])
    assert exc.value.error_code == "file_not_in_submission"
    assert "/readme.txt" in str(exc.value)
    assert "/main.py" in str(exc.value)
    assert "/code/main.py" in str(exc.value)
    assert fake_moodle.downloads == [] and fake_moodle.uploads == [] and fake_moodle.saves == []

    # Ambiguous plain name when root and subfolder share a name -> ambiguous_filename.
    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, remove_files=["main.py"])
    assert exc.value.error_code == "ambiguous_filename"
    assert "/main.py" in str(exc.value) and "/code/main.py" in str(exc.value)
    assert fake_moodle.downloads == [] and fake_moodle.uploads == [] and fake_moodle.saves == []

    # Remove unique file by plain name.
    res1 = submissions.save_assignment_draft(ASSIGN_ID, remove_files=["readme.txt"])
    assert res1["files"] == [
        {"filename": "main.py", "filesize": len(b"root-main")},
        {"filename": "/code/main.py", "filesize": len(b"sub-main")},
    ]

    # Remove subfolder duplicate by full path.
    res2 = submissions.save_assignment_draft(ASSIGN_ID, remove_files=["/code/main.py"])
    assert res2["files"] == [{"filename": "main.py", "filesize": len(b"root-main")}]

    # Also verify removing root duplicate by full path keeps only subfolder file.
    fake_moodle.state[ASSIGN_ID]["files"] = [
        fake_moodle.make_file("main.py", b"root-main", "/"),
        fake_moodle.make_file("main.py", b"sub-main", "/code/"),
    ]
    res3 = submissions.save_assignment_draft(ASSIGN_ID, remove_files=["/main.py"])
    assert res3["files"] == [{"filename": "/code/main.py", "filesize": len(b"sub-main")}]

    # Removing from an empty file area -> file_not_in_submission.
    fake_moodle.state[ASSIGN_ID]["files"] = []
    fake_moodle.uploads.clear()
    fake_moodle.saves.clear()
    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, remove_files=["main.py"])
    assert exc.value.error_code == "file_not_in_submission"
    assert fake_moodle.uploads == [] and fake_moodle.saves == []


# ---------------------------------------------------------------------------
# Same-name collisions in keep mode & non-keep would_replace_files wording
# ---------------------------------------------------------------------------


def test_keep_mode_same_name_collision_and_non_keep_wording(fake_moodle, tmp_path):
    fake_moodle.set_config(ASSIGN_ID, "file", "maxfilesubmissions", "5")
    fake_moodle.state[ASSIGN_ID]["status"] = "draft"
    fake_moodle.state[ASSIGN_ID]["files"] = [
        fake_moodle.make_file("a.pdf", b"old-a", "/"),
        fake_moodle.make_file("b.pdf", b"keep-b", "/"),
        fake_moodle.make_file("c.py", b"sub-c", "/code/"),
    ]

    new_x = tmp_path / "x.pdf"
    new_x.write_bytes(b"new-x")

    # Non-keep mode offers keep_existing_files first, then replace_existing_files, without old claim.
    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, files=[str(new_x)])
    msg = str(exc.value)
    assert exc.value.error_code == "would_replace_files"
    assert "keep_existing_files" in msg and "replace_existing_files" in msg
    assert msg.index("keep_existing_files") < msg.index("replace_existing_files")
    assert "cannot re-upload" not in msg.lower()
    assert fake_moodle.downloads == [] and fake_moodle.uploads == [] and fake_moodle.saves == []

    # Same-name new file in keep mode refused without replace_existing_files.
    new_a = tmp_path / "a.pdf"
    new_a.write_bytes(b"brand-new-a")
    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, files=[str(new_a)], keep_existing_files=True)
    assert exc.value.error_code == "would_replace_files"
    assert "a.pdf" in str(exc.value)
    assert fake_moodle.downloads == [] and fake_moodle.uploads == [] and fake_moodle.saves == []

    # With replace_existing_files=True, replaces ONLY a.pdf and keeps b.pdf and /code/c.py.
    res = submissions.save_assignment_draft(
        ASSIGN_ID,
        files=[str(new_a)],
        keep_existing_files=True,
        replace_existing_files=True,
    )
    assert len(fake_moodle.downloads) == 2
    assert all("a.pdf" not in d["url"] for d in fake_moodle.downloads)
    assert res["files"] == [
        {"filename": "b.pdf", "filesize": len(b"keep-b")},
        {"filename": "/code/c.py", "filesize": len(b"sub-c")},
        {"filename": "a.pdf", "filesize": len(b"brand-new-a")},
    ]
    stored = {(f["filepath"], f["filename"]): f["content"] for f in fake_moodle.state[ASSIGN_ID]["files"]}
    assert stored == {
        ("/", "b.pdf"): b"keep-b",
        ("/code/", "c.py"): b"sub-c",
        ("/", "a.pdf"): b"brand-new-a",
    }

    # New root c.py does NOT collide with /code/c.py.
    new_c = tmp_path / "c.py"
    new_c.write_bytes(b"root-c")
    res2 = submissions.save_assignment_draft(ASSIGN_ID, files=[str(new_c)], keep_existing_files=True)
    assert {f["filename"] for f in res2["files"]} == {"b.pdf", "/code/c.py", "a.pdf", "c.py"}


# ---------------------------------------------------------------------------
# Emptying the file area (unused itemid, fallback, empty submission refusal)
# ---------------------------------------------------------------------------


def test_remove_all_files_keeps_text_uses_unused_itemid_fallback_and_refuses_empty(fake_moodle, caplog):
    fake_moodle.state[ASSIGN_ID]["status"] = "draft"
    fake_moodle.state[ASSIGN_ID]["files"] = [
        fake_moodle.make_file("a.pdf", b"aaa", "/"),
        fake_moodle.make_file("b.pdf", b"bbb", "/"),
    ]
    fake_moodle.state[ASSIGN_ID]["text"] = "<p>Keep this essay</p>"
    fake_moodle.state[ASSIGN_ID]["text_format"] = 2

    res = submissions.save_assignment_draft(ASSIGN_ID, remove_files=["a.pdf", "b.pdf"])

    assert fake_moodle.unused_itemid_calls == 1
    assert fake_moodle.downloads == [] and fake_moodle.uploads == []
    saved = fake_moodle.saves[0]
    assert saved["plugindata[files_filemanager]"] == str(fake_moodle.next_itemid)
    assert saved["plugindata[onlinetext_editor][text]"] == "<p>Keep this essay</p>"
    assert saved["plugindata[onlinetext_editor][format]"] == "2"
    assert res["files"] == []
    assert res["online_text_words"] == 3
    assert "modification time" not in res["next_step"].lower()

    # Fallback to random draft itemid when core_files_get_unused_draft_itemid fails.
    fake_moodle.state[ASSIGN_ID]["files"] = [fake_moodle.make_file("c.pdf", b"ccc", "/")]
    fake_moodle.unused_itemid_error = {
        "errorcode": "accessexception",
        "message": "Access control exception",
    }
    with caplog.at_level(logging.WARNING, logger="moodle-mcp"):
        res_fb = submissions.save_assignment_draft(ASSIGN_ID, remove_files=["c.pdf"])
    assert fake_moodle.unused_itemid_calls == 2
    sent_id = int(fake_moodle.saves[-1]["plugindata[files_filemanager]"])
    assert 1 <= sent_id <= 999_999_999
    assert "falling back" in caplog.text.lower()
    assert res_fb["files"] == [] and res_fb["online_text_words"] == 3

    # Removing all files with no existing text -> would_empty_submission; nothing sent.
    fake_moodle.unused_itemid_error = None
    fake_moodle.state[ASSIGN_ID]["files"] = [fake_moodle.make_file("only.pdf", b"1", "/")]
    fake_moodle.state[ASSIGN_ID]["text"] = ""
    saves_before = len(fake_moodle.saves)
    unused_before = fake_moodle.unused_itemid_calls

    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, remove_files=["only.pdf"])
    assert exc.value.error_code == "would_empty_submission"
    assert "remove_assignment_submission" in str(exc.value)
    assert len(fake_moodle.saves) == saves_before
    assert fake_moodle.unused_itemid_calls == unused_before

    # Online text disabled with stale text -> also would_empty_submission.
    fake_moodle.state[ASSIGN_ID]["text"] = "<p>Disabled text</p>"
    fake_moodle.set_config(ASSIGN_ID, "onlinetext", "enabled", "0")
    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, remove_files=["only.pdf"])
    assert exc.value.error_code == "would_empty_submission"
    assert len(fake_moodle.saves) == saves_before

    # Removing all files while supplying new online_text succeeds.
    fake_moodle.set_config(ASSIGN_ID, "onlinetext", "enabled", "1")
    fake_moodle.state[ASSIGN_ID]["text"] = ""
    res_new_text = submissions.save_assignment_draft(
        ASSIGN_ID, remove_files=["only.pdf"], online_text="Replacement essay text"
    )
    assert res_new_text["files"] == []
    assert res_new_text["online_text_words"] == 3


# ---------------------------------------------------------------------------
# Limits in keep mode
# ---------------------------------------------------------------------------


def test_keep_mode_counts_kept_files_and_skips_size_extension_checks_on_kept(fake_moodle, tmp_path):
    fake_moodle.set_config(ASSIGN_ID, "file", "maxfilesubmissions", "2")
    fake_moodle.state[ASSIGN_ID]["status"] = "draft"
    fake_moodle.state[ASSIGN_ID]["files"] = [
        fake_moodle.make_file("legacy.zip", b"z" * 500, "/"),
        fake_moodle.make_file("old.pdf", b"p" * 10, "/"),
    ]

    new_pdf = tmp_path / "new.pdf"
    new_pdf.write_bytes(b"small")

    # 2 kept + 1 new > maxfilesubmissions (2) -> too_many_files before any download/upload.
    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, files=[str(new_pdf)], keep_existing_files=True)
    assert exc.value.error_code == "too_many_files"
    assert fake_moodle.downloads == [] and fake_moodle.uploads == [] and fake_moodle.saves == []

    # Tight size and extension limits apply ONLY to new files, not already-accepted kept files.
    fake_moodle.set_config(ASSIGN_ID, "file", "maxfilesubmissions", "3")
    fake_moodle.set_config(ASSIGN_ID, "file", "maxsubmissionsizebytes", "50")
    fake_moodle.set_config(ASSIGN_ID, "file", "filetypeslist", ".pdf")

    bad_new = tmp_path / "bad.txt"
    bad_new.write_bytes(b"hi")
    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, files=[str(bad_new)], keep_existing_files=True)
    assert exc.value.error_code == "invalid_file_type"
    assert fake_moodle.downloads == [] and fake_moodle.uploads == []

    res = submissions.save_assignment_draft(ASSIGN_ID, files=[str(new_pdf)], keep_existing_files=True)
    assert {f["filename"] for f in res["files"]} == {"legacy.zip", "old.pdf", "new.pdf"}


# ---------------------------------------------------------------------------
# Kept-file download failures, >25 MiB, empty (0 B), and 100 MiB memory cap
# ---------------------------------------------------------------------------


def test_kept_file_download_failures_size_limits_empty_and_memory_cap(fake_moodle, tmp_path):
    new_file = tmp_path / "add.pdf"
    new_file.write_bytes(b"new")

    # 1. HTTP 403 on download -> existing_file_unavailable, nothing uploaded or saved.
    fake_moodle.state[ASSIGN_ID]["status"] = "draft"
    fake_moodle.state[ASSIGN_ID]["files"] = [fake_moodle.make_file("secret.pdf", b"secret", "/")]
    fake_moodle.download_override = FakeFileResponse(b"Forbidden", status_code=403, content_type="text/plain")
    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, files=[str(new_file)], keep_existing_files=True)
    assert exc.value.error_code == "existing_file_unavailable"
    assert "secret.pdf" in str(exc.value)
    assert fake_moodle.uploads == [] and fake_moodle.saves == []

    # 2. Size mismatch on download -> existing_file_unavailable, nothing uploaded or saved.
    fake_moodle.download_override = None
    fake_moodle.state[ASSIGN_ID]["files"] = [
        fake_moodle.make_file("truncated.pdf", b"short", "/", filesize=100)
    ]
    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, files=[str(new_file)], keep_existing_files=True)
    assert exc.value.error_code == "existing_file_unavailable"
    assert "truncated.pdf" in str(exc.value)
    assert fake_moodle.uploads == [] and fake_moodle.saves == []

    # 3. Second kept file fails download -> ALL downloads ran first, so ZERO uploads happened.
    fake_moodle.downloads.clear()
    fake_moodle.state[ASSIGN_ID]["files"] = [
        fake_moodle.make_file("first.pdf", b"ok-bytes", "/"),
        fake_moodle.make_file("second.pdf", b"fail-bytes", "/"),
    ]
    def fail_second(rec):
        if rec["url"].endswith("/second.pdf"):
            return FakeFileResponse(b"Forbidden", status_code=403, content_type="text/plain")
        return FakeFileResponse(b"ok-bytes", status_code=200)

    fake_moodle.download_override = fail_second
    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, files=[str(new_file)], keep_existing_files=True)
    assert exc.value.error_code == "existing_file_unavailable"
    assert "second.pdf" in str(exc.value)
    assert len(fake_moodle.downloads) == 2
    assert fake_moodle.uploads == [] and fake_moodle.saves == []

    # 4. Kept file over 25 MiB -> existing_file_unavailable WITHOUT downloading it.
    fake_moodle.download_override = None
    fake_moodle.downloads.clear()
    fake_moodle.state[ASSIGN_ID]["files"] = [
        fake_moodle.make_file("huge.bin", b"", "/", filesize=files.MAX_FILE_BYTES + 1)
    ]
    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, files=[str(new_file)], keep_existing_files=True)
    assert exc.value.error_code == "existing_file_unavailable"
    assert "huge.bin" in str(exc.value)
    assert fake_moodle.downloads == [] and fake_moodle.uploads == [] and fake_moodle.saves == []

    # 5. Kept file with filesize == 0 -> existing_file_unavailable before any network write.
    fake_moodle.state[ASSIGN_ID]["files"] = [
        fake_moodle.make_file("empty.txt", b"", "/", filesize=0)
    ]
    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, files=[str(new_file)], keep_existing_files=True)
    assert exc.value.error_code == "existing_file_unavailable"
    assert "empty.txt" in str(exc.value)
    assert "empty" in str(exc.value).lower()
    assert "remove_files" in str(exc.value)
    assert fake_moodle.downloads == [] and fake_moodle.uploads == [] and fake_moodle.saves == []

    # 6. Total kept files exceeding 100 MiB memory cap -> too_much_to_keep before downloading.
    fake_moodle.set_config(ASSIGN_ID, "file", "maxfilesubmissions", "10")
    chunk_21mib = 21 * 1024 * 1024
    fake_moodle.state[ASSIGN_ID]["files"] = [
        fake_moodle.make_file(f"part{i}.bin", b"", "/", filesize=chunk_21mib)
        for i in range(5)  # 105 MiB total, each <= 25 MiB
    ]
    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, files=[str(new_file)], keep_existing_files=True)
    assert exc.value.error_code == "too_much_to_keep"
    assert "browser" in str(exc.value).lower()
    assert fake_moodle.downloads == [] and fake_moodle.uploads == [] and fake_moodle.saves == []


# ---------------------------------------------------------------------------
# File byte cache enabled & exact metadata passed to files._fetch
# ---------------------------------------------------------------------------


def test_keep_mode_with_file_byte_cache_enabled_passes_exact_metadata(fake_moodle, monkeypatch, tmp_path):
    monkeypatch.setenv(files.FILE_CACHE_MB_ENV, "64")
    seen_metadata: list[dict] = []
    real_fetch = files._fetch

    def spy_fetch(metadata, fileurl):
        seen_metadata.append(dict(metadata))
        return real_fetch(metadata, fileurl)

    monkeypatch.setattr(files, "_fetch", spy_fetch)

    pdf_bytes = b"%PDF-1.4 cached bytes"
    fake_moodle.state[ASSIGN_ID]["status"] = "draft"
    fake_moodle.state[ASSIGN_ID]["files"] = [
        fake_moodle.make_file(
            "cached.pdf",
            pdf_bytes,
            "/",
            timemodified=fake_moodle.now,
            mimetype="application/pdf",
        )
    ]

    f1 = tmp_path / "one.txt"
    f1.write_bytes(b"one")
    res1 = submissions.save_assignment_draft(ASSIGN_ID, files=[str(f1)], keep_existing_files=True)
    assert {f["filename"] for f in res1["files"]} == {"cached.pdf", "one.txt"}
    assert seen_metadata == [
        {
            "filename": "cached.pdf",
            "filesize": len(pdf_bytes),
            "timemodified": fake_moodle.now,
            "mimetype": "application/pdf",
        }
    ]
    assert len(fake_moodle.downloads) == 1

    # Second keep-mode save while cached.pdf has the same size and timemodified hits the byte cache.
    f2 = tmp_path / "two.txt"
    f2.write_bytes(b"two")
    res2 = submissions.save_assignment_draft(ASSIGN_ID, files=[str(f2)], keep_existing_files=True)
    assert {f["filename"] for f in res2["files"]} == {"cached.pdf", "one.txt", "two.txt"}
    # Only one.txt needed a network download; cached.pdf came from the file byte cache.
    assert len(fake_moodle.downloads) == 2
    assert fake_moodle.downloads[1]["url"].endswith("/one.txt")


# ---------------------------------------------------------------------------
# Never save a partial set (second kept upload fails; extra stray file)
# ---------------------------------------------------------------------------


def test_second_kept_upload_failure_never_saves(fake_moodle, tmp_path):
    fake_moodle.state[ASSIGN_ID]["status"] = "draft"
    fake_moodle.state[ASSIGN_ID]["files"] = [
        fake_moodle.make_file("first.pdf", b"first", "/"),
        fake_moodle.make_file("second.pdf", b"second", "/"),
    ]
    new_file = tmp_path / "third.pdf"
    new_file.write_bytes(b"third")

    upload_count = [0]

    def fail_on_second_upload(rec):
        upload_count[0] += 1
        if upload_count[0] == 2:
            return FakeResponse({"error": "Upload failed on second file", "errorcode": "uploaderror"})
        fake_moodle.next_itemid += 1
        return FakeResponse(
            [
                {
                    "component": "user",
                    "contextid": 5,
                    "userid": str(fake_moodle.userid),
                    "filearea": "draft",
                    "filename": rec["filename"],
                    "filepath": rec["filepath"],
                    "itemid": fake_moodle.next_itemid,
                }
            ]
        )

    fake_moodle.upload_override = fail_on_second_upload
    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, files=[str(new_file)], keep_existing_files=True)
    assert exc.value.error_code == "uploaderror"
    assert fake_moodle.saves == []


def test_stray_file_on_readback_raises_save_unverified_and_keeps_upload(fake_moodle):
    fake_moodle.state[ASSIGN_ID]["status"] = "draft"
    fake_moodle.state[ASSIGN_ID]["files"] = [fake_moodle.make_file("kept.pdf", b"kept", "/")]
    fake_moodle.extra_files_on_save = [fake_moodle.make_file("stray.pdf", b"stray", "/")]

    link = uploads.issue(ASSIGN_ID, "new.pdf", base_url=BASE_URL)
    token = _token_from_url(link["upload_url"])
    client = TestClient(uploads.upload_app)
    assert client.put(f"/upload/{token}", content=b"new").status_code == 201
    [staged] = uploads.take([link["upload_id"]], ASSIGN_ID)
    stored_path = staged.path

    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(
            ASSIGN_ID, uploads=[link["upload_id"]], keep_existing_files=True
        )
    assert exc.value.error_code == "save_unverified"
    assert "stray.pdf" in str(exc.value)
    assert "went through" in str(exc.value).lower()
    # Staged upload is NOT discarded when read-back verification fails.
    assert stored_path.exists()


# ---------------------------------------------------------------------------
# moodle.upload_draft_file validation and backwards compatibility
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_filepath",
    [
        "../",
        "/../",
        "/code/../",
        "/code",
        "code/",
        "",
        "/code\n/",
        "/code\x00/",
        "/code\x7f/",
    ],
)
def test_upload_draft_file_rejects_invalid_filepaths(fake_moodle, tmp_path, bad_filepath):
    f = tmp_path / "hw.pdf"
    f.write_bytes(b"pdf")
    with pytest.raises(MoodleAPIError) as exc:
        moodle.upload_draft_file(f, "hw.pdf", filepath=bad_filepath)
    assert exc.value.error_code == "invalid_filepath"
    assert fake_moodle.uploads == []


def test_upload_draft_file_positional_path_and_content_modes(fake_moodle, tmp_path):
    f = tmp_path / "hw.pdf"
    f.write_bytes(b"from-disk")

    rec1 = moodle.upload_draft_file(f, "hw.pdf")
    assert rec1["filename"] == "hw.pdf"
    assert fake_moodle.uploads[0]["data"]["filepath"] == "/"
    assert fake_moodle.uploads[0]["content"] == b"from-disk"

    rec2 = moodle.upload_draft_file(
        filename="main.py",
        itemid=rec1["itemid"],
        content=b"from-bytes",
        filepath="/v1..2/code/",
    )
    assert rec2["filename"] == "main.py"
    assert rec2["filepath"] == "/v1..2/code/"
    assert fake_moodle.uploads[1]["data"]["filepath"] == "/v1..2/code/"
    assert fake_moodle.uploads[1]["content"] == b"from-bytes"

    # Exactly one of path / content must be provided.
    with pytest.raises(ValueError):
        moodle.upload_draft_file(f, "hw.pdf", content=b"both")
    with pytest.raises(ValueError):
        moodle.upload_draft_file(filename="neither.pdf")


# ---------------------------------------------------------------------------
# remove_assignment_submission
# ---------------------------------------------------------------------------


def _seed_removable_draft(fake_moodle):
    fake_moodle.state[ASSIGN_ID]["status"] = "draft"
    fake_moodle.state[ASSIGN_ID]["canedit"] = True
    fake_moodle.state[ASSIGN_ID]["files"] = [
        fake_moodle.make_file("hw5.pdf", b"pdf-bytes", "/"),
        fake_moodle.make_file("main.py", b"print(1)\n", "/code/"),
    ]
    fake_moodle.state[ASSIGN_ID]["text"] = "<p>Four words right here</p>"


def test_remove_submission_preview_confirm_and_cache_drop(fake_moodle):
    _seed_removable_draft(fake_moodle)
    assert api.get_assignment_status(ASSIGN_ID)["submission_status"] == "draft"

    preview = submissions.remove_assignment_submission(ASSIGN_ID)
    assert preview["removed"] is False
    assert preview["status"] == "draft"
    assert preview["confirmation"] is not None
    assert len(preview["confirmation"]) == 12
    assert all(c in "0123456789abcdef" for c in preview["confirmation"])
    assert preview["files"] == [
        {"filename": "hw5.pdf", "filesize": len(b"pdf-bytes")},
        {"filename": "/code/main.py", "filesize": len(b"print(1)\n")},
    ]
    assert preview["online_text_words"] == 4
    assert "2 file" in preview["note"]
    assert "hw5.pdf" in preview["note"] and "/code/main.py" in preview["note"]
    assert "4 word" in preview["note"]
    assert "cannot be undone" in preview["note"].lower()
    assert fake_moodle.removes == []

    done = submissions.remove_assignment_submission(ASSIGN_ID, confirmation=preview["confirmation"])
    assert done["removed"] is True
    assert done["confirmation"] is None
    assert done["status"] == "new"
    assert done["files"] == []
    assert done["online_text_words"] == 0
    assert fake_moodle.removes == [
        {"wstoken": fake_moodle.token, "userid": str(fake_moodle.userid), "assignid": str(ASSIGN_ID)}
    ]
    assert api.get_assignment_status(ASSIGN_ID)["submission_status"] == "new"


def test_remove_submission_submitted_preview_and_nothing_to_remove(fake_moodle):
    _seed_removable_draft(fake_moodle)
    fake_moodle.state[ASSIGN_ID]["status"] = "submitted"

    preview = submissions.remove_assignment_submission(ASSIGN_ID)
    assert preview["removed"] is False
    assert preview["status"] == "submitted"
    assert "handed in" in preview["note"].lower()
    assert "no longer handed in" in preview["note"].lower()
    assert fake_moodle.removes == []

    done = submissions.remove_assignment_submission(ASSIGN_ID, confirmation=preview["confirmation"])
    assert done["removed"] is True and done["status"] == "new"

    # Nothing to remove: status new, status reopened, and no submission -> no write.
    for setup in (
        lambda st: st.update(status="new", files=[], text="", no_submission=False),
        lambda st: st.update(status="reopened", files=[], text="", no_submission=False),
        lambda st: st.update(status="new", files=[], text="", no_submission=True),
    ):
        setup(fake_moodle.state[ASSIGN_ID])
        removes_before = len(fake_moodle.removes)
        res = submissions.remove_assignment_submission(ASSIGN_ID)
        assert res["removed"] is False
        assert res["confirmation"] is None
        assert "nothing to remove" in res["note"].lower()
        assert len(fake_moodle.removes) == removes_before


def test_confirmation_codes_are_separate_per_action_and_detect_changes(fake_moodle):
    _seed_removable_draft(fake_moodle)

    submit_preview = submissions.submit_assignment_for_grading(ASSIGN_ID)
    remove_preview = submissions.remove_assignment_submission(ASSIGN_ID)
    submit_code = submit_preview["confirmation"]
    remove_code = remove_preview["confirmation"]
    assert submit_code is not None and remove_code is not None
    assert submit_code != remove_code

    # A submit preview code can never confirm a removal.
    with pytest.raises(MoodleAPIError) as exc:
        submissions.remove_assignment_submission(ASSIGN_ID, confirmation=submit_code)
    assert exc.value.error_code == "confirmation_mismatch"
    assert fake_moodle.removes == []

    # A remove preview code can never confirm a hand-in.
    with pytest.raises(MoodleAPIError) as exc:
        submissions.submit_assignment_for_grading(ASSIGN_ID, confirmation=remove_code)
    assert exc.value.error_code == "confirmation_mismatch"
    assert fake_moodle.submits == []

    # Wrong code and changed draft both fail with confirmation_mismatch.
    with pytest.raises(MoodleAPIError) as exc:
        submissions.remove_assignment_submission(ASSIGN_ID, confirmation="000000000000")
    assert exc.value.error_code == "confirmation_mismatch"

    # Moving a file into a different subfolder changes the fingerprint even with same name/size/mtime.
    fake_moodle.state[ASSIGN_ID]["files"][0]["filepath"] = "/moved/"
    with pytest.raises(MoodleAPIError) as exc:
        submissions.remove_assignment_submission(ASSIGN_ID, confirmation=remove_code)
    assert exc.value.error_code == "confirmation_mismatch"
    assert fake_moodle.removes == []


def test_remove_submission_errors_canedit_team_warnings_old_moodle_and_unverified(fake_moodle):
    # canedit False -> cannot_edit.
    _seed_removable_draft(fake_moodle)
    fake_moodle.state[ASSIGN_ID]["canedit"] = False
    with pytest.raises(MoodleAPIError) as exc:
        submissions.remove_assignment_submission(ASSIGN_ID)
    assert exc.value.error_code == "cannot_edit"
    assert fake_moodle.removes == []

    # Team assignment: preview warns about group; Moodle not-found explains team limitation & browser.
    fake_moodle.state[ASSIGN_ID]["canedit"] = True
    fake_moodle.assignments[ASSIGN_ID]["teamsubmission"] = 1
    fake_moodle.state[ASSIGN_ID]["team"] = True
    moodle.forget(moodle.APIFunction.mod_assign_get_assignments)

    team_preview = submissions.remove_assignment_submission(ASSIGN_ID)
    assert "group" in team_preview["note"].lower()
    assert "refuse" in team_preview["note"].lower()
    with pytest.raises(MoodleAPIError) as exc:
        submissions.remove_assignment_submission(ASSIGN_ID, confirmation=team_preview["confirmation"])
    assert exc.value.error_code == "remove_failed"
    assert "team" in str(exc.value).lower()
    assert "browser" in str(exc.value).lower()

    # Non-team assignment returning status: false with warnings -> remove_failed.
    fake_moodle.assignments[ASSIGN_ID]["teamsubmission"] = 0
    fake_moodle.state[ASSIGN_ID]["team"] = False
    moodle.forget(moodle.APIFunction.mod_assign_get_assignments)
    preview = submissions.remove_assignment_submission(ASSIGN_ID)
    fake_moodle.remove_warnings = [
        {"warningcode": "cannotremove", "message": "Submission is locked by grading"}
    ]
    with pytest.raises(MoodleAPIError) as exc:
        submissions.remove_assignment_submission(ASSIGN_ID, confirmation=preview["confirmation"])
    assert exc.value.error_code == "remove_failed"
    assert "Submission is locked by grading" in str(exc.value)

    # Older Moodle / unknown function error gets a helpful hint.
    fake_moodle.remove_warnings = None
    fake_moodle.remove_override = FakeResponse(
        {
            "errorcode": "invalidrecord",
            "message": "Can not find data record in database table external_functions.",
        }
    )
    with pytest.raises(MoodleAPIError) as exc:
        submissions.remove_assignment_submission(ASSIGN_ID, confirmation=preview["confirmation"])
    assert exc.value.error_code == "invalidrecord"
    assert "too old" in str(exc.value).lower() or "not allow" in str(exc.value).lower()

    # Content still present after remove -> remove_unverified.
    fake_moodle.remove_override = None
    fake_moodle.keep_content_on_remove = True
    with pytest.raises(MoodleAPIError) as exc:
        submissions.remove_assignment_submission(ASSIGN_ID, confirmation=preview["confirmation"])
    assert exc.value.error_code == "remove_unverified"
    assert "went through" in str(exc.value).lower()


# ---------------------------------------------------------------------------
# MCP server registration and schema validation
# ---------------------------------------------------------------------------


def test_remove_tool_annotations_and_mcp_call_tool_schemas(fake_moodle, tmp_path):
    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    assert "remove_assignment_submission" in tools
    ann = tools["remove_assignment_submission"].annotations
    assert ann is not None
    assert ann.read_only_hint is False
    assert ann.destructive_hint is True
    assert ann.idempotent_hint is False
    assert ann.open_world_hint is True

    fake_moodle.state[ASSIGN_ID]["status"] = "draft"
    fake_moodle.state[ASSIGN_ID]["files"] = [
        fake_moodle.make_file("a.pdf", b"aaa", "/"),
        fake_moodle.make_file("b.py", b"bbb", "/code/"),
    ]
    fake_moodle.state[ASSIGN_ID]["text"] = "<p>Some text</p>"

    c_file = tmp_path / "c.txt"
    c_file.write_bytes(b"ccc")

    def call(name, arguments):
        result = asyncio.run(server.mcp.call_tool(name, arguments))
        assert not getattr(result, "is_error", False), result
        return result.structured_content

    kept = call(
        "save_assignment_draft",
        {"assignid": ASSIGN_ID, "files": [str(c_file)], "keep_existing_files": True},
    )
    assert kept["files"] == [
        {"filename": "a.pdf", "filesize": 3},
        {"filename": "/code/b.py", "filesize": 3},
        {"filename": "c.txt", "filesize": 3},
    ]

    trimmed = call(
        "save_assignment_draft",
        {"assignid": ASSIGN_ID, "remove_files": ["/code/b.py"]},
    )
    assert trimmed["files"] == [
        {"filename": "a.pdf", "filesize": 3},
        {"filename": "c.txt", "filesize": 3},
    ]

    preview = call("remove_assignment_submission", {"assignid": ASSIGN_ID})
    assert preview["removed"] is False
    assert preview["confirmation"] is not None and len(preview["confirmation"]) == 12
    assert preview["files"] == [
        {"filename": "a.pdf", "filesize": 3},
        {"filename": "c.txt", "filesize": 3},
    ]

    removed = call(
        "remove_assignment_submission",
        {"assignid": ASSIGN_ID, "confirmation": preview["confirmation"]},
    )
    assert removed["removed"] is True
    assert removed["confirmation"] is None
    assert removed["status"] == "new"
    assert removed["files"] == []
    assert removed["online_text_words"] == 0
