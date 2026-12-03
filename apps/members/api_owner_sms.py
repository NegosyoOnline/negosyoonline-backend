"""The store owner's Store SMS (bulk and scheduled texts) in the Santé Dashboard (ClickUp z8uq9mpued, S4),
mounted under /storefront/v1/member/owner/ next to the S0 to S3 owner routers.

Each route is a working dash route of apps/inquiries/api_owner.py (the STORE-BULK and Schedule SMS routes) with the
`sites/{site_id}/` part left out, called with POST because the member session token travels in the body: the dash
query parameters and JSON fields are body fields next to {host, token, visitor_ip}. The dash lists and creates share
a path (GET and POST), and its GET and PATCH of one scheduled batch share a path, so those verbs are distinct
sub-paths here. The answers and status codes (201 on a new batch) are the dash's own (the same functions build them).

    inquiries/sms/bulk/status/ | audience/ {audience, groups?, contacts?} | preview/ {text} | test/ {text, idempotency_key}
    inquiries/sms/bulk/batches/ {cursor?, limit?} | batches/create/ {text, audience, idempotency_key, confirm, ...}
    inquiries/sms/bulk/batches/{id}/ {cursor?, limit?} | batches/{id}/stop/ | batches/{id}/continue/
    inquiries/sms/bulk/scheduled/ {cursor?, limit?} | scheduled/create/ {text, audience, scheduled_at, idempotency_key, ...}
    inquiries/sms/bulk/scheduled/{id}/ | scheduled/{id}/update/ {text?, audience?, scheduled_at?, groups?, contacts?}
    inquiries/sms/bulk/scheduled/{id}/cancel/

The gate is the S0 owner check (404 for anything else), then the dash's own switches (INQUIRIES, store bulk and the
tables answer 404 while off) and its Billing-only rule (403 `billing_only`). Only the store's own batches (never a
distributor's) and the store's own contacts and groups (owner_kind=site, never the owner's distributor ones) are
reachable; BULK-WINDOW-6AM, opt-outs and the gateway checks are the shared functions'. Writes run as the site's
Account and the audit events carry `via` "(Santé Dashboard)" (no name, no number, no text). Every answer is
Cache-Control: no-store (the surface wrapper sets it).
"""
from ninja import Router

from apps.common.throttle import hit
from apps.inquiries import api_owner as dash
from apps.inquiries.switch import inquiries_on, store_bulk_ready, tables_exist

from . import owner_link
from .api_owner_orders import Gate, need
from .api_owner_store import OwnerIn

router = Router()

_OWNER_KEYS = ("host", "token", "visitor_ip")


def _on():
    return inquiries_on() and tables_exist() and store_bulk_ready() and dash._stored_on()


def _gate(body, scope, limit):
    g = Gate(body, _on)
    hit(scope, g.account.pk, limit=limit, window=dash.WINDOW)  # the dash bucket, keyed by the site's Account
    return g


def _read(body):
    return _gate(body, "inq-read", dash.READ_LIMIT)


def _write(body):
    return _gate(body, "inq-reply", dash.REPLY_LIMIT)


def _fields(body, *names):
    return {n: getattr(body, n) for n in names}


class AudienceIn(OwnerIn):
    audience: str | None = None  # a missing audience is refused (400 invalid_audience) by the shared function, never "all"
    groups: list[str] | None = None
    contacts: list[str] | None = None


class TextIn(OwnerIn):
    text: str | None = None


class KeyedTextIn(TextIn):
    idempotency_key: str | None = None


class ConfirmIn(AudienceIn, KeyedTextIn):
    confirm: bool = False
    expected_count: int | None = None


class ScheduleIn(AudienceIn, KeyedTextIn):
    scheduled_at: str | None = None


class ScheduleEditIn(AudienceIn, TextIn):
    scheduled_at: str | None = None


class PageIn(OwnerIn):
    cursor: str | None = None
    limit: int | None = None


@router.post("/inquiries/sms/bulk/status/")
def bulk_status(request, body: OwnerIn):
    return dash.bulk_status_out(_read(body).site)


