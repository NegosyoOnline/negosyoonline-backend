"""A distributor member's SMS Marketing (DISTRIBUTOR-SMS, ClickUp z8uq9mn1r8), added to the storefront
surface under /storefront/v1/member/sms/ (apps/storefront/api.py mounts this router under /member/).

Every route is POST, server-to-server like the other member routes: the body carries `{host, token}` (the
member's session token) and may carry `visitor_ip`; unknown keys are refused (422). Order of the gates:
the storefronts server's credential, a served Santé host (404 `not_found`), DISTRIBUTOR_SMS_ENABLED (404
`not_found` while off), a live member session of that host's site (401 `member_session_invalid`), then
`is_distributor(member)` (403 `forbidden`; the backend enforces it, not only the UI). A member of type
`member` gets 403 on every route. Rows are read and written under the session's own member only: another
distributor's, the store's or HQ's id answers the same 404 as a missing one.

    status/                                  -> status (own_phone, line_ready, blocked, phone_online, you.used_today, window, active_batch, unread_total)
    gateway/                                 -> {server_address, device | null, step_up: {channel, masked_destination}}
    gateway/register/                        {step_up_code?} -> 201 {server_address, device, token} (the token once; 409 `phone_exists`;
                                             403 `step_up_required` when the member ever had a phone and sends no code)
    gateway/step-up/                         -> the Security check's {kind, step, channel, masked_destination, resend_after_seconds, no_code_needed, sent}
    gateway/rotate/                          {step_up_code} -> {server_address, device, token}  (409 `no_phone`/`phone_disabled`)
    gateway/disable/                         {step_up_code} -> {server_address, device}  (403 `step_up_required` without a code)
    contacts/status/                         -> {contacts, count, max, referrals}
    contacts/                                {q?, group?, cursor?, limit?, referrals?, kind? (member|distributor|affiliate), rank?}
                                             -> {results, next, count}: the store owner's My Team list, scoped to her own contacts plus
                                             her paid referrals, which are real contacts of hers in her own built-in groups
                                             (DIST-MY-TEAM-EXACT-COPY: apps/inbox/member_team.py)
    contacts/create/                         {first_name, last_name?, mobile, groups?} -> 201 row
    contacts/upload/check/                   {text, group?} -> {new, already, refused: [{line, reason}]}
    contacts/upload/save/                    {text, group?, expected_new} -> 201 counts
    contacts/{id}/                           -> the row with its full `mobile`
    contacts/{id}/main-group/                -> {main_group: null}
    contacts/{id}/update/                    {first_name?, last_name?, mobile?, groups?} -> row
    contacts/{id}/delete/                    -> {deleted: true}
    groups/                                  -> {groups: [{id, name, count}]}
    groups/create/                           {name} -> 201 group
    groups/{id}/update/                      {name} -> group
    groups/{id}/delete/                      -> {deleted: true}  (the contacts stay)
    templates/                               -> {templates: [{id, shortcut, message}], max}  (quick replies, private to her; z8uq9mtbu8)
    templates/add/                           {shortcut, message} -> 201 {id, shortcut, message}  (400 `invalid_request` with `fields`)
    templates/{id}/update/                   {shortcut?, message?} -> {id, shortcut, message}  (404 for anyone else's id)
    templates/{id}/delete/                   -> 204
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

Refusals: 409 `no_line` (the distributor has no active phone of their own: nothing falls back to the store's),
409 `sms_off`/`site_held` (texting is off or the site is held); there is no daily cap on an own phone,
409 `opted_out`, 409 `batch_running`, 409 `empty_audience`, 422 `invalid` with `fields` for a text over 160 characters,
with a link or a non-plain character. Static paths come before the {id} paths so "create" is never read as an id.
"""
from django.conf import settings
from django.http import JsonResponse
from django.utils import timezone
from ninja import Router, Schema
from pydantic import ConfigDict, Field

from apps.common.errors import ApiError
from apps.common.throttle import hit
from apps.inbox import contacts, contacts_owner as dash, member_team
from apps.inquiries import (
    distributor_sms,
    sms_templates,
    outcomes,
    store_bulk,
    store_bulk_schedule,
    stored,
)
from apps.inquiries.api_owner import KEY_RE, REF_RE
from apps.inquiries.switch import (
    quick_reply_table_exists,
    distributor_sms_on,
    store_bulk_ready,
    stored_tables_exist,
)
from apps.members import contact_gate, otp
from apps.members.api import _ip, _session, _site
from apps.members.models import MemberOtpChallenge
from apps.members.types import is_distributor, refuse_affiliate
from apps.notifications import devices, sms
from apps.notifications.models import SmsDevice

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


# -- status ---------------------------------------------------------------------------------

@router.post("/sms/status/")
def sms_status(request, body: SessionIn):
    _, member = _gate(body)
    return distributor_sms.status(member)


# -- the distributor's own phone (DIST-OWN-PHONE) -------------------------------------------

