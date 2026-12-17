"""Every tool, called through the MCP server against a fake Moodle shaped like moodle2.

The first test only checks that each tool runs and its output validates; the others pin
down the problems found when each tool was run against the real site.
"""

import asyncio
import io
import json
import re

import pytest

import fake_moodle as fake
from moodle_mcp import activities, api, files
from moodle_mcp.server import mcp

CALLS = {
    "get_upcoming_events": {}, "get_my_courses": {}, "get_course_content": {"courseid": fake.CALC},
    "get_activity_details": {"courseid": fake.CALC, "moduleid": 376621},
    "get_assignments": {}, "get_assignment_status": {"assignid": 58253}, "get_upcoming_deadlines": {},
    "get_grades": {}, "search_course_materials": {"query": "Chapter 6"}, "semester_dashboard": {},
    "get_actionable_tasks": {}, "get_overdue_assignments": {}, "get_recent_activity": {},
    "get_course_announcements": {}, "get_course_health": {"courseid": fake.CALC},
    "get_course_progress": {}, "get_study_load": {}, "daily_briefing": {}, "weekly_review": {},
    "ask_moodle": {"question": "微積分期末考是什麼時候？"}, "analyze_assignment": {"assignid": 58753},
    "extract_assignment_requirements": {"assignid": 58753}, "find_relevant_materials": {"assignid": 58253},
    "decompose_task": {"assignid": 58753}, "create_implementation_plan": {"assignid": 58253},
    "list_course_files": {"courseid": fake.CALC},
    "read_course_file": {"courseid": fake.CALC, "moduleid": 380217},
}


class Response:
    status_code = 200
    headers = {"Content-Type": "application/pdf"}

    def __init__(self, body):
        self.body = body

    def iter_content(self, chunk_size=65536):
        yield self.body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture(autouse=True)
def moodle(monkeypatch):
    def call(function, params=None, use_original_data=True, timeout=30):
        return fake.respond(function, params)

    for module in (api, activities, files):
        monkeypatch.setattr(module, "get_moodle_api_data", call)
    monkeypatch.setattr(api, "to_json_file", lambda *a, **k: None)
    monkeypatch.setattr(api, "_user_id_cache", None, raising=False)
    monkeypatch.setattr(files, "get_token", lambda: "t")
    monkeypatch.setattr(files, "MOODLE_URL", "https://m/webservice/rest/server.php")
    from test_files import make_pdf
    body = make_pdf(["Slides for 2026-12-07"])
    bodies = {"final_exam_notice.pdf": make_pdf([fake.NOTICE_TEXT])}
    monkeypatch.setattr(files.requests, "post",
                        lambda url, *a, **k: Response(bodies.get(url.rsplit("/", 1)[-1], body)))
    for section in [s for sections in fake.CONTENTS.values() for s in sections]:
        for item in section["modules"]:
            for content in item.get("contents") or []:
                content["filesize"] = len(bodies.get(content["filename"], body))
    for assign in fake.ASSIGNMENTS[fake.CALC]:
        for attachment in assign.get("introattachments") or []:
            attachment["filesize"] = len(body)


def run(name, arguments=None):
    result = asyncio.run(mcp.call_tool(name, CALLS[name] if arguments is None else arguments))
    texts = [c.text for c in result.content if getattr(c, "type", "") == "text"]
    data = result.structured_content
    if isinstance(data, dict) and set(data) == {"result"}:
        data = data["result"]
    return data, "\n".join(texts)


# Write tools are tested separately in tests/test_submissions.py and tests/test_submission_edits.py.
WRITE_TOOLS = {"save_assignment_draft", "submit_assignment_for_grading", "remove_assignment_submission"}


def test_the_harness_covers_every_tool():
    tools = {t.name for t in asyncio.run(mcp.list_tools())}
    assert tools == set(CALLS) | WRITE_TOOLS


@pytest.mark.parametrize("name", sorted(CALLS))
def test_every_tool_runs_and_validates(name):
    run(name)


def iso_times(text):
    return re.findall(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}([+-]\d{2}:\d{2}|Z)", text)


def test_times_are_in_the_local_time_zone():
    _, text = run("get_upcoming_deadlines")
    offsets = set(iso_times(text))
    assert offsets == {"+08:00"}


