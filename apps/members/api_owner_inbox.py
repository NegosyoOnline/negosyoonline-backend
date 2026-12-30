"""The store owner's Inbox in the Santé Dashboard (ClickUp z8uq9mpu7f, S3), mounted under
/storefront/v1/member/owner/ next to the S0 owner router and the S1 Orders routes.

Each route is a working route of the dash Inbox (apps/inquiries/api_owner.py, api_comments.py and the member
search of apps/members/api_owner.py) with the `sites/{site_id}/` part left out, called with POST because the member
session token travels in the body: the dash query parameters and JSON fields are body fields next to
{host, token, visitor_ip}. The answers are the dash's own (the same functions build them),
`messenger_available` and `channel=messenger` of the Messenger tab included. One word is these routes' own:
`channel=all` on conversations/ and unread/ (the dash routes refuse it).

    inquiries/conversations/                  {stored_cursor?, q?, status?, unread?, answered?, channel?}
    inquiries/unread/                         {channel?}
    inquiries/conversations/{ref}/            the thread
    inquiries/conversations/{ref}/reply/      {text, idempotency_key}
    inquiries/conversations/{ref}/close|reopen|read/
    inquiries/bulk-close/                     {refs}  -> {closed, skipped}  the dash's bulk close (not under conversations/,
                                              where a second path segment is a ref)
    inquiries/channels/                       the dash's GET: the channel switches, SMS included (sms_available, sms_enabled)
    inquiries/channels/update/                {webchat_enabled?, email_enabled?, sms_enabled?, paused_until?}  the dash's PUT
    inquiries/sms/status/ | inquiries/sms/compose/
    inquiries/messenger/start/                -> {url}  (Facebook Login; only the stores listed for connecting here)
    inquiries/messenger/finish/               {ticket} -> {items: [{id, name}]}  (409 ticket_expired)
    inquiries/messenger/connection/           the dash's GET
    inquiries/messenger/pages/ | connect/ {page_id} | disconnect/ -> 204   the dash's routes; 410 is 409, 502 is 503
    inquiries/sms/templates/                  the store's quick reply templates (z8uq9mtbu8): the dash's GET -> {templates, max}
    inquiries/sms/templates/add/              {shortcut, message} -> {id, shortcut, message}  (the dash's POST, 201)
    inquiries/sms/templates/{id}/update/      {shortcut?, message?}  (the dash's PATCH)
    inquiries/sms/templates/{id}/delete/      -> 204  (the dash's DELETE; audit `via` is the Santé Dashboard label)
    inquiries/email/status/ | settings/ | settings/update/ {from_address, from_name?, bcc_sender?} | compose/   {email, subject, text, idempotency_key}  (EMAIL_MARKETING_ENABLED)
    inquiries/messenger/broadcasts/audience/ | broadcasts/ {list_id, request_id, text, all_except | only} | broadcasts/latest/
    inquiries/messenger/broadcasts/list/ {cursor?, limit?}  (the dash's GET broadcasts/)
    inquiries/messenger/broadcasts/{id}/ | broadcasts/{id}/stop/   the Messenger broadcast (INQUIRY_MESSENGER_BROADCAST_ENABLED)
    inquiries/comments/status/ | comments/ | comments/{ref}/ | .../read|reply|private-reply|hide/
    members/                                  {q?}  the plain member search of the New text picker

Not here: the live stream (the Santé Dashboard polls), Messenger connection, comment rules, channel settings and
the bulk and scheduled texts. The gate is the S0 owner check (404 for anything else), then the dash's own switches
(404 while off) and its Billing-only rule (403 `billing_only`). Writes run as the site's Account, which is all the
dash records for an Inbox reply (the author is the Account; there is no label column). A distributor's
conversations are never reached: the shared functions keep them out as the dash does. Every answer is
Cache-Control: no-store (the surface wrapper sets it).
"""
from contextlib import contextmanager
from datetime import datetime

from django.conf import settings
from ninja.files import UploadedFile
from ninja import File, Form, Router
from ninja.decorators import decorate_view