GATEWAY_WRITE_LIMIT, GATEWAY_WINDOW = 20, 3600  # register / rotate / disable per member per hour


class RotateIn(SessionIn):
    step_up_code: str = Field("", max_length=20)


def _gateway_gate(body, kind="read"):
    """(site, member) as `_gate`, and only while the gateway itself is on (404 otherwise)."""
    site, member = _gate(body, kind)
    if not sms.gateway_on():
        raise _not_found()
    if kind == "write":
        hit("dist-sms-gateway-write", member.pk, limit=GATEWAY_WRITE_LIMIT, window=GATEWAY_WINDOW)
    return site, member


def _gateway_json(device, token=None, status=200, member=None):
    """{server_address, device | null, [token], [step_up]}. The token only on register and rotate, once, and
    always Cache-Control: no-store. The device is `devices.status`: never a token or a hash."""
    shown = devices.status(device) if device is not None else None
    answer = {"server_address": settings.SMS_GATEWAY_PUBLIC_URL, "device": shown}
    if token is not None:
        answer["token"] = token
    if member is not None:
        target = contact_gate.gate_target(member, "mobile")
        answer["step_up"] = {
            "channel": target[0] if target else "",
            "masked_destination": contact_gate._mask_for(target[0], target[1]) if target else "",
        }
    response = JsonResponse(answer, status=status)
    response["Cache-Control"] = "no-store"
    return response


@router.post("/sms/gateway/")
def gateway_status(request, body: SessionIn):
    _, member = _gateway_gate(body)
    return _gateway_json(devices.member_phone(member), member=member)


@router.post("/sms/gateway/register/")
def gateway_register(request, body: RotateIn):
    """Pair a phone. The very first pairing needs no code; any pairing after one existed (a Replace done as
    disable then register) needs the step-up code, as rotate does: 403 `step_up_required` when none was sent."""
    site, member = _gateway_gate(body, "write")
    mine = SmsDevice.objects.filter(member=member)
    if mine.exists() and not mine.filter(is_active=True).exists():  # an active phone is the 409 `phone_exists`, no code
        _require_step_up(site, member, _session(site, body.token), body)
    try:
        device, token = devices.register_member(member)
    except devices.DeviceError as error:
        raise ApiError(error.code, error.message, status=409) from None
    return _gateway_json(device, token, status=201)


@router.post("/sms/gateway/step-up/")
def gateway_step_up(request, body: SessionIn):
    """Send the one-time code that Replace needs: the member's own Security check (the same code and channel
    as Account > Contact & Security), to their own verified email or mobile. Answers the check's
    {kind, step, channel, masked_destination, resend_after_seconds, no_code_needed, sent}."""
    site, member = _gateway_gate(body, "write")
    session = _session(site, body.token)
    # A Security check proof still open would skip the send: Replace always asks for a fresh code.
    MemberOtpChallenge.objects.filter(
        site=site, member=member, purpose=contact_gate.GATE_PURPOSE["mobile"], replacement_for=contact_gate.GATE_FOR["mobile"],
        binding_hash=otp.binding_hash(body.token), used_at__isnull=False, superseded_at__isnull=True,
    ).update(superseded_at=timezone.now())
    return contact_gate.gate_send(site, member, session, body.token, "mobile", ip=_ip(body.visitor_ip))


def _require_step_up(site, member, session, body):
    """The step-up for Replace: a fresh one-time code (used up here, so it proves nothing else). With no verified
    channel to send one to, only a sign-in by one-time code under 10 minutes ago counts, as the Security check."""
    if contact_gate.gate_target(member, "mobile") is None:
        if contact_gate.signed_in_by_code(site, member, session, timezone.now()):
            return
        raise ApiError("reauth_required", contact_gate.REAUTH, status=403)
    code = (body.step_up_code or "").strip()
    if not code:
        raise ApiError("step_up_required", "Enter the code we sent you.", status=403)
    otp.throttle_verify(_ip(body.visitor_ip))
    challenge = otp.verify_challenge(site, purpose=contact_gate.GATE_PURPOSE["mobile"], binding_raw=body.token, code=code)
    if challenge.member_id != member.pk or challenge.replacement_for != contact_gate.GATE_FOR["mobile"]:
        raise otp.error("expired")
    MemberOtpChallenge.objects.filter(pk=challenge.pk).update(superseded_at=timezone.now())


@router.post("/sms/gateway/rotate/")
def gateway_rotate(request, body: RotateIn):
    site, member = _gateway_gate(body, "write")
    _require_step_up(site, member, _session(site, body.token), body)
    try:
        device, token = devices.rotate_member(member)
    except devices.DeviceError as error:
        raise ApiError(error.code, error.message, status=409) from None
    return _gateway_json(device, token)


