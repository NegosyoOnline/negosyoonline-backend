"""The Subscriber's customer inquiries, under /v1/sites/{site_id}/inquiries/:

    GET    .../conversations/?stored_cursor=&q=&status=&unread=&answered= -> {items, stored_next_cursor, unread_total}
                                                 (`q`: 2 to 80 characters, else 422 `invalid_query`; matches the name,
                                                 contact email or any message text of this site's conversations)
                                                 (`status`: `open` or `closed` keeps only those; missing or empty is all,
                                                 anything else 422 `invalid_status`; `unread_total` is never filtered)
                                                 (`unread`: `1` keeps only unread, `0` only read; missing or empty is all,
                                                 anything else 422 `invalid_unread`; combines with `q` and `status`)
                                                 (`channel`: `sms` keeps only texts, `nosms` every channel but texts; missing or
                                                 empty is all, anything else 422 `invalid_channel`; `unread_total` follows it)
                                                 (`answered`: `answered` or `unanswered` filters, `all` or empty is all, else 422
                                                 `invalid_answered`; every item has `answered`: latest message is the store's and
                                                 not failed or bounced)
    GET    .../unread/?channel=                 -> {count}  (this site's unread conversations; `channel` as above)
    GET    .../conversations/{ref}/             -> the thread, whether a reply may be sent, the replies sent
    POST   .../conversations/{ref}/reply/       {text, idempotency_key} -> {state, error_code, created_at}
                                                 (a Messenger conversation's answer, and reply-image's, also
                                                 carries `message_id`: the stored message's id in the thread, or null)
    GET    .../channels/                        -> {webchat_enabled, email_enabled, paused_until, chat_limit_reached, webchat_available,
                                                 contact_inbox_available}
                                                 (while the Messenger tab is open, switch.messenger_tab_open_for, this answer and
                                                 every `unread/` answer also carry `messenger_available: true`, and `channel`
                                                 also takes `messenger`. This answer then also carries
                                                 `messenger_connection` (`unset`, `active` or `invalid`) and, only for an account
                                                 that may connect a Page while the state is not `active`,
                                                 `messenger_connect_url`; neither for a reviewer's session)
    PUT    .../channels/                        {webchat_enabled?, email_enabled?, paused_until?}  (null clears the pause)
    POST   .../conversations/{ref}/close/       -> {ref, status, unread}
    POST   .../conversations/{ref}/reopen/      -> {ref, status, unread}
    POST   .../conversations/{ref}/read/        -> {ref, status, unread}
    POST   .../bulk-close/                      {refs: 1 to 100 strings} -> {closed, skipped}
                                                 (closes this site's open conversations; a ref that is malformed, missing,
                                                 another site's, a distributor's or already closed is skipped, never an
                                                 error; duplicates count once; an empty or longer list is 422 `invalid`)

The store's quick reply templates for texts (z8uq9mtbu8): GET and POST .../sms/templates/ ({templates, max} and
201 {id, shortcut, message}), PATCH and DELETE .../sms/templates/{id}/ (204). Same gate as the SMS routes. Each is the signed-in
Account's own (private to its owner; a distributor's are under /storefront/v1/member/sms/templates/).

The store bulk text routes are under .../sms/bulk/; Schedule SMS adds .../sms/bulk/scheduled/ (create, list,
get, PATCH, cancel; apps/inquiries/store_bulk_schedule.py).

Every conversation is a stored channel's (website chat, refs `wc_`; the contact form as email,
refs `em_`), read from our own tables. A ref that is not a stored ref is not this site's: 404.
There is no provider connection and no route for one.

Paging. The list carries the newest 30 conversations and `stored_next_cursor` (null when there are
no more). Pass it back as `?stored_cursor=` to get the next page. The cursor is opaque (last
message time and id); a malformed one is 422. Before inquiries.0002 is applied the list is empty.

While INQUIRIES_ENABLED is off, or before the tables exist, every route answers 404, signed in or
not. The site is found in the router's sign-in step through site_for(account, site_id,
template=SANTE), so a missing, removed, foreign or non-Santé site answers 404 before any body is
read; then the Billing-only rule (403 `billing_only`).
"""
import logging
import re
from functools import wraps
from datetime import datetime, timezone as dt_timezone
from types import SimpleNamespace

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.utils import timezone
from django.core.exceptions import RequestDataTooBig, TooManyFilesSent
from django.http import HttpResponse, JsonResponse
from django.http.multipartparser import MultiPartParserError
from ninja import File, Form, Router, Schema
from ninja.files import UploadedFile
from pydantic import ConfigDict

from apps.accounts import reviewer
from apps.accounts.api import signed_in
from apps.common.errors import ApiError, error_body
from apps.common.ids import is_public_id
from apps.common.phones import normalise_ph_mobile
from apps.common.throttle import hit
from apps.inquiries import (
    email_inbox, messenger, messenger_inbox, messenger_store, outcomes, pictures, sms_inbox, sms_templates, store_bulk, store_bulk_schedule, stored,
)
from apps.inquiries.models import InquiryConversation, InquiryMessageImage, InquirySmsSettings
from apps.inquiries.switch import (
    broadcast_ready, contact_inbox_on, email_marketing_ready, inquiries_on, messenger_listed, messenger_on, messenger_tab_open_for,
    picture_on,
    picture_schema_exists, quick_reply_table_exists, sms_ready, store_bulk_ready, stored_tables_exist, tables_exist,
)
from apps.sites import templates
from apps.sites.api import _owner_site
from apps.sites.services import site_for

