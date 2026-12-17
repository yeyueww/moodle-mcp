"""Tests for assignment submission write tools (save_assignment_draft, submit_assignment_for_grading)."""

import asyncio
import copy
import json
import time

import pytest
import requests

from moodle_mcp import api, autologin, moodle, serve_http, server, submissions
from moodle_mcp.moodle import APIFunction, MoodleAPIError

SITE = "https://moodle.example"
REST_URL = f"{SITE}/webservice/rest/server.php"
UPLOAD_URL = f"{SITE}/webservice/upload.php"
ASSIGN_ID = 501


class FakeResponse:
    def __init__(self, body=None, *, status_code: int = 200, raw_text: str | None = None,
                 content_type: str = "application/json"):
        self._body = body
        self.status_code = status_code
        self._raw_text = raw_text
        self.headers = {"Content-Type": content_type}
        if raw_text is not None:
            self.text = raw_text
        else:
            self.text = json.dumps(body)
        self.content = self.text.encode("utf-8")

    def json(self):
        if self._raw_text is not None:
            return json.loads(self._raw_text)
        return copy.deepcopy(self._body)


class FakeSubmissionMoodle:
    """In-memory Moodle fake modelling upload.php and mod_assign_* submission endpoints."""

    def __init__(self):
        self.now = int(time.time())
        self.token = "secret-token-123"
        self.next_itemid = 1000
        self.drafts: dict[int, list[dict]] = {}
        self.calls: list[dict] = []
        self.uploads: list[dict] = []
        self.saves: list[dict] = []
        self.submits: list[dict] = []
        self.filename_cleaner = lambda name: name
        self.upload_override = None
        self.save_warnings: list[dict] = []
        self.submit_warnings: list[dict] = []
        self.drop_files_on_save = False

        self.assignments: dict[int, dict] = {
            ASSIGN_ID: {
                "id": ASSIGN_ID,
                "cmid": 9001,
                "name": "HW5 &amp; Report",
                "duedate": self.now + 86400,
                "cutoffdate": self.now + 2 * 86400,
                "submissiondrafts": 1,
                "requiresubmissionstatement": 0,
                "teamsubmission": 0,
                "requireallteammemberssubmit": 0,
                "configs": [
                    {"plugin": "file", "subtype": "assignsubmission", "name": "enabled", "value": "1"},
                    {"plugin": "file", "subtype": "assignsubmission", "name": "maxfilesubmissions", "value": "3"},
                    {"plugin": "file", "subtype": "assignsubmission", "name": "maxsubmissionsizebytes", "value": "1048576"},
                    {"plugin": "file", "subtype": "assignsubmission", "name": "filetypeslist", "value": ""},
                    {"plugin": "onlinetext", "subtype": "assignsubmission", "name": "enabled", "value": "1"},
                    {"plugin": "onlinetext", "subtype": "assignsubmission", "name": "wordlimitenabled", "value": "0"},
                    {"plugin": "onlinetext", "subtype": "assignsubmission", "name": "wordlimit", "value": "0"},
                    # Feedback plugin with same plugin name, different subtype (must be ignored).
                    {"plugin": "file", "subtype": "assignfeedback", "name": "enabled", "value": "0"},
                ],
            }
        }
        self.state: dict[int, dict] = {
            ASSIGN_ID: {
                "id": 7001,
                "status": "new",
                "timemodified": self.now - 3600,
                "canedit": True,
                "cansubmit": True,
                "locked": False,
                "submissionsenabled": True,
                "extensionduedate": None,
                "late": False,
                "team": False,
                "files": [],
                "text": "",
                "text_format": 1,
                "onlinetext_embedded_files": [],
            }
        }

    def set_config(self, assignid: int, plugin: str, name: str, value: str) -> None:
        configs = self.assignments[assignid]["configs"]
        for cfg in configs:
            if cfg["subtype"] == "assignsubmission" and cfg["plugin"] == plugin and cfg["name"] == name:
                cfg["value"] = str(value)
                moodle.forget(APIFunction.mod_assign_get_assignments)
                return
        configs.append({"plugin": plugin, "subtype": "assignsubmission", "name": name, "value": str(value)})
        moodle.forget(APIFunction.mod_assign_get_assignments)

    def _onlinetext_enabled(self, assign: dict) -> bool:
        return any(
            c["subtype"] == "assignsubmission" and c["plugin"] == "onlinetext"
            and c["name"] == "enabled" and str(c["value"]) == "1"
            for c in assign.get("configs") or []
        )

    def post(self, url, params=None, data=None, files=None, timeout=None, allow_redirects=True):
        if url == UPLOAD_URL:
            file_field = (files or {}).get("file_1")
            fname, content = "", b""
            if file_field is not None:
                fname, fh = file_field
                content = fh.read()
            rec = {
                "url": url,
                "params": params,
                "data": dict(data or {}),
                "filename": fname,
                "size": len(content),
                "content": content,
                "allow_redirects": allow_redirects,
            }
            self.calls.append(rec)
            self.uploads.append(rec)
            if self.upload_override is not None:
                return self.upload_override(rec) if callable(self.upload_override) else self.upload_override
            if (data or {}).get("token") != self.token:
                return FakeResponse({"error": "Invalid token", "errorcode": "invalidtoken"})
            itemid = int((data or {}).get("itemid") or 0)
            if itemid == 0:
                self.next_itemid += 1
                itemid = self.next_itemid
            clean_name = self.filename_cleaner(fname)
            self.drafts.setdefault(itemid, []).append(
                {
                    "filename": clean_name,
                    "filepath": "/",
                    "filesize": len(content),
                    "fileurl": f"{SITE}/webservice/pluginfile.php/1/assignsubmission_file/submission_files/1/{clean_name}",
                    "timemodified": self.now,
                    "mimetype": "application/octet-stream",
                }
            )
            return FakeResponse(
                [
                    {
                        "component": "user",
                        "contextid": 5,
                        "userid": "42",
                        "filearea": "draft",
                        "filename": clean_name,
                        "filepath": "/",
                        "itemid": itemid,
                    }
                ]
            )

        assert url == REST_URL, f"unexpected URL {url}"
        wsfunction = (params or {}).get("wsfunction")
        self.calls.append(
            {
                "url": url,
                "params": dict(params or {}),
                "data": dict(data or {}),
                "wsfunction": wsfunction,
                "allow_redirects": allow_redirects,
            }
        )
        if (data or {}).get("wstoken") != self.token:
            return FakeResponse({"errorcode": "invalidtoken", "message": "Invalid token"})

        if wsfunction == APIFunction.mod_assign_get_assignments.value:
            return FakeResponse(
                {
                    "courses": [
                        {
                            "id": 100,
                            "fullname": "CS101 Intro &amp; Practice",
                            "assignments": list(self.assignments.values()),
                        }
                    ]
                }
            )

        if wsfunction == APIFunction.mod_assign_get_submission_status.value:
            aid = int(data["assignid"])
            st = self.state[aid]
            sub_obj = {
                "id": st["id"],
                "status": st["status"],
                "timemodified": st["timemodified"],
                "plugins": [
                    {
                        "type": "file",
                        "name": "File submissions",
                        "fileareas": [{"area": "submission_files", "files": list(st["files"])}],
                    },
                    {
                        "type": "onlinetext",
                        "name": "Online text",
                        "fileareas": [
                            {"area": "submissions_onlinetext", "files": list(st["onlinetext_embedded_files"])}
                        ],
                        "editorfields": [
                            {
                                "name": "onlinetext",
                                "description": "Online text",
                                "text": st["text"],
                                "format": st["text_format"],
                            }
                        ],
                    },
                ],
            }
            lastattempt = {
                "canedit": st["canedit"],
                "cansubmit": st["cansubmit"],
                "locked": st["locked"],
                "submissionsenabled": st["submissionsenabled"],
                "extensionduedate": st["extensionduedate"],
                "late": st["late"],
                "gradingstatus": "notgraded",
            }
            if st["team"]:
                lastattempt["teamsubmission"] = sub_obj
            else:
                lastattempt["submission"] = sub_obj
            return FakeResponse({"lastattempt": lastattempt})

        if wsfunction == APIFunction.mod_assign_save_submission.value:
            self.saves.append(dict(data or {}))
            if self.save_warnings:
                return FakeResponse(list(self.save_warnings))
            aid = int(data["assignmentid"])
            assign = self.assignments[aid]
            st = self.state[aid]
            if "plugindata[files_filemanager]" in data:
                itemid = int(data["plugindata[files_filemanager]"])
                if not self.drop_files_on_save:
                    st["files"] = copy.deepcopy(self.drafts.get(itemid, []))
            if "plugindata[onlinetext_editor][text]" in data:
                st["text"] = data["plugindata[onlinetext_editor][text]"]
                st["text_format"] = int(data.get("plugindata[onlinetext_editor][format]", 1))
            elif self._onlinetext_enabled(assign):
                # Real Moodle clears online text when the editor fields are omitted on a save.
                st["text"] = ""
            st["timemodified"] += 10
            st["status"] = "draft" if assign.get("submissiondrafts") else "submitted"
            return FakeResponse([])

        if wsfunction == APIFunction.mod_assign_submit_for_grading.value:
            self.submits.append(dict(data or {}))
            if self.submit_warnings:
                return FakeResponse(list(self.submit_warnings))
            aid = int(data["assignmentid"])
            assign = self.assignments[aid]
            st = self.state[aid]
            st["timemodified"] += 10
            if assign.get("teamsubmission") and assign.get("requireallteammemberssubmit"):
                st["status"] = "draft"
            else:
                st["status"] = "submitted"
                st["cansubmit"] = False
            return FakeResponse([])

        raise AssertionError(f"Unhandled Moodle function: {wsfunction}")


