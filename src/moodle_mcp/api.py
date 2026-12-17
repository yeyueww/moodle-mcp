import html
import re
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing_extensions import TypedDict

from glom import Coalesce, glom

from .activities import (
    DATED_TYPES,
    ActivityDate,
    course_instances,
    html_to_text,
    instance_dates,
    module_dates,
    short_description,
)
from .logger import logger
from .timeutil import DAY, day_bounds, iso, local_tz, now_ts, week_bounds, week_start
from .moodle import (
    INVALID_TOKEN_CODES,
    MOODLE_URL,
    APIFunction,
    MoodleAPIError,
    format_moodle_array_params,
    get_moodle_api_data,
)
from . import files, textstore
from .utils import normalize as _normalize, search_text, to_json_file


# ---------------------------------------------------------------------------
# TypedDict definitions
# ---------------------------------------------------------------------------


class UpcomingEvent(TypedDict):
    id: int
    name: str
    formattedtime: str
    url: str
    description: str
    popupname: str
    timestart: int


class Course(TypedDict):
    id: int
    fullname: str
    shortname: str
    category: int
    progress: float | None
    format: str
    startdate: int
    enddate: int


class CourseModule(TypedDict):
    id: int
    name: str
    modname: str
    url: str | None
    description: str | None
    dates: list[ActivityDate]
    restrictions: str | None
    contents: list[dict] | None


class CourseSection(TypedDict):
    name: str
    section: int
    summary: str | None
    visible: int
    uservisible: bool
    modules: list[CourseModule]


class Assignment(TypedDict):
    id: int
    # The course module id: what read_course_file and get_course_content call moduleid.
    cmid: int
    name: str
    duedate: int
    cutoffdate: int
    intro: str | None
    courseid: int
    coursename: str
    # A grade item with nothing to hand in (a quiz score, an offline mark).
    grade_only: bool
    # Files attached to the assignment (often the handout): read with read_course_file(courseid, cmid, filename).
    attachments: list[str]


class AssignmentStatus(TypedDict):
    submission_status: str | None
    grading_status: str | None
    duedate: int
    cutoffdate: int
    extensionduedate: int
    late: bool
    submitted: bool
    submitted_at: int
    graded: bool
    grade: str | None
    graded_at: int


class UpcomingDeadline(TypedDict):
    assignment_id: int
    assignment_name: str
    course_name: str
    duedate: int
    duedate_formatted: str
    submitted: bool
    submission_status: str | None


class CourseGrade(TypedDict):
    courseid: int
    course_name: str
    grade: str
    rank: str | None


class GradeItem(TypedDict):
    itemname: str
    itemtype: str | None
    grade: str | None
    range: str | None
    percentage: str | None
    weight: str | None
    feedback: str | None


class SearchResult(TypedDict):
    title: str
    url: str
    content: str
    course_name: str | None


class FileTextMatch(TypedDict):
    title: str
    url: str
    course_name: str | None
    courseid: int
    moduleid: int
    filename: str
    filepath: str
    section: str
    page: int | None
    offset: int | None
    snippet: str


class SearchReport(TypedDict):
    results: list[SearchResult]
    file_text_matches: list[FileTextMatch]
    files_searched: int
    pages_searched: int
    note: str


class RecentGrade(TypedDict):
    assignment_id: int
    name: str
    course: str
    grade: str | None
    graded_at: int
    graded_at_formatted: str | None


class SemesterDashboardCourse(TypedDict):
    id: int
    fullname: str
    shortname: str
    progress: float | None
    grade: str | None


class SemesterDashboard(TypedDict):
    courses: list[SemesterDashboardCourse]
    upcoming_deadlines: list[UpcomingDeadline]
    recent_grades: list[RecentGrade]


class ActionableTask(TypedDict):
    id: int
    name: str
    course: str
    duedate: int
    duedate_formatted: str | None
    status: str
    urgency: str
    type: str


class OverdueAssignment(TypedDict):
    id: int
    name: str
    course: str
    duedate: int
    duedate_formatted: str
    days_overdue: int
    submission_status: str | None


class RecentActivity(TypedDict):
    course: str
    type: str
    description: str
    # 0 / None when Moodle does not say when (it often does not for grades, submissions and posts).
    timestamp: int
    timestamp_formatted: str | None
    url: str | None


class CourseAnnouncement(TypedDict):
    id: int
    subject: str
    message: str
    course: str
    author: str
    date: int
    date_formatted: str


class CourseHealth(TypedDict):
    courseid: int
    coursename: str
    progress: float | None
    # The course total as Moodle shows it: points in some courses ("325.00"), so see the range and percentage.
    grade: str | None
    grade_range: str | None
    grade_percentage: str | None
    unsubmitted_count: int
    overdue_count: int
    # Assignments that take submissions.
    total_assignments: int
    # Grade-only items ("期中考個人成績"): scores entered by the teacher, nothing to hand in.
    grade_only_items: list[str]
    last_activity: str | None


class CourseProgress(TypedDict):
    courseid: int
    coursename: str
    progress_percentage: float | None
    completed_activities: int
    total_activities: int
    # "activity completion" (Moodle's completion tracking), "assignments submitted", or None.
    basis: str | None


class WeekLoad(TypedDict):
    week_start: str
    week_end: str
    # Still to hand in; those already submitted are in submitted_count.
    assignment_count: int
    submitted_count: int
    courses: list[str]
    load_level: str


class StudyLoad(TypedDict):
    weeks: list[WeekLoad]
    # Still to hand in, over all weeks.
    total_assignments: int
    heaviest_week: str | None
    average_per_week: float


class DailyBriefing(TypedDict):
    date: str
    overdue_count: int
    today_deadlines: list[UpcomingDeadline]
    recent_grades: list[RecentGrade]
    upcoming_events: list[UpcomingEvent]
    actionable_tasks_summary: list[dict]


class WeeklyReview(TypedDict):
    week_start: str
    week_end: str
    submitted_count: int
    graded_count: int
    upcoming_deadlines: list[UpcomingDeadline]
    overdue_count: int
    progress_summary: list[CourseProgress]


class MoodleAnswer(TypedDict):
    question: str
    answer: str
    data_sources: list[str]
    relevant_items: list[dict]


class RequirementItem(TypedDict):
    requirement: str
    category: str  # "deliverable", "format", "constraint", "evaluation", "deadline"
    priority: str  # "must", "should", "optional"
    source: str  # which part of the assignment text this came from


class AssignmentAnalysis(TypedDict):
    assignment_id: int
    assignment_name: str
    course_name: str
    status: str | None
    submitted: bool
    graded: bool
    duedate: int
    duedate_formatted: str | None
    days_remaining: int | None
    is_overdue: bool
    intro_length: int
    has_intro: bool
    requirements_count: int
    requirements: list[RequirementItem]
    relevant_materials_count: int
    course_progress: float | None
    course_grade: str | None


class AssignmentRequirements(TypedDict):
    assignment_id: int
    assignment_name: str
    course_name: str
    intro: str | None
    requirements: list[RequirementItem]
    deliverables: list[str]
    constraints: list[str]
    evaluation_criteria: list[str]
    deadlines: list[str]
    summary: str


class MaterialItem(TypedDict):
    title: str
    type: str  # "file", "url", "page", "forum", "assignment", "search_result"
    course_name: str
    relevance_score: float  # 0.0-1.0 how relevant to the assignment
    url: str | None
    description: str | None
    section: str | None  # which course section it's in
    reason: str  # why it was picked: where it sits relative to the assignment, words it shares


class RelevantMaterials(TypedDict):
    assignment_id: int
    assignment_name: str
    course_name: str
    # The assignment's own description (shortened) and page: the first thing to read.
    assignment_description: str | None
    assignment_url: str | None
    course_content_items: list[MaterialItem]
    # Announcements of the course that share the assignment's words.
    announcements: list[MaterialItem]
    search_results: list[MaterialItem]
    total_count: int


class SubTask(TypedDict):
    id: str  # e.g. "1.1", "2.3"
    title: str
    description: str
    estimated_effort: str  # "low", "medium", "high"
    dependencies: list[str]  # ids of subtasks this depends on
    category: str  # "research", "writing", "coding", "review", "submission"


class TaskDecomposition(TypedDict):
    assignment_id: int
    assignment_name: str
    course_name: str
    total_subtasks: int
    subtasks: list[SubTask]
    critical_path: list[str]  # ordered list of subtask ids on the critical path
    estimated_total_effort: str  # "low", "medium", "high"


class PlanStep(TypedDict):
    step_number: int
    title: str
    description: str
    subtask_ids: list[str]  # references to SubTask ids from decomposition
    estimated_duration: str  # e.g. "2-3 hours", "1 day"
    resources: list[str]  # material titles or descriptions


class ImplementationPlan(TypedDict):
    assignment_id: int
    assignment_name: str
    course_name: str
    duedate: int
    duedate_formatted: str | None
    days_remaining: int | None
    total_steps: int
    steps: list[PlanStep]
    milestones: list[str]  # key checkpoints
    risk_factors: list[str]


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

_user_id_cache: int | None = None


def _get_user_id() -> int:
    """Get the current Moodle user ID, caching the result."""
    global _user_id_cache
    if _user_id_cache is not None:
        return _user_id_cache

    data = get_moodle_api_data(APIFunction.core_webservice_get_site_info)
    _user_id_cache = glom(data, "userid")
    logger.info(f"Retrieved and cached Moodle user ID: {_user_id_cache}")
    return _user_id_cache


# ---------------------------------------------------------------------------
# Tool: get_upcoming_events (existing)
# ---------------------------------------------------------------------------


def get_upcoming_events() -> list[UpcomingEvent]:
    data = get_moodle_api_data(APIFunction.core_calendar_get_calendar_upcoming_view)

    to_json_file(data, "calendar_upcoming_view.json")

    events = [
        {
            "id": event.get("id", 0),
            "name": _text(event.get("name"), plain=True) or "",
            # formattedtime is HTML ("<a href=...>明天</a>, PM 11:59"); timestart is exact.
            "formattedtime": iso(event.get("timestart")) or _text(event.get("formattedtime"), plain=True) or "",
            "url": event.get("url") or "",
            "description": _text(event.get("description")) or "",
            "popupname": _text(event.get("popupname"), plain=True) or "",
            "timestart": event.get("timestart") or 0,
        }
        for event in data.get("events") or []
    ]

    logger.info(f"Extracted {len(events)} upcoming events")
    return events


# ---------------------------------------------------------------------------
# Tool: get_my_courses
# ---------------------------------------------------------------------------


def _name(value) -> str:
    """Moodle sends names HTML-escaped ("Quiz &amp; Solution"); give them as they are meant to read."""
    return html.unescape(value).strip() if isinstance(value, str) else (value or "")


def get_my_courses() -> list[Course]:
    user_id = _get_user_id()
    data = get_moodle_api_data(
        APIFunction.core_enrol_get_users_courses,
        params={"userid": str(user_id)},
    )

    to_json_file(data, "user_courses.json")

    spec = [
        {
            "id": "id",
            "fullname": ("fullname", _name),
            "shortname": ("shortname", _name),
            "category": Coalesce("category", default=0),
            "progress": Coalesce("progress", default=None),
            "format": Coalesce("format", default=""),
            "startdate": Coalesce("startdate", default=0),
            "enddate": Coalesce("enddate", default=0),
        }
    ]

    courses = glom(data, spec)
    logger.info(f"Extracted {len(courses)} courses")
    return courses


# ---------------------------------------------------------------------------
# Tool: get_course_content
# ---------------------------------------------------------------------------


def get_course_content(courseid: int) -> list[CourseSection]:
    data = get_moodle_api_data(
        APIFunction.core_course_get_contents,
        params={"courseid": str(courseid)},
        use_original_data=False,
    )

    to_json_file(data, f"course_content_{courseid}.json")

    module_spec = {
        "id": "id",
        "name": ("name", _name),
        "modname": "modname",
        "url": Coalesce("url", default=None),
        # Only sent when the teacher shows it on the course page; filled in below otherwise.
        "description": (Coalesce("description", default=None), short_description),
        "dates": module_dates,
        "restrictions": (Coalesce("availabilityinfo", default=None), html_to_text),
        "contents": Coalesce("contents", default=None),
    }

    section_spec = {
        "name": (Coalesce("name", default=""), _name),
        "section": "section",
        "summary": (Coalesce("summary", default=None), html_to_text),
        "visible": Coalesce("visible", default=1),
        "uservisible": Coalesce("uservisible", default=True),
        "modules": (Coalesce("modules", default=[]), [module_spec]),
    }

    sections = glom(data, [section_spec])

    # core_course_get_contents leaves out descriptions that are not shown on the course page,
    # which is most quizzes and assignments: get them from each activity type's own function.
    modules = [m for section in sections for m in section["modules"]]
    missing = {m["modname"] for m in modules
               if not m["description"] or (not m["dates"] and m["modname"] in DATED_TYPES)}
    instances = course_instances(courseid, missing) if missing else {}
    for module in modules:
        instance = instances.get(module["id"])
        if not instance:
            continue
        if not module["description"]:
            module["description"] = short_description(instance.get("intro"))
        if not module["dates"]:
            module["dates"] = instance_dates(instance)

    logger.info(f"Extracted {len(sections)} sections for course {courseid}")
    return sections


# ---------------------------------------------------------------------------
# Tool: get_assignments
# ---------------------------------------------------------------------------


def get_assignments(courseids: list[int] | None = None) -> list[Assignment]:
    params = None
    if courseids:
        params = format_moodle_array_params("courseids", courseids)

    data = get_moodle_api_data(
        APIFunction.mod_assign_get_assignments,
        params=params,
    )

    to_json_file(data, "assignments.json")

    # The response is {"courses": [{"id": ..., "fullname": ..., "assignments": [...]}]}
    courses_data = data.get("courses", [])

    result: list[Assignment] = []
    for course in courses_data:
        course_id = course.get("id", 0)
        course_name = _name(course.get("fullname", ""))
        for assign in course.get("assignments", []):
            result.append(
                {
                    "id": assign.get("id", 0),
                    "cmid": assign.get("cmid", 0),
                    "name": _name(assign.get("name", "")),
                    "duedate": assign.get("duedate") or 0,
                    "cutoffdate": assign.get("cutoffdate") or 0,
                    "intro": html_to_text(assign.get("intro")),
                    "courseid": course_id,
                    "coursename": course_name,
                    "grade_only": bool(assign.get("nosubmissions")),
                    "attachments": [f.get("filename", "") for f in assign.get("introattachments") or []],
                }
            )

    logger.info(f"Extracted {len(result)} assignments across {len(courses_data)} courses")
    return result


