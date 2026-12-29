"""The signed-in member's own routes, the dashboard and the directory. The person is always the
session's: no route takes a member from the body."""
from typing import Any

from ninja import File, Form
from ninja.files import UploadedFile
from pydantic import SecretStr, StrictBool

from apps.common import throttle
from apps.common.errors import ApiError
from apps.fraternity import account, directory, forms, gates, password_change, profiles, web
from apps.members import account_settings, contact_gate, sessions
from apps.members.models import SIGN_OUT, Member

router = web.router()
CONTACT_KINDS = ("email", "mobile")
BASE_FIELDS = {"host", "visitor_ip", "token"}


class ProfileIn(web.Private):
    first_name: str | None = None
    last_name: str | None = None
    city: str | None = None
    profession: str | None = None
    business: str | None = None
    link: str | None = None


class PreferencesIn(web.Private):
    share_contact: StrictBool | None = None
    sms_opt_in: StrictBool | None = None


class PasswordIn(web.Private):
    current_password: SecretStr = SecretStr("")
    new_password: SecretStr = SecretStr("")


class BatchIn(web.Private):
    batch: Any = None


class KindIn(web.Private):
    kind: str = ""


class KindCodeIn(KindIn):
    code: str = ""


class KindValueIn(KindIn):
    value: str = ""


class SearchIn(web.Paged):
    q: str = ""
    batch: Any = None
    city: str = ""
    profession: str = ""


def _gate(body):
    return gates.member_gate(body.host, body.token)


def _me(gate):
    return {"me": profiles.me_out(gate.profile)}


@router.post("/me/")
def me(request, body: web.Private):
    return _me(_gate(body))


@router.post("/me/update/")
def update(request, body: ProfileIn):
    gate = _gate(body)
    account.update(gate, body.dict(exclude_unset=True, exclude=BASE_FIELDS))
    return _me(gate)


@router.post("/me/preferences/")
def preferences(request, body: PreferencesIn):
    gate = _gate(body)
    account.preferences(gate, body.dict(exclude=BASE_FIELDS))
    return _me(gate)


@router.post("/me/batch/")
def ask_batch(request, body: BatchIn):
    gate = _gate(body)
    account.ask_batch(gate, body.batch)
    return _me(gate)


@router.post("/me/batch/cancel/")
def cancel_batch(request, body: web.Private):
    gate = _gate(body)
    account.cancel_batch(gate)
    return _me(gate)


@router.post("/me/photo/")
def save_photo(request, body: Form[web.Private], file: File[UploadedFile] = None):
    gate = _gate(body)
    forms.only(request)
    if file is None:
        raise ApiError("invalid_image", "Choose a photo.", fields={"file": ["Choose a photo."]})
    throttle.hit("member-avatar", gate.member.pk, limit=20, window=3600)
    try:
        account_settings.save_avatar(gate.site, gate.member, file)
    except ApiError as error:
        if error.fields and "image" in error.fields:
            error.fields = {"file": error.fields["image"]}
        raise
    return _me(gate)


@router.post("/me/photo/delete/")
def delete_photo(request, body: web.Private):
    gate = _gate(body)
    account_settings.delete_avatar(gate.site, gate.member)
    return _me(gate)


def _contact(body):
    """(gate, kind). Only the email and the mobile are a fraternity member's to change."""
    gate = _gate(body)
    if body.kind not in CONTACT_KINDS:
        raise web.invalid("kind", "Choose email or mobile.")
    return gate, body.kind


@router.post("/me/contact/gate-send/")
def gate_send(request, body: KindIn):
    gate, kind = _contact(body)
    return contact_gate.gate_send(gate.site, gate.member, gate.session, gate.token, kind, ip=web.ip(body.visitor_ip))


@router.post("/me/contact/gate-verify/")
def gate_verify(request, body: KindCodeIn):
    gate, kind = _contact(body)
    return contact_gate.gate_verify(gate.site, gate.member, gate.token, kind, code=body.code, ip=web.ip(body.visitor_ip))


@router.post("/me/contact/new-send/")
def new_send(request, body: KindValueIn):
    gate, kind = _contact(body)
    return contact_gate.new_send(gate.site, gate.member, gate.session, gate.token, kind, raw_value=body.value,
                                 ip=web.ip(body.visitor_ip))


@router.post("/me/contact/new-verify/")
def new_verify(request, body: KindCodeIn):
    gate, kind = _contact(body)
    done = contact_gate.new_verify(gate.site, gate.member, gate.session, gate.token, kind, code=body.code,
                                   ip=web.ip(body.visitor_ip))
    gate.profile.member = Member.objects.get(pk=gate.member.pk, site=gate.site)
    return {**done, **_me(gate)}


@router.post("/me/password/")
def change_password(request, body: PasswordIn):
    return {"ended": password_change.change(
        _gate(body), current=body.current_password.get_secret_value(),
        new=body.new_password.get_secret_value())}


@router.post("/signout/")
def signout(request, body: web.Private):
    sessions.revoke_session(_gate(body).session)
    return {"ok": True}


@router.post("/signout-others/")
def signout_others(request, body: web.Private):
    gate = _gate(body)
    return {"ended": sessions.revoke_other_sessions(gate.member, gate.session.pk, SIGN_OUT)}


@router.post("/dashboard/")
def dashboard(request, body: web.Private):
    return directory.dashboard(_gate(body))


@router.post("/members/")
def members(request, body: SearchIn):
    return directory.members(_gate(body), q=body.q, batch=body.batch, city=body.city, profession=body.profession,
                             page=body.page)


@router.post("/members/photo/")
def member_photo(request, body: web.ById):
    return directory.photo(_gate(body), body.id)
