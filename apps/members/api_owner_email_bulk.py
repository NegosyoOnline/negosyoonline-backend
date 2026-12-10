"""The store owner's bulk and scheduled email in the Santé Dashboard (ClickUp z8uq9mrxem, BE-B), mounted under
/storefront/v1/member/owner/ next to the other owner routers. Each route is the dash route of
apps/notifications/api_email_bulk.py with the `sites/{site_id}/` part left out, called with POST because the member
session token travels in the body: the dash query parameters and JSON fields are body fields next to
{host, token, visitor_ip}. The answers and status codes (201 on a new batch) are the dash's own.

    email/bulk/status/   {}                                  -> {available, sender_ready, daily_limit, used_today, left_today, active}
    email/bulk/          {cursor?, limit?}                   -> {items, next_cursor}
    email/bulk/preview/  {audience, groups?, contacts?}      -> {audience, size, left_out, sender_ready}
    email/bulk/create/   {subject, text, audience, groups?, contacts?, scheduled_at?, idempotency_key}   -> 201 batch (200 for a repeat)
    email/bulk/{id}/     {}                                  -> batch
    email/bulk/{id}/update/  {subject?, text?, audience?, groups?, contacts?, scheduled_at?}  (scheduled only)
    email/bulk/{id}/cancel/  {}                              -> batch (a scheduled one is cancelled, a sending one stopped)

Batch: id, state, subject, text, audience, groups, contacts, size, sent, failed, not_sent, waiting, left_out, end_reason, end_message,
scheduled_at, created_at, stopped_at, finished_at. No address is ever in an answer.

The gate is the S0 owner check (404 for anything else), then EMAIL_MARKETING_ENABLED (404 while off) and the dash's
Billing-only rule (403 `billing_only`). Writes run as the site's Account and audit entries carry `via`
"(Santé Dashboard)" with the batch id and counts only. Every answer is Cache-Control: no-store.
"""
from django.conf import settings
from ninja import Router

from apps.common.throttle import hit
from apps.notifications import api_email_bulk as dash, email_bulk

from . import owner_link
from .api_owner_orders import Gate, need
from .api_owner_store import OwnerIn

router = Router()

_OWNER_KEYS = ("host", "token", "visitor_ip")


def _on():
    return settings.EMAIL_MARKETING_ENABLED


def _gate(body, scope, limit):
    g = Gate(body, _on)
    hit(scope, g.account.pk, limit=limit, window=dash.WINDOW)
    return g


def _read(body):
    return _gate(body, "email-read", dash.READ_LIMIT)


def _write(body):
    return _gate(body, "email-write", dash.WRITE_LIMIT)


class PageIn(OwnerIn):
    cursor: str | None = None
    limit: int | None = None


class PreviewIn(OwnerIn):
    audience: str = "all"
    groups: list[str] | None = None
    contacts: list[str] | None = None


class CreateIn(OwnerIn):
    subject: str | None = None
    text: str | None = None
    audience: str = "all"
    groups: list[str] | None = None
    contacts: list[str] | None = None
    scheduled_at: str | None = None
    idempotency_key: str | None = None


class UpdateIn(OwnerIn):
    subject: str | None = None
    text: str | None = None
    audience: str | None = None
    groups: list[str] | None = None
    contacts: list[str] | None = None
    scheduled_at: str | None = None


@router.post("/email/bulk/status/")
def bulk_status(request, body: OwnerIn):
    return email_bulk.status(_read(body).site)


@router.post("/email/bulk/")
def bulk_list(request, body: PageIn):
    return dash.list_out(_read(body).site, body.cursor, body.limit)


@router.post("/email/bulk/preview/")
def bulk_preview(request, body: PreviewIn):
    g = _read(body)
    return dash.preview_out(g.site, g.account, body.audience, body.groups, body.contacts)


# `preview` and `create` are static segments: they are declared before {batch_id} so they never read as an id.
@router.post("/email/bulk/create/", response={200: dict, 201: dict})
def bulk_create(request, body: CreateIn):
    g = _write(body)
    need(subject=body.subject, text=body.text, idempotency_key=body.idempotency_key)
    data = {k: v for k, v in body.model_dump().items() if k not in _OWNER_KEYS}
    return dash.create_out(g.site, g.account, data, via=owner_link.AUDIT_LABEL)


@router.post("/email/bulk/{batch_id}/")
def bulk_one(request, batch_id: str, body: OwnerIn):
    return email_bulk.get(_read(body).site, batch_id)


@router.post("/email/bulk/{batch_id}/update/")
def bulk_update(request, batch_id: str, body: UpdateIn):
    g = _write(body)
    data = {k: v for k, v in body.model_dump(exclude_unset=True).items() if k not in _OWNER_KEYS}
    return email_bulk.edit(g.site, g.account, batch_id, data, via=owner_link.AUDIT_LABEL)


@router.post("/email/bulk/{batch_id}/cancel/")
def bulk_cancel(request, batch_id: str, body: OwnerIn):
    g = _write(body)
    return email_bulk.cancel(g.site, g.account, batch_id, via=owner_link.AUDIT_LABEL)
