"""The Messenger broadcast's dash routes (z8uq9n1e3m), under /v1/sites/{site_id}/inquiries/messenger/broadcasts/.
The Santé Dashboard's are in apps/members/api_owner_inbox.py and call the same functions.

    POST  audience/     -> {list_id, expires_at, count, max_text, people: [{ref, display_name, avatar_url, closes_at, seconds_left}]}
    GET   (root)        ?cursor=&limit= -> {items, next_cursor, active, messenger_image_available}
    POST  (root)        {list_id, request_id, text, all_except: [refs] | only: [refs]} -> the broadcast (201; 200 for the same request_id)
    POST  picture/      multipart image, list_id, request_id, text?, all_except | only (a JSON array each) -> as (root)
    GET   latest/       -> {broadcast: the broadcast or null, messenger_image_available}
    GET   {id}/         -> the broadcast
    POST  {id}/stop/    -> the broadcast
    GET   scheduled/    -> {items, next_cursor, max_text, messenger_image_available}
    POST  scheduled/    {request_id, scheduled_at, text} -> the broadcast (201; 200 for the same request_id)
    POST  scheduled/picture/      multipart image, request_id, scheduled_at, text? -> as scheduled/
    PATCH scheduled/{id}/         any of {text, scheduled_at, remove_picture} -> the broadcast
    POST  scheduled/{id}/picture/ multipart image, text?, scheduled_at? -> the broadcast
    POST  scheduled/{id}/cancel/  -> the broadcast

While INQUIRY_MESSENGER_BROADCAST_ENABLED (with the Messenger switches) is off, or the Meta app values are not
set, every route answers 404, as for a store left out of INQUIRY_MESSENGER_LIMIT_SITES. A reviewer's session is refused (403): the session layer's default deny, and
again in the service. The work is in apps/inquiries/broadcast.py and broadcast_schedule.py."""
import json

from ninja import File, Form, Router, Schema
from ninja.files import UploadedFile
from pydantic import ConfigDict

from apps.common.errors import ApiError
from apps.common.throttle import hit
from apps.inquiries import api_owner, broadcast, broadcast_schedule
from apps.inquiries.switch import broadcast_ready, messenger_listed_id

BASE = "/sites/{site_id}/inquiries/messenger/broadcasts/"
CREATE_LIMIT = 30  # confirms per account per hour


def broadcast_site(request):
    """The router's sign-in step: closed unless the broadcast is on and Messenger is configured, and for a store
    that is not listed (INQUIRY_MESSENGER_LIMIT_SITES). Both are read before anyone is signed in, so the two
    refusals are the same."""
    if not broadcast_ready() or not messenger_listed_id(request.resolver_match.kwargs["site_id"]):
        raise ApiError("not_found", "Not found.", status=404)
    return api_owner.inquiries_site(request)


router = Router(tags=["inquiries"], auth=broadcast_site)


class CreateIn(Schema):
    model_config = ConfigDict(extra="forbid")
    list_id: str
    request_id: str
    text: str
    all_except: list[str] | None = None
    only: list[str] | None = None


class ScheduleIn(Schema):
    model_config = ConfigDict(extra="forbid")
    request_id: str
    scheduled_at: str
    text: str


class ScheduleEditIn(Schema):
    model_config = ConfigDict(extra="forbid")
    scheduled_at: str | None = None
    text: str | None = None
    remove_picture: bool | None = None


def refs_field(name, value):
    """A multipart field that holds a JSON array of refs, or None when it was not sent."""
    if value is None:
        return None
    try:
        refs = json.loads(value)
    except (ValueError, RecursionError):  # RecursionError: nested too deeply to read
        refs = None
    if not isinstance(refs, list) or not all(isinstance(ref, str) for ref in refs):
        raise broadcast._invalid("refs", "Send either all_except or only.")
    return refs


def _reviewer(request):
    return api_owner._messenger_only(request)


# The `scheduled/` routes are registered before `{broadcast_id}/`, so they win.
@router.get(BASE + "scheduled/")
def scheduled_list(request, site_id: str, cursor: str = "", limit: int | None = None):
    hit("inq-read", request.account.pk, limit=api_owner.READ_LIMIT, window=api_owner.WINDOW)
    return broadcast_schedule.list_scheduled(
        request.inquiry_site, cursor=cursor, limit=limit, reviewer_session=_reviewer(request))


@router.post(BASE + "scheduled/", response={200: dict, 201: dict})
def scheduled_create(request, site_id: str, payload: ScheduleIn):
    hit("inq-broadcast", request.account.pk, limit=CREATE_LIMIT, window=api_owner.WINDOW)
    data, created = broadcast_schedule.create(
        request.inquiry_site, request.account, **payload.model_dump(), reviewer_session=_reviewer(request))
    return (201 if created else 200), data