WRITE_LIMIT, READ_LIMIT, REPLY_LIMIT, WINDOW = 20, 1200, 120, 3600  # per account per hour
PICTURE_LIMIT = 30  # picture uploads per account per hour: one `inq-picture` bucket for every upload route
PICTURE_READ_LIMIT = 1200  # picture reads per account per hour: `inq-picture-read`, so they leave `inq-read` to the Inbox
MAX_REPLY = 2000
REF_RE = re.compile(r"^[A-Za-z0-9_.:-]{3,128}$")
KEY_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


UNREADABLE = "We could not read that upload."


def read_form(request):
    """Parse a multipart body here, so one that cannot be read is a 400 and not a 500."""
    if request.content_type == "multipart/form-data":
        try:
            request.POST  # noqa: B018 - reading it parses the body
        except (MultiPartParserError, TooManyFilesSent, RequestDataTooBig):
            raise ApiError("invalid_request", UNREADABLE, status=400) from None


def readable_form(view):
    """`read_form` for a route whose sign-in is inside the view (the owner routes), for `decorate_view`."""
    @wraps(view)
    def run(request, *args, **kwargs):
        try:
            read_form(request)
        except ApiError as error:
            return JsonResponse(error_body(error.code, error.message), status=error.status)
        return view(request, *args, **kwargs)

    return run


def inquiries_site(request):
    """The router's sign-in step. It finds the site before any body is read."""
    if not inquiries_on() or not tables_exist():
        raise ApiError("not_found", "Not found.", status=404)
    account = signed_in(request)
    if account:
        site_id = request.resolver_match.kwargs["site_id"]
        site_for(account, site_id, template=templates.SANTE)
        request.inquiry_site = _owner_site(request, site_id)
        read_form(request)
    return account


router = Router(tags=["inquiries"], auth=inquiries_site)


class ComposeIn(Schema):
    model_config = ConfigDict(extra="forbid")
    member_id: str | None = None
    contact_id: str | None = None
    prospect_mobile: str | None = None
    mobile: str | None = None
    text: str
    idempotency_key: str


class EmailComposeIn(Schema):
    model_config = ConfigDict(extra="forbid")
    email: str
    subject: str
    text: str
    idempotency_key: str


class EmailSettingsIn(Schema):
    model_config = ConfigDict(extra="forbid")
    from_address: str
    from_name: str = ""
    bcc_sender: bool | None = None


class ReplyIn(Schema):
    model_config = ConfigDict(extra="forbid")
    text: str
    idempotency_key: str


class BulkAudienceIn(Schema):
    model_config = ConfigDict(extra="forbid")
    audience: str | None = None  # no default: a missing audience is refused (400 invalid_audience), never "all"
    groups: list[str] | None = None
    contacts: list[str] | None = None


class BulkTextIn(Schema):
    model_config = ConfigDict(extra="forbid")
    text: str


class BulkTestIn(Schema):
    model_config = ConfigDict(extra="forbid")
    text: str
    idempotency_key: str


class BulkConfirmIn(Schema):
    model_config = ConfigDict(extra="forbid")
    text: str
    audience: str | None = None  # no default: a missing audience is refused (400 invalid_audience), never "all"
    idempotency_key: str
    confirm: bool = False
    expected_count: int | None = None
    groups: list[str] | None = None
    contacts: list[str] | None = None


class BulkScheduleIn(Schema):
    model_config = ConfigDict(extra="forbid")
    text: str
    audience: str | None = None  # no default: a missing audience is refused (400 invalid_audience), never "all"
    scheduled_at: str
    idempotency_key: str
    groups: list[str] | None = None
    contacts: list[str] | None = None


class BulkScheduleEditIn(Schema):
    model_config = ConfigDict(extra="forbid")
    text: str | None = None
    audience: str | None = None
    scheduled_at: str | None = None
    groups: list[str] | None = None
    contacts: list[str] | None = None


class ChannelsIn(Schema):
    model_config = ConfigDict(extra="forbid")
    webchat_enabled: bool | None = None
    email_enabled: bool | None = None
    sms_enabled: bool | None = None
    paused_until: datetime | None = None


BULK_CLOSE_MAX = 100
CONNECT_PATH = "/inbox/settings/"  # the dashboard page that connects a Facebook Page

logger = logging.getLogger(__name__)


class QuickReplyIn(Schema):
    model_config = ConfigDict(extra="forbid")
    shortcut: str | None = None  # checked in sms_templates, so every refusal names its field in plain words
    message: str | None = None


class BulkCloseIn(Schema):
    refs: list[str] | None = None  # a missing list is 422 `invalid` from bulk_close_out, as an empty one


def _invalid(field, message):
    return ApiError("invalid", message, status=422, fields={field: [message]})


def _not_found():
    return ApiError("not_found", "Not found.", status=404)


def _check_ref(ref):
    if not REF_RE.match(ref):
        raise _not_found()


