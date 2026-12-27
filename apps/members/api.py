"""The member routes of the storefront surface, added to it by one line in apps/storefront/api.py:

    POST /storefront/v1/member/signin/request/  {host, visitor_ip, binding, contact}
    POST /storefront/v1/member/signin/resend/   {host, visitor_ip, binding}
    POST /storefront/v1/member/signin/accept-email/ {host, visitor_ip, binding}
    POST /storefront/v1/member/signin/verify/   {host, visitor_ip, binding, code}  -> {token, member}
    POST /storefront/v1/member/claim/resend|verify|finish/   (distributor claim: see claim.py, docs/runbooks/members.md)
    POST /storefront/v1/member/me/              {host, token}                    -> {member}
    POST /storefront/v1/member/signout/         {host, token}
    POST /storefront/v1/member/address/         {host, visitor_ip, member_token, line, barangay, city, province,
                                                 zip, landmark} -> {home_address, home_address_source}

Every call carries the storefronts server's credential (the surface checks it). The session
token travels as data: verify answers it once, for the storefronts server to put in its own
host-only cookie. So does the binding of a sign-in attempt to one browser: the storefronts server
keeps a random pre-sign-in value in its own cookie and passes it as `binding` (16 to 200
characters); a code is good only with the binding it was sent with. Django sets no cookie here. While MEMBERS_ENABLED is off, and for an unknown,
foreign or non-Santé host, every route answers the same 404 before any member table is read.
"""
import hashlib
import ipaddress

from django.http import JsonResponse
from ninja import Router, Schema

from apps.common.errors import ApiError
from django.conf import settings
from django.utils import timezone

from apps.members.models import Member
from apps.members import claim, legacy_access, owner_link, promo, referral, reviewer, services, sessions, signin, types
from apps.storefront.services import served_sante_site

router = Router()


def _site(host):
    # A store HQ has suspended by hand (Site.operator_hold) still answers its members: sign-in
    # codes still send and members read their own orders. The public host and checkout stay closed.
    site = served_sante_site(host, include_held=True) if services.enabled() else None
    if site is None:
        raise ApiError("not_found", "Not found.", status=404, event="site_not_found", reason="missing")
    return site


def _ip(value):
    try:
        return str(ipaddress.ip_address((value or "").strip()))
    except ValueError:
        return ""


class MemberOut(Schema):
    id: str
    full_name: str
    email: str
    mobile: str
    email_verified: bool
    mobile_verified: bool
    membership_type: str
    rank: str | None = None
    sante_ref_code: str = ""
    username_step: bool = False
    has_avatar: bool = False
    avatar_v: str = ""
    capabilities: dict
    registration_required: bool = False  # a paid pack order whose Santé form is not done (z8uq9mt9yx)
    sante_app_prompt: bool = False  # show the Santé Mobile App install prompt (z8uq9mwyub)
    twc_home_prompt: bool = False  # show the TWC Home Screen prompt (z8uq9mwzz3)


def capabilities(member):
    """What this member may use. sms_marketing: a distributor, while DISTRIBUTOR_SMS_ENABLED is on.
    store_owner: the member linked as this store's owner (apps/members/owner_link.py)."""
    return {"sms_marketing": bool(settings.DISTRIBUTOR_SMS_ENABLED and types.is_distributor(member)),
            "affiliate": types.is_affiliate(member),
            "store_owner": owner_link.is_owner(member.site, member),
            # The Legacy Distributor menu: the store owner of the one allowed store only (legacy_access.py).
            "legacy_distributor": owner_link.is_owner(member.site, member) and legacy_access.is_allowed(member.site)}


def _avatar_version(member):
    # A cache-buster for the header picture: changes with every upload (a new key each time) without
    # exposing the private storage key.
    if not member.avatar_key:
        return ""
    return hashlib.sha256(member.avatar_key.encode()).hexdigest()[:12]


def _registration_required(member):
    from apps.pack import registration  # the pack app imports members, so it is read here
    return registration.registration_required(member)