def test_recent_activity_names_the_activity_and_when_it_changed():
    data, _ = run("get_recent_activity")
    assert [(a["course"][:6], a["description"]) for a in data] == [
        ("115.1【", "公告 (forum): new or changed discussions"),
        ("115.1【", "HW4 (assign): grades changed"),
        ("115.1【", "Slides for 20261207 (resource): file updated, settings changed"),
        ("115.1【", "公告 (forum): new or changed discussions (time not given by Moodle)"),
    ]
    # Moodle names the new discussion but gives no time: the discussion has one.
    assert "離散數學" in data[0]["course"] and data[0]["timestamp"] == fake.NOW - fake.DAY
    # Discussions that are not the changed one, and none changed in the week: no time to give.
    assert data[-1]["timestamp"] == 0 and data[-1]["timestamp_formatted"] is None
    assert data[1]["timestamp"] == fake.NOW - 2 * fake.DAY
    assert data[1]["url"] == "https://m/mod/assign/view.php?id=376616"


def test_course_health_has_progress_grade_and_last_activity():
    data, _ = run("get_course_health")
    assert data["progress"] == 66.7  # 2 of 3 tracked activities complete
    assert data["grade"] == "38.25"
    assert data["last_activity"] is not None
    assert data["unsubmitted_count"] == 3 and data["overdue_count"] == 1


def test_dashboard_has_progress_and_course_grades():
    data, _ = run("semester_dashboard")
    calc = next(c for c in data["courses"] if c["id"] == fake.CALC)
    assert calc["progress"] == 66.7 and calc["grade"] == "38.25"


def test_grade_only_assignments_are_not_tasks():
    data, _ = run("get_actionable_tasks")
    names = {t["name"]: t["urgency"] for t in data}
    assert "小考1個人成績" not in names
    assert names["HW4"] == "recently_graded" and "HW1" not in names  # graded 75 days ago
    assert names["Lab11"] == "overdue" and names["HW5"] == "due_soon"
    overdue, _ = run("get_overdue_assignments")
    assert [o["name"] for o in overdue] == ["Lab11"]


def test_progress_skips_grade_only_assignments():
    data, _ = run("get_course_progress")
    discrete = next(p for p in data if p["courseid"] == fake.DISCRETE)
    assert discrete["total_activities"] == 0 and discrete["progress_percentage"] is None


def test_weekly_review_counts_this_weeks_grading_only():
    data, _ = run("weekly_review")
    assert data["graded_count"] in (0, 1)  # only HW4 was graded in the last 7 days


def test_study_load_starts_this_week():
    data, _ = run("get_study_load")
    starts = [w["week_start"] for w in data["weeks"]]
    assert starts == sorted(starts) and len(starts) >= 1
    assert all(w["assignment_count"] for w in data["weeks"])
    from moodle_mcp.timeutil import week_bounds
    this_monday = week_bounds()[0].date().isoformat()
    assert starts[0] >= this_monday


def test_text_fields_are_text_not_html():
    for name, field in [("get_assignments", "intro"), ("get_upcoming_events", "description"),
                        ("get_upcoming_events", "formattedtime"), ("get_course_announcements", "message")]:
        data, _ = run(name)
        for item in data:
            assert "<" not in (item[field] or "").replace("<作業編號>", ""), (name, field, item[field])
            assert "&amp;" not in (item[field] or "") and "&lt;" not in (item[field] or "")
    announcements, _ = run("get_course_announcements")
    post = next(a for a in announcements if a["subject"] == "作業繳交與檔名格式")
    assert "學號_HW<作業編號>.pdf" in post["message"]
    assignments, _ = run("get_assignments")
    hw4 = next(a for a in assignments if a["name"] == "HW4")
    assert hw4["intro"] == "Due date: Dec. 4　繳交期限：\n\nTotal: 4 pts　總分：4 分"


def test_chinese_requirements_are_split_and_classified():
    data, _ = run("extract_assignment_requirements")
    texts = [r["requirement"] for r in data["requirements"]]
    assert len(texts) >= 8
    assert any("僅接受 PDF" in t for t in data["constraints"] + data["deliverables"]
               + [r["requirement"] for r in data["requirements"] if r["category"] == "format"])
    assert any("嚴禁抄襲" in r["requirement"] and r["priority"] == "must" for r in data["requirements"])
    assert any("佔分" in t for t in data["evaluation_criteria"])
    assert "Complete the assignment as described" not in data["deliverables"]