def _stored_on():
    return stored_tables_exist()


def _channel(value, site, messenger_only=False, allow_all=False):
    """`channel` (`sms`, `nosms` or `email`; missing or empty is every channel) -> None or the word, else 422.
    `messenger` is a word too, only while the Messenger tab is open (switch.messenger_tab_open_for). A reviewer's
    session (`messenger_only`) sees Messenger alone: no channel, and `nosms` (the dash Inbox asks for it), are narrowed to "messenger"; `sms` and `email` are a 403.
    `all` is a word only where the caller allows it (`allow_all`: the Santé Dashboard owner routes)."""
    if messenger_only and value in (None, "", "nosms"):
        return "messenger"
    if value in (None, ""):
        return None
    if value == "messenger" and messenger_tab_open_for(site):
        return value
    if value == "all" and allow_all and not messenger_only:
        return value
    if value not in ("sms", "nosms", "email"):
        message = "Channel must be sms, nosms or email."
        raise ApiError("invalid_channel", message, status=422, fields={"channel": [message]})
    if messenger_only:
        raise ApiError("forbidden", "This sign-in cannot do that.", status=403)
    return value


def _messenger_only(request):
    """Whether this signed-in owner request comes from a reviewer's session."""
    return reviewer.is_reviewer_session(request.account_session)


@router.get("/sites/{site_id}/inquiries/conversations/")
def conversations(request, site_id: str, stored_cursor: str | None = None, q: str | None = None,
                  status: str | None = None, unread: str | None = None,
                  answered: str | None = None, channel: str | None = None):
    hit("inq-read", request.account.pk, limit=READ_LIMIT, window=WINDOW)
    return conversations_out(request.inquiry_site, stored_cursor, q, status, unread, answered, channel,
                             messenger_only=_messenger_only(request))


@router.get("/sites/{site_id}/inquiries/unread/")
def unread(request, site_id: str, channel: str | None = None):
    hit("inq-read", request.account.pk, limit=READ_LIMIT, window=WINDOW)
    return unread_out(request.inquiry_site, channel, messenger_only=_messenger_only(request))


@router.get("/sites/{site_id}/inquiries/conversations/{ref}/")
def conversation_thread(request, site_id: str, ref: str):
    hit("inq-read", request.account.pk, limit=READ_LIMIT, window=WINDOW)
    return thread_out(request.inquiry_site, ref, reviewer_session=_messenger_only(request))


@router.post("/sites/{site_id}/inquiries/conversations/{ref}/reply-image/")
def conversation_reply_image(request, site_id: str, ref: str, idempotency_key: Form[str] = "",
                             image: File[UploadedFile] = None):
    hit("inq-reply", request.account.pk, limit=REPLY_LIMIT, window=WINDOW)
    hit("inq-picture", request.account.pk, limit=PICTURE_LIMIT, window=WINDOW)
    return reply_image_out(request.inquiry_site, request.account, ref, image, idempotency_key)


@router.get("/sites/{site_id}/inquiries/messenger/images/{image_id}/")
def messenger_image(request, site_id: str, image_id: str):
    hit("inq-picture-read", request.account.pk, limit=PICTURE_READ_LIMIT, window=WINDOW)
    return image_out(request.inquiry_site, image_id)


@router.post("/sites/{site_id}/inquiries/conversations/{ref}/reply/")
def conversation_reply(request, site_id: str, ref: str, payload: ReplyIn):
    hit("inq-reply", request.account.pk, limit=REPLY_LIMIT, window=WINDOW)
    return reply_out(request.inquiry_site, request.account, ref, payload.text, payload.idempotency_key)


# The work of each working route, shared with the owner's Santé Dashboard (apps/members/api_owner_inbox.py).
# The throttle and the sign-in step stay with each router.

def _contact_filters(contact_mobile, contact_email):
    """The owner Prospects drawer's exact-match filters: a Philippine mobile (+639..., 09... or 9...) and an email."""
    mobile = email = None
    if contact_mobile not in (None, ""):
        try:
            mobile = normalise_ph_mobile(contact_mobile)
        except ValueError:
            raise _invalid("contact_mobile", "Enter a valid Philippine mobile number.") from None
    if contact_email not in (None, ""):
        email = str(contact_email).strip().lower()
        try:
            validate_email(email)
        except ValidationError:
            raise _invalid("contact_email", "Enter a valid email address.") from None
    return mobile, email


