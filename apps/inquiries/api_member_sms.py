"""A distributor member's SMS Marketing (DISTRIBUTOR-SMS, ClickUp z8uq9mn1r8), added to the storefront
surface under /storefront/v1/member/sms/ (apps/storefront/api.py mounts this router under /member/).

Every route is POST, server-to-server like the other member routes: the body carries `{host, token}` (the
member's session token) and may carry `visitor_ip`; unknown keys are refused (422). Order of the gates:
the storefronts server's credential, a served Santé host (404 `not_found`), DISTRIBUTOR_SMS_ENABLED (404
`not_found` while off), a live member session of that host's site (401 `member_session_invalid`), then
`is_distributor(member)` (403 `forbidden`; the backend enforces it, not only the UI). A member of type
`member` gets 403 on every route. Rows are read and written under the session's own member only: another
distributor's, the store's or HQ's id answers the same 404 as a missing one.

    status/                                  -> status (line_ready, you/site room today, window, active_batch, unread_total)
    contacts/                                {q?, group?, cursor?, limit?} -> {results, next, count}
    contacts/create/                         {first_name, last_name?, mobile, groups?} -> 201 row
    contacts/upload/check/                   {text, group?} -> {new, already, refused: [{line, reason}]}
    contacts/upload/save/                    {text, group?, expected_new} -> 201 counts
    contacts/{id}/                           -> the row with its full `mobile`
    contacts/{id}/update/                    {first_name?, last_name?, mobile?, groups?} -> row
    contacts/{id}/delete/                    -> {deleted: true}
    groups/                                  -> {groups: [{id, name, count}]}
    groups/create/                           {name} -> 201 group
    groups/{id}/update/                      {name} -> group
    groups/{id}/delete/                      -> {deleted: true}  (the contacts stay)
    compose/                                 {contact_id, text, idempotency_key} -> {ref, new_conversation, state, error_code, created_at, message?}
    conversations/                           {q?, unread?, cursor?} -> {items, next_cursor, unread_total}
    conversations/{ref}/                     -> the thread
    conversations/{ref}/reply/               {text, idempotency_key} -> {state, error_code, created_at, message?}
    conversations/{ref}/read/                -> {ref, unread: false}
    bulk/audience/                           {audience, groups?, contacts?} -> {audience, total_members, will_send, left_out}
    bulk/preview/                            {text} -> {text, length, max_length, remaining}
    bulk/test/                               {text, idempotency_key} -> {state, ...} (to their own verified mobile)
    bulk/batches/create/                     {text, audience, groups?, contacts?, idempotency_key, confirm, expected_count?} -> 201 or 200 batch
    bulk/batches/                            {cursor?, limit?} -> {items, next_cursor}
    bulk/batches/{id}/                       {cursor?, limit?} -> the batch with its recipients
    bulk/batches/{id}/stop/                  -> the batch
    bulk/scheduled/create/                   {text, audience, scheduled_at, idempotency_key, groups?, contacts?} -> 201 or 200 batch
    bulk/scheduled/                          {cursor?, limit?} -> {items, next_cursor}
    bulk/scheduled/{id}/                     -> the scheduled batch
    bulk/scheduled/{id}/update/              {text?, audience?, scheduled_at?, groups?, contacts?} -> the batch
    bulk/scheduled/{id}/cancel/              -> the batch

Refusals: 409 `distributor_limit` (their own daily share, default 200, compose + bulk), 409 `bulk_limit`
(the site's day, 2,000), 409 `no_line`/`sms_off`/`replies_off`/`site_held` (the site's line is not ready),
409 `opted_out`, 409 `batch_running`, 409 `empty_audience`, 422 `invalid` with `fields` for a text over 160 characters,
with a link or a non-plain character. Static paths come before the {id} paths so "create" is never read as an id.
"""
from ninja import Router, Schema
from pydantic import ConfigDict

from apps.common.errors import ApiError
from apps.common.masking import mask_mobile
from apps.common.throttle import hit
from apps.inbox import contacts
from apps.inquiries import (
    distributor_sms,
    outcomes,
    store_bulk,
    store_bulk_schedule,
    stored,
)
from apps.inquiries.api_owner import KEY_RE, REF_RE
from apps.inquiries.switch import (
    distributor_sms_on,
    store_bulk_ready,
    stored_tables_exist,
)
from apps.members.api import _session, _site
from apps.members.types import is_distributor, refuse_affiliate

router = Router(tags=["member-sms"])

READ_LIMIT, WRITE_LIMIT, SEND_LIMIT, WINDOW = 1200, 300, 300, 3600  # per member per hour


class SessionIn(Schema):
    model_config = ConfigDict(extra="forbid")
    host: str = ""
    token: str = ""
    visitor_ip: str = ""