@pytest.fixture
def fake_moodle(monkeypatch):
    fake = FakeSubmissionMoodle()
    monkeypatch.setattr(moodle, "MOODLE_URL", REST_URL)
    monkeypatch.setattr(moodle, "get_token", lambda: fake.token)
    monkeypatch.setattr(moodle.requests, "post", fake.post)
    monkeypatch.delenv(submissions.UPLOAD_DIR_ENV, raising=False)
    monkeypatch.setattr(api, "to_json_file", lambda *a, **k: None)
    return fake


# ---------------------------------------------------------------------------
# save_assignment_draft: happy paths
# ---------------------------------------------------------------------------


def test_save_draft_uploads_files_and_reads_back(fake_moodle, tmp_path):
    f1 = tmp_path / "report.pdf"
    f2 = tmp_path / "code.py"
    f1.write_bytes(b"%PDF-1.4 hello")
    f2.write_bytes(b"print('hi')\n")

    result = submissions.save_assignment_draft(ASSIGN_ID, files=[str(f1), str(f2)])

    assert len(fake_moodle.uploads) == 2
    assert fake_moodle.uploads[0]["data"]["itemid"] == "0"
    assert fake_moodle.uploads[0]["data"]["filearea"] == "draft"
    assert fake_moodle.uploads[0]["data"]["token"] == fake_moodle.token
    assert fake_moodle.uploads[0]["params"] is None
    assert fake_moodle.uploads[0]["allow_redirects"] is False
    # Second upload reuses the itemid returned by the first upload.
    itemid = fake_moodle.saves[0]["plugindata[files_filemanager]"]
    assert fake_moodle.uploads[1]["data"]["itemid"] == itemid

    assert result["assignment"] == "HW5 & Report"
    assert result["course"] == "CS101 Intro & Practice"
    assert result["status"] == "draft"
    assert result["handed_in"] is False
    assert result["files"] == [
        {"filename": "report.pdf", "filesize": len(b"%PDF-1.4 hello")},
        {"filename": "code.py", "filesize": len(b"print('hi')\n")},
    ]
    assert result["online_text_words"] == 0
    assert "draft" in result["next_step"].lower()
    assert "submit_assignment_for_grading" in result["next_step"]