@router.post("/sms/gateway/disable/")
def gateway_disable(request, body: RotateIn):
    """Switch the active phone off. It needs the step-up code (403 `step_up_required` without it), so it cannot
    be used to swap the phone with no code. With no active phone there is nothing to protect: 409 `no_phone`."""
    site, member = _gateway_gate(body, "write")
    if SmsDevice.objects.filter(member=member, is_active=True).exists():
        _require_step_up(site, member, _session(site, body.token), body)
    try:
        device = devices.disable_member(member)
    except devices.DeviceError as error:
        raise ApiError(error.code, error.message, status=409) from None
    return _gateway_json(device)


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
    main_group: str | None = None  # refused for her (400): the member's group is the store's to change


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
    referrals: bool | None = None  # true: only her referrals ("My referrals")
    kind: str | None = None  # "member" | "distributor" | "affiliate" (exclusive), as the owner's list
    rank: str | None = None  # one Santé rank code, as the owner's list


_ENVELOPE = {"host", "token", "visitor_ip"}


@router.post("/sms/contacts/status/", response=dict)
def contacts_status(request, body: SessionIn):
    """The owner's `contacts/status/` answer, for her scope: {contacts, count, max, referrals}."""
    _, member = _gate(body)
    scope = _scope(member)
    team = member_team.referred(member)
    if contacts.auto_on():
        member_team.sync(member, team)  # her referrals are contacts of hers before they are counted
    return {**dash.status_out(scope), "referrals": scope.contacts.filter(mobile__in=list(member_team.mobiles(member, team))).count()
            + len(member_team.overseas(member, team))}  # her overseas referrals are read-only rows of the list (AFFILIATES-INTL)


@router.post("/sms/contacts/", response=dict)
def contacts_list(request, body: ListIn):
    """The owner's My Team list (apps/inbox/contacts_owner.team_list_out), scoped to her own contacts and paid referrals."""
    _, member = _gate(body)
    team = member_team.referred(member)  # once per request
    return dash.team_list_out(
        _scope(member), body.group or None, body.q, body.cursor or "", body.limit, body.kind or None, body.rank or None,
        member_team.mobiles(member, team) if body.referrals else None, team=team,
    )


@router.post("/sms/contacts/create/", response={201: dict})
def contacts_create(request, body: ContactIn):
    _, member = _gate(body, "write")
    return 201, dash.add_out(_scope(member), body.model_dump(exclude=_ENVELOPE))


@router.post("/sms/contacts/upload/check/", response=dict)
def contacts_upload_check(request, body: UploadIn):
    _, member = _gate(body, "write")
    answer = contacts.check_upload(_scope(member), body.text, body.group)
    return {"new": answer["new"], "already": answer["existing"], "refused": answer["refused"]}


@router.post("/sms/contacts/upload/save/", response={201: dict})
def contacts_upload_save(request, body: UploadSave):
    _, member = _gate(body, "write")
    return 201, contacts.save_upload(_scope(member), body.text, body.group, body.expected_new)


@router.post("/sms/contacts/{contact_id}/main-group/", response=dict)
def contacts_main_group(request, contact_id: str, body: SessionIn):
    """As the owner's: {main_group}, always null for her (the Main group, Rank and Username controls change a member's account store-wide)."""
    _, member = _gate(body)
    return dash.main_group_out(_scope(member), contact_id)


@router.post("/sms/contacts/{contact_id}/", response=dict)
def contacts_get(request, contact_id: str, body: SessionIn):
    _, member = _gate(body)
    return dash.open_out(_scope(member), contact_id)


@router.post("/sms/contacts/{contact_id}/update/", response=dict)
def contacts_update(request, contact_id: str, body: ContactPatch):
    _, member = _gate(body, "write")
    return dash.edit_out(_scope(member), contact_id, body.model_dump(exclude=_ENVELOPE, exclude_unset=True))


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


# -- quick reply templates (z8uq9mtbu8): her own, private to her ------------------------------

class TemplateIn(SessionIn):
    shortcut: str | None = None  # checked in sms_templates, so every refusal names its field in plain words
    message: str | None = None


def _templates_ready():
    _sms_ready()
    if not quick_reply_table_exists():
        raise _not_found()


@router.post("/sms/templates/", response=dict)
def templates_list(request, body: SessionIn):
    site, member = _gate(body)
    _templates_ready()
    return sms_templates.list_out(site, member)


@router.post("/sms/templates/add/", response={201: dict})
def templates_add(request, body: TemplateIn):
    site, member = _gate(body, "write")
    _templates_ready()
    return 201, sms_templates.create(site, member, body.shortcut, body.message)


@router.post("/sms/templates/{template_id}/update/", response=dict)
def templates_update(request, template_id: str, body: TemplateIn):
    site, member = _gate(body, "write")
    _templates_ready()
    return sms_templates.update(site, member, template_id, body.model_dump(exclude=_ENVELOPE, exclude_unset=True))


@router.post("/sms/templates/{template_id}/delete/", response={204: None})
def templates_delete(request, template_id: str, body: SessionIn):
    site, member = _gate(body, "write")
    _templates_ready()
    sms_templates.delete(site, member, template_id)
    return 204, None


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