from apps.common.errors import ApiError
from apps.common.throttle import hit
from apps.inquiries import (
    api_broadcast, api_comments as comment_routes, api_messenger, api_owner as inbox, broadcast, broadcast_schedule, messenger,
    messenger_inbox, messenger_store,
)
from apps.inquiries.switch import (
    broadcast_ready, comment_tables_exist, comments_on, inquiries_on, messenger_listed, tables_exist,
)

from . import api_owner as member_routes, owner_link, sessions
from .api_owner_orders import Gate, need
from .api_owner_store import OwnerIn

router = Router()


def _inbox_on():
    return inquiries_on() and tables_exist()


def _comments_on():
    return comments_on() and messenger.configured() and comment_tables_exist()


def _members_on():
    return settings.MEMBERS_ENABLED


def _throttle(g, scope, limit):
    """The dash bucket for this route, keyed by the site's Account as the dash keys it."""
    hit(scope, g.account.pk, limit=limit, window=inbox.WINDOW)


# --- Conversations ----------------------------------------------------------------------------

class ListIn(OwnerIn):
    stored_cursor: str | None = None
    q: str | None = None
    status: str | None = None
    unread: str | None = None
    answered: str | None = None
    channel: str | None = None
    contact_mobile: str | None = None
    contact_email: str | None = None


class UnreadIn(OwnerIn):
    channel: str | None = None


class ReplyIn(OwnerIn):
    text: str | None = None
    idempotency_key: str | None = None


@router.post("/inquiries/conversations/")
def conversations(request, body: ListIn):
    """The dash list; `channel` also takes "all": this store's SMS, email and Messenger conversations in one list,
    only the channels open now (stored.open_providers). `unread_total` follows it."""
    g = Gate(body, _inbox_on)
    _throttle(g, "inq-read", inbox.READ_LIMIT)
    return inbox.conversations_out(
        g.site, body.stored_cursor, body.q, body.status, body.unread, body.answered, body.channel,
        body.contact_mobile, body.contact_email, allow_all=True,
    )


@router.post("/inquiries/unread/")
def unread(request, body: UnreadIn):
    """The dash unread count; `channel` also takes "all", as the list does."""
    g = Gate(body, _inbox_on)
    _throttle(g, "inq-read", inbox.READ_LIMIT)
    return inbox.unread_out(g.site, body.channel, allow_all=True)


@router.post("/inquiries/conversations/{ref}/")
def conversation_thread(request, ref: str, body: OwnerIn):
    g = Gate(body, _inbox_on)
    _throttle(g, "inq-read", inbox.READ_LIMIT)
    return inbox.thread_out(g.site, ref)


@router.post("/inquiries/conversations/{ref}/reply/")
def conversation_reply(request, ref: str, body: ReplyIn):
    g = Gate(body, _inbox_on)
    _throttle(g, "inq-reply", inbox.REPLY_LIMIT)
    need(text=body.text, idempotency_key=body.idempotency_key)
    return inbox.reply_out(g.site, g.account, ref, body.text, body.idempotency_key)


# --- Messenger pictures (z8uq9n1h19) -------------------------------------------------------------

class ReplyImageIn(OwnerIn):
    idempotency_key: str | None = None


@router.post("/inquiries/conversations/{ref}/reply-image/")
@decorate_view(inbox.readable_form)
def conversation_reply_image(request, ref: str, body: Form[ReplyImageIn], image: File[UploadedFile] = None):
    g = Gate(body, _inbox_on)
    _throttle(g, "inq-reply", inbox.REPLY_LIMIT)
    _throttle(g, "inq-picture", inbox.PICTURE_LIMIT)
    need(idempotency_key=body.idempotency_key)
    return inbox.reply_image_out(g.site, g.account, ref, image, body.idempotency_key)


@router.post("/inquiries/messenger/images/{image_id}/")
def messenger_image(request, image_id: str, body: OwnerIn):
    g = Gate(body, _inbox_on)
    _throttle(g, "inq-picture-read", inbox.PICTURE_READ_LIMIT)
    return inbox.image_out(g.site, image_id)