def test_save_draft_files_only_sends_an_empty_editor_when_there_is_no_text(fake_moodle, tmp_path):
    # Moodle runs the online text plugin's save() on every save; leaving its editor out makes PHP
    # read a missing property, so an empty editor is sent instead.
    f1 = tmp_path / "hw.pdf"
    f1.write_bytes(b"pdf")

    submissions.save_assignment_draft(ASSIGN_ID, files=[str(f1)])

    saved = fake_moodle.saves[0]
    assert saved["plugindata[onlinetext_editor][text]"] == ""
    assert saved["plugindata[onlinetext_editor][itemid]"] == "0"


def test_save_draft_files_only_sends_no_editor_when_online_text_is_off(fake_moodle, tmp_path):
    fake_moodle.set_config(ASSIGN_ID, "onlinetext", "enabled", "0")
    f1 = tmp_path / "hw.pdf"
    f1.write_bytes(b"pdf")

    submissions.save_assignment_draft(ASSIGN_ID, files=[str(f1)])

    assert not any(k.startswith("plugindata[onlinetext_editor]") for k in fake_moodle.saves[0])


def test_save_draft_verifies_against_cleaned_filename_from_upload_php(fake_moodle, tmp_path):
    f1 = tmp_path / "hw 5 (final).pdf"
    f1.write_bytes(b"pdf-bytes")
    fake_moodle.filename_cleaner = lambda name: name.replace(" ", "_")

    result = submissions.save_assignment_draft(ASSIGN_ID, files=[str(f1)])
    assert [f["filename"] for f in result["files"]] == ["hw_5_(final).pdf"]


def test_save_draft_online_text_only_formats_plain_text_and_keeps_files(fake_moodle):
    fake_moodle.state[ASSIGN_ID]["files"] = [
        {"filename": "existing.pdf", "filepath": "/", "filesize": 42, "timemodified": fake_moodle.now}
    ]
    fake_moodle.state[ASSIGN_ID]["status"] = "draft"

    result = submissions.save_assignment_draft(
        ASSIGN_ID,
        online_text="Line 1 with a < b & c > d\nLine 2\n\nSecond paragraph",
    )

    assert len(fake_moodle.uploads) == 0
    assert len(fake_moodle.saves) == 1
    saved = fake_moodle.saves[0]
    assert "plugindata[files_filemanager]" not in saved
    assert saved["plugindata[onlinetext_editor][format]"] == "1"
    assert saved["plugindata[onlinetext_editor][itemid]"] == "0"
    assert saved["plugindata[onlinetext_editor][text]"] == (
        "<p>Line 1 with a &lt; b &amp; c &gt; d<br>Line 2</p><p>Second paragraph</p>"
    )
    assert result["files"] == [{"filename": "existing.pdf", "filesize": 42}]
    assert result["online_text_words"] == 14
    assert result["status"] == "draft"
    assert result["handed_in"] is False


def test_save_draft_online_text_preserves_existing_html(fake_moodle):
    html_body = "<p>Already <strong>HTML</strong></p>"
    result = submissions.save_assignment_draft(ASSIGN_ID, online_text=html_body, online_text_is_html=True)

    assert fake_moodle.saves[0]["plugindata[onlinetext_editor][text]"] == html_body
    assert fake_moodle.saves[0]["plugindata[onlinetext_editor][itemid]"] == "0"
    assert result["online_text_words"] == 2


def test_save_draft_online_text_keeps_code_with_angle_brackets(fake_moodle):
    # Plain text is never sniffed for tags: C++ includes and templates look like HTML but are not.
    code = "#include <iostream>\nvector<int> v;\n\nif (a<b and c>d) {}"
    result = submissions.save_assignment_draft(ASSIGN_ID, online_text=code)

    sent = fake_moodle.saves[0]["plugindata[onlinetext_editor][text]"]
    assert sent == ("<p>#include &lt;iostream&gt;<br>vector&lt;int&gt; v;</p>"
                    "<p>if (a&lt;b and c&gt;d) {}</p>")
    assert result["online_text_words"] == 9