# ---------------------------------------------------------------------------
# Tool: get_assignment_status
# ---------------------------------------------------------------------------


def _get_assignment_dates(assignid: int) -> tuple[int, int]:
    """Due date and cut-off date of an assignment, (0, 0) if not found."""
    for assign in get_assignments():
        if assign["id"] == assignid:
            return assign["duedate"] or 0, assign["cutoffdate"] or 0
    logger.warning(f"Assignment {assignid} not found in enrolled courses")
    return 0, 0


def get_assignment_status(assignid: int, with_dates: bool = False) -> AssignmentStatus:
    """Submission and grading status of one assignment.

    mod_assign_get_submission_status does not return the assignment's due
    or cut-off date. With ``with_dates=True`` they are looked up through
    mod_assign_get_assignments (one extra request); otherwise they are 0.
    Internal callers that already have the dates leave it off.
    """
    data = get_moodle_api_data(
        APIFunction.mod_assign_get_submission_status,
        params={"assignid": str(assignid)},
        use_original_data=False,
    )

    to_json_file(data, f"assignment_status_{assignid}.json")

    # Moodle sends JSON null for fields that are not set (e.g. extensionduedate
    # when no extension was granted), so `.get(key, default)` is not enough:
    # coerce None to the default as well, otherwise the AssignmentStatus
    # output schema rejects the result.
    lastattempt = data.get("lastattempt") or {}
    # Group assignments report the submission under "teamsubmission".
    submission = lastattempt.get("teamsubmission") or lastattempt.get("submission") or {}
    submission_status = submission.get("status")
    submitted = submission_status == "submitted"
    # "feedback" is only there once a grade has been released to the student.
    feedback = data.get("feedback") or {}
    grade = feedback.get("grade") or {}
    duedate, cutoffdate = _get_assignment_dates(assignid) if with_dates else (0, 0)

    return {
        "submission_status": submission_status,
        "grading_status": lastattempt.get("gradingstatus"),
        "duedate": duedate,
        "cutoffdate": cutoffdate,
        "extensionduedate": lastattempt.get("extensionduedate") or 0,
        "late": bool(lastattempt.get("late")),
        "submitted": submitted,
        "submitted_at": (submission.get("timemodified") or 0) if submitted else 0,
        "graded": bool(lastattempt.get("graded")) or bool(feedback.get("gradefordisplay")),
        "grade": _text(feedback.get("gradefordisplay"), plain=True),
        "graded_at": grade.get("timemodified") or 0,
    }


# ---------------------------------------------------------------------------
# Tool: get_upcoming_deadlines
# ---------------------------------------------------------------------------


def get_upcoming_deadlines() -> list[UpcomingDeadline]:
    now = now_ts()
    upcoming = [a for a in get_assignments() if not a["grade_only"] and a["duedate"] > now]
    result = _upcoming(upcoming, _statuses(upcoming))
    logger.info(f"Found {len(result)} upcoming deadlines")
    return result


# ---------------------------------------------------------------------------
# Tool: get_grades
# ---------------------------------------------------------------------------


def get_grades(courseid: int | None = None) -> list[CourseGrade] | list[GradeItem]:
    if courseid:
        return _get_course_grades_detail(courseid)
    return _get_course_grades_overview()


def _get_course_grades_overview() -> list[CourseGrade]:
    user_id = _get_user_id()
    data = get_moodle_api_data(
        APIFunction.gradereport_overview_get_course_grades,
        params={"userid": str(user_id)},
    )

    to_json_file(data, "grades_overview.json")

    # Merge course names from get_my_courses
    courses = get_my_courses()
    course_map = {c["id"]: c["fullname"] for c in courses}

    grades = data.get("grades", [])
    result: list[CourseGrade] = []
    for g in grades:
        course_id = g.get("courseid", 0)
        result.append(
            {
                "courseid": course_id,
                "course_name": course_map.get(course_id, "Unknown"),
                "grade": g.get("grade", ""),
                "rank": g.get("rank"),
            }
        )

    logger.info(f"Extracted {len(result)} course grade overviews")
    return result


GRADE_TIMEOUT = 60

STATUS_WORKERS = 6
# Errors that mean no request can succeed, as opposed to one assignment being off limits.
CONNECTION_ERRORS = INVALID_TOKEN_CODES | {"no_token", "invalidlogin", "servicerequireslogin", "network_error",
                                         "http_error", "invalid_response"}
RECENTLY_GRADED_DAYS = 14
DUE_SOON_DAYS = 3

# core_course_get_updates_since names what changed in an activity.
UPDATE_NAMES = {
    "configuration": "settings changed",
    "fileupdated": "file updated",
    "contentfiles": "files changed",
    "grades": "grades changed",
    "introfiles": "description files changed",
    "gradeitems": "grades changed",
    "outcomes": "outcomes changed",
    "comments": "new comments",
    "ratings": "new ratings",
    "completion": "completion changed",
    "submissions": "submission changed",
    "usersubmissions": "submissions changed",
    "discussions": "new or changed discussions",
    "posts": "new posts",
    "entries": "new entries",
    "attempts": "attempts changed",
    "questions": "questions changed",
    "answers": "answers changed",
}


def _text(value, plain: bool = False) -> str | None:
    """Moodle grade values are strings, numbers, HTML or null; give readable text or None.

    plain drops markup and link targets (for names); otherwise HTML becomes text with links.
    """
    if value is None or value == "":
        return None
    if isinstance(value, float):
        value = f"{value:.2f}"
    value = str(value)
    if plain:
        text = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", value)).split())
    elif "<" in value or "&" in value:
        text = html_to_text(value) or ""
    else:
        text = value.strip()
    return text or None


def _get_course_grades_detail(courseid: int) -> list[GradeItem]:
    user_id = _get_user_id()
    params = {"courseid": str(courseid), "userid": str(user_id)}
    try:
        data = get_moodle_api_data(APIFunction.gradereport_user_get_grade_items, params=params,
                                   timeout=GRADE_TIMEOUT)
        to_json_file(data, f"grades_detail_{courseid}.json")
        result = _grade_items(data)
    except MoodleAPIError as e:
        if e.error_code not in {"network_error", "http_error", "invalid_response"}:
            raise
        # Some gradebooks make this call fail; the Moodle app's other grade report still works.
        logger.warning(f"gradereport_user_get_grade_items failed for course {courseid} "
                       f"({e.error_code}); trying gradereport_user_get_grades_table")
        data = get_moodle_api_data(APIFunction.gradereport_user_get_grades_table, params=params,
                                   timeout=GRADE_TIMEOUT)
        to_json_file(data, f"grades_table_{courseid}.json")
        result = _grade_table_items(data)

    logger.info(f"Extracted {len(result)} grade items for course {courseid}")
    return result


def _grade_items(data: dict) -> list[GradeItem]:
    user_grades = data.get("usergrades", [])
    if not user_grades:
        return []
    result: list[GradeItem] = []
    for item in user_grades[0].get("gradeitems", []):
        itemname = item.get("itemname")
        if isinstance(itemname, dict):  # some versions wrap it
            itemname = itemname.get("value")
        itemtype = item.get("itemtype")
        if not itemname:
            itemname = {"course": "Course total", "category": "Category total"}.get(itemtype, "(unnamed)")
        result.append({
            "itemname": _text(itemname, plain=True) or "(unnamed)",
            "itemtype": itemtype,
            "grade": _text(item.get("gradeformatted")) or _text(item.get("graderaw")),
            "range": _text(item.get("rangeformatted")),
            "percentage": _text(item.get("percentageformatted")),
            "weight": _text(item.get("weightformatted")),
            "feedback": _text(item.get("feedback")),
        })
    return result


def _grade_table_items(data: dict) -> list[GradeItem]:
    """Rows of gradereport_user_get_grades_table: every cell is {"content": html, ...}."""
    tables = data.get("tables", [])
    if not tables:
        return []
    result: list[GradeItem] = []
    for row in tables[0].get("tabledata", []):
        if not isinstance(row, dict) or "grade" not in row:
            continue  # category headings and spacer rows
        def cell(key, plain=False):
            value = row.get(key)
            return _text(value.get("content"), plain) if isinstance(value, dict) else None

        name_cell = row.get("itemname") or {}
        name_html = name_cell.get("content", "") if isinstance(name_cell, dict) else ""
        itemtype = "mod" if "/mod/" in name_html else None  # the table does not say more
        result.append({
            "itemname": cell("itemname", plain=True) or "(unnamed)",
            "itemtype": itemtype,
            "grade": cell("grade"),
            "range": cell("range"),
            "percentage": cell("percentage"),
            "weight": cell("weight"),
            "feedback": cell("feedback"),
        })
    return result


# ---------------------------------------------------------------------------
# Tool: search_course_materials
# ---------------------------------------------------------------------------


MAX_TEXT_MATCHES = 20
MAX_TEXT_MATCHES_PER_FILE = 3


def search_course_materials(query: str, file_text: bool = True) -> SearchReport:
    """Search the user's course materials for a query string.

    Moodle global search (core_search_*) is an optional subsystem that is
    disabled by default and needs a configured search engine, so it cannot be
    relied on. Instead we search client-side over the contents of the enrolled
    courses, matching section names, activity names, file names and activity
    descriptions, and the text of the files already read with read_course_file
    (textstore.py) unless file_text is false. A result has the whole query in it,
    or every word of it.
    """
    needle = search_text(query)
    # "Chapter 6" / "第六章" / "ch6" is one term, so "6" alone does not match every date.
    terms = re.findall(r"chapter \d+|\S+", needle)
    results: list[SearchResult] = []
    ranked: list[tuple[tuple[bool, int], FileTextMatch, textstore.Page]] = []
    files_searched = pages_searched = 0
    if needle:
        owner = _text_owner() if file_text else None
        stored = textstore.courses(owner) if owner else set()
        for course in get_my_courses():
            try:
                sections = get_course_content(course["id"])
            except MoodleAPIError as e:
                logger.warning(f"Skipping course {course['id']} in search: {e}")
                continue
            results.extend(_name_matches(course, sections, needle, terms))
            if course["id"] in stored:
                try:
                    found, searched, pages = _text_matches(owner, course, sections, needle, terms)
                except Exception as e:
                    logger.warning(f"Could not search the file text of course {course['id']}: {e}")
                    continue
                ranked.extend(found)
                files_searched += searched
                pages_searched += pages

    ranked.sort(key=lambda item: item[0], reverse=True)  # stable: files keep their order on a tie
    matches = [_with_snippet(owner, match, page, needle, terms) for _, match, page in ranked[:MAX_TEXT_MATCHES]]
    logger.info(f"Search for '{query}' matched {len(results)} materials by name and "
                f"{len(ranked)} pages in {files_searched} files read")
    return {
        "results": results,
        "file_text_matches": matches,
        "files_searched": files_searched,
        "pages_searched": pages_searched,
        "note": _search_note(files_searched, pages_searched, len(ranked)),
    }


def _name_matches(course: Course, sections: list[CourseSection], needle: str, terms: list[str]) -> list[SearchResult]:
    results: list[SearchResult] = []
    for section in sections:
        section_name = section.get("name") or ""
        for module in section.get("modules", []):
            name = module.get("name") or ""
            filenames = [
                c.get("filename", "")
                for c in (module.get("contents") or [])
                if isinstance(c, dict)
            ]
            haystack = search_text(" ".join([name, section_name, *filenames, module.get("description") or ""]))
            if needle in haystack or all(term in haystack for term in terms):
                results.append(
                    {
                        "title": name,
                        "url": module.get("url") or "",
                        "content": section_name,
                        "course_name": course.get("fullname"),
                    }
                )
    return results


def _text_owner() -> str | None:
    try:
        return files.text_owner()
    except Exception as e:
        logger.warning(f"File text is not searched: {e}")
        return None


def _text_matches(owner: str, course: Course, sections: list[CourseSection], needle: str,
                  terms: list[str]) -> tuple[list[tuple[tuple[bool, int], FileTextMatch, textstore.Page]], int, int]:
    """Pages of a course's files read so far that match, ranked, with how many files and pages were searched.

    Only the text of a file as Moodle lists it now counts: a file replaced since it was read
    (another size or time) or removed is not searched. The matches have no snippet yet: only
    those shown get one (_with_snippet), as it needs the page's text as read.
    """
    module_urls = {m["id"]: m.get("url") or "" for section in sections for m in section["modules"]}
    current = {files.url_key(fileurl): metadata for metadata, fileurl in files._files(course["id"])}
    found: list[tuple[tuple[bool, int], FileTextMatch, textstore.Page]] = []
    searched: set[str] = set()
    pages = 0
    file_hits: list[tuple[tuple[bool, int], FileTextMatch, textstore.Page]] = []
    last_url = None
    for page in textstore.pages(owner, course["id"]) + [None]:
        if page is None or page.url != last_url:
            file_hits.sort(key=lambda item: item[0], reverse=True)
            found.extend(file_hits[:MAX_TEXT_MATCHES_PER_FILE])
            file_hits = []
        if page is None:
            break
        last_url = page.url
        metadata = current.get(page.url)
        if metadata is None or (int(metadata["filesize"] or 0), int(metadata["timemodified"] or 0)) \
                != (page.filesize, page.timemodified):
            continue
        searched.add(page.url)
        pages += 1
        whole = needle in page.norm
        if not whole and not all(term in page.norm for term in terms):
            continue
        hits = page.norm.count(needle) if whole else sum(page.norm.count(term) for term in terms)
        paged = page.kind in files.PAGED_KINDS
        file_hits.append(((whole, hits), {
            "title": metadata["module"],
            "url": module_urls.get(metadata["moduleid"], ""),
            "course_name": course.get("fullname"),
            "courseid": course["id"],
            "moduleid": metadata["moduleid"],
            "filename": metadata["filename"],
            "filepath": metadata["filepath"],
            "section": metadata["section"],
            "page": page.page + 1 if paged else None,
            "offset": None,
            "snippet": "",
        }, page))
    return found, len(searched), pages


def _with_snippet(owner: str, match: FileTextMatch, page: textstore.Page, needle: str,
                  terms: list[str]) -> FileTextMatch:
    """A match with a snippet of the page around the query and, for a file without pages, the
    offset to read from. Normalized text stands in when the query is not there as written."""
    text = textstore.text(owner, page.url, page.page)
    position = _match_position(text, needle, terms)
    if position is None:
        return {**match, "snippet": _snippet(page.norm, _match_position(page.norm, needle, terms) or 0)}
    offset = None if page.kind in files.PAGED_KINDS else max(0, position - 200)
    return {**match, "offset": offset, "snippet": _snippet(text, position)}


