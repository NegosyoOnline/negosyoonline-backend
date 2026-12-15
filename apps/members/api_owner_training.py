"""The store owner's Training editor in the Command Center (ClickUp z8uq9m92fv, 2b), mounted under /storefront/v1/member/owner/training/.

It is the Subscriber's training editor of the dash (apps/training/api_owner.py, /v1/sites/{site_id}/training/...) for the owner of the store, without the
dash sign-in: the owner gate first (apps/members/api_owner_store.owner_context: anything but the linked owner is the plain 404), the site from that
gate (never an id the browser sends), the Billing-only rule (403), then the SAME training services and the same answers as the dash. Every call is a POST
with {host, token, visitor_ip?} and the dash's own body fields next to them; the dash's GET, PATCH and DELETE become POSTs with the verb in the path:

    courses/ (list)  courses/add/  courses/reorder/  courses/{id}/ (read)  courses/{id}/update/  courses/{id}/delete/
    courses/{id}/image/ (multipart `file`)  courses/{id}/image/clear/  courses/{id}/watch/
    courses/{id}/modules/add/  courses/{id}/modules/reorder/  modules/{id}/update/  modules/{id}/delete/
    modules/{id}/lessons/add/  modules/{id}/lessons/reorder/  lessons/{id}/update/  lessons/{id}/delete/
    lessons/{id}/image/ (multipart)  lessons/{id}/image/clear/  lessons/{id}/video/upload/ (the signed Bunny Stream upload the browser sends the file with)
    lessons/{id}/video/ (read, asks Bunny while the video is on its way)  lessons/{id}/video/remove/
    live/ (list)  live/add/  live/{id}/update/  live/{id}/delete/  live/{id}/thumbnail/ (multipart)  live/{id}/thumbnail/clear/

Unknown keys are 400. Every answer is Cache-Control: no-store.
"""
from datetime import datetime

from ninja import File, Form, Router
from ninja.files import UploadedFile

from apps.training import services as svc
from apps.training import video as vid
from apps.training.api_owner import (
    CourseIn, CoursePatch, LessonIn, LessonPatch, LiveIn, LivePatch, ModuleIn, ModulePatch, ReorderIn, DELETED, _json,
)

from .api_owner_orders import Gate, _members_on, need
from .api_owner_store import OwnerIn

router = Router()

OWNER_KEYS = {"host", "token", "visitor_ip"}


def _site(body, **required):
    """The owner's site, past the gate. A field the dash schema requires is checked AFTER the gate (so a caller who is not the owner gets the 404, never a 400)."""
    site = Gate(body, _members_on).site
    need(**required)
    return site


def _sent(body):
    """The dash's own keys: what the caller sent, without the owner call's {host, token, visitor_ip}."""
    return {k: v for k, v in body.dict(exclude_unset=True).items() if k not in OWNER_KEYS}


class CourseAdd(OwnerIn, CourseIn):
    title: str | None = None
class CourseUpd(OwnerIn, CoursePatch): pass
class ModuleAdd(OwnerIn, ModuleIn):
    title: str | None = None
class ModuleUpd(OwnerIn, ModulePatch): pass
class LessonAdd(OwnerIn, LessonIn):
    title: str | None = None
class LessonUpd(OwnerIn, LessonPatch): pass
class LiveAdd(OwnerIn, LiveIn):
    title: str | None = None
    starts_at: datetime | None = None
class LiveUpd(OwnerIn, LivePatch): pass
class Reorder(OwnerIn, ReorderIn):
    ids: list[str] | None = None


# -- courses ------------------------------------------------------------------------------------

@router.post("/training/courses/")
def course_list(request, body: OwnerIn):
    return _json({"courses": [svc.course_owner_out(c) for c in svc.list_courses_for_owner(_site(body))]})


@router.post("/training/courses/add/")
def course_create(request, body: CourseAdd):
    return _json(svc.course_owner_out(svc.create_course(_site(body, title=body.title), _sent(body))), 201)


@router.post("/training/courses/reorder/")
def course_reorder(request, body: Reorder):
    rows = svc.reorder(_site(body, ids=body.ids), "course", None, body.ids)
    return _json({"courses": [svc.course_owner_out(c) for c in rows]})


@router.post("/training/courses/{course_id}/")
def course_get(request, course_id: str, body: OwnerIn):
    return _json(svc.course_tree(svc.get_course(_site(body), course_id)))


@router.post("/training/courses/{course_id}/update/")
def course_update(request, course_id: str, body: CourseUpd):
    return _json(svc.course_owner_out(svc.update_course(_site(body), course_id, _sent(body))))


@router.post("/training/courses/{course_id}/delete/")
def course_delete(request, course_id: str, body: OwnerIn):
    svc.delete_course(_site(body), course_id)
    return _json(DELETED)


@router.post("/training/courses/{course_id}/image/")
def course_image_set(request, course_id: str, body: Form[OwnerIn], file: File[UploadedFile] = None):
    return _json(svc.course_owner_out(svc.set_image(_site(body), "course", course_id, file)))


