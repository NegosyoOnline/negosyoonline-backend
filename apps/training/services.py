"""Member training: what a member reads and does, and what the site owner writes.

Every read and write starts from one site: a course, module, lesson or live training of another
site is never found (404, the same answer as a missing id). Percent is computed from the
active lessons, so there is no progress rollup to keep right. Write the tables through here.

TWCinc source for the shape: app/university/models.py (Course, Module, Lesson, LessonProgress,
the active/archived rule and next/previous lesson), trimmed as the plan sets out. The sequential
unlock is new: TWCinc opens every lesson of a course the member may enter.

The sequence of a course is its active lessons of active modules, in module order and then
lesson order, and only the PLAYABLE ones (video.is_playable: a ready Stream video, or a legacy link).
A lesson is open when it is the first of the sequence or the one before it is complete. A lesson
completed before it was switched off stays in the database and counts for nothing while it is off.

ACADEMY-STRUCTURE (Coach Ed, 16 Dec 2026): an active lesson with no playable video is "coming soon".
It is listed (coming_soon true), cannot be opened (409 coming_soon), is left out of the totals, the
percent and the lock chain (so it never locks the lessons after it), and a module whose active lessons
are all coming soon is listed as coming_soon too. This replaces the 22 Nov video_required activation
rule: a course, module or lesson may be switched on without a video.

always_open (16 Dec 2026, how-to videos): a course with this flag has no lock chain, so every playable
lesson is open, and it is never coming_soon as a course even with no playable lesson. A lesson with no
playable video is still coming soon (409 coming_soon); percent and totals stay over playable lessons.
"""
import math
import re
from datetime import timedelta
from urllib.parse import urlsplit

from django.db import IntegrityError, transaction
from django.db.models import Max
from django.utils import timezone
from django.utils.text import slugify

from apps.catalog import media
from apps.catalog.services import IMAGE_MESSAGES
from apps.common import file_refs, private_files, throttle
from apps.common.errors import ApiError
from apps.members import notices

from . import video
from .models import Course, Lesson, LessonProgress, LiveTraining, Module

IMAGE_FOLDER = "training"
LIVE_PATH = "/dashboard/training/"
INVALID_MSG = "Some values are missing or invalid."
IMAGE_NOT_CONFIGURED_MSG = "Pictures cannot be stored yet: the image store is not configured."
IMAGE_NOT_SAVED_MSG = "The picture could not be stored. Try again."
LOCKED_MSG = "Finish the lesson before this one first."
COMING_SOON_MSG = "This lesson is coming soon."

# -- video allowlist ----------------------------------------------------------------------------
# https embed URLs of YouTube, Vimeo and Bunny Stream only. Anything else (a watch page, a file, a
# script, another host) is refused, so a lesson page can only ever put these three players in an
# iframe.
_YOUTUBE_HOSTS = {"www.youtube.com", "youtube.com", "www.youtube-nocookie.com", "youtube-nocookie.com"}
_YOUTUBE_PATH = re.compile(r"^/embed/[A-Za-z0-9_-]{11}$")
_VIMEO_PATH = re.compile(r"^/video/[0-9]{1,15}$")
_BUNNY_PATH = re.compile(r"^/(embed|play)/[0-9]{1,10}/[A-Za-z0-9-]{8,64}$")
VIDEO_MESSAGE = (
    "Use an https embed link from YouTube (youtube.com/embed/...), Vimeo (player.vimeo.com/video/...) "
    "or Bunny Stream (iframe.mediadelivery.net/embed/...)."
)
URL_MAX = 500
UPLOAD_INSTEAD_MSG = "Upload your video instead."


def video_url_ok(value):
    if not isinstance(value, str) or len(value) > URL_MAX or value != value.strip():
        return False
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return False
    if parts.scheme != "https" or port is not None or parts.username or parts.password or parts.fragment:
        return False
    host = (parts.hostname or "").lower()
    if host in _YOUTUBE_HOSTS:
        return bool(_YOUTUBE_PATH.match(parts.path))
    if host == "player.vimeo.com":
        return bool(_VIMEO_PATH.match(parts.path))
    if host == "iframe.mediadelivery.net":
        return bool(_BUNNY_PATH.match(parts.path))
    return False


def join_url_ok(value):
    if not isinstance(value, str) or len(value) > URL_MAX or value != value.strip():
        return False
    try:
        parts = urlsplit(value)
        parts.port  # noqa: B018 - raises on a bad port
    except ValueError:
        return False
    return parts.scheme == "https" and bool(parts.hostname) and not (parts.username or parts.password)