def _match_position(text: str, needle: str, terms: list[str]) -> int | None:
    """Where in a text the query is: the whole of it, else its earliest word.

    None when it is not there as written: normalizing found it ("chapter 6" for 第六章, or words
    on two lines), and the caller looks in the normalized text instead."""
    lowered = text.lower()
    whole = lowered.find(needle)
    if whole >= 0:
        return whole
    positions = [p for p in (lowered.find(term) for term in terms) if p >= 0]
    return min(positions) if positions else None


def _snippet(text: str, position: int, before: int = 80, after: int = 220) -> str:
    start, end = max(0, position - before), min(len(text), position + after)
    return ("…" if start else "") + " ".join(text[start:end].split()) + ("…" if end < len(text) else "")


def _search_note(files_searched: int, pages_searched: int, matched_pages: int) -> str:
    if not textstore.enabled():
        return (f"Matched names, section titles, file names and descriptions only: file text is not kept "
                f"({textstore.TEXT_STORE_ENV}=off).")
    if not files_searched:
        return ("Matched names, section titles, file names and descriptions only: no file has been read yet. "
                "read_course_file keeps the text of the pages it reads, and later searches look inside it.")
    note = (f"Also searched the text of the {files_searched} file(s) read so far ({pages_searched} pages); "
            "other files were matched by name only. A file text match gives the page (or offset) to pass "
            "to read_course_file.")
    if matched_pages > MAX_TEXT_MATCHES:
        note += f" Showing the best {MAX_TEXT_MATCHES} of {matched_pages} matching pages."
    return note


# ---------------------------------------------------------------------------
# Tool: semester_dashboard
# ---------------------------------------------------------------------------


def semester_dashboard() -> SemesterDashboard:
    courses: list[Course] = []
    try:
        courses = get_my_courses()
    except Exception as e:
        logger.warning(f"Failed to fetch courses for dashboard: {e}")

    # The summary is built on these: if they cannot be read, say so instead of reporting zeros.
    assignments = get_assignments()
    statuses = _statuses(assignments)

    grade_overview: list[CourseGrade] = []
    try:
        grade_overview = _get_course_grades_overview()
    except Exception as e:
        logger.warning(f"Failed to fetch grades for dashboard: {e}")

    dashboard_courses: list[SemesterDashboardCourse] = []
    for c in courses:
        progress = c["progress"]
        try:
            progress = _progress(c, assignments, statuses)["progress_percentage"]
        except Exception as e:
            logger.warning(f"Could not work out progress for course {c['id']}: {e}")
        dashboard_courses.append(
            {
                "id": c["id"],
                "fullname": c["fullname"],
                "shortname": c["shortname"],
                "progress": progress,
                "grade": _course_grade(grade_overview, c["id"]),
            }
        )

    return {
        "courses": dashboard_courses,
        "upcoming_deadlines": _upcoming(assignments, statuses),
        "recent_grades": _recent_grades(assignments, statuses, now_ts() - RECENTLY_GRADED_DAYS * DAY),
    }


# ---------------------------------------------------------------------------
# Tool: get_actionable_tasks
# ---------------------------------------------------------------------------


def get_actionable_tasks() -> list[ActionableTask]:
    """Returns prioritized list of tasks needing action, sorted by urgency."""
    assignments = get_assignments()
    tasks = _tasks(assignments, _statuses(assignments))
    logger.info(f"Found {len(tasks)} actionable tasks")
    return tasks


# ---------------------------------------------------------------------------
# Tool: get_overdue_assignments
# ---------------------------------------------------------------------------


def get_overdue_assignments() -> list[OverdueAssignment]:
    """Returns assignments past due date that are unsubmitted, sorted by most overdue first."""
    now = now_ts()
    past = [a for a in get_assignments() if not a["grade_only"] and 0 < a["duedate"] < now]
    overdue = _overdue(past, _statuses(past))
    logger.info(f"Found {len(overdue)} overdue assignments")
    return overdue


# ---------------------------------------------------------------------------
# Tool: get_recent_activity
# ---------------------------------------------------------------------------


def get_recent_activity(since: int | None = None) -> list[RecentActivity]:
    """Returns recent activity/updates across courses."""
    if since is None:
        since = now_ts() - 7 * DAY

    activities: list[RecentActivity] = []
    errors: list[MoodleAPIError] = []
    courses = get_my_courses()
    for course in courses:
        try:
            data = get_moodle_api_data(
                APIFunction.core_course_get_updates_since,
                params={"courseid": str(course["id"]), "since": str(since)},
            )
        except MoodleAPIError as e:
            logger.warning(f"Course updates API unavailable for course {course['id']}: {e}")
            errors.append(e)
            continue
        to_json_file(data, f"course_updates_{course['id']}.json")

        # {"instances": [{"contextlevel": "module", "id": <cmid>, "updates": [{"name", "timeupdated"}]}]}
        instances = [i for i in (data.get("instances") or []) if i.get("updates")]
        if not instances:
            continue
        try:
            modules = _modules(_raw_contents(course["id"]))
        except MoodleAPIError as e:
            logger.warning(f"Could not name the updated activities in course {course['id']}: {e}")
            modules = {}

        for inst in instances:
            updates = sorted(inst["updates"], key=lambda u: u.get("timeupdated") or 0, reverse=True)
            when = max(u.get("timeupdated") or 0 for u in updates)
            changes = ", ".join(dict.fromkeys(UPDATE_NAMES.get(u.get("name"), u.get("name") or "changed")
                                              for u in updates))
            module = modules.get(inst.get("id")) or {}
            if not when and module.get("modname") == "forum":
                when = _forum_update_time(module, updates, since)
            if inst.get("contextlevel") == "module":
                what = f"{_name(module.get('name')) or 'Activity ' + str(inst.get('id'))} ({module.get('modname', 'activity')})"
            else:
                what = inst.get("contextlevel") or "course"
            activities.append(
                {
                    "course": course["fullname"],
                    "type": module.get("modname") or inst.get("contextlevel") or "update",
                    "description": f"{what}: {changes}" + ("" if when else " (time not given by Moodle)"),
                    "timestamp": when,
                    "timestamp_formatted": iso(when),
                    "url": module.get("url"),
                }
            )

    if errors and len(errors) == len(courses):
        raise errors[0]

    # Newest first; changes without a time go last.
    activities.sort(key=lambda x: x["timestamp"], reverse=True)
    logger.info(f"Found {len(activities)} recent activities since {since}")
    return activities


def _forum_update_time(module: dict, updates: list[dict], since: int) -> int:
    """When a forum changed: core_course_get_updates_since names the discussions but gives no time.

    The newest of those discussions (or, if they cannot be matched, of any changed since `since`).
    0 if the forum cannot be read."""
    if not module.get("instance"):
        return 0
    try:
        data = get_moodle_api_data(APIFunction.mod_forum_get_forum_discussions,
                                   params={"forumid": str(module["instance"]), "page": "0", "perpage": "20"})
    except MoodleAPIError as e:
        logger.warning(f"Could not read forum {module['instance']} for its update time: {e}")
        return 0
    discussions = data.get("discussions", []) if isinstance(data, dict) else data or []
    itemids = {i for u in updates for i in u.get("itemids") or []}

    def changed(d: dict) -> int:
        return max(d.get("timemodified") or 0, d.get("modified") or 0, d.get("created") or 0)

    # The discussion's id is "discussion" in this answer ("id" is its first post), "id" in some versions.
    named = [changed(d) for d in discussions if d.get("discussion", d.get("id")) in itemids]
    times = named or [t for t in map(changed, discussions) if t >= since]
    return max(times, default=0)


# ---------------------------------------------------------------------------
# Tool: get_course_announcements
# ---------------------------------------------------------------------------


def get_course_announcements(courseid: int | None = None) -> list[CourseAnnouncement]:
    """Gets announcements from course news forums."""
    announcements: list[CourseAnnouncement] = []

    courses = get_my_courses()
    if courseid:
        course_ids = [courseid]
        course_map = {c["id"]: c["fullname"] for c in courses if c["id"] == courseid}
    else:
        course_ids = [c["id"] for c in courses]
        course_map = {c["id"]: c["fullname"] for c in courses}

    params = format_moodle_array_params("courseids", course_ids)
    try:
        forums_data = get_moodle_api_data(
            APIFunction.mod_forum_get_forums_by_courses,
            params=params,
        )
    except MoodleAPIError as e:
        logger.warning(f"Forum API unavailable: {e}")
        return announcements

    to_json_file(forums_data, "forums.json")

    forums_list = forums_data if isinstance(forums_data, list) else forums_data.get("forums", [])

    # News forums ("公告") hold the announcements.
    for forum in forums_list:
        if forum.get("type", "") != "news":
            continue

        forum_id = forum.get("id", 0)
        course_name = course_map.get(forum.get("course", 0), "")

        try:
            discussions_data = get_moodle_api_data(
                APIFunction.mod_forum_get_forum_discussions,
                # page defaults to -1; Moodle computes the offset as page * perpage
                params={"forumid": str(forum_id), "page": "0", "perpage": "20"},
            )
        except MoodleAPIError as e:
            logger.warning(f"Could not get discussions for forum {forum_id}: {e}")
            continue

        to_json_file(discussions_data, f"forum_discussions_{forum_id}.json")

        discussion_list = discussions_data.get("discussions", []) if isinstance(discussions_data, dict) else discussions_data
        for disc in discussion_list:
            created = disc.get("created", 0) or disc.get("timemodified", 0)
            announcements.append(
                {
                    "id": disc.get("id", 0),
                    "subject": _text(disc.get("subject"), plain=True) or "",
                    "message": html_to_text(disc.get("message")) or "",
                    "course": course_name,
                    "author": disc.get("userfullname", ""),
                    "date": created,
                    "date_formatted": iso(created) or "",
                }
            )

    announcements.sort(key=lambda x: x["date"], reverse=True)
    logger.info(f"Found {len(announcements)} announcements")
    return announcements


# ---------------------------------------------------------------------------
# Tool: get_course_health
# ---------------------------------------------------------------------------


def get_course_health(courseid: int) -> CourseHealth:
    """Overall health check for a course: progress, grades, unsubmitted/overdue counts."""
    now = now_ts()
    courses = get_my_courses()
    course = next((c for c in courses if c["id"] == courseid), None)
    course_name = course["fullname"] if course else ""

    sections: list[dict] = []
    try:
        sections = _raw_contents(courseid)
    except MoodleAPIError as e:
        logger.warning(f"Could not fetch course content for course {courseid}: {e}")

    all_assignments = get_assignments(courseids=[courseid])
    assignments = [a for a in all_assignments if not a["grade_only"]]
    statuses = _statuses(assignments)

    progress = None
    if course:
        try:
            progress = _progress(course, assignments, statuses, sections)["progress_percentage"]
        except Exception as e:
            logger.warning(f"Could not work out progress for course {courseid}: {e}")

    # The course total from the user report, which also gives its range and percentage: the overview
    # alone shows points in some courses ("325.00" out of 400), which read like a percentage.
    grade = grade_range = grade_percentage = None
    try:
        total = next((item for item in _get_course_grades_detail(courseid)
                      if item["itemtype"] == "course" and item["grade"] and item["grade"].strip() != "-"), None)
        if total:
            grade, grade_range, grade_percentage = total["grade"], total["range"], total["percentage"]
    except Exception as e:
        logger.warning(f"Could not fetch grades for course {courseid}: {e}")
    if grade is None:
        try:
            grade = _course_grade(_get_course_grades_overview(), courseid)
        except Exception as e:
            logger.warning(f"Could not fetch the grade overview: {e}")

    unsubmitted = [a for a in assignments if a["id"] in statuses and not statuses[a["id"]]["submitted"]]
    overdue = [a for a in unsubmitted if 0 < a["duedate"] < now]

    # The newest file in the course: when a teacher last uploaded or replaced something.
    last = max((c.get("timemodified") or c.get("timecreated") or 0
                for m in _modules(sections).values() for c in m.get("contents") or []), default=0)

    return {
        "courseid": courseid,
        "coursename": course_name,
        "progress": progress,
        "grade": grade,
        "grade_range": grade_range,
        "grade_percentage": grade_percentage,
        "unsubmitted_count": len(unsubmitted),
        "overdue_count": len(overdue),
        "total_assignments": len(assignments),
        "grade_only_items": [a["name"] for a in all_assignments if a["grade_only"]],
        "last_activity": iso(last),
    }


# ---------------------------------------------------------------------------
# Tool: get_course_progress
# ---------------------------------------------------------------------------


def get_course_progress(courseid: int | None = None) -> list[CourseProgress]:
    """Progress/completion for courses. Optionally specify a course ID, or get all courses."""
    courses = get_my_courses()
    if courseid:
        courses = [c for c in courses if c["id"] == courseid]

    assignments = get_assignments(courseids=[c["id"] for c in courses]) if courses else []
    statuses: dict[int, AssignmentStatus] = {}
    results: list[CourseProgress] = []
    for course in courses:
        try:
            sections = _raw_contents(course["id"])
        except MoodleAPIError as e:
            logger.warning(f"Could not fetch course content for course {course['id']}: {e}")
            sections = []
        if not _tracked_completion(sections)[1]:
            own = [a for a in assignments if a["courseid"] == course["id"]]
            statuses.update(_statuses(own))
        results.append(_progress(course, assignments, statuses, sections))

    logger.info(f"Calculated progress for {len(results)} courses")
    return results


# ---------------------------------------------------------------------------
# Tool: get_study_load
# ---------------------------------------------------------------------------


