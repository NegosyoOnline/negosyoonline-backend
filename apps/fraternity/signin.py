"""Sign-in: the platform's member codes (apps/members/signin.py, unchanged) with the fraternity's
wording. Every request is answered alike, whether or not the contact belongs to anyone.

One rule of its own: no sign-in code is texted to a mobile that is not verified. Nobody has shown that
such a number is the member's (a claim or the operator only typed it), so it is answered exactly as an
unknown number. The member signs in by email and confirms the mobile in Account Settings."""
from apps.common.errors import ApiError
from apps.fraternity import gates, profiles
from apps.fraternity.models import ACTIVE, FraternityProfile
from apps.members import contacts, otp, sessions
from apps.members import signin as member_signin
from apps.members.models import VERIFIED, Member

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


def _unproved_mobile(site, kind, value):
    """Would the platform text this typed mobile to a member who never proved it? An overseas mobile
    whose code goes to the verified email is not texted, so it is not one."""
    if kind != "mobile":
        return False
    match = member_signin._match(site, kind, value)
    return match is not None and match[1] == "sms" and match[0].mobile_state != VERIFIED


def _send(site, contact, *, binding, ip, defer):
    kind, value = contacts.parse_identifier(contact)
    if not _unproved_mobile(site, kind, value):
        member_signin.request_code(site, contact, binding_raw=binding, ip=ip, defer=defer, member_flow=False)
        return
    # The path of an unknown number in member_signin.request_code, step for step.
    otp.throttle_signed_out(site, ip)
    otp.check_send_allowed(site, purpose="signin", requested=value, binding_raw=binding)
    member_signin._mobile_prechecks(site, value)
    if member_signin._sms_refused(site):
        member_signin._offer_without_sending(site, value, None, binding)
    else:
        otp.open_challenge(site, purpose="signin", channel="sms", target=value, requested=value,
                           binding_raw=binding, decoy=True)


def request_code(site, contact, *, binding, ip):
    return paced(lambda defer: _send(site, contact, binding=binding, ip=ip, defer=defer))


def resend(site, *, binding, ip):
    """Not member_signin.resend: that one calls the platform's request_code and would pass the rule by."""
    def again(defer):
        last = otp.latest_recent(site, purpose="signin", binding_raw=binding)
        if last is None:
            raise otp.error("expired")
        _send(site, last.requested_contact, binding=binding, ip=ip, defer=defer)

    return paced(again)


def _refuse_texted_unproved(site, binding):
    """The second lock: the platform's verify would confirm the mobile on its first right code, so a
    texted code of an unconfirmed mobile is withdrawn before it is checked."""
    row = otp.latest_open(site, purpose="signin", binding_raw=binding)
    if row is None or row.channel != "sms" or row.member_id is None:
        return
    if not Member.objects.filter(pk=row.member_id, site=site, mobile_state=VERIFIED).exists():
        otp.mark_held(row.pk)
        raise otp.error("expired")


def verify(site, *, binding, code, ip):
    """{token, me}, or ApiError."""
    _refuse_texted_unproved(site, binding)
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