def conversations_out(site, stored_cursor, q, status, unread, answered, channel, contact_mobile=None, contact_email=None,
                      messenger_only=False, allow_all=False):
    if stored_cursor and not stored.STORED_CURSOR_RE.match(stored_cursor):
        raise _invalid("stored_cursor", "That cursor does not look right.")
    query = None
    if q is not None:
        query = stored.valid_query(q)
        if query is None:
            message = f"Search needs {stored.SEARCH_MIN} to {stored.SEARCH_MAX} characters."
            raise ApiError("invalid_query", message, status=422, fields={"q": [message]})
    if status not in (None, "", "open", "closed"):
        message = "Status must be open or closed."
        raise ApiError("invalid_status", message, status=422, fields={"status": [message]})
    if unread not in (None, "", "1", "0"):
        message = "Unread must be 1 or 0."
        raise ApiError("invalid_unread", message, status=422, fields={"unread": [message]})
    if answered not in (None, "", "all", "answered", "unanswered"):
        message = "Answered must be all, answered or unanswered."
        raise ApiError("invalid_answered", message, status=422, fields={"answered": [message]})
    channel = _channel(channel, site, messenger_only, allow_all)
    mobile, email = _contact_filters(contact_mobile, contact_email)
    if not _stored_on():
        return {"items": [], "stored_next_cursor": None, "unread_total": 0}
    items, next_cursor = stored.list_items(site, after=stored_cursor or None, query=query, status=status or None,
                                           unread=None if not unread else unread == "1",
                                           answered=None if answered in (None, "", "all") else answered == "answered",
                                           channel=channel, contact_mobile=mobile, contact_email=email)
    return {"items": items, "stored_next_cursor": next_cursor,
            "unread_total": stored.unread_count(site, channel=channel)}


def unread_out(site, channel, messenger_only=False, allow_all=False):
    channel = _channel(channel, site, messenger_only, allow_all)
    return _with_tab({"count": stored.unread_count(site, channel=channel) if _stored_on() else 0}, site)


def _with_tab(data, site):
    """`messenger_available` is there only while the Messenger tab is open; otherwise the answer has no such key."""
    if messenger_tab_open_for(site):
        data["messenger_available"] = True
    return data


def thread_out(site, ref, reviewer_session=False):
    _check_ref(ref)
    data = stored.thread(site, ref) if stored.is_stored_ref(ref) and _stored_on() else None
    if data is None:
        raise _not_found()
    if data["channel"] == InquiryConversation.MESSENGER:
        data["messenger_image_available"] = bool(picture_on() and picture_schema_exists() and not reviewer_session)
    return data


def reply_image_out(site, account, ref, upload, idempotency_key):
    _check_ref(ref)
    # The conversation first: another store's ref is a 404 whatever the switch says.
    if not stored.is_stored_ref(ref) or not _stored_on() or stored.find(site, ref) is None:
        raise _not_found()
    if not (picture_on() and picture_schema_exists()):
        raise ApiError("pictures_off", "Sending pictures is turned off.", status=409)
    if not KEY_RE.match(idempotency_key or ""):
        raise _invalid("idempotency_key", "That key does not look right.")
    return _reply_answer(*stored.reply_picture(site, account, ref, upload, idempotency_key))


def image_out(site, image_id):
    """The bytes of one of this store's pictures. Never its storage key or a link."""
    if not _stored_on() or not picture_schema_exists():
        raise _not_found()
    if not is_public_id(image_id, "imi"):  # before the database sees it
        raise _not_found()
    row = InquiryMessageImage.objects.filter(site=site, public_id=image_id).first()
    if row is None:
        raise _not_found()
    try:
        content = pictures.read(row)
    except Exception:  # noqa: BLE001 - the store's own error is logged there, without the key
        raise pictures.unavailable("We could not load the picture. Try again.") from None
    response = HttpResponse(content, content_type=row.content_type)
    response["Cache-Control"] = "no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


def reply_out(site, account, ref, text, idempotency_key):
    _check_ref(ref)
    text = text.strip()
    if not text:
        raise _invalid("text", "Write a reply first.")
    limit = MAX_REPLY
    if ref.startswith(InquiryConversation.REF_PREFIX[InquiryConversation.MESSENGER]):
        limit = messenger.MAX_TEXT
    if len(text) > limit:
        raise _invalid("text", f"A reply is at most {limit} characters.")
    if not KEY_RE.match(idempotency_key):
        raise _invalid("idempotency_key", "That key does not look right.")
    if not stored.is_stored_ref(ref) or not _stored_on():
        raise _not_found()
    return _reply_answer(*stored.reply(site, account, ref, text, idempotency_key))


def _reply_answer(code, data):
    if code == stored.CLOSED_CODE:
        raise ApiError("closed", "This conversation is closed. Reopen it to reply.", status=409)
    if code == "idempotency_conflict":
        raise ApiError("conflict", "That key was already used for another conversation.", status=409)
    if code != outcomes.OK:
        raise _not_found()
    return data


# -- text (SMS) conversations with the store's members ------------------------------------------

def _need_sms():
    if not sms_ready() or not _stored_on():
        raise _not_found()


@router.post("/sites/{site_id}/inquiries/sms/compose/")
def sms_compose(request, site_id: str, payload: ComposeIn):
    hit("inq-reply", request.account.pk, limit=REPLY_LIMIT, window=WINDOW)
    return sms_compose_out(request.inquiry_site, request.account, payload)


