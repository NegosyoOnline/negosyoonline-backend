"""An operator corrects a member's email: the person lost both the password and the mailbox, or the
first admin's address was mistyped. Nothing here is self-service; only the operator command calls it.

The new email starts unconfirmed and the password goes, so the one way back in is Forgot password
with the new email (reset.py), which confirms it."""
from dataclasses import dataclass, replace

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.common.errors import ApiError
from apps.fraternity import audit, passwords
from apps.fraternity.models import ACTIVE, PENDING as CLAIM_PENDING, FraternityClaim, FraternityPassword
from apps.members import contacts, holds, messaging, services as members, sessions
from apps.members.models import PENDING, RECOVERY, VERIFIED, Member, MemberContactAudit, MemberOtpChallenge
from apps.notifications.services import EmailNotSent
from apps.notifications.store_email import send_store_email
from apps.operators import audit as operator_audit
from apps.sites import templates
from apps.sites.models import Site

NO_SITE = "No live fraternity site has that id."
NO_MEMBER = "No member of that site has that current email."
INACTIVE = "That member is suspended or deactivated. Restore them first."
MISTYPED = "The two new emails differ."
INVALID = "The new email is not a valid email address."
UNCHANGED = "The member already has that email."
TAKEN = "That new email belongs to another member of a fraternity site."


class Refused(Exception):
    """Why nothing was written. The text holds no personal value."""


@dataclass(frozen=True)
class Correction:
    member_id: str
    old_masked: str
    new_masked: str
    tell_old: bool  # only a confirmed old address is told
    claim_waiting: bool
    notice_failed: bool = False


def correct(*, site_id, current, new, repeat, operator, reason, apply=False):
    """Without `apply` everything is done and then rolled back, so every refusal shows in the dry
    run. After the commit the old address is told, when it was confirmed."""
    current = (current or "").strip().lower()
    new = (new or "").strip().lower()
    if new != (repeat or "").strip().lower():
        raise Refused(MISTYPED)
    try:
        new = contacts.clean_email(new)
    except ApiError:
        raise Refused(INVALID) from None
    if new == current:
        raise Refused(UNCHANGED)
    try:
        with transaction.atomic():
            site, old, result = _write(site_id, current, new, operator, reason)
            if not apply:
                transaction.set_rollback(True)
    except IntegrityError as exc:  # another member of this site took it meanwhile
        if members.in_use_error(exc) is None:
            raise
        raise Refused(TAKEN) from None
    if apply and result.tell_old and not _tell(site, old):
        return replace(result, notice_failed=True)
    return result


def _write(site_id, current, new, operator, reason):
    """(site, old email, Correction). Call inside a transaction."""
    site = Site.objects.select_for_update(no_key=True).filter(
        public_id=site_id, template=templates.FRATERNITY, deleted_at__isnull=True).first()
    if site is None:
        raise Refused(NO_SITE)
    pk = Member.objects.filter(site=site, email=current).values_list("pk", flat=True).first()
    profile, member = passwords.lock_person(site, pk) if pk else (None, None)
    if member is None or member.email != current:  # changed while we waited for the lock
        raise Refused(NO_MEMBER)
    if profile.status != ACTIVE or member.deactivated_at is not None:
        raise Refused(INACTIVE)
    if members.contact_taken(site, "email", new, exclude=member):
        raise Refused(TAKEN)
    try:
        members.require_free_elsewhere(site, "email", new)
    except ApiError:
        raise Refused(TAKEN) from None

    now = timezone.now()
    tell_old = member.email_state == VERIFIED
    old = member.email
    # The codes before the email: (site, email) is unique, so saving it raises the Member lock to
    # FOR UPDATE, and a resend holding a code's row would then deadlock waiting for its key share.
    _stop_codes(site, member, now)
    member.email, member.email_state, member.email_verified_at = new, PENDING, None
    member.save(update_fields=["email", "email_state", "email_verified_at", "updated_at"])
    _stop_codes(site, member, now)  # again: a resend may have written a new one meanwhile
    FraternityPassword.objects.filter(site=site, profile=profile).delete()
    sessions.revoke_sessions(member, RECOVERY, now=now)

    old_masked, new_masked = contacts.mask("email", old), contacts.mask("email", new)
    operator_audit.record(
        operator, "fraternity_email_corrected", target_type="site", target_id=site.public_id, reason=reason,
        detail={"member": member.public_id},
    )
    audit.note(site, None, "member_email_corrected", profile.public_id)
    MemberContactAudit.objects.create(
        site=site, member=member, kind="subscriber_recovery", field="email", old_masked=old_masked,
        new_masked=new_masked, actor_type="operator", actor_ref=operator.pk)
    claim_waiting = FraternityClaim.objects.filter(site=site, email=new, state=CLAIM_PENDING).exists()
    return site, old, Correction(member.public_id, old_masked, new_masked, tell_old, claim_waiting)


def _stop_codes(site, member, now):
    """Every unused code of this member, whatever it was for."""
    MemberOtpChallenge.objects.filter(
        site=site, member=member, used_at__isnull=True, superseded_at__isnull=True).update(superseded_at=now)


def _tell(site, old):
    """The notice to the old address: no new address, link or code. False when it could not be sent."""
    body = (f"The email on your account was changed on {holds.display(timezone.now())}. "
            "If this was not you, contact your fraternity administrator.")
    try:
        send_store_email(site, to=old, category="fraternity_email_corrected",
                         subject=f"Your {messaging.store_name(site)} email was changed", body=body,
                         log_detail=False)  # a provider's error text may name the address
    except (EmailNotSent, ValueError):
        return False
    return True
