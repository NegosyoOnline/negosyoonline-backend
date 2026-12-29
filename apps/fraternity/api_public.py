"""The signed-out routes. No answer here tells whether a contact belongs to anyone."""
from typing import Any

from apps.fraternity import claim, gates, signin, web
from apps.sites.models import SiteBusinessProfile

router = web.router()


class Bound(web.Body):
    binding: str = ""


class SigninRequestIn(Bound):
    contact: str = ""


class CodeIn(Bound):
    code: str = ""


class ClaimIn(Bound):
    first_name: str = ""
    last_name: str = ""
    batch: Any = None  # judged by fields.batch: a JSON integer
    email: str = ""
    mobile: str = ""
    note: str = ""
    prove: str = ""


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


@router.post("/signin/request/")
def signin_request(request, body: SigninRequestIn):
    found, binding, ip = _signed_out_call(body)
    return signin.request_code(found, body.contact, binding=binding, ip=ip)


@router.post("/signin/resend/")
def signin_resend(request, body: Bound):
    found, binding, ip = _signed_out_call(body)
    return signin.resend(found, binding=binding, ip=ip)


@router.post("/signin/verify/")
def signin_verify(request, body: CodeIn):
    found, binding, ip = _signed_out_call(body)
    return signin.verify(found, binding=binding, code=body.code, ip=ip)


@router.post("/claim/start/")
def claim_start(request, body: ClaimIn):
    found, binding, ip = _signed_out_call(body)
    typed = body.dict(exclude={"host", "visitor_ip", "binding"})
    return claim.start(found, binding=binding, ip=ip, **typed)


@router.post("/claim/resend/")
def claim_resend(request, body: Bound):
    found, binding, ip = _signed_out_call(body)
    return claim.resend(found, binding=binding, ip=ip)


@router.post("/claim/finish/")
def claim_finish(request, body: CodeIn):
    found, binding, ip = _signed_out_call(body)
    return claim.finish(found, binding=binding, code=body.code, ip=ip)