def get_study_load() -> StudyLoad:
    """Assignments still to hand in (from this week on), counted per week; those already handed in
    are counted apart and add no load."""
    this_monday, _ = week_bounds()
    start = int(this_monday.timestamp())
    relevant = [a for a in get_assignments() if not a["grade_only"] and a["duedate"] >= start]
    statuses = _statuses(relevant)

    def handed_in(a: Assignment) -> bool:
        return bool(statuses.get(a["id"]) and statuses[a["id"]]["submitted"])

    week_map: dict[str, list[Assignment]] = defaultdict(list)
    for a in relevant:
        week_map[week_start(a["duedate"]).date().isoformat()].append(a)

    weeks: list[WeekLoad] = []
    for monday, week_assignments in sorted(week_map.items()):
        pending = [a for a in week_assignments if not handed_in(a)]
        count = len(pending)
        weeks.append(
            {
                "week_start": monday,
                "week_end": (datetime.fromisoformat(monday) + timedelta(days=6)).date().isoformat(),
                "assignment_count": count,
                "submitted_count": len(week_assignments) - count,
                "courses": sorted(set(a["coursename"] for a in pending)),
                "load_level": "none" if not count else "light" if count <= 2 else "medium" if count <= 4 else "heavy",
            }
        )

    busy = [w for w in weeks if w["assignment_count"]]
    total = sum(w["assignment_count"] for w in weeks)
    return {
        "weeks": weeks,
        "total_assignments": total,
        "heaviest_week": max(busy, key=lambda w: w["assignment_count"])["week_start"] if busy else None,
        "average_per_week": round(total / len(weeks), 1) if weeks else 0.0,
    }


# ---------------------------------------------------------------------------
# Tool: daily_briefing
# ---------------------------------------------------------------------------


def daily_briefing() -> DailyBriefing:
    """Aggregated daily summary: overdue count, today's deadlines, recent grades, upcoming events, actionable tasks."""
    today_start, today_end = day_bounds()

    # The summary is built on these: if they cannot be read, say so instead of reporting zeros.
    assignments = get_assignments()
    statuses = _statuses(assignments)

    start, end = int(today_start.timestamp()), int(today_end.timestamp())
    today_deadlines = [d for d in _upcoming(assignments, statuses) if start <= d["duedate"] < end]

    upcoming_events: list[UpcomingEvent] = []
    try:
        # An assignment's event carries its whole description: a summary keeps the start of it.
        upcoming_events = [{**e, "description": _brief(e["description"]) or ""} for e in get_upcoming_events()]
    except Exception as e:
        logger.warning(f"Failed to fetch events for briefing: {e}")

    urgency_counts: dict[str, int] = {}
    for t in _tasks(assignments, statuses):
        urgency_counts[t["urgency"]] = urgency_counts.get(t["urgency"], 0) + 1

    return {
        "date": today_start.date().isoformat(),
        "overdue_count": len(_overdue(assignments, statuses)),
        "today_deadlines": today_deadlines,
        "recent_grades": _recent_grades(assignments, statuses, now_ts() - 7 * DAY),
        "upcoming_events": upcoming_events,
        "actionable_tasks_summary": [{"urgency": k, "count": v} for k, v in urgency_counts.items()],
    }


# ---------------------------------------------------------------------------
# Tool: weekly_review
# ---------------------------------------------------------------------------


def weekly_review() -> WeeklyReview:
    """This week (Monday to Sunday, local time): what was handed in and graded, and what is coming."""
    monday, next_monday = week_bounds()
    start, end = int(monday.timestamp()), int(next_monday.timestamp())

    # The summary is built on these: if they cannot be read, say so instead of reporting zeros.
    assignments = get_assignments()
    statuses = _statuses(assignments)

    submitted_count = sum(1 for s in statuses.values() if start <= s["submitted_at"] < end)
    graded_count = sum(1 for s in statuses.values() if s["graded"] and start <= s["graded_at"] < end)
    # Due from now until the end of next week.
    upcoming = [d for d in _upcoming(assignments, statuses) if d["duedate"] < end + 7 * DAY]

    progress_summary: list[CourseProgress] = []
    try:
        progress_summary = get_course_progress()
    except Exception as e:
        logger.warning(f"Failed to fetch progress for weekly review: {e}")

    return {
        "week_start": monday.date().isoformat(),
        "week_end": (next_monday - timedelta(days=1)).date().isoformat(),
        "submitted_count": submitted_count,
        "graded_count": graded_count,
        "upcoming_deadlines": upcoming,
        "overdue_count": len(_overdue(assignments, statuses)),
        "progress_summary": progress_summary,
    }


# ---------------------------------------------------------------------------
# Tool: ask_moodle
# ---------------------------------------------------------------------------


def ask_moodle(question: str) -> MoodleAnswer:
    """Answer a question in plain words (English or Chinese) by looking in the right places.

    Recognises deadlines, grades, courses, assignments, announcements, schedule, exams and
    material searches, a course named in the question, and today / tomorrow / this week / next week.
    """
    q = question.lower()
    sources_used: list[str] = []
    items: list[dict] = []
    answer: list[str] = []

    sources = {source for source, words in _QUESTION_KEYWORDS.items() if _mentions(q, words)}
    window = _question_window(question)

    all_courses = get_my_courses()
    named = _courses_named(q, all_courses)
    courses = named or all_courses
    course_ids = {c["id"] for c in courses}
    if named:
        answer.append("About " + ", ".join(c["fullname"] for c in named) + ".")
    if not sources:
        if window:  # "今天有什麼？"
            sources = {"deadlines", "schedule"}
        else:
            sources = {"deadlines", "assignments", "exams", "announcements"} if named else {"deadlines", "courses"}
    if window and not sources & {"deadlines", "schedule", "assignments", "exams"}:
        sources.add("deadlines")
    if window:
        answer.append(f"Between {iso(window[0])[:10]} and {iso(window[1] - 1)[:10]}.")

    def in_window(timestamp: int | None) -> bool:
        return window is None or bool(timestamp and window[0] <= timestamp < window[1])

    def attempt(source: str, fetch):
        try:
            fetch()
            sources_used.append(source)
        except Exception as e:
            answer.append(f"Could not read {source}: {e}")

    def deadlines():
        found = [d for d in get_upcoming_deadlines()
                 if (not named or d["course_name"] in {c["fullname"] for c in named}) and in_window(d["duedate"])]
        items.extend({"type": "deadline", "data": d} for d in found[:10])
        answer.append(f"{len(found)} upcoming deadline(s)." if found else "No upcoming deadlines.")

    def assignments():
        tasks = [t for t in get_actionable_tasks()
                 if (not named or t["course"] in {c["fullname"] for c in named}) and in_window(t["duedate"] or None)]
        open_tasks = [t for t in tasks if t["urgency"] != "recently_graded"]
        items.extend({"type": "task", "data": t} for t in open_tasks[:10])
        answer.append(f"{len(open_tasks)} assignment(s) to do, "
                      f"{sum(1 for t in open_tasks if t['urgency'] == 'overdue')} overdue.")

    def grades():
        overview = [g for g in _get_course_grades_overview() if g["courseid"] in course_ids]
        graded = [g for g in overview if _course_grade(overview, g["courseid"])]
        items.extend({"type": "grade", "data": g} for g in graded)
        answer.append(f"Course totals for {len(graded)} course(s)." if graded else "No course grades yet.")
        if named:
            for course in named:
                items.extend({"type": "grade_item", "data": {"course": course["fullname"], **g}}
                             for g in _get_course_grades_detail(course["id"]))

    def course_list():
        items.extend({"type": "course", "data": {"id": c["id"], "name": c["fullname"]}} for c in courses)
        answer.append(f"Enrolled in {len(all_courses)} course(s).")

    def announcements():
        found = [a for c in named for a in get_course_announcements(c["id"])] if named else get_course_announcements()
        if window:
            found = [a for a in found if in_window(a["date"])]
        items.extend({"type": "announcement", "data": {**a, "message": _brief(a["message"]) or ""}}
                     for a in found[:5])
        answer.append(f"{len(found)} announcement(s)." if found else "No announcements.")

    def schedule():
        events = [e for e in get_upcoming_events() if in_window(e["timestart"])]
        if named:
            events = [e for e in events if _event_in_courses(e, named)]
        items.extend({"type": "event", "data": {**e, "description": _brief(e["description"]) or ""}}
                     for e in events[:10])
        answer.append(f"{len(events)} calendar event(s)." if window else f"{len(events)} upcoming calendar event(s).")

    def exams():
        found = _exams(courses, named)
        # 期末考 asks for finals only, 小考 for quizzes; "考試" for any.
        kinds = {kind for kind, pattern in _EXAM_KINDS if pattern.search(q)}
        if kinds:
            found = [e for e in found if e["kind"] in kinds] or found
        today = int(day_bounds()[0].timestamp())
        if window:
            inside = [e for e in found if in_window(e["time"])]
            later = sorted((e for e in found if e["time"] >= window[1]), key=lambda e: e["time"])[:3]
            items.extend({"type": "exam", "data": e} for e in inside[:10])
            if inside:
                answer.append(f"{len(inside)} exam(s) in that period: " + _exam_lines(inside) + ".")
            else:
                answer.append("No exams found in that period.")
            if later and not inside:
                items.extend({"type": "exam", "data": {**e, "after_the_period": True}} for e in later)
                answer.append("The next ones: " + _exam_lines(later) + ".")
            # Pages and files whose time is only inside: worth opening. Not posts that name no date.
            undated = [e for e in found if not e["time"] and "open it" in e["source"]][:3]
            if undated:
                items.extend({"type": "exam", "data": {**e, "time_unknown": True}} for e in undated)
                answer.append("No date found for: " + "; ".join(e["name"] for e in undated)
                              + " (open each to see when).")
            return
        upcoming = sorted((e for e in found if e["time"] >= today), key=lambda e: e["time"])
        undated = [e for e in found if not e["time"]]
        past = sorted((e for e in found if 0 < e["time"] < today), key=lambda e: -e["time"])
        found = upcoming + undated + past
        items.extend({"type": "exam", "data": e} for e in found[:10])
        if not found:
            answer.append("No exams found in quizzes, the calendar or announcements; details may be in course files.")
            return
        answer.append(f"{len(found)} exam(s)/quiz(zes)"
                      + (": " + _exam_lines(upcoming or undated) if upcoming or undated else ", all in the past")
                      + ". Times come from Moodle's quiz settings, the calendar, or dates written in descriptions "
                        "and announcements (see each item's source); check the item before relying on it.")

    def search():
        query = re.sub(_QUESTION_FILLER, " ", question)
        for word in _QUESTION_KEYWORDS["search"] + [n for c in named for n in _course_names(c["fullname"])]:
            query = re.sub(re.escape(word), " ", query, flags=re.I)
        keywords = _keywords(query)
        found = []
        for course in courses:
            for section in get_course_content(course["id"]):
                for module in section.get("modules") or []:
                    text = " ".join([section.get("name") or "", module.get("name") or "", module.get("description") or "",
                                     *[c.get("filename", "") for c in module.get("contents") or []]])
                    score = _keyword_score(text, keywords) if keywords else 0
                    if score >= 0.4:
                        found.append((score, {"title": module.get("name"), "url": module.get("url"),
                                              "section": section.get("name"), "course": course["fullname"],
                                              "type": module.get("modname")}))
        found.sort(key=lambda f: -f[0])
        items.extend({"type": "search_result", "data": f} for _, f in found[:8])
        answer.append(f"{len(found)} matching item(s) in the course materials." if found
                      else "Nothing in the course materials matched.")

    fetchers = {"deadlines": deadlines, "assignments": assignments, "grades": grades, "courses": course_list,
                "announcements": announcements, "schedule": schedule, "exams": exams, "search": search}
    for source, fetch in fetchers.items():
        if source in sources:
            attempt(source, fetch)

    return {
        "question": question,
        "answer": " ".join(answer) if answer else "No relevant information found.",
        "data_sources": sources_used,
        "relevant_items": items,
    }


# ---------------------------------------------------------------------------
# Tool: analyze_assignment
# ---------------------------------------------------------------------------


def _extract_requirements_from_intro(intro: str | None) -> list[RequirementItem]:
    """Requirements in an assignment description (plain text from get_assignments), English or Chinese."""
    if not intro:
        return []
    text = html_to_text(intro) if "<" in intro else intro

    requirements: list[RequirementItem] = []
    for piece in _requirement_pieces(text):
        lowered = piece.lower()
        category = _category(lowered)
        if _mentions(lowered, _NOT_NEEDED):
            priority = "optional"
        elif _mentions(lowered, _MUST):
            priority = "must"
        elif _mentions(lowered, _SHOULD):
            priority = "should"
        else:
            priority = "optional"
        requirements.append({"requirement": piece, "category": category, "priority": priority, "source": "intro"})
    return requirements


def analyze_assignment(assignid: int) -> AssignmentAnalysis:
    """Comprehensive analysis of an assignment: status, requirements, materials, progress."""
    now = now_ts()
    assignment = _find_assignment(assignid, "analyze_assignment")

    status = None
    try:
        status = get_assignment_status(assignid)
    except Exception as e:
        logger.warning(f"Could not get status for assignment {assignid}: {e}")
    submitted = bool(status and status["submitted"])

    duedate = assignment["duedate"]
    days_remaining = (duedate - now) // DAY if duedate > 0 else None

    intro = assignment.get("intro")
    requirements = _extract_requirements_from_intro(intro)

    course_progress = None
    try:
        course = next((c for c in get_my_courses() if c["id"] == assignment["courseid"]), None)
        if course:
            course_progress = _progress(course)["progress_percentage"]
    except Exception as e:
        logger.warning(f"Could not work out progress for course {assignment['courseid']}: {e}")

    materials_count = 0
    try:
        materials_count = len(_materials_for(assignment))
    except Exception as e:
        logger.warning(f"Could not fetch course content for course {assignment['courseid']}: {e}")

    return {
        "assignment_id": assignid,
        "assignment_name": assignment["name"],
        "course_name": assignment["coursename"],
        "status": status["submission_status"] if status else None,
        "submitted": submitted,
        "graded": bool(status and status["graded"]),
        "duedate": duedate,
        "duedate_formatted": iso(duedate),
        "days_remaining": days_remaining,
        "is_overdue": 0 < duedate < now and not submitted and not assignment["grade_only"],
        "intro_length": len(intro) if intro else 0,
        "has_intro": bool(intro and intro.strip()),
        "requirements_count": len(requirements),
        "requirements": requirements[:10],
        "relevant_materials_count": materials_count,
        "course_progress": course_progress,
        # The grade of this assignment, once released.
        "course_grade": status["grade"] if status else None,
    }


# ---------------------------------------------------------------------------
# Tool: extract_assignment_requirements
# ---------------------------------------------------------------------------


def extract_assignment_requirements(assignid: int) -> AssignmentRequirements:
    """Extract and structure requirements, deliverables, constraints, and evaluation criteria from an assignment."""
    return _requirements_for(_find_assignment(assignid, "extract_assignment_requirements"))


# ---------------------------------------------------------------------------
# Tool: find_relevant_materials
# ---------------------------------------------------------------------------


