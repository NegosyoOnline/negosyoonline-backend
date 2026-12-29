"""The signed-out routes. No answer here tells whether a contact belongs to anyone."""
from typing import Any

from pydantic import SecretStr

from apps.fraternity import claim, gates, reset, signin, web
from apps.sites.models import SiteBusinessProfile

router = web.router()


class Bound(web.Body):
    binding: str = ""


class SigninIn(web.Body):
    email: str = ""
    password: SecretStr = SecretStr("")


class ForgotIn(Bound):
    email: str = ""


class CodeIn(Bound):
    code: str = ""


class ClaimIn(Bound):
    first_name: str = ""
    last_name: str = ""
    batch: Any = None  # judged by fields.batch: a JSON integer
    email: str = ""
    mobile: str = ""
    note: str = ""
    password: SecretStr = SecretStr("")


class ResetIn(CodeIn):
    password: SecretStr = SecretStr("")


def _signed_out_call(body):
    return gates.served_fraternity_site(body.host), web.binding(body.binding), web.ip(body.visitor_ip)


@router.post("/site/")
def site(request, body: web.Body):
    found = gates.served_fraternity_site(body.host)
    profile = SiteBusinessProfile.objects.filter(site=found).first()
    return {
        "display_name": found.display_name,
        "privacy_contact": profile.privacy_contact_email if profile else "",
    }


@router.post("/signin/")
def sign_in(request, body: SigninIn):
    found, ip = gates.served_fraternity_site(body.host), web.ip(body.visitor_ip)
    return signin.sign_in(found, email=body.email, password=body.password.get_secret_value(), ip=ip)


@router.post("/password/forgot/")
def forgot_password(request, body: ForgotIn):
    found, binding, ip = _signed_out_call(body)
    return reset.forgot(found, body.email, binding=binding, ip=ip)


@router.post("/password/resend/")
def resend_password_code(request, body: Bound):
    found, binding, ip = _signed_out_call(body)
    return reset.resend(found, binding=binding, ip=ip)


@router.post("/password/reset/")
def reset_password(request, body: ResetIn):
    found, binding, ip = _signed_out_call(body)
    return reset.reset(found, binding=binding, code=body.code, password=body.password.get_secret_value(), ip=ip)


@router.post("/claim/start/")
def claim_start(request, body: ClaimIn):
    found, binding, ip = _signed_out_call(body)
    typed = body.dict(exclude={"host", "visitor_ip", "binding", "password"})
    return claim.start(found, binding=binding, ip=ip, password=body.password.get_secret_value(), **typed)


@router.post("/claim/resend/")
def claim_resend(request, body: Bound):
    found, binding, ip = _signed_out_call(body)
    return claim.resend(found, binding=binding, ip=ip)


@router.post("/claim/finish/")
def claim_finish(request, body: CodeIn):
    found, binding, ip = _signed_out_call(body)
    return claim.finish(found, binding=binding, code=body.code, ip=ip)
