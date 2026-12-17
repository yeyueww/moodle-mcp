"""Exam dates read from texts shaped like those on moodle2 in December 2026 (names left out)."""

import pytest

from moodle_mcp import api, files

DISCRETE = "115.1【資工系】CS3003302 離散數學 / 【電資學士班】EC3007302 離散數學"
LAB = "115.1【資工系】CS1004302 計算機程式設計實習 Lab. of Computer Programming"
CALC = "115.1【資工系】CS161A001 微積分(上) Calculus (I)"
RULES = "\n\n注意事項：\n\n- 不得使用任何計算器\n\n- 以上事項違反者成績將以零分計算。\n\n如有任何問題，請與助教聯繫。"
POSTS = [
    ("期末考公告：12/24（四）", "12/23（三）期末考週，停課溫書。\n\n考試時間：12/24（四）10:20 ~ 12:10\n\n"
                          "考試地點：TR-312（上課教室）" + RULES, "2026-12-17"),
    ("期末考公告：12/24（四）", "考試時間：12/24（四）10:20 ~ 12:10\n\n考試範圍：Chapter 6、Chapter 7" + RULES, "2026-12-10"),
    ("第五次小考成績", "第五次小考成績和解答已公布在Moodle上，請大家在今天12:00 - 13:30之間來TR-520領取考卷。", "2026-12-10"),
    ("第四次小考成績&第五次小考", "第四次小考的成績和解答已公布在Moodle上，請各位同學在12/08的Office Hour來TR-520領取考卷。"
                           "\n\n這裡再提醒一次第五次小考：\n\n12/9(三) 將舉行第五次小考，範圍為Chapter 7 (7.1 ~ 7.4)。", "2026-12-06"),
    ("第五次小考", "12/9(三) 將舉行第五次小考，範圍為Chapter 7 (7.1 ~ 7.4) (至page 58)。", "2026-12-03"),
    ("期中考成績公告", "期中考卷已批改完成。考試平均62.1，標準差20.8。\n\n想看考卷的同學，請於這週四（11/19）12:20～14:00"
                    "或下週二（11/24）10:00～12:00，至TR-520詢問。", "2026-11-18"),
    ("期中考公告：11/12（四）", "考試時間：11/12（四）10:20 ~ 12:10\n\n考試範圍：Chapter 1、Chapter 2" + RULES, "2026-11-09"),
    ("11/12(四)期中考", "考試時間：11/12 (四) 10:20 ~ 12:10" + RULES, "2026-10-30"),
    ("第三次小考", "10/28 將舉行第三次小考，範圍為Chapter 2 (2.1 ~ 2.4)。\n\n另，第二次小考的成績已公布在Moodle上，"
                "請各位同學在10/27的Office Hour來TR-520領取考卷。", "2026-10-22"),
]
NOTICE = ("File: 期末考注意事項_FinalExamNotice.pdf (application/pdf, 153 KiB) - course 2, module 7 \"Final Exam Notice\", "
          "section \"12月 21日 - 12月 27日\"\nShowing pages 1-2 of 2.\n\n--- Page 1 ---\n計算機程式設計實習 期末考注意事項\n"
          "計算機程式設計實習的期末考試將在 12/22(二)號實習課上舉行。\n考試注意事項如下：\n"
          "2. 考試時間為上課時間(13:20~16:20)，請同學提早 10~20分鐘入座。\n3. 助教會於 13:40以前依序請同學簽到。\n"
          "--- Page 2 ---\nThe final exam of Lab. of Computer Programming class is scheduled on December 22(Tuesday).")
CALC_FILES = ["[quiz and attendance] List", "Quiz and Attendance List", "quiz and attendance20261001", "Attend List",
              "Midterm cheat sheet (full) - Not the one in the exam", "Mid-term Solution", "期中考詳解",
              "20261116 Quiz & Solution (EN)", "微積分 課堂小考", "Revision Slides for finals", "Practice Questions (09/30)"]


def ts(day: str) -> int:
    from datetime import datetime
    from moodle_mcp.timeutil import local_tz
    return int(datetime.fromisoformat(day).replace(tzinfo=local_tz()).timestamp())


