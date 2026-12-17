from mcp.server.mcpserver import Image, MCPServer
from mcp.types import ToolAnnotations

from . import activities
from . import api
from . import files
from . import submissions
from .logger import logger

mcp = MCPServer("moodle-mcp", dependencies=["glom", "requests"])


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True))
def list_course_files(courseid: int) -> list[files.CourseFile]:
    """List a course's files with module IDs, names, paths, types, sizes and dates, without tokens:
    those of its resources and folders, and those attached to assignments (moduleid is the assignment's).

    readable is true when read_course_file can return the file's contents.
    """
    return files.list_course_files(courseid)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True))
def read_course_file(courseid: int, moduleid: int, filename: str | None = None,
                     filepath: str | None = None, pages: str | None = None,
                     offset: int = 0, max_chars: int = files.DEFAULT_MAX_CHARS,
                     as_images: bool = False) -> list[str | Image]:
    """Read a course file: text from PDF, .docx and .pptx (equations included), .xlsx, web pages,
    subtitles, plain text and source code; images as images.

    Use list_course_files to find moduleid and filename; pass filepath when a folder has
    duplicate names. For PDFs and slides, pages selects pages or slides ("3", "2-5", "1,4,7-",
    1-based). For other text, offset is the character to start from. max_chars caps the
    text returned (default 60000, at most 140000); the header says how to get the rest.

    as_images=true returns PDF pages as images (up to 5 per call) instead of text: use it for
    scanned PDFs, formulas, diagrams and slide layouts, with pages to pick which ones. Text is
    cheaper for plain prose. In text mode, up to 3 pages without a text layer come back as images
    too, and the header names the rest. Nothing is saved to disk. Limit 25 MiB per file.
    """
    return files.read_course_file(courseid, moduleid, filename, filepath, pages, offset, max_chars, as_images)


@mcp.tool()
def get_upcoming_events() -> list[api.UpcomingEvent]:
    """Upcoming calendar events (deadlines, exams, meetings): times in local time, descriptions as text"""
    return api.get_upcoming_events()


@mcp.tool()
def get_my_courses() -> list[api.Course]:
    """Get all courses the current user is enrolled in"""
    return api.get_my_courses()


@mcp.tool()
def get_course_content(courseid: int) -> list[api.CourseSection]:
    """Get a course's sections (with summaries) and activities (with dates, restrictions and files).

    An activity's description is only here when the teacher shows it on the course page, and
    is cut short; get_activity_details always has the full description.
    """
    return api.get_course_content(courseid)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True))
def get_activity_details(courseid: int, moduleid: int) -> activities.ActivityDetails:
    """Full description, dates, restrictions and attachment names of one activity (quiz,
    assignment, forum, page, lesson, choice, ...); pages also return their content.

    For quizzes it adds the time limit, attempts allowed, grading method, access rules,
    whether you can attempt it now (and why not), your attempts and your best grade.
    moduleid is the activity's id from get_course_content. Times are unix timestamps.
    """
    return activities.get_activity_details(courseid, moduleid)


@mcp.tool()
def get_assignments(courseids: list[int] | None = None) -> list[api.Assignment]:
    """Get assignments for courses (all enrolled courses if no course IDs are given). intro is plain text;
    grade_only marks grade items with nothing to hand in; attachments are files attached to the assignment,
    read with read_course_file(courseid, moduleid=cmid, filename)."""
    return api.get_assignments(courseids)


@mcp.tool()
def get_assignment_status(assignid: int) -> api.AssignmentStatus:
    """Get submission and grading status for a specific assignment by its ID"""
    return api.get_assignment_status(assignid, with_dates=True)


@mcp.tool()
def get_upcoming_deadlines() -> list[api.UpcomingDeadline]:
    """Get upcoming assignment deadlines across all courses, sorted by due date"""
    return api.get_upcoming_deadlines()


@mcp.tool()
def get_grades(courseid: int | None = None) -> list[api.CourseGrade] | list[api.GradeItem]:
    """Get grade overview for all courses, or detailed grades for a specific course if courseid is provided"""
    return api.get_grades(courseid)