def test_save_draft_files_only_resends_existing_online_text(fake_moodle, tmp_path):
    fake_moodle.state[ASSIGN_ID]["text"] = "<p>Keep this text</p>"
    fake_moodle.state[ASSIGN_ID]["text_format"] = 2
    f1 = tmp_path / "hw.pdf"
    f1.write_bytes(b"pdf")

    result = submissions.save_assignment_draft(ASSIGN_ID, files=[str(f1)])

    saved = fake_moodle.saves[0]
    assert saved["plugindata[onlinetext_editor][text]"] == "<p>Keep this text</p>"
    assert saved["plugindata[onlinetext_editor][format]"] == "2"
    assert saved["plugindata[onlinetext_editor][itemid]"] == "0"
    assert result["online_text_words"] == 3
    assert [f["filename"] for f in result["files"]] == ["hw.pdf"]


def test_save_draft_files_only_refuses_when_existing_text_has_pluginfile(fake_moodle, tmp_path):
    fake_moodle.state[ASSIGN_ID]["text"] = (
        '<p>Diagram: <img src="https://moodle.example/webservice/pluginfile.php/1/img.png"></p>'
    )
    f1 = tmp_path / "hw.pdf"
    f1.write_bytes(b"pdf")

    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, files=[str(f1)])
    assert exc.value.error_code == "would_change_text"
    assert fake_moodle.uploads == [] and fake_moodle.saves == []


def test_onlinetext_plugin_filearea_is_not_treated_as_submission_files(fake_moodle, tmp_path):
    fake_moodle.state[ASSIGN_ID]["onlinetext_embedded_files"] = [
        {"filename": "inline.png", "filepath": "/", "filesize": 123, "timemodified": fake_moodle.now}
    ]
    f1 = tmp_path / "hw.pdf"
    f1.write_bytes(b"pdf")

    # Should NOT trigger would_replace_files because inline.png belongs to onlinetext, not file.
    result = submissions.save_assignment_draft(ASSIGN_ID, files=[str(f1)])
    assert [f["filename"] for f in result["files"]] == ["hw.pdf"]


def test_save_draft_no_draft_stage_allowed_hands_in_immediately(fake_moodle, tmp_path):
    fake_moodle.assignments[ASSIGN_ID]["submissiondrafts"] = 0
    f1 = tmp_path / "hw.pdf"
    f1.write_bytes(b"pdf")

    result = submissions.save_assignment_draft(
        ASSIGN_ID, files=[str(f1)], allow_immediate_submission=True
    )
    assert result["status"] == "submitted"
    assert result["handed_in"] is True
    assert "already handed in" in result["next_step"].lower()


# ---------------------------------------------------------------------------
# save_assignment_draft: refusals (nothing uploaded or saved)
# ---------------------------------------------------------------------------


def test_refuses_nothing_to_save(fake_moodle):
    for kwargs in ({}, {"files": [], "online_text": "   "}):
        with pytest.raises(MoodleAPIError) as exc:
            submissions.save_assignment_draft(ASSIGN_ID, **kwargs)
        assert exc.value.error_code == "nothing_to_save"
    assert fake_moodle.uploads == [] and fake_moodle.saves == []


def test_refuses_unknown_assignment(fake_moodle):
    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(99999, online_text="hi")
    assert exc.value.error_code == "assignment_not_found"
    assert fake_moodle.uploads == [] and fake_moodle.saves == []


def test_refuses_cannot_edit(fake_moodle):
    fake_moodle.state[ASSIGN_ID]["canedit"] = False
    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, online_text="hi")
    assert exc.value.error_code == "cannot_edit"
    assert fake_moodle.uploads == [] and fake_moodle.saves == []


def test_refuses_disabled_plugins(fake_moodle, tmp_path):
    f1 = tmp_path / "hw.pdf"
    f1.write_bytes(b"pdf")

    fake_moodle.set_config(ASSIGN_ID, "file", "enabled", "0")
    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, files=[str(f1)])
    assert exc.value.error_code == "files_not_enabled"

    fake_moodle.set_config(ASSIGN_ID, "onlinetext", "enabled", "0")
    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, online_text="hi")
    assert exc.value.error_code == "onlinetext_not_enabled"
    assert fake_moodle.uploads == [] and fake_moodle.saves == []


def test_refuses_no_draft_stage_without_flag(fake_moodle, tmp_path):
    fake_moodle.assignments[ASSIGN_ID]["submissiondrafts"] = 0
    f1 = tmp_path / "hw.pdf"
    f1.write_bytes(b"pdf")

    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, files=[str(f1)])
    assert exc.value.error_code == "no_draft_stage"
    assert "allow_immediate_submission" in str(exc.value)
    assert fake_moodle.uploads == [] and fake_moodle.saves == []


def test_no_draft_stage_refusal_shows_the_submission_statement(fake_moodle, tmp_path):
    assign = fake_moodle.assignments[ASSIGN_ID]
    assign.update(submissiondrafts=0, requiresubmissionstatement=1,
                  submissionstatement="<p>This is <b>my own</b> work.</p>")
    f1 = tmp_path / "hw.pdf"
    f1.write_bytes(b"pdf")

    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, files=[str(f1)])
    assert exc.value.error_code == "no_draft_stage"
    assert "This is my own work." in str(exc.value)
    assert fake_moodle.uploads == [] and fake_moodle.saves == []


