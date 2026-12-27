"""Member sessions. The token is random and shown once; only its SHA-256 is stored, bound to
the site and the member. Every call re-reads the rows: nothing is cached between requests, and
use never extends the fixed 30 days."""
import hashlib
import secrets
from datetime import timedelta

from django.utils import timezone

from apps.members.models import CONTACT_CHANGE, SIGN_OUT, Member, MemberSession

SESSION_LIFETIME = timedelta(days=30)
# A token that starts with this is a reviewer's (apps/members/reviewer.py). "." is never in token_urlsafe().
REVIEW_PREFIX = "rv."


def token_hash(raw):
    return hashlib.sha256(raw.encode()).hexdigest()


def create_session(site, member, *, ip="", now=None, prefix="", not_after=None):
    """(session, raw token). Call it inside the transaction that holds the member row lock."""
    now = now or timezone.now()
    raw = prefix + secrets.token_urlsafe(32)
    expires_at = now + SESSION_LIFETIME
    session = MemberSession.objects.create(
        site=site, member=member, token_hash=token_hash(raw), created_at=now,
        expires_at=min(expires_at, not_after) if not_after else expires_at, ip_advisory=(ip or "")[:45],
    )
    # First sign-in stamp: only while null, so a later session never moves it.
    Member.objects.filter(pk=member.pk, first_signed_in_at__isnull=True).update(first_signed_in_at=session.created_at)
    if member.first_signed_in_at is None:
        member.first_signed_in_at = session.created_at
    return session, raw


def issue_session(site, member, *, ip="", now=None):
    """For the order slice: sign a new member in after checkout. (session, raw token); runs the
    session_issued hooks. The caller hands the raw token to the storefronts server."""
    from apps.members import hooks
    session, raw = create_session(site, member, ip=ip, now=now)
    hooks.run_session_issued_hooks(site, member)
    return session, raw


def recheck(session_pk, member_pk, *, now=None):
    """Inside the caller's transaction, after the member row lock: is this session still live."""
    now = now or timezone.now()
    return (
        MemberSession.objects.select_for_update()
        .filter(pk=session_pk, member_id=member_pk, revoked_at__isnull=True, expires_at__gt=now, member__deactivated_at__isnull=True)
        .first()
    ) is not None


def find_session(site, raw):
    """The live session of this site for this token, or None. The member row is read with it."""
    if not raw or len(raw) > 200:
        return None
    session = (
        MemberSession.objects.select_related("member")
        .filter(
            token_hash=token_hash(raw), site_id=site.pk, member__site_id=site.pk,
            revoked_at__isnull=True, expires_at__gt=timezone.now(), member__deactivated_at__isnull=True,
        )
        .first()
    )
    if session is not None and raw.startswith(REVIEW_PREFIX):
        from apps.members import reviewer  # it imports this module
        return reviewer.guard(session)
    return session


def revoke_session(session, reason=SIGN_OUT, *, now=None):
    MemberSession.objects.filter(pk=session.pk, revoked_at__isnull=True).update(
        revoked_at=now or timezone.now(), revoke_reason=reason
    )


def revoke_sessions(member, reason=CONTACT_CHANGE, *, now=None):
    """Revoke every live session of the member. Returns how many."""
    return MemberSession.objects.filter(member=member, revoked_at__isnull=True).update(
        revoked_at=now or timezone.now(), revoke_reason=reason
    )


def revoke_other_sessions(member, keep_session_pk, reason=CONTACT_CHANGE, *, now=None):
    """Revoke every live session of the member except one (the device making the change). Returns how many."""
    return MemberSession.objects.filter(member=member, revoked_at__isnull=True).exclude(pk=keep_session_pk).update(
        revoked_at=now or timezone.now(), revoke_reason=reason
    )