def _member_out(member):
    caps = capabilities(member)
    return {
        "id": member.public_id,
        "full_name": member.full_name,
        "email": member.email,
        "mobile": member.mobile,
        "email_verified": member.email_state == "verified",
        "mobile_verified": member.mobile_state == "verified",
        "membership_type": member.membership_type,
        "rank": services.distributor_rank(member),
        "sante_ref_code": member.sante_ref_code,
        "username_step": referral.username_step(member),
        "has_avatar": bool(member.avatar_key),
        "avatar_v": _avatar_version(member),
        "capabilities": caps,
        "registration_required": _registration_required(member),
        # The app prompt is for a member or distributor who is not the store owner and has not confirmed the app.
        "sante_app_prompt": not types.is_affiliate(member) and not caps["store_owner"] and member.sante_app_confirmed_at is None,
        # The Home Screen prompt is for any dashboard member (member, distributor, affiliate) who is not the store owner.
        "twc_home_prompt": not caps["store_owner"] and member.twc_home_confirmed_at is None,
    }


class StatusOut(Schema):
    status: str


class AnswerOut(Schema):
    step: str
    message: str
    offer_email: bool
    next: str = "code_sent"  # "username" | "not_found" for a contact no member holds (legacy claim)


class MemberAnswerOut(AnswerOut):
    """The member sign-in answer; the pack buyer portal keeps AnswerOut."""
    sent_to: str = ""  # masked email the code went to, "" when texted or nothing was sent


def _answer(answer, *, member=False):
    out = {"step": answer.step, "message": answer.message, "offer_email": answer.offer_email, "next": answer.next}
    if member:
        out["sent_to"] = answer.sent_to
    return out


def _binding(value):
    value = (value or "").strip()
    if not 16 <= len(value) <= 200:
        raise ApiError(
            "invalid_request", "Some values are missing or invalid.",
            fields={"binding": ["A browser binding of 16 to 200 characters is required."]},
        )
    return value


def _paced(call, *, member=False, started=None):
    """Run a sign-in step. The code email is held until the challenge rows are written, sent, and
    only then is the response time padded to the floor, so neither the answer nor the time says
    whether a contact is a member and the mail provider never sets the request time."""
    started = signin.clock() if started is None else started
    deferred = []
    try:
        answer = call(deferred.append)
        for send in deferred:
            send()
    finally:
        signin.pad(started)
    return _answer(answer, member=member)


class RequestIn(Schema):
    host: str = ""
    visitor_ip: str = ""
    binding: str = ""
    contact: str = ""


@router.post("/signin/request/", response=MemberAnswerOut)
def signin_request(request, body: RequestIn):
    site, binding, ip = _site(body.host), _binding(body.binding), _ip(body.visitor_ip)
    started = signin.clock()
    token = reviewer.try_sign_in(site, body.contact, ip=ip)
    if token:  # the storefronts server puts it in its own cookie; the published API does not have this answer
        signin.pad(started)
        return JsonResponse({"token": token})
    return _paced(lambda defer: signin.request_code(site, body.contact, binding_raw=binding, ip=ip, defer=defer,
                                                        member_flow=True), member=True, started=started)


class BindingIn(Schema):
    host: str = ""
    visitor_ip: str = ""
    binding: str = ""


@router.post("/signin/resend/", response=MemberAnswerOut)
def signin_resend(request, body: BindingIn):
    site, binding, ip = _site(body.host), _binding(body.binding), _ip(body.visitor_ip)
    return _paced(lambda defer: signin.resend(site, binding_raw=binding, ip=ip, defer=defer, member_flow=True), member=True)


@router.post("/signin/accept-email/", response=MemberAnswerOut)
def signin_accept_email(request, body: BindingIn):
    site, binding, ip = _site(body.host), _binding(body.binding), _ip(body.visitor_ip)
    return _paced(lambda defer: signin.accept_email(site, binding_raw=binding, ip=ip, defer=defer), member=True)


class VerifyIn(Schema):
    host: str = ""
    visitor_ip: str = ""
    binding: str = ""
    code: str = ""


class VerifyOut(Schema):
    token: str
    member: MemberOut