@router.post("/inquiries/conversations/{ref}/close/")
def conversation_close(request, ref: str, body: OwnerIn):
    g = Gate(body, _inbox_on)
    _throttle(g, "inq-status", inbox.REPLY_LIMIT)
    return inbox.status_out(g.site, ref, "closed")


class BulkCloseIn(OwnerIn):
    refs: list[str] | None = None  # optional in the schema so the gate answers 404 first; bulk_close_out gives 422


@router.post("/inquiries/bulk-close/")
def conversations_bulk_close(request, body: BulkCloseIn):
    g = Gate(body, _inbox_on)
    _throttle(g, "inq-status", inbox.REPLY_LIMIT)
    return inbox.bulk_close_out(g.site, body.refs)


@router.post("/inquiries/conversations/{ref}/reopen/")
def conversation_reopen(request, ref: str, body: OwnerIn):
    g = Gate(body, _inbox_on)
    _throttle(g, "inq-status", inbox.REPLY_LIMIT)
    return inbox.status_out(g.site, ref, "open")


@router.post("/inquiries/conversations/{ref}/read/")
def conversation_read(request, ref: str, body: OwnerIn):
    g = Gate(body, _inbox_on)
    _throttle(g, "inq-mark", inbox.READ_LIMIT)
    return inbox.read_out(g.site, ref)


@router.post("/inquiries/channels/")
def channels(request, body: OwnerIn):
    g = Gate(body, _inbox_on)
    _throttle(g, "inq-read", inbox.READ_LIMIT)
    return inbox.channels_read(g.site, g.account, in_store=True)


class ChannelsUpdateIn(OwnerIn):
    webchat_enabled: bool | None = None
    email_enabled: bool | None = None
    sms_enabled: bool | None = None
    paused_until: datetime | None = None


@router.post("/inquiries/channels/update/")
def channels_update(request, body: ChannelsUpdateIn):
    g = Gate(body, _inbox_on)
    hit("inq-write", g.account.pk, limit=inbox.WRITE_LIMIT, window=inbox.WINDOW)
    return inbox.channels_update_out(g.site, body)


# --- Texts with the store's members -----------------------------------------------------------

class ComposeIn(OwnerIn):
    member_id: str | None = None
    contact_id: str | None = None
    prospect_mobile: str | None = None
    mobile: str | None = None
    text: str | None = None
    idempotency_key: str | None = None


@router.post("/inquiries/sms/status/")
def sms_status(request, body: OwnerIn):
    g = Gate(body, _inbox_on)
    _throttle(g, "inq-read", inbox.READ_LIMIT)
    return inbox.sms_status_out(g.site)


@router.post("/inquiries/sms/compose/")
def sms_compose(request, body: ComposeIn):
    g = Gate(body, _inbox_on)
    _throttle(g, "inq-reply", inbox.REPLY_LIMIT)
    need(text=body.text, idempotency_key=body.idempotency_key)
    return inbox.sms_compose_out(g.site, g.account, body)


@router.post("/inquiries/sms/templates/")
def sms_templates(request, body: OwnerIn):
    g = Gate(body, _inbox_on)
    _throttle(g, "inq-read", inbox.READ_LIMIT)
    return inbox.sms_templates_list_out(g.site, g.account)


class TemplateIn(OwnerIn):
    shortcut: str | None = None
    message: str | None = None


@router.post("/inquiries/sms/templates/add/", response={201: dict})
def sms_templates_add(request, body: TemplateIn):
    g = Gate(body, _inbox_on)
    hit("inq-write", g.account.pk, limit=inbox.WRITE_LIMIT, window=inbox.WINDOW)
    return 201, inbox.sms_templates_create_out(g.site, g.account, body.shortcut, body.message, via=owner_link.AUDIT_LABEL)


