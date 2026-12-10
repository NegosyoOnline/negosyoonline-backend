"""A store's bulk and scheduled email, under /v1/sites/{site_id}/email/bulk/ (Email Marketing, ClickUp z8uq9mrxem),
and the public unsubscribe page, /v1/email/unsubscribe/{token}/.

    GET  .../email/bulk/                  ?cursor&limit -> {items, next_cursor}
    GET  .../email/bulk/status/           -> {available, sender_ready, daily_limit, used_today, left_today, active}
    POST .../email/bulk/preview/          {audience, groups?, contacts?} -> {audience, size, left_out, sender_ready}
    POST .../email/bulk/create/           {subject, text, audience, groups?, contacts?, scheduled_at?, idempotency_key} -> 201 batch (200 for a repeat)
    GET  .../email/bulk/{id}/             -> batch
    POST .../email/bulk/{id}/update/      {subject?, text?, audience?, groups?, contacts?, scheduled_at?} (scheduled only)
    POST .../email/bulk/{id}/cancel/      -> batch (a scheduled one is cancelled, a sending one is stopped)

Every dash route answers 404 while EMAIL_MARKETING_ENABLED is off, and for a site that is not the account's own
Santé site. The unsubscribe routes need no login and work whatever the switch says: a link already sent must keep
working. GET only shows the confirm page (or JSON); POST (also the one-click POST of Gmail and Yahoo) records it.
The batch JSON never holds an address.
"""
import html

from django.conf import settings
from django.http import HttpResponse
from ninja import Router, Schema
from pydantic import ConfigDict

from apps.accounts.api import signed_in
from apps.common.errors import ApiError
from apps.common.masking import mask_email
from apps.common.throttle import hit
from apps.notifications import email_bulk
from apps.sites import templates
from apps.sites.api import _owner_site
from apps.sites.services import site_for

WRITE_LIMIT, READ_LIMIT, WINDOW = 120, 1200, 3600  # per account per hour


def email_site(request):
    """The router's sign-in step: the switch, then the site, before any body is read."""
    if not settings.EMAIL_MARKETING_ENABLED:
        raise ApiError("not_found", "Not found.", status=404)
    account = signed_in(request)
    if account:
        site_id = request.resolver_match.kwargs["site_id"]
        site_for(account, site_id, template=templates.SANTE)
        request.email_site = _owner_site(request, site_id)
    return account


router = Router(tags=["email-bulk"], auth=email_site)
public = Router(tags=["email-unsubscribe"])


class PreviewIn(Schema):
    model_config = ConfigDict(extra="forbid")
    audience: str = "all"
    groups: list[str] | None = None
    contacts: list[str] | None = None


class CreateIn(Schema):
    model_config = ConfigDict(extra="forbid")
    subject: str | None = None
    text: str | None = None
    audience: str = "all"
    groups: list[str] | None = None
    contacts: list[str] | None = None
    scheduled_at: str | None = None
    idempotency_key: str | None = None


class UpdateIn(Schema):
    model_config = ConfigDict(extra="forbid")
    subject: str | None = None
    text: str | None = None
    audience: str | None = None
    groups: list[str] | None = None
    contacts: list[str] | None = None
    scheduled_at: str | None = None


def _read(request):
    hit("email-read", request.account.pk, limit=READ_LIMIT, window=WINDOW)
    return request.email_site


def _write(request):
    hit("email-write", request.account.pk, limit=WRITE_LIMIT, window=WINDOW)
    return request.email_site


# The `*_out` functions are shared with the Santé Dashboard's owner routes (apps/members/api_owner_email_bulk.py).

def list_out(site, cursor, limit):
    items, nxt = email_bulk.list_batches(site, cursor=cursor or "", limit=limit)
    return {"items": items, "next_cursor": nxt}


def preview_out(site, account, audience, groups=None, contacts=None):
    return email_bulk.preview(site, account, audience, groups, contacts)