# -- errors -------------------------------------------------------------------------------------

def _not_found():
    return ApiError("not_found", "Not found.", status=404, event="object_not_found", reason="missing")


def _invalid(fields):
    return ApiError("invalid_request", INVALID_MSG, fields={k: [v] for k, v in fields.items()})


def _locked():
    return ApiError("lesson_locked", LOCKED_MSG, status=409)


def _coming_soon():
    return ApiError("coming_soon", COMING_SOON_MSG, status=409)


# -- member reads -------------------------------------------------------------------------------

def visible_courses(site):
    """Active, unarchived courses of the site."""
    return Course.objects.filter(site=site, active=True, archived_at__isnull=True)


def _course_active_lessons(course_ids):
    """{course pk: [lesson, ...]} in sequence order, active lessons of active modules, playable or not."""
    rows = (
        Lesson.objects.filter(module__course_id__in=course_ids, module__active=True, active=True)
        .select_related("module")
        .order_by("module__order", "module__pk", "order", "pk")
    )
    found = {pk: [] for pk in course_ids}
    for lesson in rows:
        found[lesson.module.course_id].append(lesson)
    return found


def _course_lessons(course_ids):
    """The same, playable lessons only: the sequence that totals, percent and the lock chain run over."""
    return {pk: [x for x in rows if video.is_playable(x)] for pk, rows in _course_active_lessons(course_ids).items()}


def _completed_ids(member, lessons):
    return set(
        LessonProgress.objects.filter(
            member=member, lesson__in=lessons, completed_at__isnull=False
        ).values_list("lesson_id", flat=True)
    )


def _percent(done, total):
    return 0 if total == 0 else (done * 100) // total


def _open_flags(lessons, done, always_open=False):
    """{lesson pk: locked?} - a lesson is open only when EVERY playable lesson before it is complete
    (a gap earlier in the course keeps all later lessons locked). An always_open course (how-to
    videos) has no chain: every playable lesson is open."""
    flags, all_before_done = {}, True
    for lesson in lessons:
        flags[lesson.pk] = not all_before_done and not always_open
        all_before_done = all_before_done and lesson.pk in done
    return flags


def _lesson_ref(lesson):
    return None if lesson is None else {"id": lesson.public_id, "title": lesson.title}


def course_out(course, lessons, done, active_lessons=None):
    """`lessons` are the playable ones; `active_lessons` all the active ones (modules shown)."""
    count = len(lessons)
    visible_modules = len({lesson.module_id for lesson in (lessons if active_lessons is None else active_lessons)})
    finished = sum(1 for lesson in lessons if lesson.pk in done)
    return {
        "id": course.public_id, "slug": course.slug, "title": course.title,
        "description": course.description, "image_url": media.url_for(course.image_key),
        "order": course.order, "coming_soon": count == 0 and not course.always_open,
        "always_open": course.always_open, "module_count": visible_modules,
        "completed_lessons": finished, "total_lessons": count, "percent": _percent(finished, count),
    }


def _next_incomplete(lessons, done):
    return next((lesson for lesson in lessons if lesson.pk not in done), None)


def list_courses(member):
    """Every visible course with its percent, and where to pick up: the first unfinished lesson of
    the course the member touched last (None when they have not started or have finished all)."""
    courses = list(visible_courses(member.site))
    every = _course_active_lessons([c.pk for c in courses])
    sequences = {pk: [x for x in rows if video.is_playable(x)] for pk, rows in every.items()}
    done = _completed_ids(member, [lesson for lessons in sequences.values() for lesson in lessons])
    out = [course_out(c, sequences[c.pk], done, every[c.pk]) for c in courses]
    resume = None
    by_pk = {c.pk: c for c in courses}
    touched = (
        LessonProgress.objects.filter(member=member, lesson__module__course_id__in=by_pk)
        .order_by("-started_at", "-pk").select_related("lesson__module")
    )
    seen = set()
    for row in touched:
        course = by_pk[row.lesson.module.course_id]
        if course.pk in seen:
            continue
        seen.add(course.pk)
        lesson = _next_incomplete(sequences[course.pk], done)
        if lesson is not None:
            resume = {"course": {"id": course.public_id, "title": course.title}, **_lesson_ref(lesson)}
            break
    return {"courses": out, "resume": resume}


def _visible_course(member, course_id):
    course = visible_courses(member.site).filter(public_id=course_id).first()
    if course is None:
        raise _not_found()
    return course