@router.post("/inquiries/sms/templates/{template_id}/update/")
def sms_templates_update(request, template_id: str, body: TemplateIn):
    g = Gate(body, _inbox_on)
    hit("inq-write", g.account.pk, limit=inbox.WRITE_LIMIT, window=inbox.WINDOW)
    data = {k: getattr(body, k) for k in ("shortcut", "message") if k in body.model_fields_set}
    return inbox.sms_templates_edit_out(g.site, g.account, template_id, data, via=owner_link.AUDIT_LABEL)


@router.post("/inquiries/sms/templates/{template_id}/delete/", response={204: None})
def sms_templates_delete(request, template_id: str, body: OwnerIn):
    g = Gate(body, _inbox_on)
    hit("inq-write", g.account.pk, limit=inbox.WRITE_LIMIT, window=inbox.WINDOW)
    inbox.sms_templates_delete_out(g.site, g.account, template_id, via=owner_link.AUDIT_LABEL)
    return 204, None


class EmailComposeIn(OwnerIn):
    email: str | None = None
    subject: str | None = None
    text: str | None = None
    idempotency_key: str | None = None


@router.post("/inquiries/email/status/")
def email_status(request, body: OwnerIn):
    g = Gate(body, _inbox_on)
    _throttle(g, "inq-read", inbox.READ_LIMIT)
    return inbox.email_status_out(g.site)


@router.post("/inquiries/email/settings/")
def email_settings(request, body: OwnerIn):
    g = Gate(body, _inbox_on)
    _throttle(g, "inq-read", inbox.READ_LIMIT)
    return inbox.email_settings_out(g.site)


class EmailSettingsIn(OwnerIn):
    from_address: str | None = None
    from_name: str | None = None
    bcc_sender: bool | None = None


@router.post("/inquiries/email/settings/update/")
def email_settings_update(request, body: EmailSettingsIn):
    g = Gate(body, _inbox_on)
    hit("inq-write", g.account.pk, limit=inbox.WRITE_LIMIT, window=inbox.WINDOW)
    need(from_address=body.from_address)
    return inbox.email_settings_update_out(g.site, body)


@router.post("/inquiries/email/compose/")
def email_compose(request, body: EmailComposeIn):
    g = Gate(body, _inbox_on)
    _throttle(g, "inq-reply", inbox.REPLY_LIMIT)
    need(email=body.email, subject=body.subject, text=body.text, idempotency_key=body.idempotency_key)
    return inbox.email_compose_out(g.site, g.account, body)


class MembersIn(OwnerIn):
    q: str = ""


@router.post("/members/")
def members_search(request, body: MembersIn):
    g = Gate(body, _members_on)
    hit(member_routes.SEARCH_LIMIT[0], g.account.pk, limit=member_routes.SEARCH_LIMIT[1],
        window=member_routes.SEARCH_LIMIT[2])
    return member_routes.search_out(g.site, body.q)


# --- Messenger broadcast (z8uq9n1e3m) ----------------------------------------------------------

def _broadcast_on():
    return _inbox_on() and broadcast_ready()


def _broadcast_gate(body):
    """The gate of every broadcast route: a store that is not listed answers as with the broadcast off."""
    return Gate(body, _broadcast_on, site_switch=messenger_listed)


class BroadcastIn(OwnerIn):
    list_id: str | None = None  # optional in the schema so the gate answers 404 first
    request_id: str | None = None
    text: str | None = None
    all_except: list[str] | None = None
    only: list[str] | None = None


@router.post("/inquiries/messenger/broadcasts/audience/")
def broadcast_audience(request, body: OwnerIn):
    g = _broadcast_gate(body)
    _throttle(g, "inq-read", inbox.READ_LIMIT)
    return broadcast.audience(g.site)


@router.post("/inquiries/messenger/broadcasts/", response={200: dict, 201: dict})
def broadcast_create(request, body: BroadcastIn):
    g = _broadcast_gate(body)
    _throttle(g, "inq-broadcast", api_broadcast.CREATE_LIMIT)
    need(list_id=body.list_id, request_id=body.request_id, text=body.text)
    data, created = broadcast.create(
        g.site, g.account, list_id=body.list_id, request_id=body.request_id, text=body.text,
        all_except=body.all_except, only=body.only, via=owner_link.AUDIT_LABEL,
    )
    return (201 if created else 200), data