def sms_compose_out(site, account, payload):
    """`payload` has member_id, contact_id, prospect_mobile, mobile, text, idempotency_key (ComposeIn, or the owner's copy of it)."""
    _need_sms()
    if not KEY_RE.match(payload.idempotency_key):
        raise _invalid("idempotency_key", "That key does not look right.")
    prospect_mobile = getattr(payload, "prospect_mobile", None)
    mobile = getattr(payload, "mobile", None)
    if sum(v is not None for v in (payload.member_id, payload.contact_id, prospect_mobile, mobile)) != 1:
        raise _invalid("member_id", "Send one of member_id, contact_id, prospect_mobile or mobile.")
    if mobile is not None:
        try:
            number = normalise_ph_mobile(mobile)
        except ValueError:
            raise _invalid("mobile", "Enter a valid Philippine mobile number.")
        if number.startswith("+63900"):
            raise _invalid("mobile", "Enter a valid Philippine mobile number.")
        code, data = sms_inbox.compose_number(site, account, number, payload.text, payload.idempotency_key)
    elif prospect_mobile is not None:
        code, data = sms_inbox.compose_prospect(site, account, prospect_mobile, payload.text, payload.idempotency_key)
    elif payload.contact_id is not None:
        code, data = sms_inbox.compose_contact(site, account, payload.contact_id, payload.text, payload.idempotency_key)
    else:
        if not REF_RE.match(payload.member_id):
            raise _not_found()
        code, data = sms_inbox.compose(site, account, payload.member_id, payload.text, payload.idempotency_key)
    if code == "idempotency_conflict":
        raise ApiError("conflict", "That key was already used for another conversation.", status=409)
    if code != outcomes.OK:
        raise _not_found()
    return data


@router.get("/sites/{site_id}/inquiries/sms/status/")
def sms_status(request, site_id: str):
    hit("inq-read", request.account.pk, limit=READ_LIMIT, window=WINDOW)
    return sms_status_out(request.inquiry_site)


def sms_status_out(site):
    _need_sms()
    return sms_inbox.status(site)


# -- quick reply templates for texts (z8uq9mtbu8): per store, owner-managed -------------------

@router.get("/sites/{site_id}/inquiries/sms/templates/")
def sms_templates_list(request, site_id: str):
    hit("inq-read", request.account.pk, limit=READ_LIMIT, window=WINDOW)
    return sms_templates_list_out(request.inquiry_site, request.account)


def _need_templates():
    """The quick replies serve text and Messenger conversations: either one being on opens them."""
    if not (_stored_on() and (sms_ready() or messenger_on())) or not quick_reply_table_exists():
        raise _not_found()


def sms_templates_list_out(site, owner):
    _need_templates()
    return sms_templates.list_out(site, owner)


@router.post("/sites/{site_id}/inquiries/sms/templates/", response={201: dict})
def sms_templates_create(request, site_id: str, payload: QuickReplyIn):
    hit("inq-write", request.account.pk, limit=WRITE_LIMIT, window=WINDOW)
    return 201, sms_templates_create_out(request.inquiry_site, request.account, payload.shortcut, payload.message)


def sms_templates_create_out(site, account, shortcut, message, via=""):
    _need_templates()
    return sms_templates.create(site, account, shortcut, message, via=via)


@router.patch("/sites/{site_id}/inquiries/sms/templates/{template_id}/")
def sms_templates_edit(request, site_id: str, template_id: str, payload: QuickReplyIn):
    hit("inq-write", request.account.pk, limit=WRITE_LIMIT, window=WINDOW)
    return sms_templates_edit_out(request.inquiry_site, request.account, template_id, payload.model_dump(exclude_unset=True))


def sms_templates_edit_out(site, account, template_id, data, via=""):
    _need_templates()
    return sms_templates.update(site, account, template_id, data, via=via)


@router.delete("/sites/{site_id}/inquiries/sms/templates/{template_id}/", response={204: None})
def sms_templates_delete(request, site_id: str, template_id: str):
    hit("inq-write", request.account.pk, limit=WRITE_LIMIT, window=WINDOW)
    sms_templates_delete_out(request.inquiry_site, request.account, template_id)
    return 204, None


def sms_templates_delete_out(site, account, template_id, via=""):
    _need_templates()
    sms_templates.delete(site, account, template_id, via=via)


# -- bulk text to the store's own members (STORE-BULK) ------------------------------------------

def _need_bulk():
    if not store_bulk_ready() or not _stored_on():
        raise _not_found()


def _bulk_key(value):
    if not KEY_RE.match(value):
        raise _invalid("idempotency_key", "That key does not look right.")
    return value


@router.get("/sites/{site_id}/inquiries/sms/bulk/status/")
def bulk_status(request, site_id: str):
    hit("inq-read", request.account.pk, limit=READ_LIMIT, window=WINDOW)
    return bulk_status_out(request.inquiry_site)


def bulk_status_out(site):
    _need_bulk()
    return store_bulk.status(site)


@router.post("/sites/{site_id}/inquiries/sms/bulk/audience/")
def bulk_audience(request, site_id: str, payload: BulkAudienceIn):
    hit("inq-read", request.account.pk, limit=READ_LIMIT, window=WINDOW)
    return bulk_audience_out(request.inquiry_site, request.account, payload.audience, payload.groups, payload.contacts)


def bulk_audience_out(site, account, audience, groups, contacts):
    _need_bulk()
    return store_bulk.audience(site, audience, account, {"groups": groups, "contacts": contacts})


@router.post("/sites/{site_id}/inquiries/sms/bulk/preview/")
def bulk_preview(request, site_id: str, payload: BulkTextIn):
    hit("inq-read", request.account.pk, limit=READ_LIMIT, window=WINDOW)
    return bulk_preview_out(request.inquiry_site, payload.text)


