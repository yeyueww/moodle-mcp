"""Shared in-memory Moodle fake for submission and upload tests."""

import copy
import json
import time

from moodle_mcp import moodle
from moodle_mcp.moodle import APIFunction

SITE = "https://moodle.example"
REST_URL = f"{SITE}/webservice/rest/server.php"
UPLOAD_URL = f"{SITE}/webservice/upload.php"
PLUGINFILE_PREFIX = f"{SITE}/webservice/pluginfile.php/"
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


class FakeFileResponse:
    def __init__(self, body: bytes, *, status_code: int = 200,
                 content_type: str = "application/octet-stream"):
        self._body = body
        self.status_code = status_code
        self.headers = {"Content-Type": content_type}
        self.content = body

    def iter_content(self, chunk_size: int = 65536):
        if self._body:
            for i in range(0, len(self._body), chunk_size):
                yield self._body[i : i + chunk_size]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeSubmissionMoodle:
    """In-memory Moodle fake modelling upload.php and mod_assign_* submission endpoints."""

    def __init__(self):
        self.now = int(time.time())
        self.token = "secret-token-123"
        self.userid = 42
        self.next_itemid = 1000
        self.drafts: dict[int, list[dict]] = {}
        self.calls: list[dict] = []
        self.uploads: list[dict] = []
        self.downloads: list[dict] = []
        self.saves: list[dict] = []
        self.submits: list[dict] = []
        self.removes: list[dict] = []
        self.unused_itemid_calls = 0
        self.filename_cleaner = lambda name: name
        self.upload_override = None
        self.download_override = None
        self.unused_itemid_error: dict | None = None
        self.remove_override = None
        self.save_warnings: list[dict] = []
        self.submit_warnings: list[dict] = []
        self.remove_warnings: list[dict] | None = None
        self.drop_files_on_save = False
        self.extra_files_on_save: list[dict] = []
        self.keep_content_on_remove = False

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

    def make_file(
        self,
        filename: str,
        content: bytes,
        filepath: str = "/",
        *,
        timemodified: int | None = None,
        mimetype: str = "application/octet-stream",
        filesize: int | None = None,
    ) -> dict:
        return {
            "filename": filename,
            "filepath": filepath,
            "filesize": len(content) if filesize is None else filesize,
            "fileurl": f"{SITE}/webservice/pluginfile.php/1/assignsubmission_file/submission_files/1{filepath}{filename}",
            "timemodified": self.now if timemodified is None else timemodified,
            "mimetype": mimetype,
            "content": content,
        }

    def post(self, url, params=None, data=None, files=None, timeout=None, allow_redirects=True, stream=False):
        if url == UPLOAD_URL:
            file_field = (files or {}).get("file_1")
            fname, content = "", b""
            if file_field is not None:
                fname, fh = file_field
                content = fh.read() if hasattr(fh, "read") else bytes(fh)
            filepath = (data or {}).get("filepath") or "/"
            rec = {
                "url": url,
                "params": params,
                "data": dict(data or {}),
                "filename": fname,
                "filepath": filepath,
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
                    "filepath": filepath,
                    "filesize": len(content),
                    "fileurl": f"{SITE}/webservice/pluginfile.php/1/assignsubmission_file/submission_files/1{filepath}{clean_name}",
                    "timemodified": self.now,
                    "mimetype": "application/octet-stream",
                    "content": content,
                }
            )
            return FakeResponse(
                [
                    {
                        "component": "user",
                        "contextid": 5,
                        "userid": str(self.userid),
                        "filearea": "draft",
                        "filename": clean_name,
                        "filepath": filepath,
                        "itemid": itemid,
                    }
                ]
            )

        if url.startswith(PLUGINFILE_PREFIX):
            rec = {
                "url": url,
                "params": params,
                "data": dict(data or {}),
                "allow_redirects": allow_redirects,
            }
            self.calls.append(rec)
            self.downloads.append(rec)
            if self.download_override is not None:
                return self.download_override(rec) if callable(self.download_override) else self.download_override
            if (data or {}).get("token") != self.token:
                return FakeFileResponse(b"Forbidden", status_code=403, content_type="text/plain")
            url_no_query = url.split("?", 1)[0]
            for st in self.state.values():
                for f in st["files"]:
                    furl = (f.get("fileurl") or "").split("?", 1)[0]
                    if furl and furl == url_no_query:
                        return FakeFileResponse(
                            f.get("content", b""),
                            status_code=200,
                            content_type=f.get("mimetype") or "application/octet-stream",
                        )
            return FakeFileResponse(b"Not found", status_code=404, content_type="text/plain")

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

        if wsfunction == APIFunction.core_webservice_get_site_info.value:
            return FakeResponse({"userid": self.userid, "username": "student"})

        if wsfunction == APIFunction.core_files_get_unused_draft_itemid.value:
            self.unused_itemid_calls += 1
            if self.unused_itemid_error is not None:
                return FakeResponse(copy.deepcopy(self.unused_itemid_error))
            self.next_itemid += 1
            itemid = self.next_itemid
            self.drafts[itemid] = []
            return FakeResponse(
                {
                    "component": "user",
                    "contextid": 5,
                    "userid": self.userid,
                    "filearea": "draft",
                    "itemid": itemid,
                    "warnings": [],
                }
            )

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
            public_files = [{k: v for k, v in f.items() if k != "content"} for f in st["files"]]
            sub_obj = {
                "id": st["id"],
                "status": st["status"],
                "timemodified": st["timemodified"],
                "plugins": [
                    {
                        "type": "file",
                        "name": "File submissions",
                        "fileareas": [{"area": "submission_files", "files": public_files}],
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
            if not st.get("no_submission"):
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
                candidate_files = copy.deepcopy(self.drafts.get(itemid, []))
            else:
                candidate_files = list(st["files"])
            if "plugindata[onlinetext_editor][text]" in data:
                candidate_text = data["plugindata[onlinetext_editor][text]"]
                candidate_format = int(data.get("plugindata[onlinetext_editor][format]", 1))
            elif self._onlinetext_enabled(assign):
                # Real Moodle clears online text when the editor fields are omitted on a save.
                candidate_text = ""
                candidate_format = st["text_format"]
            else:
                candidate_text = st["text"]
                candidate_format = st["text_format"]
            if not candidate_files and not candidate_text.strip():
                return FakeResponse(
                    [
                        {
                            "item": "assignment",
                            "itemid": aid,
                            "warningcode": "couldnotsavesubmission",
                            "message": "Nothing was submitted.",
                        }
                    ]
                )
            if "plugindata[files_filemanager]" in data and not self.drop_files_on_save:
                st["files"] = candidate_files + copy.deepcopy(self.extra_files_on_save)
            st["text"] = candidate_text
            st["text_format"] = candidate_format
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

        if wsfunction == APIFunction.mod_assign_remove_submission.value:
            self.removes.append(dict(data or {}))
            if self.remove_override is not None:
                return self.remove_override(data) if callable(self.remove_override) else self.remove_override
            if self.remove_warnings is not None:
                return FakeResponse({"status": False, "warnings": list(self.remove_warnings)})
            aid = int(data["assignid"])
            st = self.state[aid]
            if not st["canedit"]:
                return FakeResponse(
                    {
                        "status": False,
                        "warnings": [
                            {
                                "item": "assignment",
                                "itemid": aid,
                                "warningcode": "couldnotsavesubmission",
                                "message": "Cannot edit submission.",
                            }
                        ],
                    }
                )
            if (
                st.get("no_submission")
                or st["status"] in {"new", "reopened"}
                or (st["team"] and not st.get("team_has_user_submission", False))
            ):
                return FakeResponse(
                    {
                        "status": False,
                        "warnings": [
                            {
                                "item": "assignment",
                                "itemid": aid,
                                "warningcode": "submissionnotfoundtoremove",
                                "message": "Submission not found to remove.",
                            }
                        ],
                    }
                )
            if not self.keep_content_on_remove:
                st["files"] = []
                st["text"] = ""
                st["onlinetext_embedded_files"] = []
                st["status"] = st.get("removed_status", "new")
                st["timemodified"] += 10
            return FakeResponse({"status": True, "warnings": []})

        raise AssertionError(f"Unhandled Moodle function: {wsfunction}")
