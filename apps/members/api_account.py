"""The member's Account settings routes (ClickUp z8uq9mpgyw), added beside apps/members/api.py under
the same /storefront/v1/member/ prefix. Every call carries {host, token} (the member session) and
`visitor_ip`; the member is the verified session of this host's site, never a field of the body.
The picture comes as multipart (a base64 body would pass Django's 2.5 MB body cap)."""
from django.http import HttpResponse
from ninja import File, Form, Router, Schema
from ninja.files import UploadedFile

from apps.common import throttle
from apps.common.errors import ApiError
from apps.members import account_settings as settings_
from apps.members import contact_gate
from apps.members.types import refuse_affiliate

from .api import AccountIn, _ip, _session, _site

router = Router()


class ProfileIn(AccountIn):
    full_name: str = ""
    gender: str = ""
    birth_date: str = ""  # YYYY-MM-DD, or "" to clear


class ProfileOut(Schema):
    full_name: str
    gender: str
    birth_date: str | None


@router.post("/account/profile/", response=ProfileOut)
def save_profile(request, body: ProfileIn):
    site = _site(body.host)
    member = _session(site, body.token).member
    member = settings_.save_profile(site, member, full_name=body.full_name, gender=body.gender,
                                    birth_date=body.birth_date)
    return {"full_name": member.full_name, "gender": member.gender,
            "birth_date": member.birth_date.isoformat() if member.birth_date else None}


class AvatarOut(Schema):
    has_avatar: bool


class SanteRefIn(AccountIn):
    sante_ref_code: str = ""  # the bare code or a pasted Santé link; "" clears


class SanteRefOut(Schema):
    sante_ref_code: str


@router.post("/account/sante-ref/", response=SanteRefOut)
def save_sante_ref(request, body: SanteRefIn):
    site = _site(body.host)
    member = refuse_affiliate(_session(site, body.token).member)
    member = settings_.save_sante_ref(site, member, value=body.sante_ref_code)
    return {"sante_ref_code": member.sante_ref_code}


class UsernameIn(AccountIn):
    referral_username: str = ""


class UsernameOut(Schema):
    referral_username: str


@router.post("/account/username/", response=UsernameOut)
def save_username(request, body: UsernameIn):
    """The member's own Santé/Negosyo username (the referral-link handle), only while it is blank. 403
    username_locked ("To change your username, contact your store owner.") once it is set; 400 invalid_request with
    fields.referral_username when blank, over 80, holding a control character or already taken."""
    site = _site(body.host)
    member = _session(site, body.token).member
    member = settings_.save_username(site, member, value=body.referral_username)
    return {"referral_username": member.referral_username}


class UsernameConfirmIn(AccountIn):
    username: str = ""


class UsernameConfirmOut(Schema):
    username: str


@router.post("/me/username/confirm/", response=UsernameConfirmOut)
def confirm_username(request, body: UsernameConfirmIn):
    """The Legacy distributor's one confirmation of their username after a claim made before the claim asked for it
    (`username_step` true on /me/). Sets the handle and stamps username_confirmed_at. 400 invalid_request with
    fields.username when blank, malformed or taken; 403 username_locked ("To change your username, contact your
    store owner.") once confirmed, and for a member who is not a Legacy distributor."""
    from apps.common import throttle
    from apps.members import referral

    site = _site(body.host)
    member = _session(site, body.token).member
    throttle.hit("member-username", member.pk, limit=30, window=3600)
    member = referral.confirm_own(site, member.pk, body.username)
    return {"username": member.referral_username}


@router.post("/account/avatar/", response=AvatarOut)
def save_avatar(request, body: Form[AccountIn], image: File[UploadedFile] = None):
    """Multipart: `host`, `token`, `visitor_ip` and the file `image` (JPEG, PNG or WebP, at most 5 MB).
    Stored re-encoded as a square JPEG, replacing the old picture."""
    site = _site(body.host)
    member = _session(site, body.token).member
    if image is None:
        raise ApiError("invalid_image", "Choose a photo.", fields={"image": ["Choose a photo."]})
    throttle.hit("member-avatar", member.pk, limit=20, window=3600)
    settings_.save_avatar(site, member, image)
    return {"has_avatar": True}