def bulk_preview_out(site, text):
    _need_bulk()
    return store_bulk.preview(site, text)


@router.post("/sites/{site_id}/inquiries/sms/bulk/test/")
def bulk_test(request, site_id: str, payload: BulkTestIn):
    hit("inq-reply", request.account.pk, limit=REPLY_LIMIT, window=WINDOW)
    return bulk_test_out(request.inquiry_site, request.account, payload.text, payload.idempotency_key)


def bulk_test_out(site, account, text, idempotency_key):
    _need_bulk()
    return store_bulk.test_send(site, account, text, _bulk_key(idempotency_key))


@router.post("/sites/{site_id}/inquiries/sms/bulk/batches/", response={200: dict, 201: dict})
def bulk_confirm(request, site_id: str, payload: BulkConfirmIn):
    hit("inq-reply", request.account.pk, limit=REPLY_LIMIT, window=WINDOW)
    return bulk_confirm_out(request.inquiry_site, request.account, payload.model_dump())


def bulk_confirm_out(site, account, data, via=""):
    """`data`: the BulkConfirmIn fields. `via` is the Santé Dashboard's audit label (the dash passes none)."""
    _need_bulk()
    data = dict(data)
    data["idempotency_key"] = _bulk_key(data["idempotency_key"])
    expected = data.get("expected_count")
    if expected is not None and expected < 0:
        raise _invalid("expected_count", "That count does not look right.")
    batch, created = store_bulk.confirm(site, account, data, via=via)
    return (201 if created else 200), batch


@router.get("/sites/{site_id}/inquiries/sms/bulk/batches/")
def bulk_batches(request, site_id: str, cursor: str | None = None, limit: int | None = None):
    hit("inq-read", request.account.pk, limit=READ_LIMIT, window=WINDOW)
    return bulk_batches_out(request.inquiry_site, cursor, limit)


def bulk_batches_out(site, cursor, limit):
    _need_bulk()
    items, following = store_bulk.list_batches(site, cursor=cursor or "", limit=limit)
    return {"items": items, "next_cursor": following}


@router.get("/sites/{site_id}/inquiries/sms/bulk/batches/{batch_id}/")
def bulk_batch(request, site_id: str, batch_id: str, cursor: str | None = None, limit: int | None = None):
    hit("inq-read", request.account.pk, limit=READ_LIMIT, window=WINDOW)
    return bulk_batch_out(request.inquiry_site, batch_id, cursor, limit)


def bulk_batch_out(site, batch_id, cursor, limit):
    _need_bulk()
    return store_bulk.open_batch(site, batch_id, cursor=cursor or "", limit=limit)


@router.post("/sites/{site_id}/inquiries/sms/bulk/batches/{batch_id}/stop/")
def bulk_stop(request, site_id: str, batch_id: str):
    hit("inq-reply", request.account.pk, limit=REPLY_LIMIT, window=WINDOW)
    return bulk_stop_out(request.inquiry_site, request.account, batch_id)


def bulk_stop_out(site, account, batch_id, via=""):
    _need_bulk()
    return store_bulk.stop(site, account, batch_id, via=via)


@router.post("/sites/{site_id}/inquiries/sms/bulk/batches/{batch_id}/continue/")
def bulk_continue(request, site_id: str, batch_id: str):
    hit("inq-reply", request.account.pk, limit=REPLY_LIMIT, window=WINDOW)
    return bulk_continue_out(request.inquiry_site, request.account, batch_id)


def bulk_continue_out(site, account, batch_id, via=""):
    _need_bulk()
    return store_bulk.continue_batch(site, account, batch_id, via=via)


# -- scheduled bulk text (Schedule SMS; apps/inquiries/store_bulk_schedule.py) ----------------

@router.post("/sites/{site_id}/inquiries/sms/bulk/scheduled/", response={200: dict, 201: dict})
def bulk_schedule(request, site_id: str, payload: BulkScheduleIn):
    hit("inq-reply", request.account.pk, limit=REPLY_LIMIT, window=WINDOW)
    return bulk_schedule_out(request.inquiry_site, request.account, payload.model_dump())


def bulk_schedule_out(site, account, data, via=""):
    _need_bulk()
    data = dict(data)
    data["idempotency_key"] = _bulk_key(data["idempotency_key"])
    batch, created = store_bulk_schedule.create(site, account, data, via=via)
    return (201 if created else 200), batch


@router.get("/sites/{site_id}/inquiries/sms/bulk/scheduled/")
def bulk_scheduled(request, site_id: str, cursor: str | None = None, limit: int | None = None):
    hit("inq-read", request.account.pk, limit=READ_LIMIT, window=WINDOW)
    return bulk_scheduled_out(request.inquiry_site, cursor, limit)


def bulk_scheduled_out(site, cursor, limit):
    _need_bulk()
    items, following = store_bulk_schedule.list_scheduled(site, cursor=cursor or "", limit=limit)
    return {"items": items, "next_cursor": following}


@router.get("/sites/{site_id}/inquiries/sms/bulk/scheduled/{batch_id}/")
def bulk_scheduled_one(request, site_id: str, batch_id: str):
    hit("inq-read", request.account.pk, limit=READ_LIMIT, window=WINDOW)
    return bulk_scheduled_one_out(request.inquiry_site, batch_id)