def test_refuses_relative_missing_directory_and_duplicate_paths(fake_moodle, tmp_path):
    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, files=["relative/hw.pdf"])
    assert exc.value.error_code == "invalid_path"

    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, files=[str(tmp_path / "missing.pdf")])
    assert exc.value.error_code == "file_not_found"

    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, files=[str(tmp_path)])
    assert exc.value.error_code == "invalid_file"

    d1, d2 = tmp_path / "a", tmp_path / "b"
    d1.mkdir()
    d2.mkdir()
    (d1 / "dup.pdf").write_bytes(b"1")
    (d2 / "dup.pdf").write_bytes(b"2")
    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, files=[str(d1 / "dup.pdf"), str(d2 / "dup.pdf")])
    assert exc.value.error_code == "duplicate_filename"
    assert fake_moodle.uploads == [] and fake_moodle.saves == []


def test_upload_dir_enforced_including_symlinks_and_http_requirement(fake_moodle, monkeypatch, tmp_path):
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    ok_file = allowed / "ok.pdf"
    secret = outside / "secret.pdf"
    ok_file.write_bytes(b"ok")
    secret.write_bytes(b"secret")
    link = allowed / "escape.pdf"
    link.symlink_to(secret)

    # HTTP mode without MOODLE_MCP_UPLOAD_DIR refuses uploads.
    monkeypatch.setattr(submissions, "UPLOAD_DIR_REQUIRED", True)
    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, files=[str(ok_file)])
    assert exc.value.error_code == "uploads_disabled"
    assert "MOODLE_MCP_UPLOAD_DIR" in str(exc.value)
    assert fake_moodle.uploads == [] and fake_moodle.saves == []

    # With MOODLE_MCP_UPLOAD_DIR set, direct outside path and symlink escape are refused.
    monkeypatch.setenv(submissions.UPLOAD_DIR_ENV, str(allowed))
    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, files=[str(secret)])
    assert exc.value.error_code == "path_outside_upload_dir"

    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, files=[str(link)])
    assert exc.value.error_code == "path_outside_upload_dir"
    assert fake_moodle.uploads == [] and fake_moodle.saves == []

    # Inside the allowed directory succeeds.
    result = submissions.save_assignment_draft(ASSIGN_ID, files=[str(ok_file)])
    assert [f["filename"] for f in result["files"]] == ["ok.pdf"]


def test_refuses_too_many_files_too_big_and_wrong_extension(fake_moodle, tmp_path):
    fake_moodle.set_config(ASSIGN_ID, "file", "maxfilesubmissions", "1")
    f1 = tmp_path / "a.pdf"
    f2 = tmp_path / "b.pdf"
    f1.write_bytes(b"a")
    f2.write_bytes(b"b")
    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, files=[str(f1), str(f2)])
    assert exc.value.error_code == "too_many_files"

    fake_moodle.set_config(ASSIGN_ID, "file", "maxfilesubmissions", "3")
    fake_moodle.set_config(ASSIGN_ID, "file", "maxsubmissionsizebytes", "5")
    big = tmp_path / "big.pdf"
    big.write_bytes(b"123456")
    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, files=[str(big)])
    assert exc.value.error_code == "file_too_large"

    fake_moodle.set_config(ASSIGN_ID, "file", "maxsubmissionsizebytes", "1048576")
    fake_moodle.set_config(ASSIGN_ID, "file", "filetypeslist", ".pdf, .docx")
    wrong = tmp_path / "notes.txt"
    wrong.write_bytes(b"hi")
    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, files=[str(wrong)])
    assert exc.value.error_code == "invalid_file_type"
    assert ".pdf" in str(exc.value) and ".docx" in str(exc.value)
    assert fake_moodle.uploads == [] and fake_moodle.saves == []

    # Group name in filetypeslist skips local check (Moodle checks server-side).
    fake_moodle.set_config(ASSIGN_ID, "file", "filetypeslist", "document, .pdf")
    res = submissions.save_assignment_draft(ASSIGN_ID, files=[str(wrong)])
    assert [f["filename"] for f in res["files"]] == ["notes.txt"]


def test_refuses_word_limit_exceeded(fake_moodle):
    fake_moodle.set_config(ASSIGN_ID, "onlinetext", "wordlimitenabled", "1")
    fake_moodle.set_config(ASSIGN_ID, "onlinetext", "wordlimit", "3")
    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, online_text="one two three four")
    assert exc.value.error_code == "word_limit_exceeded"
    assert fake_moodle.uploads == [] and fake_moodle.saves == []


def test_refuses_existing_files_without_replace_flag(fake_moodle, tmp_path):
    fake_moodle.state[ASSIGN_ID]["files"] = [
        {"filename": "old1.pdf", "filepath": "/", "filesize": 10, "timemodified": fake_moodle.now},
        {"filename": "old2.pdf", "filepath": "/", "filesize": 20, "timemodified": fake_moodle.now},
    ]
    new_file = tmp_path / "new.pdf"
    new_file.write_bytes(b"new")

    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, files=[str(new_file)])
    assert exc.value.error_code == "would_replace_files"
    assert "old1.pdf" in str(exc.value) and "old2.pdf" in str(exc.value)
    assert fake_moodle.uploads == [] and fake_moodle.saves == []

    result = submissions.save_assignment_draft(
        ASSIGN_ID, files=[str(new_file)], replace_existing_files=True
    )
    assert [f["filename"] for f in result["files"]] == ["new.pdf"]