@router.post("/signin/verify/", response=VerifyOut)
def signin_verify(request, body: VerifyIn):
    site, binding = _site(body.host), _binding(body.binding)
    member, token = signin.verify(site, binding_raw=binding, code=body.code, ip=_ip(body.visitor_ip))
    return {"token": token, "member": _member_out(member)}


# -- the distributor claim (apps/members/claim.py). Off (DISTRIBUTOR_CLAIM_ENABLED), every route answers the 404
#    of an unknown site. The same binding and visitor_ip as sign-in; one neutral answer for every outcome. ----


def _claim_site(host):
    if not settings.DISTRIBUTOR_CLAIM_ENABLED:
        raise ApiError("not_found", "Not found.", status=404, event="site_not_found", reason="missing")
    return _site(host)


class ClaimOut(Schema):
    step: str
    message: str


def _claim_paced(call):
    started = signin.clock()
    try:
        message = call()
    finally:
        signin.pad(started)
    return {"step": "code", "message": message}


class ClaimStatusIn(Schema):
    host: str = ""


class ClaimStatusOut(Schema):
    enabled: bool


class SigninUsernameIn(Schema):
    host: str = ""
    visitor_ip: str = ""
    binding: str = ""
    username: str = ""


class SigninUsernameOut(Schema):
    next: str  # code_sent | username_mismatch | claimed | no_email
    message: str
    channel: str = ""
    sent_to: str = ""


@router.post("/signin/username/", response=SigninUsernameOut)
def signin_username(request, body: SigninUsernameIn):
    """Legacy claim through sign-in: the username step. The contact is the sign-in challenge's, never the client's."""
    site, binding, ip = _claim_site(body.host), _binding(body.binding), _ip(body.visitor_ip)
    started = signin.clock()
    deferred = []
    try:
        answer = claim.request_from_signin(site, body.username, binding_raw=binding, ip=ip, defer=deferred.append)
        for send in deferred:
            send()
    finally:
        signin.pad(started)
    return {"next": answer.next, "message": answer.message, "channel": answer.channel, "sent_to": answer.sent_to}


@router.post("/claim/status/", response=ClaimStatusOut)
def claim_status(request, body: ClaimStatusIn):
    """Is the claim open for this host. Sends nothing and counts toward no limit; 404 while the switch is off."""
    _claim_site(body.host)
    return {"enabled": True}


@router.post("/claim/resend/", response=ClaimOut)
def claim_resend(request, body: BindingIn):
    site, binding, ip = _claim_site(body.host), _binding(body.binding), _ip(body.visitor_ip)
    return _claim_paced(lambda: claim.resend(site, binding_raw=binding, ip=ip))


class ClaimVerifyOut(Schema):
    ticket: str
    full_name: str
    email: str
    username: str = ""  # the prefill for the finish step: "" when none is usable, and always "" for an affiliate invite
    username_step: bool = True  # false for an AFFILIATE invite: show no "Your Santé User" step; finish takes no username
    email_verified: bool = False  # the claim code went by email: that email is already proved, skip the email step
    email_proof_required: bool = False  # an overseas (not +63) mobile: verify the email by code before finish


@router.post("/claim/verify/", response=ClaimVerifyOut)
def claim_verify(request, body: VerifyIn):
    site, binding = _claim_site(body.host), _binding(body.binding)
    return claim.verify(site, binding_raw=binding, code=body.code, ip=_ip(body.visitor_ip))


class ClaimEmailSendIn(Schema):
    host: str = ""
    visitor_ip: str = ""
    binding: str = ""
    ticket: str = ""
    email: str = ""


class ClaimEmailVerifyIn(Schema):
    host: str = ""
    visitor_ip: str = ""
    binding: str = ""
    ticket: str = ""
    code: str = ""


@router.post("/claim/email/send/", response=ClaimOut)
def claim_email_send(request, body: ClaimEmailSendIn):
    site, binding, ip = _claim_site(body.host), _binding(body.binding), _ip(body.visitor_ip)
    message = claim.request_email_code(site, ticket=body.ticket, email=body.email, binding_raw=binding, ip=ip)
    return {"step": "email_code", "message": message}