@mcp.tool()
def search_course_materials(query: str) -> api.SearchReport:
    """Search every course by activity and section names, file names and descriptions, and
    inside the text of files already read with read_course_file (the note says how many).

    A match has the whole query or every word of it; Chinese words match as written. results
    are name matches; file_text_matches give the file, the page (PDF, slides) or character
    offset (other files) and a snippet, to pass on to read_course_file."""
    return api.search_course_materials(query)


@mcp.tool()
def semester_dashboard() -> api.SemesterDashboard:
    """Get an aggregated overview combining courses, upcoming deadlines, and grades"""
    return api.semester_dashboard()


@mcp.tool()
def get_actionable_tasks() -> list[api.ActionableTask]:
    """Assignments needing action, most urgent first: overdue, due within 3 days, upcoming, graded in the
    last 14 days, no due date. Grade-only items are left out."""
    return api.get_actionable_tasks()


@mcp.tool()
def get_overdue_assignments() -> list[api.OverdueAssignment]:
    """Returns assignments past due date that are unsubmitted, sorted by most overdue first"""
    return api.get_overdue_assignments()


@mcp.tool()
def get_recent_activity(since: int | None = None) -> list[api.RecentActivity]:
    """What changed in each course (files, grades, settings, posts), newest first, naming the activity.
    Optionally specify 'since' as Unix timestamp (defaults to 7 days ago)"""
    return api.get_recent_activity(since)


@mcp.tool()
def get_course_announcements(courseid: int | None = None) -> list[api.CourseAnnouncement]:
    """Gets announcements from course news forums. Optionally filter by course ID"""
    return api.get_course_announcements(courseid)


@mcp.tool()
def get_course_health(courseid: int) -> api.CourseHealth:
    """Overall health check for a course: progress, the course total with its range and percentage,
    unsubmitted/overdue counts, and the grade-only items (scores with nothing to hand in) by name"""
    return api.get_course_health(courseid)


@mcp.tool()
def get_course_progress(courseid: int | None = None) -> list[api.CourseProgress]:
    """Progress for one course or all: Moodle's activity completion where the course tracks it, otherwise the
    share of assignments submitted ("basis" says which)"""
    return api.get_course_progress(courseid)


@mcp.tool()
def get_study_load() -> api.StudyLoad:
    """Assignments still to hand in, from this week on, counted per week (Monday to Sunday), with the heaviest
    week. Those already handed in add no load and are counted apart (submitted_count)"""
    return api.get_study_load()


@mcp.tool()
def daily_briefing() -> api.DailyBriefing:
    """Today in one call: overdue count, deadlines due today, assignments graded in the last 7 days, upcoming
    events and a count of actionable tasks"""
    return api.daily_briefing()


@mcp.tool()
def weekly_review() -> api.WeeklyReview:
    """This week (Monday to Sunday, local time): assignments handed in and graded this week, deadlines until the
    end of next week, overdue count, progress per course"""
    return api.weekly_review()


@mcp.tool()
def ask_moodle(question: str) -> api.MoodleAnswer:
    """Ask a question in English or Chinese about deadlines, grades, courses, assignments, announcements,
    the calendar, exams or course materials. A course named in the question and words like today, tomorrow,
    this week or next week (今天, 明天, 這週, 下週) narrow the results. Exams come from quizzes, calendar events
    and dates written in announcements; each says its source. Long texts are shortened."""
    return api.ask_moodle(question)


@mcp.tool()
def analyze_assignment(assignid: int) -> api.AssignmentAnalysis:
    """Comprehensive analysis of an assignment: status, requirements, materials count, course progress, and deadline info"""
    return api.analyze_assignment(assignid)


@mcp.tool()
def extract_assignment_requirements(assignid: int) -> api.AssignmentRequirements:
    """Split an assignment description into requirements, deliverables, constraints, evaluation criteria and
    deadlines. Categories and priorities are keyword guesses (English and Chinese) and teachers write
    descriptions in many ways: intro has the full text, so check against it."""
    return api.extract_assignment_requirements(assignid)