def course_detail(member, course_id):
    course = _visible_course(member, course_id)
    every = _course_active_lessons([course.pk])[course.pk]
    lessons = [x for x in every if video.is_playable(x)]
    done = _completed_ids(member, lessons)
    locked = _open_flags(lessons, done, course.always_open)
    modules = []
    for module in course.modules.filter(active=True):
        mine = [lesson for lesson in every if lesson.module_id == module.pk]
        if not mine:
            continue  # a module with no active lesson is not shown
        playable = [lesson for lesson in mine if lesson.pk in locked]
        modules.append({
            "id": module.public_id, "title": module.title, "order": module.order,
            "module_number": len(modules) + 1, "coming_soon": not playable,
            "completed_lessons": sum(1 for lesson in playable if lesson.pk in done),
            "total_lessons": len(playable),
            "lessons": [
                {
                    "id": lesson.public_id, "title": lesson.title, "duration": lesson.duration,
                    "image_url": media.url_for(lesson.image_key),
                    "completed": lesson.pk in done, "locked": locked.get(lesson.pk, False),
                    "coming_soon": lesson.pk not in locked,
                }
                for lesson in mine
            ],
        })
    nxt = _next_incomplete(lessons, done)
    return {**course_out(course, lessons, done, every), "modules": modules, "next_lesson": _lesson_ref(nxt)}


def _visible_lesson(member, lesson_id):
    lesson = (
        Lesson.objects.filter(public_id=lesson_id, active=True, module__active=True)
        .select_related("module__course").first()
    )
    if lesson is None or lesson.module.course not in visible_courses(member.site):
        raise _not_found()
    return lesson


def _module_ref(module, every, playable, number):
    """A neighbouring module. first_lesson_id is its first playable lesson, or its first active one
    when the module is coming soon (opening it answers 409 coming_soon), so the id is never empty."""
    mine = [lesson for lesson in every if lesson.module_id == module.pk]
    first = next((lesson for lesson in mine if lesson in playable), mine[0])
    return {
        "id": module.public_id, "title": module.title, "module_number": number,
        "first_lesson_id": first.public_id, "coming_soon": not any(lesson in playable for lesson in mine),
    }


def lesson_detail(member, lesson_id):
    """The lesson, or 409 coming_soon (no playable video) or 409 lesson_locked. Opening an open lesson
    records that the member started it."""
    lesson = _visible_lesson(member, lesson_id)
    if not video.is_playable(lesson):
        raise _coming_soon()
    course = lesson.module.course
    every = _course_active_lessons([course.pk])[course.pk]
    lessons = [x for x in every if video.is_playable(x)]
    done = _completed_ids(member, lessons)
    locked = _open_flags(lessons, done, course.always_open)
    if locked[lesson.pk]:
        raise _locked()
    LessonProgress.objects.get_or_create(member=member, lesson=lesson)
    index = lessons.index(lesson)
    module = lesson.module
    with_lessons = {x.module_id for x in every}
    modules = [m for m in course.modules.filter(active=True) if m.pk in with_lessons]  # the visible ones
    position = modules.index(module)
    mine = [x for x in every if x.module_id == module.pk]
    previous_module = _module_ref(modules[position - 1], every, lessons, position) if position > 0 else None
    next_module = (
        _module_ref(modules[position + 1], every, lessons, position + 2) if position + 1 < len(modules) else None
    )
    nxt = lessons[index + 1] if index + 1 < len(lessons) else None
    return {
        "id": lesson.public_id, "title": lesson.title, "duration": lesson.duration,
        "description": lesson.description, "video_url": video.legacy_url_for_member(lesson),
        "video": video.video_out(lesson),
        "image_url": media.url_for(lesson.image_key), "completed": lesson.pk in done,
        "course": {"id": course.public_id, "title": course.title},
        "module": {"id": module.public_id, "title": module.title, "module_number": position + 1},
        "lessons": [
            {"id": x.public_id, "title": x.title, "duration": x.duration,
             "completed": x.pk in done, "locked": locked.get(x.pk, False), "coming_soon": x.pk not in locked}
            for x in mine
        ],
        "previous_lesson": _lesson_ref(lessons[index - 1] if index > 0 else None),
        "next_lesson": _lesson_ref(nxt),
        "next_lesson_locked": nxt is not None and locked[nxt.pk],
        "previous_module": previous_module, "next_module": next_module,
    }