# ---------------------------------------------------------------------------
# save warnings, unverified read-back, and upload.php edge cases
# ---------------------------------------------------------------------------


def test_save_warnings_raise_save_failed(fake_moodle, tmp_path):
    fake_moodle.save_warnings = [
        {"item": "assignment", "itemid": ASSIGN_ID, "warningcode": "couldnotsavesubmission",
         "message": "Submissions are closed"}
    ]
    f1 = tmp_path / "hw.pdf"
    f1.write_bytes(b"pdf")

    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, files=[str(f1)])
    assert exc.value.error_code == "save_failed"
    assert "Submissions are closed" in str(exc.value)


def test_missing_file_on_readback_raises_save_unverified(fake_moodle, tmp_path):
    fake_moodle.drop_files_on_save = True
    f1 = tmp_path / "hw.pdf"
    f1.write_bytes(b"pdf")

    with pytest.raises(MoodleAPIError) as exc:
        submissions.save_assignment_draft(ASSIGN_ID, files=[str(f1)])
    assert exc.value.error_code == "save_unverified"
    assert "hw.pdf" in str(exc.value)
    assert "went through" in str(exc.value).lower()


def test_upload_php_errors_permissions_hint_and_autologin_retry(fake_moodle, monkeypatch, tmp_path):
    f1 = tmp_path / "hw.pdf"
    f1.write_bytes(b"pdf")

    # Top-level error dict with upload permissions mentions web service hint.
    fake_moodle.upload_override = FakeResponse(
        {"error": "You do not have permission to upload files", "errorcode": "nopermissions"}
    )
    with pytest.raises(MoodleAPIError) as exc:
        moodle.upload_draft_file(f1, "hw.pdf")
    assert exc.value.error_code == "nopermissions"
    assert "allow file uploads" in str(exc.value)

    # Per-entry error inside the JSON list response.
    fake_moodle.upload_override = FakeResponse(
        [{"error": "The file exceeds the maximum size", "errortype": "fileoversized"}]
    )
    with pytest.raises(MoodleAPIError) as exc:
        moodle.upload_draft_file(f1, "hw.pdf")
    assert exc.value.error_code == "fileoversized"

    # Non-200 HTTP status and non-JSON body.
    fake_moodle.upload_override = FakeResponse(status_code=500, raw_text="Internal Error", content_type="text/plain")
    with pytest.raises(MoodleAPIError) as exc:
        moodle.upload_draft_file(f1, "hw.pdf")
    assert exc.value.error_code == "http_error"

    fake_moodle.upload_override = FakeResponse(status_code=200, raw_text="<html>PHP Fatal</html>", content_type="text/html")
    with pytest.raises(MoodleAPIError) as exc:
        moodle.upload_draft_file(f1, "hw.pdf")
    assert exc.value.error_code == "invalid_response"

    # Network error leaks neither URL nor token.
    def boom(*a, **k):
        raise requests.ConnectionError(f"failed {UPLOAD_URL}?token={fake_moodle.token}")

    monkeypatch.setattr(moodle.requests, "post", boom)
    with pytest.raises(MoodleAPIError) as exc:
        moodle.upload_draft_file(f1, "hw.pdf")
    assert exc.value.error_code == "network_error"
    assert "ConnectionError" in str(exc.value)
    assert fake_moodle.token not in str(exc.value)
    assert UPLOAD_URL not in str(exc.value)

    # Autologin retry once on invalidtoken.
    monkeypatch.setattr(moodle.requests, "post", fake_moodle.post)
    fake_moodle.upload_override = None
    tokens = ["expired-tok"]
    monkeypatch.setattr(moodle, "get_token", lambda: tokens[0])
    monkeypatch.setattr(autologin, "enabled", lambda: True)

    def refresh(stale):
        assert stale == "expired-tok"
        tokens[0] = fake_moodle.token
        return fake_moodle.token

    monkeypatch.setattr(autologin, "refresh", refresh)
    fake_moodle.uploads.clear()
    rec = moodle.upload_draft_file(f1, "hw.pdf")
    assert rec["filename"] == "hw.pdf"
    assert [u["data"]["token"] for u in fake_moodle.uploads] == ["expired-tok", fake_moodle.token]


def test_upload_multipart_uses_raw_utf8_filename_without_rfc5987(tmp_path):
    """PHP ignores filename*=; requests/urllib3 must emit raw UTF-8 filename="..."."""
    f = tmp_path / "作業5.pdf"
    f.write_bytes(b"%PDF-1.4")
    with open(f, "rb") as fh:
        prepared = requests.Request(
            "POST",
            UPLOAD_URL,
            data={"token": "tok", "filearea": "draft", "itemid": "0"},
            files={"file_1": ("作業5.pdf", fh)},
        ).prepare()
    body = prepared.body if isinstance(prepared.body, bytes) else prepared.body.encode("utf-8")
    assert 'filename="作業5.pdf"'.encode("utf-8") in body
    assert b"filename*=" not in body


# ---------------------------------------------------------------------------
# submit_assignment_for_grading: preview, confirm, mismatches, statements, edge cases
# ---------------------------------------------------------------------------


def _seed_draft(fake_moodle):
    fake_moodle.state[ASSIGN_ID]["status"] = "draft"
    fake_moodle.state[ASSIGN_ID]["files"] = [
        {"filename": "hw5.pdf", "filepath": "/", "filesize": 512, "timemodified": fake_moodle.now - 60}
    ]
    fake_moodle.state[ASSIGN_ID]["text"] = "<p>Final submission notes</p>"