def bulk_scheduled_one_out(site, batch_id):
    _need_bulk()
    return store_bulk_schedule.get(site, batch_id)


@router.patch("/sites/{site_id}/inquiries/sms/bulk/scheduled/{batch_id}/")
def bulk_schedule_edit(request, site_id: str, batch_id: str, payload: BulkScheduleEditIn):
    hit("inq-reply", request.account.pk, limit=REPLY_LIMIT, window=WINDOW)
    return bulk_schedule_edit_out(request.inquiry_site, request.account, batch_id, payload.model_dump(exclude_unset=True))


def bulk_schedule_edit_out(site, account, batch_id, data, via=""):
    """`data`: only the fields the caller sent; null text, audience or scheduled_at counts as not sent."""
    _need_bulk()
    data = {k: v for k, v in data.items() if not (v is None and k in ("text", "audience", "scheduled_at"))}
    return store_bulk_schedule.edit(site, account, batch_id, data, via=via)


@router.post("/sites/{site_id}/inquiries/sms/bulk/scheduled/{batch_id}/cancel/")
def bulk_schedule_cancel(request, site_id: str, batch_id: str):
    hit("inq-reply", request.account.pk, limit=REPLY_LIMIT, window=WINDOW)
    return bulk_schedule_cancel_out(request.inquiry_site, request.account, batch_id)


def bulk_schedule_cancel_out(site, account, batch_id, via=""):
    _need_bulk()
    return store_bulk_schedule.cancel(site, account, batch_id, via=via)


# -- Email Marketing inbox (z8uq9mrxeg): a new email to a member, and the switch's status ------------

def _need_email():
    if not email_marketing_ready():
        raise _not_found()


@router.get("/sites/{site_id}/inquiries/email/status/")
def email_status(request, site_id: str):
    hit("inq-read", request.account.pk, limit=READ_LIMIT, window=WINDOW)
    return email_status_out(request.inquiry_site)


def email_status_out(site):
    _need_email()
    return email_inbox.status(site)


@router.get("/sites/{site_id}/inquiries/email/settings/")
def email_settings(request, site_id: str):
    hit("inq-read", request.account.pk, limit=READ_LIMIT, window=WINDOW)
    return email_settings_out(request.inquiry_site)


def email_settings_out(site):
    _need_email()
    return email_inbox.settings_out(site)


@router.put("/sites/{site_id}/inquiries/email/settings/")
def email_settings_update(request, site_id: str, payload: EmailSettingsIn):
    hit("inq-write", request.account.pk, limit=WRITE_LIMIT, window=WINDOW)
    return email_settings_update_out(request.inquiry_site, payload)


def email_settings_update_out(site, payload):
    _need_email()
    return email_inbox.update_settings(site, payload.from_address, payload.from_name, payload.bcc_sender)


@router.post("/sites/{site_id}/inquiries/email/compose/")
def email_compose(request, site_id: str, payload: EmailComposeIn):
    hit("inq-reply", request.account.pk, limit=REPLY_LIMIT, window=WINDOW)
    return email_compose_out(request.inquiry_site, request.account, payload)


def email_compose_out(site, account, payload):
    """`payload` has email, subject, text, idempotency_key (EmailComposeIn, or the owner's copy of it)."""
    _need_email()
    if not KEY_RE.match(payload.idempotency_key or ""):
        raise _invalid("idempotency_key", "That key does not look right.")
    code, data = email_inbox.compose(
        site, account, payload.email, payload.subject, payload.text, payload.idempotency_key)
    if code == "idempotency_conflict":
        raise ApiError("conflict", "That key was already used for another conversation.", status=409)
    if code != outcomes.OK:
        raise _not_found()
    return data


# -- settings, close and reopen, read -----------------------------------------

def _channels_out(site):
    return {**stored.settings_out(stored.channel_settings(site)), "webchat_available": bool(settings.INQUIRY_WEBCHAT_ENABLED),
            "contact_inbox_available": contact_inbox_on(),
            "sms_available": sms_ready(), "sms_enabled": bool(sms_ready() and sms_inbox.enabled(site))}


def _need_stored():
    if not _stored_on():
        raise _not_found()


@router.get("/sites/{site_id}/inquiries/channels/")
def channels_detail(request, site_id: str):
    hit("inq-read", request.account.pk, limit=READ_LIMIT, window=WINDOW)
    return channels_read(request.inquiry_site, request.account, reviewer_session=_messenger_only(request))


def channels_read(site, account, reviewer_session=False, in_store=False):
    """The channels answer for `account`: the signed-in one on the dash, the store's own on the Santé Dashboard
    (`in_store`)."""
    _need_stored()
    data = _with_tab(_channels_out(site), site)
    if broadcast_ready() and messenger_listed(site) and not reviewer_session:
        data["messenger_broadcast_available"] = True
    if messenger_tab_open_for(site) and not reviewer_session:
        data.update(_messenger_state(site, account, in_store))
    return data