@router.post("/account/avatar/read/")
def read_avatar(request, body: AccountIn):
    """The member's own picture. No picture: 404."""
    site = _site(body.host)
    member = _session(site, body.token).member
    found = settings_.read_avatar(site, member)
    if found is None:
        raise ApiError("not_found", "Not found.", status=404)
    response = HttpResponse(found[0], content_type=found[1])
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


@router.post("/account/avatar/delete/", response=AvatarOut)
def delete_avatar(request, body: AccountIn):
    site = _site(body.host)
    member = _session(site, body.token).member
    settings_.delete_avatar(site, member)
    return {"has_avatar": False}


class LegalIn(AccountIn):
    document: str = ""  # terms | privacy | membership_agreement
    version: str = ""


class LegalOut(Schema):
    legal: dict
    setup: dict


@router.post("/account/legal/accept/", response=LegalOut)
def legal_accept(request, body: LegalIn):
    site = _site(body.host)
    member = _session(site, body.token).member
    settings_.accept_legal(site, member, document=body.document, version=body.version)
    legal = settings_.legal_status(site, member)
    return {"legal": legal, "setup": settings_.setup(member, legal)}


# -- Contact & Security (z8uq9mpqx9): the Security check gate and the new value for mobile, email and
#    alt_email. Contract: CONTRACT-acct-contact-twc-2026-12-03.md. -----------------------------------


class GateOut(Schema):
    kind: str
    step: str  # gate_code | new_value | new_code
    channel: str  # sms | email | ""
    masked_destination: str
    resend_after_seconds: int
    no_code_needed: bool
    sent: bool


class ContactCodeIn(AccountIn):
    code: str = ""


class ContactValueIn(AccountIn):
    value: str = ""


class ContactDoneOut(Schema):
    kind: str
    changed: bool
    masked_value: str
    verified: bool
    other_sessions_signed_out: int


@router.post("/account/contact/{kind}/gate/send/", response=GateOut)
def contact_gate_send(request, kind: str, body: AccountIn):
    site, kind = _site(body.host), contact_gate.check_kind(kind)
    session = _session(site, body.token)
    return contact_gate.gate_send(site, session.member, session, body.token, kind, ip=_ip(body.visitor_ip))


@router.post("/account/contact/{kind}/gate/resend/", response=GateOut)
def contact_gate_resend(request, kind: str, body: AccountIn):
    site, kind = _site(body.host), contact_gate.check_kind(kind)
    session = _session(site, body.token)
    return contact_gate.gate_send(site, session.member, session, body.token, kind, ip=_ip(body.visitor_ip),
                                  resend=True)


@router.post("/account/contact/{kind}/gate/verify/", response=GateOut)
def contact_gate_verify(request, kind: str, body: ContactCodeIn):
    site, kind = _site(body.host), contact_gate.check_kind(kind)
    session = _session(site, body.token)
    return contact_gate.gate_verify(site, session.member, body.token, kind, code=body.code, ip=_ip(body.visitor_ip))


@router.post("/account/contact/{kind}/new/send/", response=GateOut)
def contact_new_send(request, kind: str, body: ContactValueIn):
    site, kind = _site(body.host), contact_gate.check_kind(kind)
    session = _session(site, body.token)
    return contact_gate.new_send(site, session.member, session, body.token, kind, raw_value=body.value,
                                 ip=_ip(body.visitor_ip))


@router.post("/account/contact/{kind}/new/verify/", response=ContactDoneOut)
def contact_new_verify(request, kind: str, body: ContactCodeIn):
    site, kind = _site(body.host), contact_gate.check_kind(kind)
    session = _session(site, body.token)
    return contact_gate.new_verify(site, session.member, session, body.token, kind, code=body.code,
                                   ip=_ip(body.visitor_ip))