@router.post(BASE + "scheduled/picture/", response={200: dict, 201: dict})
def scheduled_create_with_picture(request, site_id: str, image: File[UploadedFile] = None,
                                  request_id: Form[str] = "", scheduled_at: Form[str] = "", text: Form[str] = ""):
    hit("inq-picture", request.account.pk, limit=api_owner.PICTURE_LIMIT, window=api_owner.WINDOW)
    hit("inq-broadcast", request.account.pk, limit=CREATE_LIMIT, window=api_owner.WINDOW)
    data, created = broadcast_schedule.create(
        request.inquiry_site, request.account, request_id=request_id, scheduled_at=scheduled_at, text=text,
        upload=image, picture=True, reviewer_session=_reviewer(request))
    return (201 if created else 200), data


@router.post(BASE + "scheduled/{broadcast_id}/picture/")
def scheduled_picture(request, site_id: str, broadcast_id: str, image: File[UploadedFile] = None,
                      text: Form[str | None] = None, scheduled_at: Form[str | None] = None):
    hit("inq-picture", request.account.pk, limit=api_owner.PICTURE_LIMIT, window=api_owner.WINDOW)
    changes = {name: value for name, value in (("text", text), ("scheduled_at", scheduled_at)) if value is not None}
    return broadcast_schedule.set_picture(
        request.inquiry_site, request.account, broadcast_id, image, changes, reviewer_session=_reviewer(request))


@router.patch(BASE + "scheduled/{broadcast_id}/")
def scheduled_edit(request, site_id: str, broadcast_id: str, payload: ScheduleEditIn):
    hit("inq-status", request.account.pk, limit=api_owner.REPLY_LIMIT, window=api_owner.WINDOW)
    return broadcast_schedule.edit(
        request.inquiry_site, request.account, broadcast_id, payload.model_dump(exclude_none=True),
        reviewer_session=_reviewer(request))


@router.post(BASE + "scheduled/{broadcast_id}/cancel/")
def scheduled_cancel(request, site_id: str, broadcast_id: str):
    hit("inq-status", request.account.pk, limit=api_owner.REPLY_LIMIT, window=api_owner.WINDOW)
    return broadcast_schedule.cancel(
        request.inquiry_site, request.account, broadcast_id, reviewer_session=_reviewer(request))


@router.post(BASE + "audience/")
def audience(request, site_id: str):
    hit("inq-read", request.account.pk, limit=api_owner.READ_LIMIT, window=api_owner.WINDOW)
    return broadcast.audience(request.inquiry_site, reviewer_session=_reviewer(request))


@router.get(BASE)
def list_all(request, site_id: str, cursor: str = "", limit: int | None = None):
    hit("inq-read", request.account.pk, limit=api_owner.READ_LIMIT, window=api_owner.WINDOW)
    return broadcast.list_all(request.inquiry_site, cursor=cursor, limit=limit, reviewer_session=_reviewer(request))


@router.post(BASE, response={200: dict, 201: dict})
def create(request, site_id: str, payload: CreateIn):
    hit("inq-broadcast", request.account.pk, limit=CREATE_LIMIT, window=api_owner.WINDOW)
    data, created = broadcast.create(
        request.inquiry_site, request.account, **payload.model_dump(), reviewer_session=_reviewer(request))
    return (201 if created else 200), data


@router.post(BASE + "picture/", response={200: dict, 201: dict})
def create_with_picture(request, site_id: str, image: File[UploadedFile] = None, list_id: Form[str] = "",
                        request_id: Form[str] = "", text: Form[str] = "", all_except: Form[str | None] = None,
                        only: Form[str | None] = None):
    hit("inq-picture", request.account.pk, limit=api_owner.PICTURE_LIMIT, window=api_owner.WINDOW)
    hit("inq-broadcast", request.account.pk, limit=CREATE_LIMIT, window=api_owner.WINDOW)
    data, created = broadcast.create(
        request.inquiry_site, request.account, list_id=list_id, request_id=request_id, text=text,
        all_except=refs_field("all_except", all_except), only=refs_field("only", only), upload=image, picture=True,
        reviewer_session=_reviewer(request))
    return (201 if created else 200), data


@router.get(BASE + "latest/")
def latest(request, site_id: str):
    hit("inq-read", request.account.pk, limit=api_owner.READ_LIMIT, window=api_owner.WINDOW)
    reviewer = _reviewer(request)
    return {"broadcast": broadcast.latest(request.inquiry_site, reviewer_session=reviewer),
            "messenger_image_available": broadcast.picture_available(reviewer)}


@router.get(BASE + "{broadcast_id}/")
def detail(request, site_id: str, broadcast_id: str):
    hit("inq-read", request.account.pk, limit=api_owner.READ_LIMIT, window=api_owner.WINDOW)
    return broadcast.get(request.inquiry_site, broadcast_id, reviewer_session=_reviewer(request))


@router.post(BASE + "{broadcast_id}/stop/")
def stop(request, site_id: str, broadcast_id: str):
    hit("inq-status", request.account.pk, limit=api_owner.REPLY_LIMIT, window=api_owner.WINDOW)
    return broadcast.stop(
        request.inquiry_site, request.account, broadcast_id, reviewer_session=_reviewer(request))