def test_materials_come_from_around_the_assignment():
    data, _ = run("find_relevant_materials")
    titles = [m["title"] for m in data["course_content_items"]]
    assert titles[:2] == ["Slides for 20261207", "Bilingual Terminology (Chapter 6 Integrals)"]
    assert "HW5" not in titles and "公告" not in titles


def test_plan_deadline_wording_matches_the_days_left():
    data, _ = run("create_implementation_plan")
    assert data["days_remaining"] in (1, 2)
    assert not any("less than 1 day" in r for r in data["risk_factors"])
    assert "Slides for 20261207" in data["steps"][1]["resources"]


def test_ask_moodle_finds_the_exam_in_chinese():
    data, _ = run("ask_moodle")
    blob = json.dumps(data, ensure_ascii=False)
    assert "Final Exam." in blob and "2026/12/21" in blob
    assert "exams" in data["data_sources"]


def test_a_dead_connection_is_reported_not_hidden(monkeypatch):
    from moodle_mcp.moodle import MoodleAPIError

    def call(function, params=None, use_original_data=True, timeout=30):
        if getattr(function, "value", function) == "mod_assign_get_submission_status":
            raise MoodleAPIError("network_error", "Network request failed (ConnectTimeout).", "x")
        return fake.respond(function, params)

    monkeypatch.setattr(api, "get_moodle_api_data", call)
    from mcp.server.mcpserver.exceptions import ToolError

    with pytest.raises(ToolError, match="Network request failed"):
        asyncio.run(mcp.call_tool("get_actionable_tasks", {}))


def test_one_off_limits_assignment_does_not_break_the_rest(monkeypatch):
    from moodle_mcp.moodle import MoodleAPIError

    def call(function, params=None, use_original_data=True, timeout=30):
        if getattr(function, "value", function) == "mod_assign_get_submission_status" and params["assignid"] == "58306":
            raise MoodleAPIError("nopermissions", "Sorry, but you do not currently have permissions", "x")
        return fake.respond(function, params)

    monkeypatch.setattr(api, "get_moodle_api_data", call)
    data, _ = run("get_actionable_tasks")
    assert {t["name"] for t in data} == {"HW4", "HW5", "期末報告"}


def test_names_are_unescaped():
    sections, _ = run("get_course_content")
    names = [m["name"] for section in sections for m in section["modules"]]
    assert "Quiz & Solution" in names
    files_listed, _ = run("list_course_files")
    assert "Quiz & Solution" in [f["module"] for f in files_listed]


def test_requirement_labels_decide_the_category():
    data, _ = run("extract_assignment_requirements")
    by_text = {r["requirement"]: r["category"] for r in data["requirements"]}
    deadline = next(t for t in by_text if t.startswith("繳交期限"))
    assert by_text[deadline] == "deadline" and deadline in data["deadlines"]
    assert by_text[next(t for t in by_text if t.startswith("檔案格式"))] == "format"
    assert by_text[next(t for t in by_text if t.startswith("第一部分"))] == "evaluation"
    assert any(t.startswith("生成式 AI 使用原則：") for t in by_text)


def test_assignment_attachments_are_files_and_materials():
    listed, _ = run("list_course_files")
    attachment = next(f for f in listed if f["filename"] == "Lab11.pdf")
    assert attachment["moduleid"] == 377001 and attachment["module"] == "Lab11"
    assert attachment["section"] == "11月 30日 - 12月 6日" and attachment["readable"]
    _, text = run("read_course_file", {"courseid": fake.CALC, "moduleid": 377001, "filename": "Lab11.pdf"})
    assert "Slides for 2026-12-07" in text  # the fake serves the same PDF for every file
    assignments, _ = run("get_assignments")
    lab = next(a for a in assignments if a["name"] == "Lab11")
    assert lab["cmid"] == 377001 and lab["attachments"] == ["Lab11.pdf"]
    materials, _ = run("find_relevant_materials", {"assignid": 58306})
    first = materials["course_content_items"][0]
    assert first["type"] == "attachment" and first["title"] == "Lab11.pdf"
    assert "moduleid=377001" in first["description"]