@router.post("/training/courses/{course_id}/image/clear/")
def course_image_clear(request, course_id: str, body: OwnerIn):
    return _json(svc.course_owner_out(svc.clear_image(_site(body), "course", course_id)))


@router.post("/training/courses/{course_id}/watch/")
def course_watch(request, course_id: str, body: OwnerIn):
    site = _site(body)
    return _json(svc.course_watch(svc.get_course(site, course_id)))


# -- modules ------------------------------------------------------------------------------------

@router.post("/training/courses/{course_id}/modules/add/")
def module_create(request, course_id: str, body: ModuleAdd):
    return _json(svc.module_owner_out(svc.create_module(_site(body, title=body.title), course_id, _sent(body))), 201)


@router.post("/training/courses/{course_id}/modules/reorder/")
def module_reorder(request, course_id: str, body: Reorder):
    rows = svc.reorder(_site(body, ids=body.ids), "module", course_id, body.ids)
    return _json({"modules": [svc.module_owner_out(m) for m in rows]})


@router.post("/training/modules/{module_id}/update/")
def module_update(request, module_id: str, body: ModuleUpd):
    return _json(svc.module_owner_out(svc.update_module(_site(body), module_id, _sent(body))))


@router.post("/training/modules/{module_id}/delete/")
def module_delete(request, module_id: str, body: OwnerIn):
    svc.delete_module(_site(body), module_id)
    return _json(DELETED)


# -- lessons ------------------------------------------------------------------------------------

@router.post("/training/modules/{module_id}/lessons/add/")
def lesson_create(request, module_id: str, body: LessonAdd):
    return _json(svc.lesson_owner_out(svc.create_lesson(_site(body, title=body.title), module_id, _sent(body))), 201)


@router.post("/training/modules/{module_id}/lessons/reorder/")
def lesson_reorder(request, module_id: str, body: Reorder):
    rows = svc.reorder(_site(body, ids=body.ids), "lesson", module_id, body.ids)
    return _json({"lessons": [svc.lesson_owner_out(x) for x in rows]})


@router.post("/training/lessons/{lesson_id}/update/")
def lesson_update(request, lesson_id: str, body: LessonUpd):
    return _json(svc.lesson_owner_out(svc.update_lesson(_site(body), lesson_id, _sent(body))))


@router.post("/training/lessons/{lesson_id}/delete/")
def lesson_delete(request, lesson_id: str, body: OwnerIn):
    svc.delete_lesson(_site(body), lesson_id)
    return _json(DELETED)


@router.post("/training/lessons/{lesson_id}/video/upload/")
def lesson_video_upload(request, lesson_id: str, body: OwnerIn):
    return _json(vid.start_upload(_site(body), lesson_id), 201)


@router.post("/training/lessons/{lesson_id}/video/")
def lesson_video_get(request, lesson_id: str, body: OwnerIn):
    return _json({"video": vid.refresh(_site(body), lesson_id)})


@router.post("/training/lessons/{lesson_id}/video/remove/")
def lesson_video_remove(request, lesson_id: str, body: OwnerIn):
    return _json({"video": vid.remove(_site(body), lesson_id)})


@router.post("/training/lessons/{lesson_id}/image/")
def lesson_image_set(request, lesson_id: str, body: Form[OwnerIn], file: File[UploadedFile] = None):
    return _json(svc.lesson_owner_out(svc.set_image(_site(body), "lesson", lesson_id, file)))


@router.post("/training/lessons/{lesson_id}/image/clear/")
def lesson_image_clear(request, lesson_id: str, body: OwnerIn):
    return _json(svc.lesson_owner_out(svc.clear_image(_site(body), "lesson", lesson_id)))


# -- live trainings -----------------------------------------------------------------------------

@router.post("/training/live/")
def live_list(request, body: OwnerIn):
    return _json({"live": [svc.live_owner_out(x) for x in svc.list_live_for_owner(_site(body))]})


@router.post("/training/live/add/")
def live_create(request, body: LiveAdd):
    return _json(svc.live_owner_out(svc.create_live(_site(body, title=body.title, starts_at=body.starts_at), _sent(body))), 201)


@router.post("/training/live/{live_id}/update/")
def live_update(request, live_id: str, body: LiveUpd):
    return _json(svc.live_owner_out(svc.update_live(_site(body), live_id, _sent(body))))


@router.post("/training/live/{live_id}/delete/")
def live_delete(request, live_id: str, body: OwnerIn):
    svc.delete_live(_site(body), live_id)
    return _json(DELETED)


@router.post("/training/live/{live_id}/thumbnail/")
def live_thumbnail_set(request, live_id: str, body: Form[OwnerIn], file: File[UploadedFile] = None):
    return _json(svc.live_owner_out(svc.set_image(_site(body), "live", live_id, file)))


@router.post("/training/live/{live_id}/thumbnail/clear/")
def live_thumbnail_clear(request, live_id: str, body: OwnerIn):
    return _json(svc.live_owner_out(svc.clear_image(_site(body), "live", live_id)))