COMPLETE_AT = 90  # percent watched that completes a lesson (TWCinc lesson-watch.js COMPLETE_AT = 0.90)
BY_WATCHING_MSG = "A lesson completes by watching its video. It is marked complete once you have watched at least 90% of it."


def complete_lesson(member, lesson_id):
    """The old manual route. A lesson completes only from the watch post (see record_watch), so this
    answers 403 complete_by_watching for every lesson. A foreign or missing lesson is still 404."""
    _visible_lesson(member, lesson_id)
    raise ApiError("complete_by_watching", BY_WATCHING_MSG, status=403)


WATCH_LIMIT, WATCH_WINDOW = 60, 60  # posts per member per minute: about 11 are sent per viewing
# ACADEMY-PLAYER-NO-SEEK: the real-time guard. The percent a member can reach is capped by the lesson's duration
# (Lesson.duration, the "6:30" the owner typed) and the wall time since the percent last moved; a post that rises
# faster than TWICE real time is clamped to the cap, not refused (so a typed duration up to 2x the real length still lets a normal
# watch complete). WATCH_SLACK_SECONDS is one allowance for player and network lag.
WATCH_SLACK_SECONDS = 15
_DURATION = re.compile(r"^(?:(\d{1,2}):)?(\d{1,3}):([0-5]\d)$")


def lesson_seconds(lesson):
    """The lesson's length in seconds from its typed duration ("6:30", "1:02:10"), or None when it is blank or
    not that shape or under 10 s (then the guard cannot compare and does not run)."""
    found = _DURATION.match((lesson.duration or "").strip())
    if not found:
        return None
    hours, minutes, seconds = int(found.group(1) or 0), int(found.group(2)), int(found.group(3))
    total = hours * 3600 + minutes * 60 + seconds
    return total if total >= 10 else None


def _guard_percent(progress, lesson, percent, now):
    """(percent to keep, clamped, when the percent counts from). Where the percent may rise to is the stored percent
    plus the wall time since it last moved (a row's started_at when it never has) plus one slack, as a share of the
    lesson's length. The time an accepted rise uses up is moved forward from there (never less than now), so rapid posts
    cannot add the slack again and again. No known duration, or a lesson already completed: nothing is clamped."""
    seconds = lesson_seconds(lesson)
    if seconds is None or progress.completed_at is not None:
        return percent, False, now
    since = progress.watched_at or progress.started_at
    room = max(0.0, (now - since).total_seconds() + WATCH_SLACK_SECONDS)
    top = min(100, progress.watched_percent + math.ceil(2 * room / seconds * 100))
    kept = min(percent, top)
    if kept <= progress.watched_percent:
        return kept, kept < percent, since
    used = timedelta(seconds=(kept - progress.watched_percent) / 100 * seconds / 2)  # at the allowed rate of twice real time
    return kept, kept < percent, max(now, since + used)


def record_watch(member, lesson_id, percent, ended=False):
    """Keep the furthest percent (0-100) of the video this member has watched. It only ever goes up.
    When the stored percent reaches 90, or the player says `ended`, a lesson that completes by
    watching (video.completes_by_watching) is marked complete in the same transaction; a completion is
    never undone. Answers {percent, completed, next_unlocked, next_lesson_id}."""
    lesson = _visible_lesson(member, lesson_id)
    if not video.is_playable(lesson):
        raise _coming_soon()
    if isinstance(percent, bool) or not isinstance(percent, int) or not 0 <= percent <= 100:
        raise _invalid({"percent": "Send a whole number from 0 to 100."})
    throttle.hit("lesson_watch", member.pk, limit=WATCH_LIMIT, window=WATCH_WINDOW)
    course = lesson.module.course
    with transaction.atomic():
        lessons = _course_lessons([course.pk])[course.pk]
        done = _completed_ids(member, lessons)
        if _open_flags(lessons, done, course.always_open)[lesson.pk]:
            raise _locked()
        try:
            with transaction.atomic():
                progress, _ = LessonProgress.objects.get_or_create(member=member, lesson=lesson)
        except IntegrityError:  # two posts at once: the other one made the row
            progress = LessonProgress.objects.get(member=member, lesson=lesson)
        progress = LessonProgress.objects.select_for_update().get(pk=progress.pk)
        percent, clamped, counts_from = _guard_percent(progress, lesson, percent, timezone.now())
        LessonProgress.objects.filter(pk=progress.pk, watched_percent__lt=percent).update(
            watched_percent=percent, watched_at=counts_from
        )
        progress.refresh_from_db(fields=["watched_percent", "completed_at"])
        if (
            progress.completed_at is None
            and video.completes_by_watching(lesson)
            and (progress.watched_percent >= COMPLETE_AT or (ended is True and not clamped))
        ):
            LessonProgress.objects.filter(pk=progress.pk, completed_at__isnull=True).update(
                completed_at=timezone.now()
            )
            progress.refresh_from_db(fields=["completed_at"])
    completed = progress.completed_at is not None
    index = lessons.index(lesson)
    nxt = lessons[index + 1] if index + 1 < len(lessons) else None
    unlocked = False
    if completed and nxt is not None:
        done = _completed_ids(member, lessons)
        unlocked = not _open_flags(lessons, done, course.always_open)[nxt.pk]
    return {
        "percent": progress.watched_percent, "completed": completed,
        "next_unlocked": unlocked, "next_lesson_id": nxt.public_id if unlocked else None,
    }