def test_submit_preview_then_confirm_hands_in(fake_moodle):
    _seed_draft(fake_moodle)

    preview = submissions.submit_assignment_for_grading(ASSIGN_ID)
    assert preview["submitted"] is False
    assert preview["changed"] is False
    assert preview["confirmation"] is not None
    assert len(preview["confirmation"]) == 12
    assert all(c in "0123456789abcdef" for c in preview["confirmation"])
    assert preview["files"] == [{"filename": "hw5.pdf", "filesize": 512}]
    assert preview["online_text_words"] == 3
    assert preview["late"] is False
    assert preview["statement"] is None
    assert fake_moodle.submits == []

    done = submissions.submit_assignment_for_grading(ASSIGN_ID, confirmation=preview["confirmation"])
    assert done["submitted"] is True
    assert done["changed"] is True
    assert done["status"] == "submitted"
    assert done["confirmation"] is None
    assert fake_moodle.submits == [
        {"wstoken": fake_moodle.token, "assignmentid": str(ASSIGN_ID), "acceptsubmissionstatement": "0"}
    ]


def test_submit_wrong_code_and_changed_draft_mismatch(fake_moodle, tmp_path):
    _seed_draft(fake_moodle)
    preview = submissions.submit_assignment_for_grading(ASSIGN_ID)
    code = preview["confirmation"]

    with pytest.raises(MoodleAPIError) as exc:
        submissions.submit_assignment_for_grading(ASSIGN_ID, confirmation="000000000000")
    assert exc.value.error_code == "confirmation_mismatch"
    assert fake_moodle.submits == []

    # Mutate draft on Moodle directly (e.g. edited in browser while cache is warm).
    fake_moodle.state[ASSIGN_ID]["text"] = "<p>Edited in browser</p>"
    fake_moodle.state[ASSIGN_ID]["timemodified"] += 120
    with pytest.raises(MoodleAPIError) as exc:
        submissions.submit_assignment_for_grading(ASSIGN_ID, confirmation=code)
    assert exc.value.error_code == "confirmation_mismatch"
    assert fake_moodle.submits == []


def test_submit_requires_statement_acceptance(fake_moodle):
    _seed_draft(fake_moodle)
    fake_moodle.assignments[ASSIGN_ID]["requiresubmissionstatement"] = 1
    fake_moodle.assignments[ASSIGN_ID]["submissionstatement"] = "<p>This work is <b>my own</b>.</p>"

    preview = submissions.submit_assignment_for_grading(ASSIGN_ID)
    assert preview["statement"] == "This work is my own."
    code = preview["confirmation"]

    with pytest.raises(MoodleAPIError) as exc:
        submissions.submit_assignment_for_grading(ASSIGN_ID, confirmation=code, accept_statement=False)
    assert exc.value.error_code == "statement_not_accepted"
    assert "This work is my own." in str(exc.value)
    assert fake_moodle.submits == []

    done = submissions.submit_assignment_for_grading(ASSIGN_ID, confirmation=code, accept_statement=True)
    assert done["submitted"] is True and done["changed"] is True
    assert fake_moodle.submits[0]["acceptsubmissionstatement"] == "1"


def test_submit_statement_required_without_text(fake_moodle):
    _seed_draft(fake_moodle)
    fake_moodle.assignments[ASSIGN_ID]["requiresubmissionstatement"] = 1
    fake_moodle.assignments[ASSIGN_ID].pop("submissionstatement", None)

    preview = submissions.submit_assignment_for_grading(ASSIGN_ID)
    assert preview["statement"] is not None
    assert "statement" in preview["statement"].lower()
    with pytest.raises(MoodleAPIError) as exc:
        submissions.submit_assignment_for_grading(ASSIGN_ID, confirmation=preview["confirmation"])
    assert exc.value.error_code == "statement_not_accepted"


def test_submit_already_submitted_empty_no_draft_stage_cannot_submit_and_warnings(fake_moodle):
    # Already submitted -> no write, changed=False, submitted=True.
    _seed_draft(fake_moodle)
    fake_moodle.state[ASSIGN_ID]["status"] = "submitted"
    fake_moodle.state[ASSIGN_ID]["cansubmit"] = False
    res = submissions.submit_assignment_for_grading(ASSIGN_ID)
    assert res["submitted"] is True and res["changed"] is False and res["confirmation"] is None
    assert fake_moodle.submits == []

    # Empty draft -> empty_draft.
    fake_moodle.state[ASSIGN_ID]["status"] = "new"
    fake_moodle.state[ASSIGN_ID]["cansubmit"] = True
    fake_moodle.state[ASSIGN_ID]["files"] = []
    fake_moodle.state[ASSIGN_ID]["text"] = ""
    with pytest.raises(MoodleAPIError) as exc:
        submissions.submit_assignment_for_grading(ASSIGN_ID)
    assert exc.value.error_code == "empty_draft"

    # cansubmit False -> cannot_submit.
    _seed_draft(fake_moodle)
    fake_moodle.state[ASSIGN_ID]["cansubmit"] = False
    with pytest.raises(MoodleAPIError) as exc:
        submissions.submit_assignment_for_grading(ASSIGN_ID)
    assert exc.value.error_code == "cannot_submit"

    # submissiondrafts == 0 -> no_draft_stage.
    fake_moodle.state[ASSIGN_ID]["cansubmit"] = True
    fake_moodle.assignments[ASSIGN_ID]["submissiondrafts"] = 0
    moodle.forget(APIFunction.mod_assign_get_assignments)
    with pytest.raises(MoodleAPIError) as exc:
        submissions.submit_assignment_for_grading(ASSIGN_ID)
    assert exc.value.error_code == "no_draft_stage"

    # Submit warnings -> submit_failed.
    fake_moodle.assignments[ASSIGN_ID]["submissiondrafts"] = 1
    moodle.forget(APIFunction.mod_assign_get_assignments)
    preview = submissions.submit_assignment_for_grading(ASSIGN_ID)
    fake_moodle.submit_warnings = [{"warningcode": "couldnotsubmit", "message": "Locked by teacher"}]
    with pytest.raises(MoodleAPIError) as exc:
        submissions.submit_assignment_for_grading(ASSIGN_ID, confirmation=preview["confirmation"])
    assert exc.value.error_code == "submit_failed"
    assert "Locked by teacher" in str(exc.value)


