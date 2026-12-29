"""Forgot password: a one-time code to the email, then a new password that ends every session.

Every request is answered alike. Nobody eligible gets a decoy challenge, so the limits and the
answer are the same for a known and an unknown email. The platform's code reuse is not used: its
carried count of wrong guesses would tell a member from a stranger."""
import logging

from django.db import transaction
from django.utils import timezone

from apps.fraternity import audit, limits, passwords
from apps.fraternity.models import ACTIVE, FraternityPassword, FraternityProfile
from apps.members import contacts, messaging, otp, sessions, signin as platform
from apps.members.models import (
    PENDING, RECOVERY, VERIFIED, Member, MemberContactAudit, MemberOtpChallenge,
)
from apps.notifications.services import EmailNotSent
from apps.notifications.store_email import send_store_email

logger = logging.getLogger(__name__)

SENT = "If this matches a member, we sent a code to that email."
PURPOSE = passwords.RESET_PURPOSE


def _may_reset(email_state, has_password):
    """A confirmed email always; one only typed (by a claim or the operator) only to set the first
    password."""
    return email_state == VERIFIED or (email_state == PENDING and not has_password)


def _eligible(site, email):
    member = Member.objects.filter(site=site, email=email, deactivated_at__isnull=True).first()
    profile = FraternityProfile.objects.filter(site=site, member=member, status=ACTIVE).first() if member else None
    if profile is None:
        return None
    has_password = FraternityPassword.objects.filter(site=site, profile=profile).exists()
    return member if _may_reset(member.email_state, has_password) else None


def _mail(site, challenge, code):
    name = messaging.store_name(site)
    body = (f"Your password reset code is {code}. It expires in 10 minutes.\n"
            "If you did not ask to reset your password, you can ignore this email. "
            "Never share this code with anyone.")
    rows = MemberOtpChallenge.objects.filter(pk=challenge.pk, delivery="sending")
    try:
        send_store_email(site, to=challenge.target, category="fraternity_password_reset",
                         subject=f"Reset your {name} password", body=body, code=code)
    except (EmailNotSent, ValueError):  # answered like any other request
        logger.warning("password reset email not sent, site %s", site.public_id)
        rows.update(delivery="failed")
    else:
        rows.update(delivery="sent")


def _send(site, email, *, binding, ip):
    # A send that would be refused anyway must not use up the address's own count.
    otp.check_send_allowed(site, purpose=PURPOSE, requested=email, binding_raw=binding)
    # Each limit is checked before the other counts, so a refused try uses up neither.
    limits.check_code_send(site, PURPOSE, email, ip)
    otp.throttle_signed_out(site, ip)
    limits.count_code_send(site, PURPOSE, email, ip)
    member = _eligible(site, email)
    challenge, code = otp.open_challenge(
        site, purpose=PURPOSE, channel="email", target=email, requested=email, binding_raw=binding,
        member=member, decoy=member is None)
    if code is not None:
        _mail(site, challenge, code)


def _paced(call):
    """The answer is padded to the platform's floor, mail included."""
    started = platform.clock()
    try:
        call()
    finally:
        platform.pad(started)
    return {"step": "code", "message": SENT, "resend_after_seconds": otp.RESEND_SECONDS}


def forgot(site, email, *, binding, ip):
    email = contacts.clean_email(email)
    return _paced(lambda: _send(site, email, binding=binding, ip=ip))


def resend(site, *, binding, ip):
    def again():
        last = otp.latest_recent(site, purpose=PURPOSE, binding_raw=binding)
        if last is None:
            raise otp.error("expired")
        _send(site, last.requested_contact, binding=binding, ip=ip)

    return _paced(again)


def reset(site, *, binding, code, password, ip):
    """Never call it inside a transaction: a wrong guess must stay counted. No session is given."""
    waiting = otp.latest_open(site, purpose=PURPOSE, binding_raw=binding)
    # Judged before the code is used, and only against the email the caller typed: a rule that read
    # the member's name here would tell a member from a stranger.
    passwords.validate("password", password, email=waiting.requested_contact if waiting else "")
    otp.throttle_verify(ip)
    challenge = otp.verify_challenge(site, purpose=PURPOSE, binding_raw=binding, code=code)
    encoded = passwords.hashed(password)
    now = timezone.now()
    with transaction.atomic():
        profile, member = passwords.lock_person(site, challenge.member_id)
        if (profile is None or member.email != challenge.target or member.deactivated_at is not None
                or profile.status != ACTIVE):
            raise otp.error("expired")  # changed or suspended after the code was sent
        row = FraternityPassword.objects.filter(site=site, profile=profile).first()
        if not _may_reset(member.email_state, row is not None):
            raise otp.error("expired")
        if row is None:
            FraternityPassword.objects.create(site=site, profile=profile, password=encoded, set_at=now)
        else:
            row.password, row.set_at = encoded, now
            row.save(update_fields=["password", "set_at", "updated_at"])
        if member.email_state == PENDING:
            member.email_state, member.email_verified_at = VERIFIED, now
            member.save(update_fields=["email_state", "email_verified_at", "updated_at"])
            MemberContactAudit.objects.create(
                site=site, member=member, kind="first_verification", field="email",
                new_masked=contacts.mask("email", member.email), actor_type="member", actor_ref=member.pk,
                ip_advisory=(ip or "")[:45])
        passwords.drop_reset_codes(site, member, now)
        sessions.revoke_sessions(member, RECOVERY, now=now)
        audit.note(site, profile, "password_set" if row is None else "password_reset", profile.public_id)
    return {"reset": True}