def test_far_away_weeks_are_not_near():
    data, _ = run("find_relevant_materials", {"assignid": 58306})
    titles = [m["title"] for m in data["course_content_items"]]
    assert "syllabusMath202609" not in titles  # other course
    assert all(m["section"] != "一般" for m in data["course_content_items"])


def test_chapter_in_a_file_name_is_found():
    data, _ = run("ask_moodle", {"question": "幫我找離散數學第七章的講義"})
    assert [i["data"]["title"] for i in data["relevant_items"]] == ["7ppt"]


def test_search_treats_a_chapter_as_one_term():
    data, _ = run("search_course_materials", {"query": "Chapter 6"})
    # The second is in the programming course's section "第六章 指標".
    assert [r["title"] for r in data["results"]] == ["Bilingual Terminology (Chapter 6 Integrals)", "Pointers slides"]
    data, _ = run("search_course_materials", {"query": "第七章"})
    assert [r["title"] for r in data["results"]] == ["7ppt"]


@pytest.fixture
def slides(monkeypatch):
    """Module 380217 holds two slides, one with a Chinese term on it."""
    from pptx import Presentation

    presentation = Presentation()
    for title, body in [("Riemann sums", "Area under a curve"), ("第六章 積分應用", "矩陣分解與 eigenvalue 的關係")]:
        slide = presentation.slides.add_slide(presentation.slide_layouts[1])
        slide.shapes.title.text, slide.placeholders[1].text = title, body
    output = io.BytesIO()
    presentation.save(output)
    return serve(monkeypatch, "20261207.pptx", output.getvalue(),
                 "application/vnd.openxmlformats-officedocument.presentationml.presentation")


def serve(monkeypatch, filename, body, mimetype):
    """Make module 380217's file this one."""
    item = next(m for s in fake.CONTENTS[fake.CALC] for m in s["modules"] if m["id"] == 380217)
    content = dict(item["contents"][0], filename=filename, filesize=len(body), mimetype=mimetype,
                   fileurl=f"https://m/webservice/pluginfile.php/1/mod_resource/content/1/{filename}")
    monkeypatch.setitem(item, "contents", [content])
    monkeypatch.setattr(files.requests, "post", lambda *a, **k: Response(body))
    return content


def search(query):
    data, _ = run("search_course_materials", {"query": query})
    return data


def test_search_looks_inside_the_files_already_read(slides):
    before = search("矩陣")
    assert before["file_text_matches"] == [] and before["files_searched"] == 0
    assert "no file has been read yet" in before["note"]

    run("read_course_file", {"courseid": fake.CALC, "moduleid": 380217})
    data = search("矩陣")  # a two-character word, which a trigram index would miss
    assert data["results"] == []
    [match] = data["file_text_matches"]
    assert (match["title"], match["filename"], match["page"], match["offset"]) == \
        ("Slides for 20261207", "20261207.pptx", 2, None)
    assert match["moduleid"] == 380217 and match["url"].endswith("id=380217")
    assert "矩陣分解" in match["snippet"]
    assert (data["files_searched"], data["pages_searched"]) == (1, 2)
    # Every word on one page; chapters written either way.
    assert [m["page"] for m in search("Eigenvalue 矩陣")["file_text_matches"]] == [2]
    [chapter] = search("chapter 6")["file_text_matches"]  # the slide says 第六章
    assert chapter["page"] == 2 and "chapter 6 積分應用" in chapter["snippet"]
    assert search("Riemann 矩陣")["file_text_matches"] == []  # on different pages


def test_a_match_deep_in_a_text_file_gives_the_offset_to_read_from(monkeypatch):
    text = "Week 1 notes\n" + "填充文字。" * 2000 + "\n期末考範圍：矩陣與行列式\n" + "結尾。" * 100
    serve(monkeypatch, "notes.txt", text.encode("utf-8"), "text/plain")
    run("read_course_file", {"courseid": fake.CALC, "moduleid": 380217})
    [match] = search("行列式")["file_text_matches"]
    assert match["page"] is None and match["offset"] > 9000
    assert "期末考範圍：矩陣與行列式" in match["snippet"]
    _, shown = run("read_course_file", {"courseid": fake.CALC, "moduleid": 380217,
                                        "offset": match["offset"], "max_chars": 1000})
    assert "矩陣與行列式" in shown