def course_watch(course):
    """Per lesson of the course, each of the site's own members who opened it: the furthest
    percent watched and whether they marked it complete. Members of any other site never appear."""
    lessons = list(
        Lesson.objects.filter(module__course=course).select_related("module").order_by("module__order", "module__pk", "order", "pk")
    )
    rows = LessonProgress.objects.filter(
        lesson__in=lessons, member__site=course.site
    ).select_related("member").order_by("member__full_name", "member__pk")
    by_lesson = {}
    for row in rows:
        by_lesson.setdefault(row.lesson_id, []).append({
            "member_id": row.member.public_id, "name": row.member.full_name,
            "percent": row.watched_percent, "completed": row.completed_at is not None,
        })
    return {
        "course_id": course.public_id,
        "lessons": [
            {"lesson_id": x.public_id, "title": x.title, "module_id": x.module.public_id,
             "module_title": x.module.title, "members": by_lesson.get(x.pk, [])}
            for x in lessons
        ],
    }


def live_out(live):
    return {
        "id": live.public_id, "title": live.title, "starts_at": live.starts_at,
        "duration_minutes": live.duration_minutes, "description": live.description,
        "join_url": live.join_url or None, "thumbnail_url": media.url_for(live.thumbnail_key),
    }


def next_live(member, now=None):
    """The soonest live training of the member's own site that has not ended. None when there is none."""
    now = now or timezone.now()
    candidates = LiveTraining.objects.filter(site=member.site, active=True)
    for live in candidates.order_by("starts_at", "pk")[:50]:  # ended ones are skipped below
        if live.starts_at + timedelta(minutes=live.duration_minutes) > now:
            return live_out(live)
    return None




# -- owner authoring ----------------------------------------------------------------------------
# Bodies are checked here, so the owner routes and any later caller share one rule. Every row is
# found through its site first, so another site's id is a 404.

def _text(data, name, errors, out, *, required=False, maximum, message=None):
    if name not in data:
        if required:
            errors[name] = message or "This is required."
        return
    value = data[name]
    if not isinstance(value, str) or len(value.strip()) > maximum or (required and not value.strip()):
        errors[name] = message or f"Use {'1' if required else '0'} to {maximum} characters."
        return
    out[name] = value.strip()


def _flag(data, name, errors, out):
    if name in data:
        if isinstance(data[name], bool):
            out[name] = data[name]
        else:
            errors[name] = "Send true or false."


def _number(data, name, errors, out, *, low, high):
    if name in data:
        value = data[name]
        if isinstance(value, int) and not isinstance(value, bool) and low <= value <= high:
            out[name] = value
        else:
            errors[name] = f"Use a whole number from {low} to {high}."


def _finish(errors):
    if errors:
        raise _invalid(errors)


def _unique_slug(site, wanted, exclude_pk=None):
    base = slugify(wanted)[:120] or "course"
    slug, n = base, 1
    taken = Course.objects.filter(site=site)
    if exclude_pk:
        taken = taken.exclude(pk=exclude_pk)
    while taken.filter(slug=slug).exists():
        n += 1
        slug = f"{base}-{n}"
    return slug


def _next_order(queryset):
    return (queryset.aggregate(top=Max("order"))["top"] or 0) + 1


def _progress_lesson_ids(**lesson_filter):
    """The ids of the lessons (matching the filter) that any member has a progress row for, in one query."""
    rows = LessonProgress.objects.filter(**{f"lesson__{k}": v for k, v in lesson_filter.items()})
    return set(rows.values_list("lesson_id", flat=True).distinct())