class BroadcastPictureIn(OwnerIn):
    list_id: str | None = None
    request_id: str | None = None
    text: str | None = None
    all_except: str | None = None  # a JSON array of refs, as `only`
    only: str | None = None


@router.post("/inquiries/messenger/broadcasts/picture/", response={200: dict, 201: dict})
@decorate_view(inbox.readable_form)
def broadcast_create_with_picture(request, body: Form[BroadcastPictureIn], image: File[UploadedFile] = None):
    g = _broadcast_gate(body)
    _throttle(g, "inq-picture", inbox.PICTURE_LIMIT)
    _throttle(g, "inq-broadcast", api_broadcast.CREATE_LIMIT)
    need(list_id=body.list_id, request_id=body.request_id)
    data, created = broadcast.create(
        g.site, g.account, list_id=body.list_id, request_id=body.request_id, text=body.text,
        all_except=api_broadcast.refs_field("all_except", body.all_except),
        only=api_broadcast.refs_field("only", body.only), upload=image, picture=True, via=owner_link.AUDIT_LABEL,
    )
    return (201 if created else 200), data


class ScheduleListIn(OwnerIn):  # the pages of list/ too
    cursor: str | None = None
    limit: int | None = None


class ScheduleIn(OwnerIn):
    request_id: str | None = None
    scheduled_at: str | None = None
    text: str | None = None


class ScheduleEditIn(OwnerIn):
    scheduled_at: str | None = None
    text: str | None = None
    remove_picture: bool | None = None


class SchedulePictureIn(OwnerIn):
    request_id: str | None = None
    scheduled_at: str | None = None
    text: str | None = None


# The `list/` and `scheduled/` routes are registered before `{broadcast_id}/`, so they win.
@router.post("/inquiries/messenger/broadcasts/list/")
def broadcast_list(request, body: ScheduleListIn):
    g = _broadcast_gate(body)
    _throttle(g, "inq-read", inbox.READ_LIMIT)
    return broadcast.list_all(g.site, cursor=body.cursor or "", limit=body.limit)


@router.post("/inquiries/messenger/broadcasts/scheduled/")
def broadcast_scheduled_list(request, body: ScheduleListIn):
    g = _broadcast_gate(body)
    _throttle(g, "inq-read", inbox.READ_LIMIT)
    return broadcast_schedule.list_scheduled(g.site, cursor=body.cursor or "", limit=body.limit)


@router.post("/inquiries/messenger/broadcasts/scheduled/add/", response={200: dict, 201: dict})
def broadcast_scheduled_create(request, body: ScheduleIn):
    g = _broadcast_gate(body)
    _throttle(g, "inq-broadcast", api_broadcast.CREATE_LIMIT)
    need(request_id=body.request_id, scheduled_at=body.scheduled_at, text=body.text)
    data, created = broadcast_schedule.create(
        g.site, g.account, request_id=body.request_id, scheduled_at=body.scheduled_at, text=body.text,
        via=owner_link.AUDIT_LABEL,
    )
    return (201 if created else 200), data


@router.post("/inquiries/messenger/broadcasts/scheduled/add-picture/", response={200: dict, 201: dict})
@decorate_view(inbox.readable_form)
def broadcast_scheduled_create_with_picture(request, body: Form[SchedulePictureIn], image: File[UploadedFile] = None):
    g = _broadcast_gate(body)
    _throttle(g, "inq-picture", inbox.PICTURE_LIMIT)
    _throttle(g, "inq-broadcast", api_broadcast.CREATE_LIMIT)
    need(request_id=body.request_id, scheduled_at=body.scheduled_at)
    data, created = broadcast_schedule.create(
        g.site, g.account, request_id=body.request_id, scheduled_at=body.scheduled_at, text=body.text,
        upload=image, picture=True, via=owner_link.AUDIT_LABEL,
    )
    return (201 if created else 200), data


