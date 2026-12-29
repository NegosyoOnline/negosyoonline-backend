"""The Messenger broadcast's dash routes (z8uq9n1e3m), under /v1/sites/{site_id}/inquiries/messenger/broadcasts/.
The Santé Dashboard's are in apps/members/api_owner_inbox.py and call the same functions.

    POST  audience/     -> {list_id, expires_at, count, max_text, people: [{ref, display_name, avatar_url, closes_at, seconds_left}]}
    POST  (root)        {list_id, request_id, text, all_except: [refs] | only: [refs]} -> the broadcast (201; 200 for the same request_id)
    GET   latest/       -> {broadcast: the broadcast or null}
    GET   {id}/         -> the broadcast
    POST  {id}/stop/    -> the broadcast

While INQUIRY_MESSENGER_BROADCAST_ENABLED (with the Messenger switches) is off, or the Meta app values are not
set, every route answers 404. A reviewer's session is refused (403): the session layer's default deny, and
again in the service. The work is in apps/inquiries/broadcast.py."""
from ninja import Router, Schema
from pydantic import ConfigDict

from apps.common.errors import ApiError
from apps.common.throttle import hit
from apps.inquiries import api_owner, broadcast
from apps.inquiries.switch import broadcast_ready

BASE = "/sites/{site_id}/inquiries/messenger/broadcasts/"
CREATE_LIMIT = 30  # confirms per account per hour


def broadcast_site(request):
    """The router's sign-in step: closed unless the broadcast is on and Messenger is configured."""
    if not broadcast_ready():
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


def _reviewer(request):
    return api_owner._messenger_only(request)


@router.post(BASE + "audience/")
def audience(request, site_id: str):
    hit("inq-read", request.account.pk, limit=api_owner.READ_LIMIT, window=api_owner.WINDOW)
    return broadcast.audience(request.inquiry_site, reviewer_session=_reviewer(request))


@router.post(BASE, response={200: dict, 201: dict})
def create(request, site_id: str, payload: CreateIn):
    hit("inq-broadcast", request.account.pk, limit=CREATE_LIMIT, window=api_owner.WINDOW)
    data, created = broadcast.create(
        request.inquiry_site, request.account, **payload.model_dump(), reviewer_session=_reviewer(request))
    return (201 if created else 200), data


@router.get(BASE + "latest/")
def latest(request, site_id: str):
    hit("inq-read", request.account.pk, limit=api_owner.READ_LIMIT, window=api_owner.WINDOW)
    return {"broadcast": broadcast.latest(request.inquiry_site, reviewer_session=_reviewer(request))}


@router.get(BASE + "{broadcast_id}/")
def detail(request, site_id: str, broadcast_id: str):
    hit("inq-read", request.account.pk, limit=api_owner.READ_LIMIT, window=api_owner.WINDOW)
    return broadcast.get(request.inquiry_site, broadcast_id, reviewer_session=_reviewer(request))


@router.post(BASE + "{broadcast_id}/stop/")
def stop(request, site_id: str, broadcast_id: str):
    hit("inq-status", request.account.pk, limit=api_owner.REPLY_LIMIT, window=api_owner.WINDOW)
    return broadcast.stop(
        request.inquiry_site, request.account, broadcast_id, reviewer_session=_reviewer(request))