def _not_found():
    return ApiError("not_found", "Not found.", status=404)


def _invalid(field, message):
    return ApiError("invalid", message, status=422, fields={field: [message]})


def _gate(body, kind="read"):
    """(site, member) for a signed-in distributor while the switch is on; else the gate's refusal."""
    site = _site(body.host)
    if not distributor_sms_on():
        raise _not_found()
    member = refuse_affiliate(_session(site, body.token).member)
    if not is_distributor(member):
        raise ApiError("forbidden", "SMS Marketing is for distributors.", status=403)
    limit = {"read": READ_LIMIT, "write": WRITE_LIMIT, "send": SEND_LIMIT}[kind]
    hit(f"dist-sms-{kind}", member.pk, limit=limit, window=WINDOW)
    return site, member


def _scope(member):
    scope = contacts.member_scope(member)
    if scope is None:  # the contact tables are not there
        raise _not_found()
    return scope


def _need_bulk():
    if not store_bulk_ready() or not stored_tables_exist():
        raise _not_found()


def _key(value):
    if not isinstance(value, str) or not KEY_RE.match(value):
        raise _invalid("idempotency_key", "That key does not look right.")
    return value


def _list_row(row):
    row = dict(row)
    row["mobile_masked"] = row.pop("mobile")
    return row


# -- status ---------------------------------------------------------------------------------

@router.post("/sms/status/")
def sms_status(request, body: SessionIn):
    _, member = _gate(body)
    return distributor_sms.status(member)


# -- contacts and groups (static paths first) -----------------------------------------------

class ContactIn(SessionIn):
    first_name: str = ""  # a missing value is the service's 400, after the gates
    last_name: str | None = None
    mobile: str = ""
    groups: list[str] | None = None


class ContactPatch(SessionIn):
    first_name: str | None = None
    last_name: str | None = None
    mobile: str | None = None
    groups: list[str] | None = None


class GroupIn(SessionIn):
    name: str = ""


class UploadIn(SessionIn):
    text: str = ""
    group: str | None = None


class UploadSave(UploadIn):
    expected_new: int = -1


class ListIn(SessionIn):
    q: str | None = None
    group: str | None = None
    cursor: str | None = None
    limit: int | None = None


_ENVELOPE = {"host", "token", "visitor_ip"}


@router.post("/sms/contacts/", response=dict)
def contacts_list(request, body: ListIn):
    _, member = _gate(body)
    rows, following, total = contacts.list_contacts_by_name(
        _scope(member), group=body.group or None, query=body.q, cursor=body.cursor or "", limit=body.limit,
    )
    return {"results": [_list_row(row) for row in rows], "next": following, "count": total}


@router.post("/sms/contacts/create/", response={201: dict})
def contacts_create(request, body: ContactIn):
    _, member = _gate(body, "write")
    row = contacts.add_contact(_scope(member), body.model_dump(exclude=_ENVELOPE))
    return 201, _list_row(row)


@router.post("/sms/contacts/upload/check/", response=dict)
def contacts_upload_check(request, body: UploadIn):
    _, member = _gate(body, "write")
    answer = contacts.check_upload(_scope(member), body.text, body.group)
    return {"new": answer["new"], "already": answer["existing"], "refused": answer["refused"]}


@router.post("/sms/contacts/upload/save/", response={201: dict})
def contacts_upload_save(request, body: UploadSave):
    _, member = _gate(body, "write")
    return 201, contacts.save_upload(_scope(member), body.text, body.group, body.expected_new)


@router.post("/sms/contacts/{contact_id}/", response=dict)
def contacts_get(request, contact_id: str, body: SessionIn):
    _, member = _gate(body)
    row = contacts.open_contact(_scope(member), contact_id)
    if row is None:
        raise _not_found()
    return {**row, "mobile_masked": mask_mobile(row["mobile"])}


@router.post("/sms/contacts/{contact_id}/update/", response=dict)
def contacts_update(request, contact_id: str, body: ContactPatch):
    _, member = _gate(body, "write")
    data = body.model_dump(exclude=_ENVELOPE, exclude_unset=True)
    for name in ("first_name", "mobile"):
        if name in data and data[name] is None:
            raise ApiError(
                "invalid_request", "Some values are missing or invalid.", fields={name: ["Enter a value."]},
            )
    if "last_name" in data and data["last_name"] is None:
        data["last_name"] = ""
    row = contacts.edit_contact(_scope(member), contact_id, data, partial=True, require_first_on_edit=True)
    if row is None:
        raise _not_found()
    return _list_row(row)


@router.post("/sms/contacts/{contact_id}/delete/", response=dict)
def contacts_delete(request, contact_id: str, body: SessionIn):
    _, member = _gate(body, "write")
    if contacts.delete_contact(_scope(member), contact_id) is None:
        raise _not_found()
    return {"deleted": True}