def _messenger_state(site, account, in_store=False):
    """`messenger_connection` and, for an account that may connect while it is not active, `messenger_connect_url`,
    or in its place `messenger_connect_here: true` on the store dashboard of a store listed for connecting there
    (messenger_store) that has a usable address.
    Neither when a read fails: the channels answer is given without them."""
    try:
        with transaction.atomic():  # a failed query must not spoil the request's transaction
            status = messenger_inbox.status_of(messenger_inbox.connection_of(site))
            out = {"messenger_connection": status}
            base = (settings.DASHBOARD_URL or "").strip().rstrip("/")
            if status != "active":
                here = in_store and messenger_store.open_for(site) and messenger_store.return_url(site) is not None
                if (here or base) and _may_connect(site, account):
                    if here:
                        out["messenger_connect_here"] = True
                    else:  # without `site` the dash picks the oldest
                        out["messenger_connect_url"] = f"{base}{CONNECT_PATH}?site={site.public_id}"
    except Exception as error:  # noqa: BLE001 - only the class name, never the values
        logger.warning("Messenger state unavailable (%s)", type(error).__name__)
        return {}
    return out


def _may_connect(site, account):
    """The checks of the dash connect route (api_messenger.messenger_site) on this account and store: Messenger
    configured, the account open (no session is found for a closed one), its own Santé site, not Billing-only."""
    if not messenger.configured() or account.closed_at is not None:
        return False
    try:
        site_for(account, site.public_id, template=templates.SANTE)
        _owner_site(SimpleNamespace(account=account), site.public_id)
    except ApiError:
        return False
    return True


@router.put("/sites/{site_id}/inquiries/channels/")
def channels_update(request, site_id: str, payload: ChannelsIn):
    hit("inq-write", request.account.pk, limit=WRITE_LIMIT, window=WINDOW)
    return channels_update_out(request.inquiry_site, payload)


def channels_update_out(site, payload):
    """The channel switches, one call for the dash PUT and the owner's Santé Dashboard route."""
    _need_stored()
    if payload.sms_enabled is not None and not sms_ready():
        raise _not_found()  # the text switch is off, or its tables are not there yet
    set_pause = "paused_until" in payload.model_fields_set
    until = payload.paused_until
    if until is not None:
        until = until if until.tzinfo else until.replace(tzinfo=dt_timezone.utc)
        now = timezone.now()
        if until <= now or until > now + stored.MAX_PAUSE:
            raise _invalid("paused_until", "Pick a time in the future, within 90 days.")
    stored.update_settings(
        site, webchat_enabled=payload.webchat_enabled, email_enabled=payload.email_enabled,
        paused_until=until, set_pause=set_pause,
    )
    if payload.sms_enabled is not None:
        InquirySmsSettings.objects.update_or_create(site=site, defaults={"enabled": payload.sms_enabled})
    return _channels_out(site)


def _stored_change(code, data):
    if code == outcomes.NOT_FOUND:
        raise _not_found()
    if code == stored.CONFLICT_CODE:
        raise ApiError("conflict", "That visitor already has another open conversation.", status=409)
    return data


@router.post("/sites/{site_id}/inquiries/conversations/{ref}/close/")
def conversation_close(request, site_id: str, ref: str):
    hit("inq-status", request.account.pk, limit=REPLY_LIMIT, window=WINDOW)
    return status_out(request.inquiry_site, ref, "closed")


@router.post("/sites/{site_id}/inquiries/bulk-close/")
def conversations_bulk_close(request, site_id: str, payload: BulkCloseIn):
    hit("inq-status", request.account.pk, limit=REPLY_LIMIT, window=WINDOW)
    return bulk_close_out(request.inquiry_site, payload.refs)


@router.post("/sites/{site_id}/inquiries/conversations/{ref}/reopen/")
def conversation_reopen(request, site_id: str, ref: str):
    hit("inq-status", request.account.pk, limit=REPLY_LIMIT, window=WINDOW)
    return status_out(request.inquiry_site, ref, "open")


@router.post("/sites/{site_id}/inquiries/conversations/{ref}/read/")
def conversation_read(request, site_id: str, ref: str):
    hit("inq-mark", request.account.pk, limit=READ_LIMIT, window=WINDOW)
    return read_out(request.inquiry_site, ref)


def bulk_close_out(site, refs):
    """Close many conversations in one call, for the dash route and the owner's Santé Dashboard route.
    Each close is stored.set_status, so the live status event is the single close's. A ref that cannot be
    closed here (malformed, not a stored ref, not this site's, a distributor's, already closed, or any
    refusal) is skipped, never a 404."""
    if not refs or len(refs) > BULK_CLOSE_MAX:
        raise _invalid("refs", f"Pick 1 to {BULK_CLOSE_MAX} conversations.")
    _need_stored()
    closed = skipped = 0
    for ref in dict.fromkeys(refs):
        conversation = stored.find(site, ref) if REF_RE.match(ref) else None
        if conversation is None or conversation.status == "closed":
            skipped += 1
            continue
        code, _ = stored.set_status(site, ref, "closed")
        if code == outcomes.OK:
            closed += 1
        else:
            skipped += 1
    return {"closed": closed, "skipped": skipped}


def status_out(site, ref, to):
    _check_ref(ref)
    _need_stored()
    return _stored_change(*stored.set_status(site, ref, to))


def read_out(site, ref):
    _check_ref(ref)
    _need_stored()
    return _stored_change(*stored.mark_read(site, ref))