@mcp.tool()
def find_relevant_materials(assignid: int) -> api.RelevantMaterials:
    """The assignment's own description and page, then course materials that may go with it, each with the
    reason it was picked: announcements sharing its words, files attached to the assignment, materials in
    its section or the few sections before it (not when it sits in a section of assignments), and
    materials sharing its words. These are guesses; an empty list means no
    match, not that the course has nothing relevant."""
    return api.find_relevant_materials(assignid)


@mcp.tool()
def decompose_task(assignid: int) -> api.TaskDecomposition:
    """A generic plan of subtasks for an assignment (understand, review materials, the graded parts or
    deliverables found in the description, review, submit), with effort guesses and a critical path"""
    return api.decompose_task(assignid)


@mcp.tool()
def create_implementation_plan(assignid: int) -> api.ImplementationPlan:
    """Create a step-by-step implementation plan for completing an assignment, with timeline, resources, milestones, and risk factors"""
    return api.create_implementation_plan(assignid)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True,
                                      idempotent_hint=False, open_world_hint=True))
def save_assignment_draft(assignid: int, files: list[str] | None = None, online_text: str | None = None,
                          uploads: list[str] | None = None,
                          replace_existing_files: bool = False,
                          allow_immediate_submission: bool = False,
                          online_text_is_html: bool = False,
                          keep_existing_files: bool = False,
                          remove_files: list[str] | None = None) -> submissions.DraftResult:
    """Save files and/or online text as your submission draft for an assignment.

    files are absolute paths on the machine running this server. Over the HTTP server, pass upload
    ids from request_upload_link in uploads instead of paths. By default, passing files or uploads
    replaces all existing submission files (requiring replace_existing_files=true when files
    already exist). Set keep_existing_files=true to keep files already on Moodle and add new ones
    (kept files are re-downloaded and re-uploaded, so teachers will see their modification time as
    now; overwriting a same-name root file still requires replace_existing_files=true). Pass
    remove_files to drop specific existing files (by filename, or full path such as
    "/code/main.py" when names clash) while keeping the rest, which likewise re-uploads kept files
    with the current modification time. To remove the whole submission (all files and online text),
    use remove_assignment_submission instead. online_text replaces any previous online text; it is
    plain text (kept as written, code included) unless online_text_is_html=true. This does NOT
    hand the assignment in — submit_assignment_for_grading does that (unless the assignment has no
    draft stage, which requires allow_immediate_submission=true). Only call this when the user
    asked to save these files or text.
    """
    return submissions.save_assignment_draft(
        assignid,
        files=files,
        online_text=online_text,
        uploads=uploads,
        replace_existing_files=replace_existing_files,
        allow_immediate_submission=allow_immediate_submission,
        online_text_is_html=online_text_is_html,
        keep_existing_files=keep_existing_files,
        remove_files=remove_files,
    )


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True,
                                      idempotent_hint=False, open_world_hint=True))
def submit_assignment_for_grading(assignid: int, confirmation: str | None = None,
                                  accept_statement: bool = False) -> submissions.SubmitResult:
    """Hand a saved assignment draft in for grading (two calls: preview, then confirm).

    Called without confirmation, this changes nothing and returns a preview (files, online text
    length, due date, whether it will be late, and any submission statement) and a confirmation
    code. Show that preview to the user, and only after they say yes call again with that code
    (and accept_statement=true when there is a statement the user accepted). After handing in,
    the user may be unable to change the submission until a teacher reverts it to draft. Never
    call this unless the user asked to hand in.
    """
    return submissions.submit_assignment_for_grading(assignid, confirmation, accept_statement)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True,
                                      idempotent_hint=False, open_world_hint=True))
def remove_assignment_submission(assignid: int, confirmation: str | None = None) -> submissions.RemoveResult:
    """Remove everything in your submission (all files and the online text) and return it to "not
    submitted" (two calls: preview, then confirm); it cannot be undone (the files are gone from
    Moodle).

    Called without confirmation, this changes nothing and returns a preview with a confirmation
    code; show it to the user and only after they say yes call again with that code. To delete
    only some files, use save_assignment_draft with remove_files instead. Never call this unless
    the user asked to remove the submission.
    """
    return submissions.remove_assignment_submission(assignid, confirmation)


def main():
    logger.info("Starting moodle-mcp server")
    mcp.run()