def test_submit_late_respects_extension_due_date(fake_moodle):
    _seed_draft(fake_moodle)
    # Past normal due date -> late.
    fake_moodle.assignments[ASSIGN_ID]["duedate"] = fake_moodle.now - 3600
    preview_late = submissions.submit_assignment_for_grading(ASSIGN_ID)
    assert preview_late["late"] is True

    # Future extension due date overrides normal due date -> not late.
    fake_moodle.state[ASSIGN_ID]["extensionduedate"] = fake_moodle.now + 7200
    preview_ext = submissions.submit_assignment_for_grading(ASSIGN_ID)
    assert preview_ext["late"] is False

    # Past extension due date -> late.
    fake_moodle.state[ASSIGN_ID]["extensionduedate"] = fake_moodle.now - 60
    preview_ext_late = submissions.submit_assignment_for_grading(ASSIGN_ID)
    assert preview_ext_late["late"] is True


def test_submit_team_assignment_requiring_all_members(fake_moodle):
    _seed_draft(fake_moodle)
    fake_moodle.assignments[ASSIGN_ID]["teamsubmission"] = 1
    fake_moodle.assignments[ASSIGN_ID]["requireallteammemberssubmit"] = 1
    fake_moodle.state[ASSIGN_ID]["team"] = True

    preview = submissions.submit_assignment_for_grading(ASSIGN_ID)
    done = submissions.submit_assignment_for_grading(ASSIGN_ID, confirmation=preview["confirmation"])
    assert done["changed"] is True
    assert done["submitted"] is False
    assert done["status"] == "draft"
    assert "team" in done["note"].lower() and "member" in done["note"].lower()


# ---------------------------------------------------------------------------
# Cache invalidation, tool registration, and HTTP flag
# ---------------------------------------------------------------------------


def test_cached_status_is_dropped_after_save(fake_moodle, tmp_path):
    # Warm the API cache via get_assignment_status (MOODLE_MCP_CACHE is enabled by default).
    before = api.get_assignment_status(ASSIGN_ID)
    assert before["submission_status"] == "new"

    f1 = tmp_path / "hw.pdf"
    f1.write_bytes(b"pdf")
    submissions.save_assignment_draft(ASSIGN_ID, files=[str(f1)])

    after = api.get_assignment_status(ASSIGN_ID)
    assert after["submission_status"] == "draft"


def test_write_tools_registered_with_destructive_annotations():
    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    for name in ("save_assignment_draft", "submit_assignment_for_grading"):
        assert name in tools
        ann = tools[name].annotations
        assert ann is not None
        assert ann.read_only_hint is False
        assert ann.destructive_hint is True
        assert ann.idempotent_hint is False
        assert ann.open_world_hint is True


def test_serve_http_build_app_requires_upload_dir():
    had_tool = server.mcp._tool_manager.get_tool("download_course_file") is not None
    try:
        assert submissions.UPLOAD_DIR_REQUIRED is False
        serve_http.build_app("b" * 32, "moodle-mcp.example.com", 8000)
        assert submissions.UPLOAD_DIR_REQUIRED is True
    finally:
        if not had_tool and server.mcp._tool_manager.get_tool("download_course_file") is not None:
            server.mcp.remove_tool("download_course_file")


def test_write_tools_run_through_the_server_and_validate(fake_moodle, tmp_path):
    """Called through MCP, both results must pass the output schemas the server derives from the TypedDicts."""
    f1 = tmp_path / "作業5.pdf"
    f1.write_bytes(b"%PDF")

    def call(name, arguments):
        result = asyncio.run(server.mcp.call_tool(name, arguments))
        assert not getattr(result, "is_error", False), result
        return result.structured_content

    saved = call("save_assignment_draft", {"assignid": ASSIGN_ID, "files": [str(f1)]})
    assert saved["files"] == [{"filename": "作業5.pdf", "filesize": 4}]
    preview = call("submit_assignment_for_grading", {"assignid": ASSIGN_ID})
    assert preview["changed"] is False and len(preview["confirmation"]) == 12
    assert fake_moodle.submits == []
    done = call("submit_assignment_for_grading", {"assignid": ASSIGN_ID, "confirmation": preview["confirmation"]})
    assert done["submitted"] is True and done["changed"] is True
    assert len(fake_moodle.submits) == 1