def create_out(site, account, data, via=""):
    batch, created = email_bulk.create(site, account, dict(data), via=via)
    return (201 if created else 200), batch


@router.get("/sites/{site_id}/email/bulk/")
def bulk_list(request, site_id: str, cursor: str | None = None, limit: int | None = None):
    return list_out(_read(request), cursor, limit)


@router.get("/sites/{site_id}/email/bulk/status/")
def bulk_status(request, site_id: str):
    return email_bulk.status(_read(request))


@router.post("/sites/{site_id}/email/bulk/preview/")
def bulk_preview(request, site_id: str, payload: PreviewIn):
    site = _read(request)
    return preview_out(site, request.account, payload.audience, payload.groups, payload.contacts)


@router.post("/sites/{site_id}/email/bulk/create/", response={200: dict, 201: dict})
def bulk_create(request, site_id: str, payload: CreateIn):
    site = _write(request)
    return create_out(site, request.account, payload.model_dump())


@router.get("/sites/{site_id}/email/bulk/{batch_id}/")
def bulk_one(request, site_id: str, batch_id: str):
    return email_bulk.get(_read(request), batch_id)


@router.post("/sites/{site_id}/email/bulk/{batch_id}/update/")
def bulk_update(request, site_id: str, batch_id: str, payload: UpdateIn):
    site = _write(request)
    return email_bulk.edit(site, request.account, batch_id, payload.model_dump(exclude_unset=True))


@router.post("/sites/{site_id}/email/bulk/{batch_id}/cancel/")
def bulk_cancel(request, site_id: str, batch_id: str):
    site = _write(request)
    return email_bulk.cancel(site, request.account, batch_id)


# -- the public unsubscribe link -----------------------------------------------------------------

PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>Unsubscribe</title></head>
<body style="font-family:sans-serif;max-width:28rem;margin:3rem auto;padding:0 1rem">%s</body></html>"""


def _page(body, status=200):
    response = HttpResponse(PAGE % body, status=status, content_type="text/html; charset=utf-8")
    response["Cache-Control"] = "no-store"
    response["Referrer-Policy"] = "no-referrer"
    return response


def _wants_html(request):
    return "text/html" in request.headers.get("Accept", "")


def _ip(request):
    return request.META.get("HTTP_X_REAL_IP") or request.META.get("REMOTE_ADDR", "")


def _read_token(request, token):
    hit("email-unsub", _ip(request), limit=120, window=WINDOW)
    found = email_bulk.read_token(token)
    if found is None:
        raise ApiError("not_found", "Not found.", status=404)
    return found


@public.get("/email/unsubscribe/{token}/")
def unsubscribe_show(request, token: str):
    """Shows the confirm page; it changes nothing (a mail scanner may fetch the link)."""
    site, address = _read_token(request, token)
    done = email_bulk.is_unsubscribed(site, address)
    if not _wants_html(request):
        return {"email": mask_email(address), "unsubscribed": done}
    who = html.escape(mask_email(address))
    if done:
        return _page(f"<h1>Unsubscribed</h1><p>{who} will not get this store's emails.</p>")
    return _page(
        f'<h1>Unsubscribe</h1><p>Stop emails to {who} from this store?</p>'
        '<form method="post"><button type="submit" style="padding:.6rem 1.2rem">Unsubscribe</button></form>')


@public.post("/email/unsubscribe/{token}/")
def unsubscribe_do(request, token: str):
    """Records the unsubscribe: the one-click POST of mail apps (`List-Unsubscribe=One-Click`) and the confirm
    page's button. Idempotent."""
    site, address = _read_token(request, token)
    email_bulk.suppress(site, address, "unsubscribed")
    if _wants_html(request):
        return _page(f"<h1>Unsubscribed</h1><p>{html.escape(mask_email(address))} will not get this store's emails.</p>")
    return {"email": mask_email(address), "unsubscribed": True}