@router.post("/inquiries/messenger/broadcasts/scheduled/{broadcast_id}/picture/")
@decorate_view(inbox.readable_form)
def broadcast_scheduled_picture(request, broadcast_id: str, body: Form[SchedulePictureIn],
                                image: File[UploadedFile] = None):
    g = _broadcast_gate(body)
    _throttle(g, "inq-picture", inbox.PICTURE_LIMIT)
    changes = {k: v for k, v in (("text", body.text), ("scheduled_at", body.scheduled_at)) if v is not None}
    return broadcast_schedule.set_picture(
        g.site, g.account, broadcast_id, image, changes, via=owner_link.AUDIT_LABEL)


@router.post("/inquiries/messenger/broadcasts/scheduled/{broadcast_id}/update/")
def broadcast_scheduled_edit(request, broadcast_id: str, body: ScheduleEditIn):
    g = _broadcast_gate(body)
    _throttle(g, "inq-status", inbox.REPLY_LIMIT)
    data = {key: value for key, value in (
        ("text", body.text), ("scheduled_at", body.scheduled_at), ("remove_picture", body.remove_picture))
        if value is not None}
    return broadcast_schedule.edit(g.site, g.account, broadcast_id, data, via=owner_link.AUDIT_LABEL)


@router.post("/inquiries/messenger/broadcasts/scheduled/{broadcast_id}/cancel/")
def broadcast_scheduled_cancel(request, broadcast_id: str, body: OwnerIn):
    g = _broadcast_gate(body)
    _throttle(g, "inq-status", inbox.REPLY_LIMIT)
    return broadcast_schedule.cancel(g.site, g.account, broadcast_id, via=owner_link.AUDIT_LABEL)


@router.post("/inquiries/messenger/broadcasts/latest/")
def broadcast_latest(request, body: OwnerIn):
    g = _broadcast_gate(body)
    _throttle(g, "inq-read", inbox.READ_LIMIT)
    return {"broadcast": broadcast.latest(g.site), "messenger_image_available": broadcast.picture_available()}


@router.post("/inquiries/messenger/broadcasts/{broadcast_id}/")
def broadcast_detail(request, broadcast_id: str, body: OwnerIn):
    g = _broadcast_gate(body)
    _throttle(g, "inq-read", inbox.READ_LIMIT)
    return broadcast.get(g.site, broadcast_id)


@router.post("/inquiries/messenger/broadcasts/{broadcast_id}/stop/")
def broadcast_stop(request, broadcast_id: str, body: OwnerIn):
    g = _broadcast_gate(body)
    _throttle(g, "inq-status", inbox.REPLY_LIMIT)
    return broadcast.stop(g.site, g.account, broadcast_id, via=owner_link.AUDIT_LABEL)


# --- Facebook comments ------------------------------------------------------------------------

class CommentListIn(OwnerIn):
    scope: str | None = None
    answered: str | None = None
    unread: str | None = None
    q: str | None = None
    cursor: str | None = None


def _comment_gate(body, scope, limit):
    g = Gate(body, _comments_on)
    _throttle(g, scope, limit)
    return g


@router.post("/inquiries/comments/status/")
def comments_status(request, body: OwnerIn):
    g = _comment_gate(body, "inq-comment-read", inbox.READ_LIMIT)
    return comment_routes.status_out(g.site)


@router.post("/inquiries/comments/")
def comments_list(request, body: CommentListIn):
    g = _comment_gate(body, "inq-comment-read", inbox.READ_LIMIT)
    return comment_routes.list_out(g.site, body.scope, body.answered, body.unread, body.q, body.cursor)


@router.post("/inquiries/comments/{ref}/")
def comment_detail(request, ref: str, body: OwnerIn):
    g = _comment_gate(body, "inq-comment-read", inbox.READ_LIMIT)
    return comment_routes.detail_out(g.site, ref)


