"""Sign-in: the platform's member codes (apps/members/signin.py, unchanged) with the fraternity's
wording. Every request is answered alike, whether or not the contact belongs to anyone."""
from apps.common.errors import ApiError
from apps.fraternity import gates, profiles
from apps.fraternity.models import ACTIVE, FraternityProfile
from apps.members import otp, sessions
from apps.members import signin as member_signin

SENT = "If this matches a member, we sent a code. If none arrives, try your email address."
SUSPENDED = "Your account is suspended. Please contact your fraternity administrator."


def suspended():
    return ApiError("account_suspended", SUSPENDED, status=403)


def paced(call):
    """Run a send step. A code email leaves only after the rows are written, and the answer is then
    padded to the platform's floor, so neither the answer nor the time tells a member from a stranger."""
    started = member_signin.clock()
    deferred = []
    try:
        call(deferred.append)
        for send in deferred:
            send()
    finally:
        member_signin.pad(started)
    return {"step": "code", "message": SENT, "resend_after_seconds": otp.RESEND_SECONDS}


def request_code(site, contact, *, binding, ip):
    return paced(lambda defer: member_signin.request_code(
        site, contact, binding_raw=binding, ip=ip, defer=defer, member_flow=False))


def resend(site, *, binding, ip):
    return paced(lambda defer: member_signin.resend(
        site, binding_raw=binding, ip=ip, defer=defer, member_flow=False))


def verify(site, *, binding, code, ip):
    """{token, me}, or ApiError."""
    try:
        member, token = member_signin.verify(site, binding_raw=binding, code=code, ip=ip)
    except ApiError as error:
        if error.code == "member_inactive":
            raise suspended() from None
        raise
    profile = FraternityProfile.objects.filter(site=site, member=member).first()
    if profile is None or profile.status != ACTIVE:
        sessions.revoke_sessions(member, "sign_out")
        raise gates.signed_out() if profile is None else suspended()
    profile.member = member
    return {"token": token, "me": profiles.me_out(profile)}