@router.post("/claim/email/verify/", response=StatusOut)
def claim_email_verify(request, body: ClaimEmailVerifyIn):
    site, binding = _claim_site(body.host), _binding(body.binding)
    return {"status": claim.verify_email_code(site, ticket=body.ticket, code=body.code, binding_raw=binding,
                                              ip=_ip(body.visitor_ip))}


class ClaimFinishIn(Schema):
    host: str = ""
    visitor_ip: str = ""
    binding: str = ""
    ticket: str = ""
    full_name: str = ""
    email: str = ""
    username: str = ""  # a distributor's: 400 invalid_request fields.username when blank, malformed or taken. An affiliate claim ignores it (may be absent or blank)


class ClaimFinishOut(VerifyOut):
    kept_type: bool = False  # an affiliate invite claimed by a member or distributor: they kept their type


@router.post("/claim/finish/", response=ClaimFinishOut)
def claim_finish(request, body: ClaimFinishIn):
    site, binding = _claim_site(body.host), _binding(body.binding)
    member, token = claim.finish(site, ticket=body.ticket, full_name=body.full_name, email=body.email,
                                 username=body.username, binding_raw=binding, ip=_ip(body.visitor_ip))
    return {"token": token, "member": _member_out(member), "kept_type": bool(getattr(member, "claim_kept_type", False))}


class SessionIn(Schema):
    host: str = ""
    token: str = ""


class MeOut(Schema):
    member: MemberOut


def _session(site, token):
    session = sessions.find_session(site, token)
    if session is None:
        raise ApiError("member_session_invalid", "Not signed in.", status=401)
    return session


@router.post("/me/", response=MeOut)
def me(request, body: SessionIn):
    return {"member": _member_out(_session(_site(body.host), body.token).member)}


@router.post("/sante-app/confirm/", response=MeOut)
def sante_app_confirm(request, body: SessionIn):
    """The member's "I already have the app" (z8uq9mwyub). Stamps sante_app_confirmed_at once: a second call keeps
    the first time. Same session rule as me/; the answer is the member as me/ gives it."""
    session = _session(_site(body.host), body.token)
    member = session.member
    Member.objects.filter(pk=member.pk, sante_app_confirmed_at__isnull=True).update(sante_app_confirmed_at=timezone.now())
    member.refresh_from_db()
    return {"member": _member_out(member)}


@router.post("/twc-home/confirm/", response=MeOut)
def twc_home_confirm(request, body: SessionIn):
    """The member's "Done" on the TWC Home Screen prompt (z8uq9mwzz3). Stamps twc_home_confirmed_at once: a second call
    keeps the first time. Same session rule as me/; the answer is the member as me/ gives it."""
    session = _session(_site(body.host), body.token)
    member = session.member
    Member.objects.filter(pk=member.pk, twc_home_confirmed_at__isnull=True).update(twc_home_confirmed_at=timezone.now())
    member.refresh_from_db()
    return {"member": _member_out(member)}


@router.post("/signout/", response=StatusOut)
def signout(request, body: SessionIn):
    session = sessions.find_session(_site(body.host), body.token)
    if session is not None:  # signing out twice, or with an old token, is not an error
        sessions.revoke_session(session)
    return {"status": "signed_out"}


# -- the member's Account page (TWCinc negosyoonline_members/site_views.py: account, verify_email,
#    change_mobile, change_email). Every call carries {host, token} (the member session) and, where a
#    code is sent or checked, `visitor_ip`. The raw session token is the binding of every code.

from apps.members import account_settings, contacts, holds  # noqa: E402


class AccountIn(Schema):
    host: str = ""
    visitor_ip: str = ""
    token: str = ""


def _hold_banner(member):
    hold = holds.current_hold(member)
    return holds.banner(hold) if hold is not None else ""


class AccountOut(Schema):
    member_name: str
    mobile_masked: str
    mobile_state: str
    email_masked: str
    email_state: str
    email_verified: bool
    default_channel: str
    hold_banner: str
    # the Account settings page (apps/members/account_settings.py)
    full_name: str
    gender: str
    birth_date: str | None
    alt_email_masked: str
    alt_email_verified: bool
    has_avatar: bool
    membership_type: str
    member_since: str
    sante_member_id: str | None
    sante_ref_code: str = ""
    referral_username: str = ""
    username_locked: bool = False
    setup: dict
    legal: dict
    address: dict


