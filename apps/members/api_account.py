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
from apps.members import contact_gate, contacts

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


class AltEmailIn(AccountIn):
    alt_email: str = ""


class AltEmailCodeIn(AccountIn):
    code: str = ""


class AltEmailOut(Schema):
    alt_email_masked: str
    alt_email_verified: bool
    pending_masked: str


def _alt_out(member, pending=""):
    return {"alt_email_masked": contacts.mask("email", member.alt_email) if member.alt_email else "",
            "alt_email_verified": bool(member.alt_email) and member.alt_email_verified_at is not None,
            "pending_masked": contacts.mask("email", pending) if pending else ""}


@router.post("/account/alt-email/send/", response=AltEmailOut)
def alt_email_send(request, body: AltEmailIn):
    site = _site(body.host)
    member = _session(site, body.token).member
    value = settings_.alt_email_send(site, member, session_raw=body.token, raw_value=body.alt_email,
                                     ip=_ip(body.visitor_ip))
    return _alt_out(member, pending=value)


@router.post("/account/alt-email/verify/", response=AltEmailOut)
def alt_email_verify(request, body: AltEmailCodeIn):
    site = _site(body.host)
    member = _session(site, body.token).member
    member = settings_.alt_email_verify(site, member, session_raw=body.token, code=body.code,
                                        ip=_ip(body.visitor_ip))
    return _alt_out(member)


class LegalIn(AccountIn):
    document: str = ""  # terms | privacy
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