@pytest.fixture
def exams(monkeypatch):
    contents = {2: [{"modules": [{"id": 7, "name": "Final Exam Notice", "modname": "resource", "url": "u",
                                  "contents": [{"filename": "期末考注意事項_FinalExamNotice.pdf", "timemodified": ts("2026-12-15")}]}]}],
                3: [{"modules": [{"id": 100 + i, "name": name, "modname": "resource", "url": "u",
                                  "contents": [{"filename": "f.docx", "timemodified": ts("2026-11-01")}]}
                                 for i, name in enumerate(CALC_FILES)]}]}
    read = []

    def read_file(courseid, moduleid, **kwargs):
        read.append(moduleid)
        return [NOTICE] if moduleid == 7 else ["File: f\n\nQ1. 1/2 + 3/4 = ?"]

    monkeypatch.setattr(api, "_raw_contents", lambda courseid: contents.get(courseid, []))
    monkeypatch.setattr(api, "get_upcoming_events", lambda: [])
    monkeypatch.setattr(api, "get_course_announcements", lambda courseid=None: [
        {"id": i, "subject": subject, "message": message, "course": DISCRETE, "author": "", "date": ts(day),
         "date_formatted": day} for i, (subject, message, day) in enumerate(POSTS)])
    monkeypatch.setattr(api, "get_moodle_api_data", lambda *a, **k: {"quizzes": []})
    monkeypatch.setattr(files, "read_course_file", read_file)
    courses = [{"id": 1, "fullname": DISCRETE}, {"id": 2, "fullname": LAB}, {"id": 3, "fullname": CALC}]
    found = api._exams(courses)
    return {(e["kind"], api.iso(e["time"])[:16] if e["time"] else None): e for e in found}, read


def test_each_exam_is_one_item_at_its_time(exams):
    found, _ = exams
    assert sorted(found) == [
        ("final", "2026-12-22T13:20"),  # the lab's, from the time a sentence after the date
        ("final", "2026-12-24T10:20"),  # not 12/23 停課溫書, not midnight
        ("midterm", "2026-11-12T10:20"),  # not 11/19, when to see the papers
        ("quiz", "2026-10-28T00:00"),  # not 10/27, when to fetch the last quiz
        ("quiz", "2026-12-09T00:00"),  # not 12/08
    ]
    assert found[("quiz", "2026-12-09T00:00")]["name"] == "第五次小考"
    assert found[("final", "2026-12-24T10:20")]["course"] == DISCRETE
    assert found[("final", "2026-12-22T13:20")]["course"] == LAB


def test_lists_solutions_and_quiz_papers_are_not_exams_nor_read(exams):
    found, read = exams
    assert not any(e["course"] == CALC for e in found.values())
    assert read == [7]  # only the notice; a quiz paper's 1/2 is not a date


# Texts the rules above must not get wrong, though nothing on the site was written this way.

def mentions(text):
    return sorted((m["kind"], api.iso(m["time"])[5:16] if m["time"] else None)
                  for m in api._exam_mentions(text, ts("2026-12-01")))


def test_a_post_about_scores_can_announce_the_next_quiz():
    assert ("quiz", "12-09T00:00") in mentions("第四次小考的成績已公布，12/9(三) 將舉行第五次小考。")


def test_a_place_to_be_announced_does_not_move_the_exam():
    assert mentions("12/24（四）期末考，地點另行公布。") == [("final", "12-24T00:00")]


def test_two_midterms_in_one_course_are_both_kept():
    assert mentions("期中考一：10/15 10:20。期中考二：11/26 10:20。") == [
        ("midterm", "10-15T10:20"), ("midterm", "11-26T10:20")]


def test_a_practice_quiz_activity_is_still_a_quiz(monkeypatch):
    monkeypatch.setattr(api, "_raw_contents", lambda courseid: [])
    monkeypatch.setattr(api, "get_upcoming_events", lambda: [])
    monkeypatch.setattr(api, "get_course_announcements", lambda courseid=None: [])
    monkeypatch.setattr(api, "get_moodle_api_data", lambda *a, **k: {"quizzes": [
        {"name": "Practice Quiz", "course": 1, "timeopen": ts("2026-12-21"), "timeclose": 0, "intro": ""},
        {"name": "Attendance check", "course": 1, "timeopen": ts("2026-12-21"), "timeclose": 0, "intro": ""}]})
    found = api._exams([{"id": 1, "fullname": CALC}])
    assert [e["name"] for e in found] == ["Practice Quiz"]