@router.post("/account/", response=AccountOut)
def account(request, body: AccountIn):
    site = _site(body.host)
    member = _session(site, body.token).member
    return {
        **account_settings.snapshot(site, member), "address": _address_read(member),
        "member_name": member.full_name, "mobile_masked": contacts.mask("mobile", member.mobile),
        "mobile_state": member.mobile_state, "email_masked": contacts.mask("email", member.email),
        "email_state": member.email_state, "email_verified": member.email_state == "verified",
        "default_channel": services.default_channel(member),
        "hold_banner": _hold_banner(member),
    }


# -- the member edits their own saved delivery address (apps/members/services.py: save_own_address).
#    The member is the verified session of this host's site, never a field of the body. -------------

import json  # noqa: E402


class AddressIn(Schema):
    host: str = ""
    visitor_ip: str = ""
    member_token: str = ""
    line: str = ""
    barangay: str = ""
    city: str = ""
    province: str = ""
    zip: str = ""
    landmark: str = ""


class AddressOut(Schema):
    home_address: dict
    home_address_source: str


@router.post("/address/", response=AddressOut)
def save_address(request, body: AddressIn):
    site = _site(body.host)
    member = _session(site, body.member_token).member
    posted = {key: getattr(body, key) for key in services.ADDRESS_KEYS}
    # An unknown key is refused by the service (never dropped): the schema drops extras, so read the raw body.
    try:
        raw = json.loads(request.body or b"{}")
    except ValueError:
        raw = {}
    posted.update({k: v for k, v in raw.items() if k not in ("host", "visitor_ip", "member_token")}
                  if isinstance(raw, dict) else {})
    address = services.save_own_address(site, member, posted, ip=_ip(body.visitor_ip))
    return {"home_address": address, "home_address_source": "profile"}


class AddressReadIn(Schema):
    host: str = ""
    visitor_ip: str = ""
    member_token: str = ""


class AddressReadOut(Schema):
    home_address: dict
    home_address_locked: bool


@router.post("/address/read/", response=AddressReadOut)
def read_address(request, body: AddressReadIn):
    """The member's own address for the dashboard form: the one the checkout quote uses (saved
    address, else the latest Membership Package order's), plus whether a recovery hold locks edits."""
    site = _site(body.host)
    member = _session(site, body.member_token).member
    return _address_read(member)


def _address_read(member):
    from apps.shop.quote import home_address  # lazy: shop imports members

    address = home_address(member)[0] or {}
    return {
        "home_address": {k: address[k] for k in services.ADDRESS_KEYS if k in address},
        "home_address_locked": holds.active_hold(member, "address_change") is not None,
    }


# -- the member's promotional text preference (PROMO-CONSENT, z8uq9mbreu; apps/members/promo.py).
#    Off (PROMO_SMS_CONSENT_ENABLED), both routes answer 404. A held store stays open, like the
#    other member writes. ---------------------------------------------------------------------------


class PreferencesReadIn(Schema):
    host: str = ""
    visitor_ip: str = ""
    member_token: str = ""


class PreferencesIn(PreferencesReadIn):
    promo_sms_ok: bool = False


class PreferencesOut(Schema):
    promo_sms_ok: bool
    promo_sms_at: str | None


def _preferences(member):
    return {"promo_sms_ok": member.promo_sms_ok,
            "promo_sms_at": member.promo_sms_at.isoformat() if member.promo_sms_at else None}


def _promo_member(body):
    if not promo.enabled():
        raise ApiError("not_found", "Not found.", status=404)
    return _session(_site(body.host), body.member_token).member


@router.post("/preferences/read/", response=PreferencesOut)
def read_preferences(request, body: PreferencesReadIn):
    return _preferences(_promo_member(body))


@router.post("/preferences/", response=PreferencesOut)
def save_preferences(request, body: PreferencesIn):
    member = _promo_member(body)
    promo.set_preference(member, body.promo_sms_ok)
    return _preferences(member)