def find_relevant_materials(assignid: int) -> RelevantMaterials:
    """Course materials for an assignment, nearest first, plus matches for its name in all courses."""
    assignment = _find_assignment(assignid, "find_relevant_materials")

    content_items: list[MaterialItem] = []
    try:
        content_items = _materials_for(assignment)
    except MoodleAPIError as e:
        logger.warning(f"Could not fetch course content for course {assignment['courseid']}: {e}")

    # Matches for the assignment's name in every course, for names such as "Chapter 6 project". Only
    # English words are searched: a search needs all of them, which Chinese character pairs rarely meet.
    search_results: list[MaterialItem] = []
    keywords = [k for k in _keywords(assignment["name"]) if k.isascii() and not re.fullmatch(r"[a-z]+\d+", k)]
    if keywords:
        seen = {item["url"] for item in content_items}
        try:
            for r in search_course_materials(" ".join(keywords[:3]), file_text=False)["results"][:10]:
                if r.get("url") in seen:
                    continue
                search_results.append(
                    {
                        "title": r.get("title", ""),
                        "type": "search_result",
                        "course_name": r.get("course_name") or assignment["coursename"],
                        "relevance_score": round(_keyword_score(r.get("title", ""), keywords), 2),
                        "url": r.get("url"),
                        "description": r.get("content"),
                        "section": None,
                        "reason": "its name matches the assignment's name",
                    }
                )
        except Exception as e:
            logger.warning(f"Could not search course materials: {e}")

    announcements: list[MaterialItem] = []
    try:
        announcements = _announcements_for(assignment)
    except Exception as e:
        logger.warning(f"Could not read announcements for course {assignment['courseid']}: {e}")

    return {
        "assignment_id": assignid,
        "assignment_name": assignment["name"],
        "course_name": assignment["coursename"],
        "assignment_description": _brief(assignment.get("intro"), 600),
        "assignment_url": f"{_site()}/mod/assign/view.php?id={assignment['cmid']}"
                          if assignment["cmid"] and _site() else None,
        "course_content_items": content_items,
        "announcements": announcements,
        "search_results": search_results,
        "total_count": len(content_items) + len(announcements) + len(search_results),
    }


def _announcements_for(assignment: Assignment, limit: int = 5) -> list[MaterialItem]:
    """Announcements of the assignment's course that share most of the words of its name
    (期末報告: 期末 and 報告), or that name it outright."""
    keywords = _keywords(assignment["name"])
    if not keywords:
        return []
    found: list[tuple[float, MaterialItem]] = []
    for post in get_course_announcements(assignment["courseid"]):
        text = f"{post['subject']} {post['message']}"
        score = 1.0 if assignment["name"].lower() in text.lower() else _keyword_score(text, keywords)
        if score < 0.6:
            continue
        lowered = post["message"].lower()
        position = min((p for p in (lowered.find(k) for k in keywords) if p >= 0), default=0)
        found.append((score, {
            "title": post["subject"],
            "type": "forum",
            "course_name": assignment["coursename"],
            "relevance_score": round(score, 2),
            "url": None,
            "description": _snippet(post["message"], position) if post["message"] else None,
            "section": None,
            "reason": f"announcement of {post['date_formatted'][:10] or 'unknown date'} sharing the assignment's words",
        }))
    found.sort(key=lambda f: -f[0])
    return [item for _, item in found[:limit]]


# ---------------------------------------------------------------------------
# Tool: decompose_task
# ---------------------------------------------------------------------------


def decompose_task(assignid: int) -> TaskDecomposition:
    """Break down an assignment into subtasks with estimated effort and dependencies."""
    assignment = _find_assignment(assignid, "decompose_task")
    return _decompose(assignment, _requirements_for(assignment), _safe_materials(assignment))


# ---------------------------------------------------------------------------
# Tool: create_implementation_plan
# ---------------------------------------------------------------------------


def create_implementation_plan(assignid: int) -> ImplementationPlan:
    """Create a step-by-step implementation plan for completing an assignment."""
    now = now_ts()
    assignment = _find_assignment(assignid, "create_implementation_plan")
    duedate = assignment["duedate"]
    remaining = duedate - now if duedate > 0 else None
    days_remaining = remaining // DAY if remaining is not None else None

    materials = _safe_materials(assignment)
    requirements = _requirements_for(assignment)
    decomposition = _decompose(assignment, requirements, materials)

    if remaining is None or remaining <= 0:
        duration_map = {"high": "5-10 hours", "medium": "2-4 hours", "low": "1-2 hours"}
    elif remaining < 2 * DAY:
        duration_map = {"high": "1-2 hours", "medium": "30-60 minutes", "low": "15-30 minutes"}
    elif remaining < 4 * DAY:
        duration_map = {"high": "3-5 hours", "medium": "1-3 hours", "low": "30-60 minutes"}
    elif remaining < 8 * DAY:
        duration_map = {"high": "5-10 hours", "medium": "2-4 hours", "low": "1-2 hours"}
    else:
        duration_map = {"high": "1-3 days", "medium": "4-8 hours", "low": "1-2 hours"}

    titles = [m["title"] for m in materials]
    steps: list[PlanStep] = []
    for number, subtask in enumerate(decomposition["subtasks"], start=1):
        if subtask["title"] == "Review course materials":
            resources = titles[:5]
        elif subtask["category"] == "writing":
            resources = titles[:2]
        else:
            resources = []
        steps.append(
            {
                "step_number": number,
                "title": subtask["title"],
                "description": subtask["description"],
                "subtask_ids": [subtask["id"]],
                "estimated_duration": duration_map.get(subtask["estimated_effort"], "1-2 hours"),
                "resources": resources,
            }
        )

    milestones: list[str] = []
    path = decomposition["critical_path"]
    for i, step_id in enumerate(path):
        task = next((s for s in decomposition["subtasks"] if s["id"] == step_id), None)
        if task:
            label = "Start" if i == 0 else "Final" if i == len(path) - 1 else "Checkpoint"
            milestones.append(f"{label}: {task['title']}")

    risk_factors: list[str] = []
    if remaining is not None:
        if remaining < 0:
            risk_factors.append(f"The assignment is {_time_left(remaining)}")
        elif remaining < DAY:
            risk_factors.append(f"Very tight deadline: {_time_left(remaining)}")
        elif remaining < 3 * DAY:
            risk_factors.append(f"Short deadline ({_time_left(remaining)}): do the critical path first")
    if not assignment.get("intro") or len(assignment.get("intro") or "") < 50:
        risk_factors.append("The description on Moodle is short: check the course materials and announcements, "
                            "or ask the teacher")
    if decomposition["estimated_total_effort"] == "high":
        risk_factors.append("A lot of work: start early")
    if not materials:
        risk_factors.append("No course materials found near this assignment")

    return {
        "assignment_id": assignid,
        "assignment_name": assignment["name"],
        "course_name": assignment["coursename"],
        "duedate": duedate,
        "duedate_formatted": iso(duedate),
        "days_remaining": days_remaining,
        "total_steps": len(steps),
        "steps": steps,
        "milestones": milestones,
        "risk_factors": risk_factors,
    }


# ---------------------------------------------------------------------------
# Helpers: assignment status
# ---------------------------------------------------------------------------


def _statuses(assignments: list[Assignment]) -> dict[int, AssignmentStatus]:
    """Submission status of each assignment that takes submissions, a few requests at a time.

    An assignment whose status cannot be read is left out. If none can be read because the
    connection or the token is bad, that error is raised, so it is not mistaken for "nothing to do".
    """
    wanted = [a for a in assignments if not a["grade_only"]]
    if not wanted:
        return {}

    def one(assign):
        try:
            return assign["id"], get_assignment_status(assign["id"]), None
        except MoodleAPIError as e:
            logger.warning(f"Could not get status for assignment {assign['id']}: {e}")
            return assign["id"], None, e

    with ThreadPoolExecutor(max_workers=min(STATUS_WORKERS, len(wanted))) as pool:
        results = list(pool.map(one, wanted))
    statuses = {assignid: status for assignid, status, _ in results if status is not None}
    errors = [error for _, _, error in results if error is not None]
    if errors and not statuses and errors[0].error_code in CONNECTION_ERRORS:
        raise errors[0]
    return statuses


def _deadline(assign: Assignment, status: AssignmentStatus | None) -> UpcomingDeadline:
    return {
        "assignment_id": assign["id"],
        "assignment_name": assign["name"],
        "course_name": assign["coursename"],
        "duedate": assign["duedate"],
        "duedate_formatted": iso(assign["duedate"]),
        "submitted": bool(status and status["submitted"]),
        "submission_status": status["submission_status"] if status else None,
    }


def _upcoming(assignments: list[Assignment], statuses: dict[int, AssignmentStatus]) -> list[UpcomingDeadline]:
    now = now_ts()
    result = [_deadline(a, statuses.get(a["id"])) for a in assignments
              if not a["grade_only"] and a["duedate"] > now]
    result.sort(key=lambda d: d["duedate"])
    return result


def _overdue(assignments: list[Assignment], statuses: dict[int, AssignmentStatus]) -> list[OverdueAssignment]:
    now = now_ts()
    overdue: list[OverdueAssignment] = []
    for assign in assignments:
        status = statuses.get(assign["id"])
        if assign["grade_only"] or not 0 < assign["duedate"] < now or not status or status["submitted"]:
            continue
        overdue.append(
            {
                "id": assign["id"],
                "name": assign["name"],
                "course": assign["coursename"],
                "duedate": assign["duedate"],
                "duedate_formatted": iso(assign["duedate"]),
                "days_overdue": (now - assign["duedate"]) // DAY,
                "submission_status": status["submission_status"],
            }
        )
    overdue.sort(key=lambda x: x["duedate"])
    return overdue


def _recent_grades(assignments: list[Assignment], statuses: dict[int, AssignmentStatus], since: int) -> list[RecentGrade]:
    grades: list[RecentGrade] = []
    for assign in assignments:
        status = statuses.get(assign["id"])
        if status and status["graded"] and status["graded_at"] >= since:
            grades.append(
                {
                    "assignment_id": assign["id"],
                    "name": assign["name"],
                    "course": assign["coursename"],
                    "grade": status["grade"],
                    "graded_at": status["graded_at"],
                    "graded_at_formatted": iso(status["graded_at"]),
                }
            )
    grades.sort(key=lambda g: g["graded_at"], reverse=True)
    return grades


def _course_grade(overview: list[CourseGrade], courseid: int) -> str | None:
    for g in overview:
        if g["courseid"] == courseid and g["grade"] and g["grade"].strip() not in ("-", ""):
            return g["grade"]
    return None


def _tasks(assignments: list[Assignment], statuses: dict[int, AssignmentStatus]) -> list[ActionableTask]:
    now = now_ts()
    recent = now - RECENTLY_GRADED_DAYS * DAY
    tasks: list[ActionableTask] = []

    for assign in assignments:
        status = statuses.get(assign["id"])
        if assign["grade_only"] or not status:
            continue
        duedate = assign["duedate"]

        if not status["submitted"]:
            if duedate > 0 and duedate < now:
                urgency = "overdue"
            elif duedate > 0 and duedate - now < DUE_SOON_DAYS * DAY:
                urgency = "due_soon"
            elif duedate > 0:
                urgency = "upcoming"
            else:
                urgency = "no_due_date"
            task_status = status["submission_status"] or "not_started"
        elif status["graded"] and status["graded_at"] >= recent:
            urgency = "recently_graded"
            task_status = "graded"
        else:
            continue  # submitted, and either waiting for a grade or graded a while ago

        tasks.append(
            {
                "id": assign["id"],
                "name": assign["name"],
                "course": assign["coursename"],
                "duedate": duedate,
                "duedate_formatted": iso(duedate),
                "status": task_status,
                "urgency": urgency,
                "type": "assignment",
            }
        )

    urgency_order = {"overdue": 0, "due_soon": 1, "upcoming": 2, "recently_graded": 3, "no_due_date": 4}
    tasks.sort(key=lambda t: (urgency_order.get(t["urgency"], 99),
                              t["duedate"] if t["duedate"] > 0 else float("inf")))
    return tasks


# ---------------------------------------------------------------------------
# Helpers: course contents and progress
# ---------------------------------------------------------------------------


def _raw_contents(courseid: int) -> list[dict]:
    """core_course_get_contents with every field (file times, completion state)."""
    return get_moodle_api_data(APIFunction.core_course_get_contents, params={"courseid": str(courseid)}) or []


def _modules(sections: list[dict]) -> dict[int, dict]:
    return {m["id"]: m for section in sections for m in section.get("modules") or [] if "id" in m}


def _tracked_completion(sections: list[dict]) -> tuple[int, int]:
    """(completed, tracked) activities from Moodle's activity completion, as on the course page."""
    completed = tracked = 0
    for section in sections:
        for module in section.get("modules") or []:
            data = module.get("completiondata") or {}
            enabled = module.get("completion", data.get("hascompletion"))
            if not enabled or not data or data.get("istrackeduser") is False or not module.get("uservisible", True):
                continue
            tracked += 1
            if data.get("state") in (1, 2):  # COMPLETION_COMPLETE, COMPLETION_COMPLETE_PASS
                completed += 1
    return completed, tracked


def _progress(course: Course, assignments: list[Assignment] | None = None,
              statuses: dict[int, AssignmentStatus] | None = None,
              sections: list[dict] | None = None) -> CourseProgress:
    """Progress from activity completion if the course tracks it, else the share of assignments handed in."""
    cid = course["id"]
    if sections is None:
        sections = _raw_contents(cid)
    completed, total = _tracked_completion(sections)
    basis = "activity completion" if total else None

    if not total:
        if assignments is None:
            assignments = get_assignments(courseids=[cid])
        own = [a for a in assignments if a["courseid"] == cid and not a["grade_only"]]
        if statuses is None or any(a["id"] not in statuses for a in own):
            statuses = {**(statuses or {}), **_statuses(own)}
        counted = [a for a in own if a["id"] in statuses]
        total = len(counted)
        completed = sum(1 for a in counted if statuses[a["id"]]["submitted"])
        basis = "assignments submitted" if total else None

    return {
        "courseid": cid,
        "coursename": course["fullname"],
        "progress_percentage": round(completed / total * 100, 1) if total else course.get("progress"),
        "completed_activities": completed,
        "total_activities": total,
        "basis": basis,
    }


# ---------------------------------------------------------------------------
# Helpers: assignments, keywords and materials
# ---------------------------------------------------------------------------


_CJK = "㐀-䶿一-鿿豈-﫿"