@router.post("/inquiries/sms/bulk/audience/")
def bulk_audience(request, body: AudienceIn):
    g = _read(body)
    return dash.bulk_audience_out(g.site, g.account, body.audience, body.groups, body.contacts)


@router.post("/inquiries/sms/bulk/preview/")
def bulk_preview(request, body: TextIn):
    g = _read(body)
    need(text=body.text)
    return dash.bulk_preview_out(g.site, body.text)


@router.post("/inquiries/sms/bulk/test/")
def bulk_test(request, body: KeyedTextIn):
    g = _write(body)
    need(text=body.text, idempotency_key=body.idempotency_key)
    return dash.bulk_test_out(g.site, g.account, body.text, body.idempotency_key)


@router.post("/inquiries/sms/bulk/batches/")
def bulk_batches(request, body: PageIn):
    return dash.bulk_batches_out(_read(body).site, body.cursor, body.limit)


# `create` is a static segment: it is declared before {batch_id} so it never reads as an id.
@router.post("/inquiries/sms/bulk/batches/create/", response={200: dict, 201: dict})
def bulk_confirm(request, body: ConfirmIn):
    g = _write(body)
    need(text=body.text, idempotency_key=body.idempotency_key)
    data = _fields(body, "text", "audience", "idempotency_key", "confirm", "expected_count", "groups", "contacts")
    return dash.bulk_confirm_out(g.site, g.account, data, via=owner_link.AUDIT_LABEL)


@router.post("/inquiries/sms/bulk/batches/{batch_id}/")
def bulk_batch(request, batch_id: str, body: PageIn):
    return dash.bulk_batch_out(_read(body).site, batch_id, body.cursor, body.limit)


@router.post("/inquiries/sms/bulk/batches/{batch_id}/stop/")
def bulk_stop(request, batch_id: str, body: OwnerIn):
    g = _write(body)
    return dash.bulk_stop_out(g.site, g.account, batch_id, via=owner_link.AUDIT_LABEL)


@router.post("/inquiries/sms/bulk/batches/{batch_id}/continue/")
def bulk_continue(request, batch_id: str, body: OwnerIn):
    g = _write(body)
    return dash.bulk_continue_out(g.site, g.account, batch_id, via=owner_link.AUDIT_LABEL)


@router.post("/inquiries/sms/bulk/scheduled/")
def bulk_scheduled(request, body: PageIn):
    return dash.bulk_scheduled_out(_read(body).site, body.cursor, body.limit)


@router.post("/inquiries/sms/bulk/scheduled/create/", response={200: dict, 201: dict})
def bulk_schedule(request, body: ScheduleIn):
    g = _write(body)
    need(text=body.text, scheduled_at=body.scheduled_at, idempotency_key=body.idempotency_key)
    data = _fields(body, "text", "audience", "scheduled_at", "idempotency_key", "groups", "contacts")
    return dash.bulk_schedule_out(g.site, g.account, data, via=owner_link.AUDIT_LABEL)


@router.post("/inquiries/sms/bulk/scheduled/{batch_id}/")
def bulk_scheduled_one(request, batch_id: str, body: OwnerIn):
    return dash.bulk_scheduled_one_out(_read(body).site, batch_id)


@router.post("/inquiries/sms/bulk/scheduled/{batch_id}/update/")
def bulk_schedule_edit(request, batch_id: str, body: ScheduleEditIn):
    g = _write(body)
    data = {k: v for k, v in body.model_dump(exclude_unset=True).items() if k not in _OWNER_KEYS}
    return dash.bulk_schedule_edit_out(g.site, g.account, batch_id, data, via=owner_link.AUDIT_LABEL)


@router.post("/inquiries/sms/bulk/scheduled/{batch_id}/cancel/")
def bulk_schedule_cancel(request, batch_id: str, body: OwnerIn):
    g = _write(body)
    return dash.bulk_schedule_cancel_out(g.site, g.account, batch_id, via=owner_link.AUDIT_LABEL)
