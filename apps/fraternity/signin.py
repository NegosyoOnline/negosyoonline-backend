"""Sign-in with email and password. A wrong email, a wrong password, an unconfirmed email and a
member without a password get one answer, after one hash check and the platform's time floor, so
neither tells a member from a stranger. Mobile never signs in here, and nothing of the platform's
code sign-in is used but its clock."""
import hashlib

from django.db import transaction
from django.utils import timezone

from apps.common import throttle
from apps.common.errors import ApiError
from apps.fraternity import passwords, profiles
from apps.fraternity.models import ACTIVE, FraternityPassword
from apps.members import contacts, sessions, signin as platform
from apps.members.models import VERIFIED, Member

WRONG = "That email and password do not match."
SUSPENDED = "Your account is suspended. Please contact your fraternity administrator."
EMAIL_LIMIT = ("fraternity-signin-email", 10, 15 * 60)  # per site and email, known or not
IP_LIMIT = ("fraternity-signin-ip", 30, 10 * 60)


def wrong():
    return ApiError("wrong_credentials", WRONG)


def suspended():
    return ApiError("account_suspended", SUSPENDED, status=403)


def _count(site, email, ip):
    """Before anything is looked up or checked."""
    if ip:
        throttle.hit(IP_LIMIT[0], ip, limit=IP_LIMIT[1], window=IP_LIMIT[2])
    key = f"{site.pk}:{hashlib.sha256(email.encode('utf-8', 'replace')).hexdigest()}"
    throttle.hit(EMAIL_LIMIT[0], key, limit=EMAIL_LIMIT[1], window=EMAIL_LIMIT[2])


def sign_in(site, *, email, password, ip):
    """{token, me}, or ApiError."""
    started = platform.clock()
    try:
        return _sign_in(site, email=email, password=password, ip=ip)
    finally:
        platform.pad(started)


def _sign_in(site, *, email, password, ip):
    email = (email or "").strip().lower()
    _count(site, email, ip)
    try:
        email = contacts.clean_email(email)
    except ApiError:
        email = ""
    member = Member.objects.filter(site=site, email=email, email_state=VERIFIED).first() if email else None
    row = FraternityPassword.objects.filter(site=site, profile__member=member).first() if member else None
    encoded = row.password if row else ""
    right, outdated = passwords.check(password, encoded)
    if not right:
        raise wrong()
    return _open_session(site, member.pk, email=email, encoded=encoded,
                         upgrade=password if outdated else None, ip=ip)


def _open_session(site, member_pk, *, email, encoded, upgrade, ip):
    """The session, made under the Member row lock after everything the check relied on is read
    again: a reset, an email change or a suspension that ran meanwhile wins."""
    with transaction.atomic():
        profile, member = passwords.lock_person(site, member_pk)
        if profile is None or member.email != email or member.email_state != VERIFIED:
            raise wrong()
        row = FraternityPassword.objects.filter(site=site, profile=profile).first()
        if row is None or row.password != encoded:
            raise wrong()
        if member.deactivated_at is not None or profile.status != ACTIVE:
            raise suspended()
        if upgrade is not None:
            row.password = passwords.hashed(upgrade)
            row.save(update_fields=["password", "updated_at"])
        _, token = sessions.create_session(site, member, ip=ip, now=timezone.now())
        return {"token": token, "me": profiles.me_out(profile)}