@router.post("/inquiries/comments/{ref}/read/")
def comment_read(request, ref: str, body: OwnerIn):
    g = _comment_gate(body, "inq-mark", inbox.READ_LIMIT)
    return comment_routes.read_out(g.site, ref)


@router.post("/inquiries/comments/{ref}/reply/")
def comment_reply(request, ref: str, body: ReplyIn):
    g = _comment_gate(body, "inq-reply", inbox.REPLY_LIMIT)
    need(text=body.text, idempotency_key=body.idempotency_key)
    return comment_routes.reply_out(g.site, g.account, ref, body)


@router.post("/inquiries/comments/{ref}/private-reply/")
def comment_private_reply(request, ref: str, body: ReplyIn):
    g = _comment_gate(body, "inq-reply", inbox.REPLY_LIMIT)
    need(text=body.text, idempotency_key=body.idempotency_key)
    return comment_routes.private_reply_out(g.site, g.account, ref, body)


@router.post("/inquiries/comments/{ref}/hide/")
def comment_hide(request, ref: str, body: OwnerIn):
    g = _comment_gate(body, "inq-reply", inbox.REPLY_LIMIT)
    return comment_routes.hide_out(g.site, g.account, ref)


# --- Messenger settings, for the stores listed for connecting here (apps/inquiries/messenger_store.py) ----

# The storefronts proxy hides 410 and 502: these routes answer the same code with a status it passes on.
_PROXY_STATUS = {410: 409, 502: 503}


@contextmanager
def _passed_on():
    try:
        yield
    except ApiError as error:
        if error.status not in _PROXY_STATUS:
            raise
        raise ApiError(error.code, error.message, status=_PROXY_STATUS[error.status]) from None


def _messenger_gate(body, scope, limit):
    """The owner gate (404, then Billing-only 403), then: a listed store whose Account may connect."""
    g = Gate(body, _inbox_on)
    if not messenger_store.open_for(g.site) or not inbox._may_connect(g.site, g.account):
        raise ApiError("not_found", "Not found.", status=404)
    _throttle(g, scope, limit)
    return g


class TicketIn(OwnerIn):
    ticket: str | None = None


class PageIn(OwnerIn):
    page_id: str | None = None


@router.post("/inquiries/messenger/start/")
def messenger_start(request, body: OwnerIn):
    g = _messenger_gate(body, "inq-write", inbox.WRITE_LIMIT)
    return api_messenger.store_start_out(request, g.site, g.account, sessions.token_hash(body.token))


@router.post("/inquiries/messenger/finish/")
def messenger_finish(request, body: TicketIn):
    # its own bucket: a page made to repeat this must not stop the owner connecting or disconnecting
    g = _messenger_gate(body, "inq-finish", inbox.WRITE_LIMIT)
    need(ticket=body.ticket)
    return api_messenger.store_finish_out(g.site, g.account, sessions.token_hash(body.token), body.ticket)


@router.post("/inquiries/messenger/connection/")
def messenger_connection(request, body: OwnerIn):
    g = _messenger_gate(body, "inq-read", inbox.READ_LIMIT)
    inbox._need_stored()
    return messenger_inbox.connection_out(g.site, g.account)


@router.post("/inquiries/messenger/pages/")
def messenger_pages(request, body: OwnerIn):
    g = _messenger_gate(body, "inq-read", inbox.READ_LIMIT)
    with _passed_on():
        return api_messenger.pages_out(g.site, g.account)


@router.post("/inquiries/messenger/connect/")
def messenger_connect(request, body: PageIn):
    g = _messenger_gate(body, "inq-write", inbox.WRITE_LIMIT)
    need(page_id=body.page_id)
    inbox._need_stored()
    with _passed_on():
        return api_messenger.connect_out(g.site, g.account, body.page_id, comments_on())


@router.post("/inquiries/messenger/disconnect/", response={204: None})
def messenger_disconnect(request, body: OwnerIn):
    g = _messenger_gate(body, "inq-write", inbox.WRITE_LIMIT)
    inbox._need_stored()
    api_messenger.disconnect_out(g.site, g.account)
    return 204, None