def course_owner_out(course, progress_ids=None):
    lessons = Lesson.objects.filter(module__course=course)
    if progress_ids is None:
        progress_ids = _progress_lesson_ids(module__course=course)
    return {
        "id": course.public_id, "title": course.title,
        "slug": course.slug, "description": course.description,
        "image_url": media.url_for(course.image_key), "order": course.order, "active": course.active,
        "shared": course.shared, "always_open": course.always_open, "copied_from": course.copied_from or None,
        "archived_at": course.archived_at, "created_at": course.created_at, "updated_at": course.updated_at,
        "has_progress": bool(progress_ids),
        "module_count": course.modules.count(),
        "needs_video_count": len(video.lessons_missing_video(course=course)),
        "lesson_count": lessons.count(), "active_lesson_count": lessons.filter(
            active=True, module__active=True
        ).count(),
    }


def module_owner_out(module, progress_ids=None):
    if progress_ids is None:
        progress_ids = _progress_lesson_ids(module=module)
    lessons = [lesson_owner_out(lesson, progress_ids) for lesson in module.lessons.all()]
    return {
        "id": module.public_id, "course_id": module.course.public_id, "title": module.title,
        "order": module.order, "active": module.active,
        "has_progress": any(lesson["has_progress"] for lesson in lessons),
        "lessons": lessons,
    }


def lesson_owner_out(lesson, progress_ids=None):
    if progress_ids is None:
        progress_ids = _progress_lesson_ids(pk=lesson.pk)
    return {
        "id": lesson.public_id, "module_id": lesson.module.public_id, "title": lesson.title,
        "duration": lesson.duration, "description": lesson.description,
        "video_url": lesson.video_url or None, "video": video.video_out(lesson),
        "image_url": media.url_for(lesson.image_key),
        "order": lesson.order, "active": lesson.active, "needs_video": video.needs_video(lesson),
        "has_progress": lesson.pk in progress_ids,
    }


def live_owner_out(live):
    return {**live_out(live), "active": live.active, "created_at": live.created_at, "updated_at": live.updated_at}


def course_tree(course):
    progress_ids = _progress_lesson_ids(module__course=course)
    return {
        **course_owner_out(course, progress_ids),
        "modules": [module_owner_out(m, progress_ids) for m in course.modules.prefetch_related("lessons")],
    }


def list_courses_for_owner(site):
    return Course.objects.filter(site=site)


def list_live_for_owner(site):
    return LiveTraining.objects.filter(site=site)


def get_course(site, public_id):
    course = Course.objects.filter(site=site, public_id=public_id).first()
    if course is None:
        raise _not_found()
    return course


def get_module(site, public_id):
    module = Module.objects.select_related("course").filter(course__site=site, public_id=public_id).first()
    if module is None:
        raise _not_found()
    return module


def get_lesson(site, public_id):
    lesson = (
        Lesson.objects.select_related("module__course").filter(module__course__site=site, public_id=public_id).first()
    )
    if lesson is None:
        raise _not_found()
    return lesson


def get_live(site, public_id):
    live = LiveTraining.objects.filter(site=site, public_id=public_id).first()
    if live is None:
        raise _not_found()
    return live


def _apply(row, values):
    for name, value in values.items():
        setattr(row, name, value)
    row.save()
    return row


@transaction.atomic
def create_course(site, data):
    errors, out = {}, {}
    _text(data, "title", errors, out, required=True, maximum=120)
    _text(data, "slug", errors, out, maximum=120)
    _text(data, "description", errors, out, maximum=5000)
    _flag(data, "active", errors, out)
    _flag(data, "always_open", errors, out)
    _number(data, "order", errors, out, low=1, high=100000)
    _finish(errors)
    out["slug"] = _unique_slug(site, out.get("slug") or out["title"])
    out.setdefault("order", _next_order(Course.objects.filter(site=site)))
    return Course.objects.create(site=site, **out)


@transaction.atomic
def update_course(site, public_id, data):
    course = Course.objects.select_for_update().filter(site=site, public_id=public_id).first()
    if course is None:
        raise _not_found()
    errors, out = {}, {}
    _text(data, "title", errors, out, required="title" in data, maximum=120)
    _text(data, "slug", errors, out, required="slug" in data, maximum=120)
    _text(data, "description", errors, out, maximum=5000)
    _flag(data, "active", errors, out)
    _flag(data, "archived", errors, out)
    _flag(data, "shared", errors, out)
    _flag(data, "always_open", errors, out)
    _number(data, "order", errors, out, low=1, high=100000)
    if "shared" in out:
        _check_shared(site, course, out, errors)
    _finish(errors)
    # No video check on switching a course on: ACADEMY-STRUCTURE (16 Dec 2026) shows lessons without a
    # video as "coming soon", replacing the 22 Nov video_required rule.
    if "slug" in out:
        out["slug"] = _unique_slug(site, out["slug"], exclude_pk=course.pk)
    archived = out.pop("archived", None)
    if archived is True:
        out["archived_at"], out["active"] = course.archived_at or timezone.now(), False
    elif archived is False or out.get("active") is True:
        out["archived_at"] = None  # switching an archived course on brings it back
    return _apply(course, out)