_STOP_WORDS = {
    "the", "and", "but", "for", "with", "from", "are", "was", "were", "been", "being",
    "have", "has", "had", "does", "did", "will", "would", "could", "should", "may", "might",
    "shall", "can", "this", "that", "these", "those", "its", "not", "lab", "homework",
    "task", "assignment", "project", "work", "exercise", "lesson", "please", "your", "you",
    "due", "date", "total", "pts", "points", "submit", "upload", "file", "files",
}

_STOP_BIGRAMS = {
    "作業", "繳交", "同學", "各位", "請於", "上傳", "檔案", "期限", "以下", "本次", "老師", "助教",
    "一下", "什麼", "時候", "哪些", "可以", "我的", "幫我", "請問", "是否", "有沒", "沒有", "知道",
    "學期", "本學", "時間", "日期", "繳交", "前繳", "交期", "截止", "總分",
}

NEARBY_SECTIONS = 3


def _site() -> str:
    """https://moodle.example from the REST endpoint https://moodle.example/webservice/rest/server.php."""
    return (MOODLE_URL or "").split("/webservice/")[0]


# Activity types that hold something to read or watch.
MATERIAL_TYPES = {"resource", "url", "page", "folder", "book", "imscp", "label"}

# A numbered item: "一、", "（二）", "(3)"; at the start of a line also "1." and "2、".
_INLINE_ENUMERATOR = r"(?:[一二三四五六七八九十]+、|[（(](?:[一二三四五六七八九十]{1,3}|\d{1,2})[）)])"

_ENUMERATOR = r"(?:[一二三四五六七八九十]+[、.．]|[（(](?:[一二三四五六七八九十]{1,3}|\d{1,2})[）)]|\d{1,2}[.、．)](?!\d))"

_CATEGORY_KEYWORDS = [
    # Checked in this order; the first list with a match decides.
    ("constraint", ["must not", "do not", "don't", "cannot", "not allowed", "prohibited", "plagiar",
                    "嚴禁", "禁止", "不得", "不可", "不能", "抄襲", "заборон"]),
    ("evaluation", ["grade", "score", "rubric", "criteria", "evaluat", "assess", "weight", "percent",
                    "point", "pts", "bonus", "penalty",
                    "評分", "配分", "佔分", "占分", "計分", "分計算", "扣分", "加分", "分數", "成績", "總分",
                    "比重", "評量", "оцінк", "бал", "критер", "штра"]),
    ("format", ["format", "length", "words", "pages", "font", "spacing", "margin", "apa", "mla",
                "docx", "pdf", "pptx", "zip", "filename",
                "格式", "檔名", "命名", "頁數", "字數", "字體", "字型", "行距", "邊界", "版面", "封面",
                "排版", "引用", "參考文獻", "標楷體", "明體", "正黑體", "times new roman", "формат", "обсяг", "сторінк", "шрифт"]),
    ("deadline", ["deadline", "due", "no later than", "late",
                  "期限", "截止", "到期", "逾期", "遲交", "補交", "дедлайн", "не пізніш"]),
    ("constraint", ["must", "required", "mandatory", "limit", "maximum", "minimum", "at least", "no more than",
                    "必須", "務必", "一律", "僅", "只接受", "限制", "至少", "最多", "不超過",
                    "обов'язк", "необхід", "ліміт", "максимум", "мінімум"]),
    ("deliverable", ["submit", "write", "create", "develop", "design", "implement", "build", "prepare",
                     "present", "report", "essay", "paper", "project", "portfolio", "upload",
                     "繳交", "上傳", "撰寫", "完成", "製作", "實作", "報告", "程式", "簡報", "提交", "設計",
                     "зда", "напиш", "створ", "розроб", "підготув", "звіт"]),
]

_MUST = ["must", "required", "mandatory", "必須", "務必", "一律", "不得", "禁止", "嚴禁", "不可", "不能",
         "僅接受", "只接受", "僅限", "obov'язк", "обов'язк"]

_NOT_NEEDED = ["無須", "無需", "不需", "不必", "optional", "可選"]

_SHOULD = ["should", "recommend", "建議", "盡量", "儘量", "最好", "鼓勵", "бажано"]


def _find_assignment(assignid: int, tool: str) -> Assignment:
    assignment = next((a for a in get_assignments() if a["id"] == assignid), None)
    if not assignment:
        raise MoodleAPIError("not_found", f"Assignment {assignid} not found", tool)
    return assignment


def _keywords(text: str | None, limit: int = 30) -> list[str]:
    """Search terms in a name or text: English words (3+ letters) and Chinese character pairs."""
    if not text:
        return []
    lowered = _normalize(text)
    # "第六章", "Ch. 6" and "chapter 6" are one search term.
    found: list[str] = re.findall(r"chapter \d+", lowered)
    lowered = re.sub(r"chapter \d+", " ", lowered)
    for word in re.findall(r"[a-z][a-z0-9]{2,}", lowered):
        if word not in _STOP_WORDS:
            found.append(word)
    for run in re.findall(f"[{_CJK}]+", lowered):
        pairs = [run] if len(run) <= 2 else [run[i:i + 2] for i in range(len(run) - 1)]
        found.extend(p for p in pairs if len(p) == 2 and p not in _STOP_BIGRAMS)
    return list(dict.fromkeys(found))[:limit]


def _keyword_score(text: str, keywords: list[str]) -> float:
    """0..1: how many of the keywords appear in the text (five hits count as a full match)."""
    if not text or not keywords:
        return 0.0
    lowered = _normalize(text)
    hits = sum(1 for kw in keywords if kw in lowered)
    return min(hits / min(len(keywords), 5), 1.0)


def _materials_for(assignment: Assignment, limit: int = 10) -> list[MaterialItem]:
    """Course materials for an assignment, each with the reason it was picked.

    Two signals, both guesses: where the assignment sits in the course (in many courses the
    slides of the same section, or of the sections just before it, go with it) and words it
    shares with a material. Where the assignment sits says nothing when it is in a section
    of assignments (a "作業區"), so then only shared words count. Files attached to the
    assignment come first. Nothing is listed on neither signal: an empty list means no match,
    not that the course has no materials.
    """
    sections = _raw_contents(assignment["courseid"])
    name_keywords = _keywords(assignment["name"])
    intro_keywords = [k for k in _keywords(assignment.get("intro"), 20) if k not in name_keywords]

    home = next((i for i, section in enumerate(sections) for m in section.get("modules") or []
                 if m.get("modname") == "assign" and m.get("instance") == assignment["id"]), None)
    if home is not None:
        modules = sections[home].get("modules") or []
        assignments_here = sum(1 for m in modules if m.get("modname") == "assign")
        materials_here = sum(1 for m in modules if m.get("modname") in MATERIAL_TYPES - {"label"})
        if home == 0 or (assignments_here >= 3 and materials_here == 0):
            home = None

    items: list[tuple[float, int, MaterialItem]] = []
    order = 0
    for index, section in enumerate(sections):
        section_name = section.get("name") or ""
        for module in section.get("modules") or []:
            if module.get("modname") not in MATERIAL_TYPES or module.get("uservisible") is False:
                continue
            order += 1
            name = _text(module.get("name"), plain=True) or ""
            filenames = " ".join(c.get("filename", "") for c in module.get("contents") or [] if isinstance(c, dict))
            text = f"{section_name} {name} {filenames} {html_to_text(module.get('description')) or ''}"
            shared = [k for k in name_keywords + intro_keywords if k in _normalize(text)]
            words = 0.7 * _keyword_score(text, name_keywords) + 0.3 * _keyword_score(text, intro_keywords)

            nearness, reasons = 0.0, []
            if home is not None and index != 0:
                distance = home - index
                if 0 <= distance <= NEARBY_SECTIONS:
                    nearness = 1 / (1 + distance)
                    reasons.append("in the same section as the assignment" if distance == 0
                                   else f"{distance} section(s) before the assignment")
                elif distance == -1:
                    nearness = 0.125
                    reasons.append("in the section after the assignment")
            if shared:
                reasons.append("shares: " + ", ".join(shared[:5]))
            score = 0.6 * nearness + 0.4 * words if home is not None else words
            if score <= 0 or (module.get("modname") == "label" and not shared):
                continue
            items.append((score, order, {
                "title": name or section_name,
                "type": module.get("modname", "unknown"),
                "course_name": assignment["coursename"],
                "relevance_score": round(score, 2),
                "url": module.get("url"),
                "description": short_description(module.get("description")),
                "section": section_name,
                "reason": "; ".join(reasons),
            }))

    items.sort(key=lambda item: (-item[0], item[1]))
    found = [item for _, _, item in items[:limit]]

    section = next((section.get("name") or "" for section in sections for m in section.get("modules") or []
                    if m.get("modname") == "assign" and m.get("instance") == assignment["id"]), None)
    attached = [{
        "title": filename,
        "type": "attachment",
        "course_name": assignment["coursename"],
        "relevance_score": 1.0,
        "url": f"{_site()}/mod/assign/view.php?id={assignment['cmid']}" if assignment["cmid"] and _site() else None,
        "description": f"read_course_file(courseid={assignment['courseid']}, moduleid={assignment['cmid']}, "
                       f"filename={filename!r})",
        "section": section,
        "reason": "attached to the assignment",
    } for filename in assignment.get("attachments") or []]
    return (attached + found)[:limit]


_LABEL_KEYWORDS = [
    # A "標籤：" at the start of a piece says what it is about better than the words after it.
    ("deadline", ["期限", "截止", "日期", "deadline", "due"]),
    ("format", ["格式", "檔名", "命名", "頁數", "字體", "字型", "邊界", "行距", "段落", "版面", "圖表", "排版", "封面",
                "引用", "參考文獻", "format", "font", "file name", "filename"]),
    ("evaluation", ["評分", "配分", "佔分", "占分", "計分", "成績", "評量", "grading", "rubric"]),
    ("constraint", ["抄襲", "倫理", "禁止", "限制", "原則", "plagiarism", "rules"]),
    ("information", ["平台", "地點", "教室", "platform", "location"]),
    ("deliverable", ["繳交", "上傳", "需包含", "內容", "submission", "deliverable"]),
]
_WEIGHT = re.compile(r"[（(]\s*(?:佔分|占分|配分)?\s*\d{1,3}\s*%\s*[）)]")


def _category(lowered: str) -> str:
    label, colon, _ = lowered.partition("：")
    if colon and len(label) <= 12:
        found = next((name for name, words in _LABEL_KEYWORDS if _mentions(label, words)), None)
        if found:
            return found
    if _WEIGHT.search(lowered):
        return "evaluation"
    return next((name for name, words in _CATEGORY_KEYWORDS if _mentions(lowered, words)), "information")


def _mentions(lowered: str, words: list[str]) -> bool:
    """Whether lower-cased text has one of the words; English words must start at a word boundary."""
    return any(re.search(r"\b" + re.escape(w), lowered) if w.isascii() else w in lowered for w in words)


def _requirement_pieces(text: str) -> list[str]:
    """Split a description into requirement-sized pieces: lines, sentences, numbered items, "標籤：" items."""
    pieces: list[str] = []
    for line in text.splitlines():
        # A numbered item or a "label：" in the middle of a line starts a new piece.
        line = re.sub(rf"\s+(?={_INLINE_ENUMERATOR})", "\n", line)
        # (Not after an English word: "生成式 AI 使用原則：" is one label.)
        line = re.sub(r"(?<=[^\x00-\x7f])[ \t\u3000]+(?=[^\s：:，。、；]{2,8}：)", "\n", line)
        for part in line.split("\n"):
            for sentence in re.split(r"(?<=[。！？；])\s*|(?<=[.!?;])\s+(?=[A-Z" + _CJK + "])", part):
                sentence = re.sub(rf"^\s*(?:[-•*·▪●○]\s*|{_ENUMERATOR}\s*)", "", sentence).strip()
                # A short piece with no digits or punctuation is a heading ("繳交資訊"), not a requirement.
                if (len(sentence) < 4 or re.fullmatch(r".{0,10}[：:]", sentence)
                        or (len(sentence) <= 8 and not re.search(r"[\d：:，。,.%]", sentence))):
                    continue
                pieces.append(sentence)
    return pieces


def _requirements_for(assignment: Assignment) -> AssignmentRequirements:
    intro = assignment.get("intro") or None
    all_requirements = _extract_requirements_from_intro(intro)

    lists: dict[str, list[str]] = {"deliverable": [], "constraint": [], "evaluation": [], "deadline": []}
    for req in all_requirements:
        lists.get(req["category"], []).append(req["requirement"])
    # A format rule ("僅接受 PDF 檔") is something the submission must meet.
    lists["constraint"].extend(r["requirement"] for r in all_requirements
                               if r["category"] == "format" and r["priority"] == "must")

    if assignment["duedate"] > 0:
        lists["deadline"].append(f"Official due date: {iso(assignment['duedate'])}")
    if not lists["deliverable"]:
        lists["deliverable"].append(assignment["name"] if not assignment["grade_only"] else
                                    f"{assignment['name']} is graded on Moodle; there is nothing to upload")

    counts = [f"{label}: {len(lists[key])}" for key, label in
              (("deliverable", "Deliverables"), ("constraint", "Constraints"),
               ("evaluation", "Evaluation criteria"), ("deadline", "Deadlines")) if lists[key]]
    summary = f"Assignment '{assignment['name']}' in {assignment['coursename']}"
    if counts:
        summary += " — " + ", ".join(counts)
    if not intro:
        summary += " (no description on Moodle; the requirements may be in the course materials or announcements)"

    return {
        "assignment_id": assignment["id"],
        "assignment_name": assignment["name"],
        "course_name": assignment["coursename"],
        "intro": intro,
        "requirements": all_requirements,
        "deliverables": lists["deliverable"],
        "constraints": lists["constraint"],
        "evaluation_criteria": lists["evaluation"],
        "deadlines": lists["deadline"],
        "summary": summary,
    }


def _safe_materials(assignment: Assignment) -> list[MaterialItem]:
    try:
        return _materials_for(assignment)
    except Exception as e:
        logger.warning(f"Could not fetch course content for course {assignment['courseid']}: {e}")
        return []