def test_only_the_pages_read_are_searched(slides):
    run("read_course_file", {"courseid": fake.CALC, "moduleid": 380217, "pages": "1"})
    data = search("矩陣")
    assert data["file_text_matches"] == [] and data["pages_searched"] == 1
    assert [m["page"] for m in search("riemann")["file_text_matches"]] == [1]


def test_a_replaced_file_is_not_searched(slides, monkeypatch):
    run("read_course_file", {"courseid": fake.CALC, "moduleid": 380217})
    monkeypatch.setitem(slides, "timemodified", slides["timemodified"] + 60)
    data = search("矩陣")
    assert data["file_text_matches"] == [] and data["files_searched"] == 0


def test_file_text_can_be_kept_off_or_on_disk(slides, monkeypatch, tmp_path):
    from moodle_mcp import textstore

    monkeypatch.setenv(textstore.TEXT_STORE_ENV, "off")
    run("read_course_file", {"courseid": fake.CALC, "moduleid": 380217})
    data = search("矩陣")
    assert data["file_text_matches"] == [] and "=off" in data["note"]

    path = tmp_path / "texts.sqlite3"
    monkeypatch.setenv(textstore.TEXT_STORE_ENV, str(path))
    run("read_course_file", {"courseid": fake.CALC, "moduleid": 380217})
    assert path.stat().st_mode & 0o777 == 0o600
    textstore._db[1].close()
    monkeypatch.setattr(textstore, "_db", None)  # as after a restart
    assert [m["page"] for m in search("矩陣")["file_text_matches"]] == [2]


def test_a_report_in_parts_is_written_part_by_part():
    data, _ = run("decompose_task")
    titles = [s["title"] for s in data["subtasks"]]
    assert "Work on: 第一部分、前沿技術背景與核心描述（25%）" in titles
    assert "Work on: 第二部分、相關學術論文研究（25%）" in titles
    assert not any(t.startswith("Complete:") for t in titles)


# The programming course is organised another way: by topic, with all assignments in one
# "作業繳交區" section and lecture files in the general section. Where an assignment sits says
# nothing there, so only shared words may pick materials, and no match must mean no list.

def test_an_assignments_section_says_nothing_about_materials():
    data, _ = run("find_relevant_materials", {"assignid": 60003})
    items = data["course_content_items"]
    assert [m["title"] for m in items] == ["第五章 遞迴"]
    assert items[0]["reason"] == "shares: 遞迴"


def test_no_shared_words_and_no_place_means_no_materials():
    data, _ = run("find_relevant_materials", {"assignid": 60001})
    assert data["course_content_items"] == []


def test_materials_say_why_they_were_picked():
    data, _ = run("find_relevant_materials")
    reasons = {m["title"]: m["reason"] for m in data["course_content_items"]}
    assert reasons["Slides for 20261207"] == "in the same section as the assignment"
    assert reasons["Slides for 20261130"] == "1 section(s) before the assignment"


def test_an_english_rubric_is_read_as_criteria():
    data, _ = run("extract_assignment_requirements", {"assignid": 60003})
    assert data["evaluation_criteria"][:3] == ["Correctness (60%)", "Coding style (20%)", "Report (20%)"]
    steps, _ = run("decompose_task", {"assignid": 60003})
    assert [s["title"] for s in steps["subtasks"] if s["category"] == "writing"] == [
        "Work on: Correctness (60%)", "Work on: Coding style (20%)", "Work on: Report (20%)"]


def test_the_other_course_changes_no_summary():
    progress, _ = run("get_course_progress", {"courseid": fake.PROG})
    assert progress[0]["progress_percentage"] == 100.0 and progress[0]["basis"] == "assignments submitted"
    tasks, _ = run("get_actionable_tasks")
    assert not any(t["course"].startswith("115.1【資工系】CS1003399") for t in tasks)


# Found when the summary tools were tried against the real site (Dec 2026).