@router.post("/sms/groups/", response=dict)
def groups_list(request, body: SessionIn):
    _, member = _gate(body)
    return {"groups": contacts.list_groups(_scope(member))}


@router.post("/sms/groups/create/", response={201: dict})
def groups_create(request, body: GroupIn):
    _, member = _gate(body, "write")
    return 201, contacts.add_group(_scope(member), {"name": body.name})


@router.post("/sms/groups/{group_id}/update/", response=dict)
def groups_update(request, group_id: str, body: GroupIn):
    _, member = _gate(body, "write")
    return contacts.rename_group(_scope(member), group_id, {"name": body.name})


@router.post("/sms/groups/{group_id}/delete/", response=dict)
def groups_delete(request, group_id: str, body: SessionIn):
    _, member = _gate(body, "write")
    contacts.remove_group(_scope(member), group_id)
    return {"deleted": True}


# -- compose and the inbox ------------------------------------------------------------------

class ComposeIn(SessionIn):
    contact_id: str = ""
    text: str = ""
    idempotency_key: str = ""


class ReplyIn(SessionIn):
    text: str = ""
    idempotency_key: str = ""


class ConversationsIn(SessionIn):
    q: str | None = None
    unread: str | None = None
    cursor: str | None = None


def _sms_ready():
    if not store_bulk_ready() or not stored_tables_exist():
        raise _not_found()


@router.post("/sms/compose/", response=dict)
def compose(request, body: ComposeIn):
    _, member = _gate(body, "send")
    _sms_ready()
    code, data = distributor_sms.compose(member, body.contact_id, body.text, _key(body.idempotency_key))
    if code == "idempotency_conflict":
        raise ApiError("conflict", "That key was already used for another conversation.", status=409)
    if code != outcomes.OK:
        raise _not_found()
    return data


@router.post("/sms/conversations/", response=dict)
def conversations(request, body: ConversationsIn):
    _, member = _gate(body)
    _sms_ready()
    if body.cursor and not stored.STORED_CURSOR_RE.match(body.cursor):
        raise _invalid("cursor", "That cursor does not look right.")
    query = None
    if body.q is not None:
        query = stored.valid_query(body.q)
        if query is None:
            message = f"Search needs {stored.SEARCH_MIN} to {stored.SEARCH_MAX} characters."
            raise ApiError("invalid_query", message, status=422, fields={"q": [message]})
    if body.unread not in (None, "", "1", "0"):
        raise _invalid("unread", "Unread must be 1 or 0.")
    items, following = distributor_sms.list_items(
        member, after=body.cursor or None, query=query, unread=None if not body.unread else body.unread == "1",
    )
    return {"items": items, "next_cursor": following, "unread_total": distributor_sms.unread_count(member)}


def _ref(ref):
    if not REF_RE.match(ref):
        raise _not_found()
    return ref


@router.post("/sms/conversations/{ref}/", response=dict)
def conversation_thread(request, ref: str, body: SessionIn):
    _, member = _gate(body)
    _sms_ready()
    data = distributor_sms.thread(member, _ref(ref))
    if data is None:
        raise _not_found()
    return data


@router.post("/sms/conversations/{ref}/reply/", response=dict)
def conversation_reply(request, ref: str, body: ReplyIn):
    _, member = _gate(body, "send")
    _sms_ready()
    code, data = distributor_sms.reply(member, _ref(ref), body.text, _key(body.idempotency_key))
    if code == "idempotency_conflict":
        raise ApiError("conflict", "That key was already used for another conversation.", status=409)
    if code != outcomes.OK:
        raise _not_found()
    return data


@router.post("/sms/conversations/{ref}/close/", response=dict)
def conversation_close(request, ref: str, body: SessionIn):
    return _set_status(ref, body, "closed")


@router.post("/sms/conversations/{ref}/reopen/", response=dict)
def conversation_reopen(request, ref: str, body: SessionIn):
    return _set_status(ref, body, "open")


def _set_status(ref, body, to):
    _, member = _gate(body, "write")
    _sms_ready()
    data = distributor_sms.set_status(member, _ref(ref), to)
    if data is None:
        raise _not_found()
    return data


@router.post("/sms/conversations/{ref}/read/", response=dict)
def conversation_read(request, ref: str, body: SessionIn):
    _, member = _gate(body, "write")
    _sms_ready()
    data = distributor_sms.mark_read(member, _ref(ref))
    if data is None:
        raise _not_found()
    return data


# -- bulk ------------------------------------------------------------------------------------

class AudienceIn(SessionIn):
    audience: str | None = None  # no default: a missing audience is refused (400 invalid_audience), never "all"
    groups: list[str] | None = None
    contacts: list[str] | None = None