def _check_shared(site, course, out, errors):
    """Only the content source store shares a course, and an archived one is never offered."""
    from apps.sante import services as sante

    if not sante.is_content_source(site):
        errors["shared"] = "Only the content source store can share courses."
    elif out["shared"] and (out.get("archived") is True or (course.archived_at and out.get("archived") is not False)):
        errors["shared"] = "An archived course cannot be shared."


def _delete_with_images(row, keys, videos=()):
    with transaction.atomic():
        row.delete()
        transaction.on_commit(lambda: [file_refs.discard_if_unreferenced(key) for key in keys])
        video.discard_pairs_on_commit(videos)


def _stream_pairs(lessons):
    return [pair for lesson in lessons for pair in video.pairs_of(lesson)]


def delete_course(site, public_id):
    course = get_course(site, public_id)
    lessons = list(Lesson.objects.filter(module__course=course))
    keys = [course.image_key, *(lesson.image_key for lesson in lessons)]
    _delete_with_images(course, keys, _stream_pairs(lessons))


@transaction.atomic
def create_module(site, course_id, data):
    course = get_course(site, course_id)
    errors, out = {}, {}
    _text(data, "title", errors, out, required=True, maximum=120)
    _flag(data, "active", errors, out)
    _number(data, "order", errors, out, low=1, high=100000)
    _finish(errors)
    out.setdefault("order", _next_order(course.modules))
    return Module.objects.create(course=course, **out)


@transaction.atomic
def update_module(site, public_id, data):
    module = Module.objects.select_for_update().filter(course__site=site, public_id=public_id).first()
    if module is None:
        raise _not_found()
    errors, out = {}, {}
    _text(data, "title", errors, out, required="title" in data, maximum=120)
    _flag(data, "active", errors, out)
    _number(data, "order", errors, out, low=1, high=100000)
    _finish(errors)
    return _apply(module, out)  # no video check: lessons without one show "coming soon" (ACADEMY-STRUCTURE)


def delete_module(site, public_id):
    module = get_module(site, public_id)
    lessons = list(module.lessons.all())
    _delete_with_images(module, [lesson.image_key for lesson in lessons], _stream_pairs(lessons))


def _lesson_values(data, errors, out, *, creating):
    _text(data, "title", errors, out, required=creating or "title" in data, maximum=160)
    _text(data, "duration", errors, out, maximum=20)
    _text(data, "description", errors, out, maximum=10000)
    _flag(data, "active", errors, out)
    _number(data, "order", errors, out, low=1, high=100000)
    if "video_url" in data:
        value = data["video_url"]
        if value is None or value == "":
            out["video_url"] = ""  # a legacy link can be cleared, never set again
        else:
            errors["video_url"] = UPLOAD_INSTEAD_MSG


@transaction.atomic
def create_lesson(site, module_id, data):
    module = get_module(site, module_id)
    errors, out = {}, {}
    _lesson_values(data, errors, out, creating=True)
    _finish(errors)
    out.setdefault("order", _next_order(module.lessons))
    return Lesson.objects.create(module=module, **out)


@transaction.atomic
def update_lesson(site, public_id, data):
    lesson = Lesson.objects.select_for_update().filter(module__course__site=site, public_id=public_id).first()
    if lesson is None:
        raise _not_found()
    errors, out = {}, {}
    _lesson_values(data, errors, out, creating=False)
    _finish(errors)
    return _apply(lesson, out)  # no video check: a lesson without one shows "coming soon" (ACADEMY-STRUCTURE)


def delete_lesson(site, public_id):
    lesson = get_lesson(site, public_id)
    _delete_with_images(lesson, [lesson.image_key], video.pairs_of(lesson))