def _decompose(assignment: Assignment, requirements: AssignmentRequirements,
               materials: list[MaterialItem]) -> TaskDecomposition:
    subtasks: list[SubTask] = []

    def add(title, description, effort, category, dependencies):
        subtasks.append({"id": str(len(subtasks) + 1), "title": title, "description": description,
                         "estimated_effort": effort, "dependencies": dependencies, "category": category})
        return subtasks[-1]["id"]

    understand = add(
        "Understand the assignment",
        f"Read the description of '{assignment['name']}' and list what must be handed in, in which format, by when.",
        "low", "research", [])

    after_research = [understand]
    if materials:
        names = ", ".join(m["title"] for m in materials[:5])
        sections = ", ".join(dict.fromkeys(m["section"] for m in materials[:5] if m["section"]))
        review = add(
            "Review course materials",
            f"Go through the materials closest to this assignment: {names}"
            + (f" (sections: {sections})" if sections else "") + ".",
            "medium", "research", [understand])
        after_research = [review]

    plan = add("Create a work plan", "Outline the approach and split the time until the deadline.",
               "low", "review", [understand])

    previous = [plan, *[d for d in after_research if d != understand]]
    # Short weighted items ("第一部分、...（25%）", "Correctness (60%)") are the parts the work is
    # graded on, whether parts of a report or criteria of a rubric: work through them one by one.
    parts = [r["requirement"] for r in requirements["requirements"]
             if r["category"] == "evaluation" and _WEIGHT.search(r["requirement"]) and len(r["requirement"]) <= 40]
    if len(parts) >= 2:
        for part in parts[:6]:
            previous = [add(f"Work on: {part}", f"Work on '{part}', as the description asks.",
                            "high", "writing", previous)]
    else:
        for deliverable in requirements["deliverables"][:5]:
            short = deliverable if len(deliverable) <= 60 else deliverable[:60] + "..."
            previous = [add(f"Complete: {short}",
                            f"Work on: {deliverable}. Keep to the format and rules in the description.",
                            "high", "writing", previous)]

    checks = requirements["constraints"][:3]
    review_all = add("Review and refine",
                     "Check the work against the requirements"
                     + (": " + "; ".join(checks) if checks else "") + ".",
                     "medium", "review", previous)
    add("Submit the assignment",
        f"Upload the final version to Moodle before the deadline (assignment {assignment['id']}).",
        "low", "submission", [review_all])

    # Critical path: from the first step, always follow the heaviest step that depends on the current one.
    effort_order = {"high": 0, "medium": 1, "low": 2}
    critical_path = [understand]
    while True:
        following = [s for s in subtasks if critical_path[-1] in s["dependencies"]]
        if not following:
            break
        critical_path.append(min(following, key=lambda s: (effort_order.get(s["estimated_effort"], 1),
                                                         -len(s["dependencies"])))["id"])

    efforts = [s["estimated_effort"] for s in subtasks]
    if efforts.count("high") >= 3:
        total = "high"
    elif efforts.count("high") >= 1 or efforts.count("medium") >= 2:
        total = "medium"
    else:
        total = "low"

    return {
        "assignment_id": assignment["id"],
        "assignment_name": assignment["name"],
        "course_name": assignment["coursename"],
        "total_subtasks": len(subtasks),
        "subtasks": subtasks,
        "critical_path": critical_path,
        "estimated_total_effort": total,
    }


def _time_left(seconds: int) -> str:
    if seconds < 0:
        return f"overdue by {(-seconds) // DAY} day(s) and {(-seconds) % DAY // 3600} hour(s)"
    return f"{seconds // DAY} day(s) and {seconds % DAY // 3600} hour(s) left"


# ---------------------------------------------------------------------------
# Helpers: ask_moodle
# ---------------------------------------------------------------------------


_QUESTION_KEYWORDS: dict[str, list[str]] = {
    "deadlines": ["deadline", "due", "overdue", "late", "submit",
                  "截止", "期限", "到期", "繳交", "交作業", "什麼時候交", "遲交", "逾期", "дедлайн"],
    "grades": ["grade", "score", "mark", "result", "gpa", "成績", "分數", "幾分", "總分", "排名", "оцінк", "бал"],
    "courses": ["course", "class", "enrol", "progress", "課程", "哪些課", "修了", "進度", "курс", "предмет"],
    "assignments": ["assignment", "homework", "task", "project", "作業", "報告", "實驗", "專題", "待辦",
                    "要做", "завдання", "робот", "практ"],
    "announcements": ["announcement", "news", "notice", "forum", "公告", "通知", "消息", "討論區", "оголошення"],
    # Words for a time (今天, 這週) set the window, not a source: "這週有什麼考試" asks about exams.
    "schedule": ["schedule", "calendar", "event", "upcoming", "timetable", "行事曆", "行程", "活動", "розклад"],
    "exams": ["exam", "quiz", "midterm", "final", "test", "考試", "考", "期中", "期末", "小考", "測驗"],
    "search": ["search", "find", "look for", "material", "slides", "resource", "找", "搜尋", "講義", "投影片",
               "教材", "檔案", "資料", "знайти", "пошук"],
}

_COMMON_WORDS = ({w for words in _QUESTION_KEYWORDS.values() for w in words} | _STOP_BIGRAMS
                 | {"作業", "資料", "報告", "實驗", "專題", "程式", "計算", "系統", "基礎", "導論", "概論", "應用",
                    "設計", "管理", "工程", "科學", "研究", "專案", "實務", "通識", "英文", "中文", "體育"})

_QUESTION_FILLER = r"請問|幫我|可以|一下|我的|我們|什麼|甚麼|哪些|哪裡|嗎|呢|的|了|有|是|在|？|\?|。|，|,|！|!"


def _course_names(fullname: str) -> list[str]:
    """Ways a student might name a course: "115.1【資工系】CS161A001 微積分(上) Calculus (I)" -> 微積分, calculus."""
    name = re.sub(r"【[^】]*】|\[[^\]]*\]|\b[A-Z]{2,}\d[\dA-Z]{3,}\b|^\s*[\d.]+", " ", fullname)
    names = [run for run in re.findall(f"[{_CJK}]{{2,}}", name)]
    # Short forms of a name of four or more characters: its first two characters (離散 for 離散數學)
    # and its first character with the first of its last two (線代, 資結, 計概). Not a short form that
    # is an everyday word in questions: 作業 is not 作業系統, 資料 is not 資料結構.
    short = [form for run in names if len(run) >= 4 for form in (run[:2], run[0] + run[-2])]
    # 資工導論 for 資訊工程導論: the first character of each two-character word but the last.
    short += [run[:-2:2] + run[-2:] for run in names if len(run) >= 6 and len(run) % 2 == 0]
    names += [form for form in dict.fromkeys(short) if form not in _COMMON_WORDS and form not in names]
    english = re.sub(r"\([^)]*\)|（[^）]*）", " ", re.sub(f"[{_CJK}]+", " ", name))
    english = " ".join(re.findall(r"[A-Za-z][A-Za-z&]+", english)).lower()
    if len(english) >= 4:
        names.append(english)
        # "lab" for "Lab. of Computer Programming", "calculus": a first word that names the course.
        first = english.split()[0]
        if len(first) >= 3 and first != english and first not in _COMMON_ENGLISH:
            names.append(first)
    return names


_COMMON_ENGLISH = {"introduction", "intro", "computer", "the", "general", "advanced", "basic", "principles",
                   "special", "selected", "topics", "applied", "engineering", "data", "modern", "elementary"}


def _says(text: str, name: str) -> bool:
    """Whether a text names a course by this name: English names as whole words ("lab", not "label")."""
    name = name.lower()
    if name.isascii():
        return re.search(rf"(?<![a-z]){re.escape(name)}(?![a-z])", text) is not None
    return name in text


def _courses_named(q: str, courses: list[Course]) -> list[Course]:
    """The courses a question names. Of two that a question names by one name inside the other
    (計算機程式設計 in 計算機程式設計實習), the longer name wins."""
    matched = {c["id"]: max((n.lower() for n in _course_names(c["fullname"]) if _says(q, n)), key=len, default="")
               for c in courses}
    return [c for c in courses if matched[c["id"]] and not any(
        other != c["id"] and len(name) > len(matched[c["id"]]) and matched[c["id"]] in name
        for other, name in matched.items())]


def _question_window(question: str) -> tuple[int, int] | None:
    """The time span a question asks about (今天/明天/本週/下週), as unix timestamps."""
    q = question.lower()
    if "今天" in q or "today" in q:
        start, end = day_bounds()
    elif "明天" in q or "tomorrow" in q:
        start, end = day_bounds(1)
    elif any(w in q for w in ("下週", "下周", "next week")):
        monday, _ = week_bounds()
        start, end = monday + timedelta(days=7), monday + timedelta(days=14)
    elif any(w in q for w in ("本週", "這週", "這周", "this week")):
        start, end = week_bounds()
    else:
        return None
    return int(start.timestamp()), int(end.timestamp())


SUMMARY_CHARS = 300

# Words that name an exam (not 期末報告, a report).
_EXAM_WORDS = re.compile(r"期[中末]考|[段小會]考|考試|測驗|\bexam(?:s|ination)?\b|\bmid-?terms?\b|\bquiz(?:zes)?\b", re.I)

# Named for an exam but not one: solutions, answers and scores after it, attendance lists ("Quiz and
# Attendance List"), which carry the word but no time.
_NOT_AN_EXAM = re.compile(r"解答|答案|詳解|檢討|成績|分數|點名|出席|簽到|solution|answer|\bkey\b|score|grade|"
                          r"attendance|roll ?call|sign-?in|roster|"
                          # Material to prepare with: "Midterm cheat sheet - Not the one in the exam".
                          r"小抄|公式|複習|練習|範例|cheat ?sheet|formula|practice|revision|review|mock|sample", re.I)

# Which exam a word is about, so that one exam named three times in a post is one item.
_EXAM_KINDS = [("final", re.compile(r"期末|final", re.I)), ("midterm", re.compile(r"期中|midterm", re.I)),
               ("quiz", re.compile(r"小考|測驗|quiz", re.I))]

# A date in the same clause as these is another day: "12/23 停課溫書", "成績 1/5 公布".
_NOT_EXAM_DAY = re.compile(r"停課|溫書|放假|補課|補假|成績|公布|公佈|截止|繳交|報告|作業|領取|考卷|閱卷|詢問|"
                           r"review|grades?|deadline|\bdue\b|no class|office hours?", re.I)
# Where a notice gives the exam's time apart from its date: "12/22(二)…考試時間為上課時間(13:20~16:20)".
_EXAM_TIME_WORDS = re.compile(r"考試時間|測驗時間|開始考試|開始作答|exam time|time of the exam|exam will start", re.I)
_CLAUSE_END = "，。；;！？!?\n、"
MAX_EXAM_FILES = 4
_KIND_LABELS = {"final": "期末考", "midterm": "期中考", "quiz": "小考", "exam": "考試"}

# 2026/12/24, 2026年12月24日, and the Republic of China years used in Taiwan: 115/12/24, 115年12月24日.
_FULL_DATE = re.compile(r"(?<!\d)(20\d{2}|1[01]\d)\s*[/\-.年]\s*(\d{1,2})\s*[/\-.月]\s*(\d{1,2})(?!\d)\s*日?")
_MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
# Dec. 22, 2026 / December 22 / 22 Dec 2026
_MONTH_DATE = re.compile(r"\b(?:(?P<m1>jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s*(?P<d1>\d{1,2})"
                         r"(?:st|nd|rd|th)?|(?P<d2>\d{1,2})(?:st|nd|rd|th)?\s+(?P<m2>jan|feb|mar|apr|may|jun|jul|"
                         r"aug|sep|oct|nov|dec)[a-z]*\.?)(?!\d)(?:,?\s*(?P<y>20\d{2}))?", re.I)
_SHORT_DATE = re.compile(r"(?<![\d/.])(\d{1,2})\s*(?:/|月)\s*(\d{1,2})(?:\s*日|(?![\d/]))")
_CLOCK = re.compile(r"(\d{1,2})\s*[:：]\s*(\d{2})")


def _brief(text: str | None, limit: int = SUMMARY_CHARS) -> str | None:
    """The start of a long text, for summaries; the tool that gives the item has all of it."""
    if not text or len(text) <= limit:
        return text
    return text[:limit].rstrip() + " …"


def _event_in_courses(event: UpcomingEvent, courses: list[Course]) -> bool:
    label = (event["popupname"] + " " + event["name"]).lower()
    return any(_says(label, n) for c in courses for n in _course_names(c["fullname"]))


def _dates_in(text: str, reference: int) -> list[tuple[int, int]]:
    """Dates written in a text ("2026/12/21 1:20", "12月24日", "12/24 (四) 10:20"), as (position, timestamp).

    A date without a year takes the year that puts it nearest the reference time (when the text
    was posted). A time of day just after the date is used; otherwise the date's midnight."""
    found: list[tuple[int, int]] = []
    ref = datetime.fromtimestamp(reference or now_ts(), local_tz())
    taken: list[tuple[int, int]] = []

    def clock(after: str) -> tuple[int, int]:
        match = _CLOCK.search(after[:25])
        if not match or not 0 <= int(match[1]) <= 23 or not 0 <= int(match[2]) <= 59:
            return 0, 0
        hour = int(match[1])
        # "1:20 – 3:10 PM": the PM of a range is written once, after its end.
        if hour < 12 and re.search(r"pm|下午|晚上", after[:match.end() + 12], re.I):
            hour += 12
        return hour, int(match[2])

    def add(position: int, end: int, year: int, month: int, day: int):
        try:
            hour, minute = clock(text[end:])
            moment = datetime(year, month, day, hour, minute, tzinfo=local_tz())
        except ValueError:
            return
        found.append((position, int(moment.timestamp())))

    for match in _FULL_DATE.finditer(text):
        taken.append(match.span())
        year = int(match[1])
        add(match.start(), match.end(), year + 1911 if year < 1000 else year, int(match[2]), int(match[3]))
    def nearest_year(month: int, day: int) -> int | None:
        years = []
        for year in (ref.year - 1, ref.year, ref.year + 1):
            try:
                years.append((abs((datetime(year, month, day, tzinfo=local_tz()) - ref).days), year))
            except ValueError:
                pass
        return min(years)[1] if years else None

    for match in _MONTH_DATE.finditer(text):
        taken.append(match.span())
        month = _MONTHS.index((match["m1"] or match["m2"]).lower()[:3]) + 1
        day = int(match["d1"] or match["d2"])
        year = int(match["y"]) if match["y"] else nearest_year(month, day)
        if year:
            add(match.start(), match.end(), year, month, day)
    for match in _SHORT_DATE.finditer(text):
        if any(a <= match.start() < b for a, b in taken):
            continue
        month, day = int(match[1]), int(match[2])
        if not (1 <= month <= 12 and 1 <= day <= 31):
            continue
        years = []
        for year in (ref.year - 1, ref.year, ref.year + 1):
            try:
                years.append((abs((datetime(year, month, day, tzinfo=local_tz()) - ref).days), year))
            except ValueError:
                pass
        if years:
            add(match.start(), match.end(), min(years)[1], month, day)
    return sorted(found)