class TextIn(SessionIn):
    text: str = ""


class TestIn(SessionIn):
    text: str = ""
    idempotency_key: str = ""


class ConfirmIn(AudienceIn):
    text: str = ""
    idempotency_key: str = ""
    confirm: bool = False
    expected_count: int | None = None


class ScheduleIn(AudienceIn):
    text: str = ""
    scheduled_at: str = ""
    idempotency_key: str = ""


class ScheduleEditIn(SessionIn):
    text: str | None = None
    audience: str | None = None
    scheduled_at: str | None = None
    groups: list[str] | None = None
    contacts: list[str] | None = None


class PageIn(SessionIn):
    cursor: str | None = None
    limit: int | None = None


@router.post("/sms/bulk/audience/", response=dict)
def bulk_audience(request, body: AudienceIn):
    site, member = _gate(body)
    _need_bulk()
    return store_bulk.audience(
        site, body.audience, None, {"groups": body.groups, "contacts": body.contacts}, member=member,
    )


@router.post("/sms/bulk/preview/", response=dict)
def bulk_preview(request, body: TextIn):
    site, _ = _gate(body)
    _need_bulk()
    return store_bulk.preview(site, body.text)


@router.post("/sms/bulk/test/", response=dict)
def bulk_test(request, body: TestIn):
    site, member = _gate(body, "send")
    _need_bulk()
    distributor_sms.refuse_if_blocked(member)
    return store_bulk.test_send(site, None, body.text, _key(body.idempotency_key), member=member)


@router.post("/sms/bulk/batches/create/", response={200: dict, 201: dict})
def bulk_confirm(request, body: ConfirmIn):
    site, member = _gate(body, "send")
    _need_bulk()
    data = body.model_dump(exclude=_ENVELOPE)
    data["idempotency_key"] = _key(body.idempotency_key)
    if body.expected_count is not None and body.expected_count < 0:
        raise _invalid("expected_count", "That count does not look right.")
    batch, created = store_bulk.confirm(site, None, data, member=member)
    return (201 if created else 200), batch


@router.post("/sms/bulk/batches/", response=dict)
def bulk_batches(request, body: PageIn):
    site, member = _gate(body)
    _need_bulk()
    items, following = store_bulk.list_batches(site, cursor=body.cursor or "", limit=body.limit, member=member)
    return {"items": items, "next_cursor": following}


@router.post("/sms/bulk/batches/{batch_id}/", response=dict)
def bulk_batch(request, batch_id: str, body: PageIn):
    site, member = _gate(body)
    _need_bulk()
    return store_bulk.open_batch(site, batch_id, cursor=body.cursor or "", limit=body.limit, member=member)


@router.post("/sms/bulk/batches/{batch_id}/stop/", response=dict)
def bulk_stop(request, batch_id: str, body: SessionIn):
    site, member = _gate(body, "write")
    _need_bulk()
    return store_bulk.stop(site, None, batch_id, member=member)


@router.post("/sms/bulk/scheduled/create/", response={200: dict, 201: dict})
def bulk_schedule(request, body: ScheduleIn):
    site, member = _gate(body, "send")
    _need_bulk()
    data = body.model_dump(exclude=_ENVELOPE)
    data["idempotency_key"] = _key(body.idempotency_key)
    batch, created = store_bulk_schedule.create(site, None, data, member=member)
    return (201 if created else 200), batch


@router.post("/sms/bulk/scheduled/", response=dict)
def bulk_scheduled(request, body: PageIn):
    site, member = _gate(body)
    _need_bulk()
    items, following = store_bulk_schedule.list_scheduled(site, cursor=body.cursor or "", limit=body.limit, member=member)
    return {"items": items, "next_cursor": following}


@router.post("/sms/bulk/scheduled/{batch_id}/", response=dict)
def bulk_scheduled_one(request, batch_id: str, body: SessionIn):
    site, member = _gate(body)
    _need_bulk()
    return store_bulk_schedule.get(site, batch_id, member=member)


@router.post("/sms/bulk/scheduled/{batch_id}/update/", response=dict)
def bulk_schedule_edit(request, batch_id: str, body: ScheduleEditIn):
    site, member = _gate(body, "write")
    _need_bulk()
    data = {
        k: v for k, v in body.model_dump(exclude=_ENVELOPE, exclude_unset=True).items()
        if not (v is None and k in ("text", "audience", "scheduled_at"))
    }
    return store_bulk_schedule.edit(site, None, batch_id, data, member=member)


@router.post("/sms/bulk/scheduled/{batch_id}/cancel/", response=dict)
def bulk_schedule_cancel(request, batch_id: str, body: SessionIn):
    site, member = _gate(body, "write")
    _need_bulk()
    return store_bulk_schedule.cancel(site, None, batch_id, member=member)
