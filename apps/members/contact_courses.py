"""Academy course progress for the owner's Partnership > Contacts table (ClickUp z8uq9murb5, H69-FIX-1).

The table gets one column per published course of the owner's own site, in the Academy's course order, and each
contact row says how far that person is in each course. A contact is matched to a member of the same site by the
mobile number (Contact.mobile == Member.mobile, as the AUTO-GROUPS link does); a contact who is not a member of
this site has `progress: null`. Everything is read from the existing Course, Lesson and LessonProgress rows:
no new personal data, no new table. Four queries for a page, whatever its size.

A row's `progress` is {course public id: {"state", "percent"}} where state is "not_started" (no lesson opened),
"in_progress" or "completed" (every lesson of the course completed) and percent is the average over the course's
lessons (a completed lesson counts 100, otherwise the furthest percent watched).
"""
from apps.members.models import Member
from apps.training import services as training
from apps.training.models import LessonProgress


def courses_for(site):
    """The site's published courses in the Academy's order, with their visible lessons: [(course, [lesson, ...])].

    Always-open courses (how-to videos) have nothing to track, so they get no column (ClickUp z8uq9mwdbu)."""
    courses = list(training.visible_courses(site).filter(always_open=False))
    lessons = training._course_lessons([c.pk for c in courses])
    return [(c, lessons[c.pk]) for c in courses]


def course_columns(pairs):
    return [{"id": c.public_id, "title": c.title} for c, _ in pairs]


def _one(lessons, rows):
    if not lessons or not rows:
        return {"state": "not_started", "percent": 0}
    total, done = 0, 0
    for lesson in lessons:
        row = rows.get(lesson.pk)
        if row is None:
            continue
        if row.completed_at is not None:
            total += 100
            done += 1
        else:
            total += row.watched_percent
    percent = total // len(lessons)
    if done == len(lessons):
        return {"state": "completed", "percent": 100}
    if not any(lesson.pk in rows for lesson in lessons):
        return {"state": "not_started", "percent": 0}
    return {"state": "in_progress", "percent": percent}


def attach(site, results):
    """Return {"courses": [...]} and set row["progress"] on every row of `results` (a page of contact rows)."""
    pairs = courses_for(site)
    mobiles = {row["mobile"] for row in results}
    members = {}
    if pairs and mobiles:
        members = {m.mobile: m.pk for m in Member.objects.filter(site=site, mobile__in=mobiles).only("pk", "mobile")}
    by_member = {}
    if members:
        lesson_pks = [lesson.pk for _, lessons in pairs for lesson in lessons]
        for p in LessonProgress.objects.filter(member_id__in=members.values(), lesson_id__in=lesson_pks):
            by_member.setdefault(p.member_id, {})[p.lesson_id] = p
    for row in results:
        pk = members.get(row["mobile"])
        if pk is None:
            row["progress"] = None
            continue
        rows = by_member.get(pk, {})
        row["progress"] = {c.public_id: _one(lessons, rows) for c, lessons in pairs}
    return course_columns(pairs)