def _timed(timestamp: int) -> bool:
    """Whether a time of day was written: a date alone becomes local midnight."""
    moment = datetime.fromtimestamp(timestamp, local_tz())
    return bool(moment.hour or moment.minute)


def _clause(text: str, position: int) -> str:
    start = max((text.rfind(c, 0, position) for c in _CLAUSE_END), default=-1) + 1
    ends = [i for i in (text.find(c, position) for c in _CLAUSE_END) if i >= 0]
    return text[start:min(ends) if ends else len(text)]


def _date_context(text: str, position: int) -> str:
    """What a date is said about: its clause, the clause before it in the same sentence ("想看考卷的
    同學，請於 11/19…"), and a short clause after it that has no date of its own ("12/23（三），停課溫書";
    not "期末考 12/24，成績 1/5 公布", where the next clause is about its own date)."""
    own = _clause(text, position)
    start = text.find(own, max(0, position - len(own)))
    context = own
    if start > 0 and text[start - 1] not in "。；;！？!?\n":
        context = _clause(text, start - 1) + context
    end = start + len(own)
    if end < len(text) and text[end] not in "。；;！？!?\n":
        after = _clause(text, end + 1)
        if len(after) <= 12 and not (_SHORT_DATE.search(after) or _FULL_DATE.search(after)):
            context += after
    return context


def _exam_kind(text: str) -> str:
    return next((kind for kind, pattern in _EXAM_KINDS if pattern.search(text)), "exam")


def _date_candidates(text: str, position: int, dates: list[tuple[int, int]]) -> list[tuple[bool, bool, int, int]]:
    """Dates near an exam word, best first: one after 改至 / 延至 / "moved to" ("原定 12/17 改至 12/24"
    means 12/24), then one with a time of day, then the nearest (looking further after the word than
    before it). A date in a clause about another day ("12/23 停課溫書") is not the exam's."""
    found = []
    for p, t in dates:
        if not position - 60 <= p <= position + 150 or _NOT_EXAM_DAY.search(_date_context(text, p)):
            continue
        moved = bool(_MOVED_TO.search(text[max(0, p - 12):p]))
        distance = p - position if p >= position else 2 * (position - p)
        found.append((not moved, not _timed(t), distance, t))
    return sorted(found)


def _exam_date(text: str, position: int, reference: int) -> int:
    """The exam's date for an exam word at a position, 0 if none is written near it."""
    found = _date_candidates(text, position, _dates_in(text, reference))
    return found[0][3] if found else 0


def _exam_mentions(text: str, reference: int) -> list[dict]:
    """The exams a text names, one per exam: {"kind", "word", "time", "position"}.

    An exam named several times ("期末考 12/24 10:20 … 12/24 期末考請準時") is one mention, at its
    best date. A midterm or final has one date; quizzes keep one per day ("小考一 10/1, 小考二 11/5")."""
    dates = _dates_in(text, reference)
    words = [(match, _exam_kind(text[max(0, match.start() - 8):match.end()])) for match in _EXAM_WORDS.finditer(text)]
    # A bare 考試 / exam in a post about one exam is that exam: "期末考公告 … 考試時間：12/24".
    specific = [(m, k) for m, k in words if k != "exam"]
    if specific:
        words = [(m, k if k != "exam" else min(specific, key=lambda w: abs(w[0].start() - m.start()))[1])
                 for m, k in words]

    def distance(p: int, position: int) -> int:
        return p - position if p >= position else 2 * (position - p)

    # A date goes with the nearest exam word: in "期末考 12/24 10:20 … 期中考（10/29）", 12/24 is
    # not the midterm's however near it is.
    owner = {p: min(words, key=lambda w: distance(p, w[0].start()))[1] for p, _ in dates} if words else {}
    by_kind: dict[str, list[tuple[re.Match, list]]] = defaultdict(list)
    for match, kind in words:
        own = [(p, t) for p, t in dates if owner.get(p) == kind]
        by_kind[kind].append((match, _date_candidates(text, match.start(), own)))

    mentions = []
    for kind, found in by_kind.items():
        candidates = sorted((c, m) for m, cs in found for c in cs)
        if not candidates:
            first = found[0][0]
            mentions.append({"kind": kind, "word": first[0], "time": 0, "position": first.start()})
            continue
        days: dict[str, tuple] = {}
        for candidate, match in candidates:
            days.setdefault(iso(candidate[3])[:10], (candidate, match))
        chosen = [candidates[0]] if kind in ("final", "midterm") else list(days.values())
        mentions += [{"kind": kind, "word": m[0], "time": _with_exam_time(text, c[3], m.start()),
                      "position": m.start()} for c, m in chosen]
    return mentions


def _with_exam_time(text: str, when: int, position: int) -> int:
    """A date without a time of day, with the time a sentence after it gives for the exam."""
    if _timed(when):
        return when
    for sentence in re.split(r"[。；;\n]", text[position:position + 600]):
        if _EXAM_TIME_WORDS.search(sentence) and (clock := _CLOCK.search(sentence)):
            hour, minute = int(clock[1]), int(clock[2])
            if hour < 12 and re.search(r"pm|下午|晚上", sentence, re.I):
                hour += 12
            if hour <= 23 and minute <= 59:
                moment = datetime.fromtimestamp(when, local_tz()).replace(hour=hour, minute=minute)
                return int(moment.timestamp())
    return when


_MOVED_TO = re.compile(r"改[至到為成在]|延[至到後]|順延[至到]?|調整[至到為成]|更改[為至]|moved to|postponed to|"
                       r"rescheduled (?:to|for)", re.I)


def _exam_lines(exams: list[dict], limit: int = 3) -> str:
    return "; ".join(f"{e['name']} ({_course_names(e['course'])[0] if _course_names(e['course']) else e['course']}): "
                     f"{e['when'] or 'time not given'}" for e in exams[:limit])


def _exam(name: str, course: str, when: int, source: str, description: str | None, url: str | None,
          **extra) -> dict:
    return {"name": name, "course": course, "time": when, "when": iso(when), "source": source,
            "description": _brief(description), "url": url, **extra}


def _exams(courses: list[Course], named: list[Course] | None = None) -> list[dict]:
    """Exams in the given courses, each with a time where one can be found, from four places:
    quizzes, pages and files named for an exam (read inside when the time is not in the name),
    calendar events named as exams, and announcements that mention an exam with a date.

    "time" is 0 when none is given. Times from text are read from the date nearest the word
    for an exam, so the source says where each came from. The same exam found in several places
    (or named three times in one post) is one item, with a time of day where any has one."""
    if not courses:
        return []
    names = {c["id"]: c["fullname"] for c in courses}
    exams: list[dict] = []

    data = get_moodle_api_data(APIFunction.mod_quiz_get_quizzes_by_courses,
                               params=format_moodle_array_params("courseids", list(names)))
    for quiz in data.get("quizzes") or []:
        name = _text(quiz.get("name"), plain=True) or ""
        if _NOT_AN_EXAM.search(name):
            continue
        intro = html_to_text(quiz.get("intro")) or ""
        dates = _dates_in(intro, now_ts())
        when = quiz.get("timeopen") or quiz.get("timeclose") or (dates[0][1] if dates else 0)
        source = "quiz settings" if quiz.get("timeopen") or quiz.get("timeclose") else \
            "a date in the quiz description" if when else "quiz (no time set)"
        exams.append(_exam(name, names.get(quiz.get("course"), ""), when,
                           source, short_description(quiz.get("intro")), None, kind=_exam_kind(f"{name} {intro}"),
                           opens=iso(quiz.get("timeopen")), closes=iso(quiz.get("timeclose")),
                           time_limit_minutes=(quiz.get("timelimit") or 0) // 60 or None,
                           courseid=quiz.get("course"), moduleid=quiz.get("coursemodule")))

    # Pages, files and labels named for an exam ("Final Exam Notice"): the time is often only inside.
    quiz_modules = {e.get("moduleid") for e in exams}
    files_read = 0
    for course in courses:
        try:
            sections = _raw_contents(course["id"])
        except MoodleAPIError as e:
            logger.warning(f"Could not read course {course['id']} for exams: {e}")
            continue
        for module in _modules(sections).values():
            name = _name(module.get("name"))
            if module["id"] in quiz_modules or module.get("modname") in ("assign", "quiz") \
                    or module.get("uservisible") is False or not _EXAM_WORDS.search(name) \
                    or _NOT_AN_EXAM.search(name):
                continue
            kind = _exam_kind(name)
            description = html_to_text(module.get("description")) or ""
            posted = max((c.get("timemodified") or 0 for c in module.get("contents") or []), default=0) or now_ts()
            when, source = _best_mention(f"{name}\n{description}", posted, kind), \
                f"a date in the {module.get('modname')}'s name or description"
            # Not a quiz's file: those are the quiz itself, full of numbers like 1/2 that read as dates.
            if not when and kind != "quiz" and module.get("modname") == "resource" and files_read < MAX_EXAM_FILES:
                files_read += 1
                when, source = _date_in_file(course["id"], module, posted, kind)
            if not when:
                if kind == "quiz":  # quiz materials and lists carry the word, not a time
                    continue
                source = f"{module.get('modname')} on the course page (open it for the time)"
            exams.append(_exam(name, course["fullname"], when, source, description, module.get("url"),
                               kind=kind, courseid=course["id"], moduleid=module["id"]))

    try:
        events = get_upcoming_events()
    except Exception as e:
        logger.warning(f"Could not read the calendar for exams: {e}")
        events = []
    for event in events:
        if not _EXAM_WORDS.search(event["name"]) or _NOT_AN_EXAM.search(event["name"]) \
                or (named and not _event_in_courses(event, named)):
            continue
        course = next((c["fullname"] for c in courses if _event_in_courses(event, [c])), "")
        exams.append(_exam(event["name"], course, event["timestart"], "calendar", event["description"],
                           event["url"] or None, kind=_exam_kind(event["name"])))

    try:
        announcements = ([a for c in named for a in get_course_announcements(c["id"])] if named
                         else [a for a in get_course_announcements() if a["course"] in names.values()])
    except Exception as e:
        logger.warning(f"Could not read announcements for exams: {e}")
        announcements = []
    for post in announcements:
        text = f"{post['subject']}\n{post['message']}"
        posted = f"announcement of {iso(post['date'])[:10] if post['date'] else 'unknown date'}"
        for mention in _exam_mentions(text, post["date"]):
            if not mention["time"] and mention["kind"] in ("quiz", "exam"):
                continue  # "第五次小考成績和解答已公布": about a quiz, not when one is
            label = post["subject"] if _exam_kind(post["subject"]) == mention["kind"] else \
                f"{_KIND_LABELS[mention['kind']]}（{post['subject']}）"
            exams.append(_exam(label, post["course"], mention["time"],
                               posted + ("" if mention["time"] else " (no date found near the exam)"),
                               _snippet(text, mention["position"], before=40, after=160), None,
                               kind=mention["kind"], announcement_id=post["id"], exam_word=mention["word"]))
    return _merge_exams(exams)


def _best_mention(text: str, reference: int, kind: str) -> int:
    """The time of the exam a text is about: of its kind if it names several (a final exam notice
    that also mentions the midterm)."""
    mentions = [m for m in _exam_mentions(text, reference) if m["time"]]
    same = [m for m in mentions if m["kind"] == kind] or mentions
    return same[0]["time"] if same else 0


def _date_in_file(courseid: int, module: dict, reference: int, kind: str) -> tuple[int, str]:
    """The exam's time written in the first pages of a course file, with the source to name."""
    try:
        parts = files.read_course_file(courseid, module["id"], pages="1-3", max_chars=6000)
    except Exception as e:
        logger.warning(f"Could not read file of module {module['id']} for an exam time: {e}")
        return 0, ""
    text = "\n".join(p for p in parts if isinstance(p, str))
    # Leave out the header read_course_file puts first: its section name is often a date range.
    text = text.split("\n\n", 1)[1] if "\n\n" in text else ""
    # A notice need not repeat the word ("期末考須知": "時間：12/22 10:20"), so its name counts as one.
    # Not for quizzes: practice sheets and lists named "Quiz" are full of other dates.
    if kind != "quiz":
        text = f"{_name(module.get('name'))}\n{text}"
    filename = next((c.get("filename") for c in module.get("contents") or [] if c.get("filename")), "the file")
    when = _best_mention(text, reference, kind)
    return when, f"a date written in {filename}"


# Which of two items for one exam to keep: the one with a time of day, then by where it came from.
_SOURCE_RANK = ["quiz settings", "calendar", "a date written in", "a date in the", "announcement"]


def _merge_exams(exams: list[dict]) -> list[dict]:
    """One item per exam: items of the same course and kind on the same day are one exam, and so is a
    final or midterm without a date when the same course has one with a date. The kept item lists the
    others' sources in "also_from"."""
    def rank(e: dict) -> tuple:
        place = next((i for i, prefix in enumerate(_SOURCE_RANK) if e["source"].startswith(prefix)), len(_SOURCE_RANK))
        # Then a post about the exam over one about scores that also mentions it.
        return (not e["time"], not (e["time"] and _timed(e["time"])), place, bool(_NOT_AN_EXAM.search(e["name"])))

    kept: dict[tuple, dict] = {}
    for exam in sorted(exams, key=rank):
        day = iso(exam["time"])[:10] if exam["time"] else None
        key = (exam["course"], exam["kind"], day)
        if day is None and exam["kind"] in ("final", "midterm"):
            dated = next((k for k in kept if k[:2] == key[:2] and k[2]), None)
            key = dated or key
        if key in kept:
            kept[key].setdefault("also_from", []).append(exam["source"])
        else:
            kept[key] = exam

    # A course has one midterm and one final. Other dates found for one (when to see the papers,
    # in a post about the scores) lose to the date most places give, and are listed with it.
    result: list[dict] = []
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for (course, kind, day), exam in kept.items():
        if kind in ("final", "midterm") and day:
            groups[(course, kind)].append(exam)
        else:
            result.append(exam)
    for group in groups.values():
        group.sort(key=lambda e: (-1 - len(e.get("also_from", [])), rank(e)))
        winner = group[0]
        if group[1:]:
            winner["other_dates"] = [{"when": e["when"], "source": e["source"]} for e in group[1:]]
        result.append(winner)
    return result