def test_this_week_means_this_week_for_exams():
    from moodle_mcp.timeutil import week_bounds
    monday, next_monday = (int(t.timestamp()) for t in week_bounds())
    data, _ = run("ask_moodle", {"question": "這週有什麼考試"})
    assert data["data_sources"] == ["exams"]  # 這週 narrows the time, it asks for no calendar dump
    inside = [i["data"] for i in data["relevant_items"]
              if not i["data"].get("after_the_period") and not i["data"].get("time_unknown")]
    assert all(monday <= e["time"] < next_monday for e in inside)
    assert not any("期中考" in e["name"] for e in inside)  # the midterm was weeks ago
    if not inside:  # then the next exams are named, marked as after the period
        assert "The next ones" in data["answer"] and data["relevant_items"]
    data, _ = run("ask_moodle", {"question": "下週有什麼考試"})
    names = [i["data"]["name"] for i in data["relevant_items"]]
    assert all(i["type"] == "exam" for i in data["relevant_items"])
    assert "期末報告 is due" not in names


def test_an_exam_date_is_read_from_an_announcement():
    data, _ = run("ask_moodle", {"question": "離散期末考什麼時候"})
    assert "離散數學" in data["answer"]
    exams = [i["data"] for i in data["relevant_items"] if i["type"] == "exam"]
    from datetime import datetime
    from moodle_mcp.timeutil import local_tz
    final = datetime.fromtimestamp(fake.FINAL_AT, local_tz()).replace(hour=10, minute=20, second=0, microsecond=0)
    assert [e["time"] for e in exams][:1] == [int(final.timestamp())]
    assert exams[0]["source"].startswith("announcement") and "期中考" not in exams[0]["name"]


def test_the_time_of_a_range_takes_its_pm():
    times = api._dates_in("Exam time 2026/12/21 1:20 – 3:10 PM", fake.NOW)
    assert api.iso(times[0][1]).startswith("2026-12-21T13:20")


def test_handed_in_assignments_add_no_load():
    data, _ = run("get_study_load")
    lab13_week = next(w for w in data["weeks"] if w["submitted_count"])
    assert lab13_week["submitted_count"] == 1
    assert data["total_assignments"] == 2  # HW5 and 期末報告; Lab13 is handed in


def test_course_health_counts_grade_only_items_and_gives_the_range():
    data, _ = run("get_course_health", {"courseid": fake.DISCRETE})
    assert data["total_assignments"] == 0 and data["grade_only_items"] == ["小考1個人成績"]
    assert (data["grade"], data["grade_range"], data["grade_percentage"]) == ("325.00", "0–400", "81.25 %")


def test_materials_start_with_the_assignment_and_its_announcements():
    data, _ = run("find_relevant_materials", {"assignid": 58753})
    assert data["assignment_description"].startswith("各位同學好")
    assert data["assignment_url"] is None or "378728" in data["assignment_url"]
    assert [a["title"] for a in data["announcements"]] == ["期末報告注意事項"]


def test_summaries_shorten_long_descriptions():
    briefing, _ = run("daily_briefing")
    assert max(len(e["description"]) for e in briefing["upcoming_events"]) <= api.SUMMARY_CHARS + 2
    answer, _ = run("ask_moodle", {"question": "微積分有什麼公告和行事曆"})
    for item in answer["relevant_items"]:
        text = item["data"].get("message") or item["data"].get("description") or ""
        assert len(text) <= api.SUMMARY_CHARS + 2


def test_short_course_names_are_not_everyday_words():
    assert "作業" not in api._course_names("115.1【資工系】CS3101 作業系統 Operating Systems")
    assert "資料" not in api._course_names("115.1【資工系】CS2001 資料結構")
    assert {"線代", "計概", "資結"} <= {n for f in ("115.1 線性代數", "115.1 計算機概論", "115.1 資料結構")
                                      for n in api._course_names(f)}


def test_exam_dates_in_taiwanese_years_and_no_exam_in_example():
    [(_, when)] = api._dates_in("期末考 115/12/24 下午2:20", fake.NOW)
    assert api.iso(when).startswith("2026-12-24T14:20")
    assert not api._EXAM_WORDS.search("for example, see the examples")
    assert api._EXAM_WORDS.search("段考") and api._EXAM_WORDS.search("Exam 2")