@transaction.atomic
def reorder(site, kind, parent, ids):
    """Set `order` 1..n for the siblings, in the order sent. `ids` must be exactly all of them."""
    if kind == "course":
        siblings = Course.objects.select_for_update().filter(site=site)
    elif kind == "module":
        siblings = Module.objects.select_for_update().filter(course=get_course(site, parent))
    else:
        siblings = Lesson.objects.select_for_update().filter(module=get_module(site, parent))
    rows = {row.public_id: row for row in siblings}
    if not isinstance(ids, list) or len(ids) != len(set(ids)) or set(ids) != set(rows):
        raise _invalid({"ids": "Send every item of the list once, in the order you want."})
    for position, public_id in enumerate(ids, start=1):
        row = rows[public_id]
        if row.order != position:
            type(row).objects.filter(pk=row.pk).update(order=position)
            row.order = position
    return [rows[public_id] for public_id in ids]


def _live_values(data, errors, out, *, creating):
    _text(data, "title", errors, out, required=creating or "title" in data, maximum=120)
    _text(data, "description", errors, out, maximum=5000)
    _flag(data, "active", errors, out)
    _number(data, "duration_minutes", errors, out, low=1, high=1440)
    if "starts_at" in data or creating:
        value = data.get("starts_at")
        if isinstance(value, str):
            from django.utils.dateparse import parse_datetime

            value = parse_datetime(value)
        if value is not None and value.tzinfo is not None and value.utcoffset() is not None:
            out["starts_at"] = value
        else:
            errors["starts_at"] = "Enter a date and time with its time zone."
    if "join_url" in data:
        value = data["join_url"]
        if value is None or value == "":
            out["join_url"] = ""
        elif join_url_ok(value):
            out["join_url"] = value
        else:
            errors["join_url"] = "Use an https link."


def notify_live(live):
    """One bell entry (kind "live") for every member of the training's site. Returns how many."""
    return notices.notify_members(live.site, "live", f"Live training: {live.title}", url=LIVE_PATH)


@transaction.atomic
def create_live(site, data):
    """A new live training. One created active puts an entry in the bell of the site's members."""
    errors, out = {}, {}
    _live_values(data, errors, out, creating=True)
    _finish(errors)
    live = LiveTraining.objects.create(site=site, **out)
    if live.active:
        notify_live(live)
    return live


@transaction.atomic
def update_live(site, public_id, data):
    live = LiveTraining.objects.select_for_update().filter(site=site, public_id=public_id).first()
    if live is None:
        raise _not_found()
    errors, out = {}, {}
    _live_values(data, errors, out, creating=False)
    _finish(errors)
    return _apply(live, out)


def delete_live(site, public_id):
    live = get_live(site, public_id)
    _delete_with_images(live, [live.thumbnail_key])


# -- pictures -----------------------------------------------------------------------------------
KINDS = {"course": get_course, "lesson": get_lesson, "live": get_live}
IMAGE_FIELD = {"course": "image_key", "lesson": "image_key", "live": "thumbnail_key"}


def set_image(site, kind, public_id, upload):
    """Store `upload` (JPEG, PNG or WebP, at most 2 MB) as the picture, replacing any. 503 when the
    store is not configured; a refused file stores nothing; the old file goes after commit."""
    KINDS[kind](site, public_id)
    if not media.configured():
        raise ApiError("image_store_not_configured", IMAGE_NOT_CONFIGURED_MSG, status=503)
    try:
        content, content_type = private_files.check(
            upload, allowed=private_files.IMAGE_TYPES, max_bytes=media.MAX_BYTES
        )
    except private_files.FileRefused as refused:
        raise _invalid({"file": IMAGE_MESSAGES[refused.reason]}) from None
    try:
        key = media.save(content, content_type, folder=IMAGE_FOLDER)
    except media.StoreError:
        raise ApiError("image_not_saved", IMAGE_NOT_SAVED_MSG, status=502) from None
    field = IMAGE_FIELD[kind]
    try:
        with transaction.atomic():
            row = KINDS[kind](site, public_id)
            old = getattr(row, field)
            setattr(row, field, key)
            row.save(update_fields=[field, "updated_at"])
            transaction.on_commit(lambda: file_refs.discard_if_unreferenced(old))
    except BaseException:
        file_refs.discard_if_unreferenced(key)
        raise
    return row


@transaction.atomic
def clear_image(site, kind, public_id):
    row = KINDS[kind](site, public_id)
    field = IMAGE_FIELD[kind]
    old = getattr(row, field)
    if old:
        setattr(row, field, "")
        row.save(update_fields=[field, "updated_at"])
        transaction.on_commit(lambda: file_refs.discard_if_unreferenced(old))
    return row