def test_a_page_named_for_an_exam_is_listed_without_inventing_a_time():
    data, _ = run("ask_moodle", {"question": "離散期末考什麼時候"})
    # The page names no time, and the announcement gives the final's: one exam, the page a source of it.
    final = next(i["data"] for i in data["relevant_items"] if i["data"]["kind"] == "final")
    assert any("open it" in s for s in final["also_from"])
    assert not any(i["data"]["name"] == "期末考注意事項" for i in data["relevant_items"])
    # A quiz's solutions are not an exam.
    data, _ = run("ask_moodle", {"question": "微積分有什麼考試"})
    assert not any("Solution" in i["data"]["name"] for i in data["relevant_items"])


def test_a_moved_exam_takes_its_new_date():
    text = "期末考原定 12/17 舉行，因故改至 12/24 10:20。"
    assert api.iso(api._exam_date(text, 0, fake.NOW))[5:16] == "12-24T10:20"


def test_one_exam_named_three_times_is_one_item_at_its_time():
    from datetime import datetime
    from moodle_mcp.timeutil import local_tz
    data, _ = run("ask_moodle", {"question": "離散期末考什麼時候"})
    finals = [i["data"] for i in data["relevant_items"] if i["data"]["kind"] == "final"]
    final = datetime.fromtimestamp(fake.FINAL_AT, local_tz()).replace(hour=10, minute=20, second=0, microsecond=0)
    assert [e["time"] for e in finals] == [int(final.timestamp())]  # not 停課溫書's day, not midnight


def test_an_exam_time_is_read_inside_a_file():
    from datetime import datetime
    from moodle_mcp.timeutil import local_tz
    data, _ = run("ask_moodle", {"question": "程式設計有什麼考試"})
    notice = next(i["data"] for i in data["relevant_items"] if i["data"]["name"] == "Final Exam Notice")
    # The date and the time are in different sentences of the notice.
    lab = datetime.fromtimestamp(fake.LAB_FINAL_AT, local_tz()).replace(hour=13, minute=20, second=0, microsecond=0)
    assert notice["time"] == int(lab.timestamp()) and "final_exam_notice.pdf" in notice["source"]


def test_attendance_lists_and_quiz_materials_are_not_exams():
    data, _ = run("ask_moodle", {"question": "微積分有什麼考試"})
    names = [i["data"]["name"] for i in data["relevant_items"]]
    assert "Quiz and Attendance List" not in names and "Quiz 3 practice" not in names


def test_english_month_dates():
    [(_, when)] = api._dates_in("Lab Final Exam: Dec. 22, 2026 10:20 - 12:10", fake.NOW)
    assert api.iso(when).startswith("2026-12-22T10:20")
    [(_, when)] = api._dates_in("final on 22 December", int(datetime_of(2026, 12, 1)))
    assert api.iso(when).startswith("2026-12-22")


def datetime_of(year, month, day):
    from datetime import datetime
    from moodle_mcp.timeutil import local_tz
    return datetime(year, month, day, tzinfo=local_tz()).timestamp()


def test_a_date_goes_with_the_nearest_exam_word():
    text = "期末考時間：12/24 10:20。期中考（10/29）成績已公布。"
    mentions = {m["kind"]: m["time"] for m in api._exam_mentions(text, fake.NOW)}
    assert api.iso(mentions["final"])[5:16] == "12-24T10:20"
    assert mentions["midterm"] != mentions["final"]


LAB = {"id": 1, "fullname": "115.1【資工系】CS1004302 計算機程式設計實習 Lab. of Computer Programming"}
PROGRAMMING = {"id": 2, "fullname": "115.1【資工系】CS1003302 計算機程式設計 Computer Programming"}
INTRO = {"id": 3, "fullname": "115.1【資工系】CS1005301 資訊工程導論 Introduction to Computer Science"}


@pytest.mark.parametrize("question, ids", [
    ("Lab 期末考什麼時候", [1]), ("計算機程式設計實習期末", [1]), ("計算機程式設計作業", [2]),
    ("label 要怎麼印", []), ("資工導論期末報告", [3]),
])
def test_courses_named_in_a_question(question, ids):
    assert [c["id"] for c in api._courses_named(question.lower(), [LAB, PROGRAMMING, INTRO])] == ids
