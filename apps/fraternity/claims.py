"""The admin's queue of claims. Approval is the only way a person becomes a Member of a fraternity
site (besides the operator's first admin)."""
from django.db import transaction
from django.utils import timezone

from apps.common.errors import ApiError
from apps.fraternity import audit, gates, matching, people, profiles, provision
from apps.fraternity.locks import lock_admin
from apps.fraternity.models import (
    APPROVED, PENDING, PROVED_EMAIL, REJECTED, FraternityClaim, FraternityPassword, FraternityRosterEntry,
)
from apps.members import contacts
from apps.members.models import UNVERIFIED, VERIFIED, Member, MemberContactAudit


def claim_out(claim):
    entry = matching.find(claim) if claim.state == PENDING else claim.match
    return {
        "id": claim.public_id,
        "first_name": claim.first_name,
        "last_name": claim.last_name,
        "batch": claim.batch,
        "email": claim.email,
        "mobile": claim.mobile,
        "proved": claim.proved_channel,
        "note": claim.note,
        "created_at": claim.created_at.isoformat(),
        "state": claim.state,
        "match": None if entry is None else {
            "id": entry.public_id,
            "name": f"{entry.first_name} {entry.last_name}",
            "batch": entry.batch,
            "same": matching.same(claim, entry),
        },
    }


def _pending(gate, public_id):
    claim = gates.row(FraternityClaim, gate.site, public_id, lock=True)
    if claim.state != PENDING:
        raise people.decided()
    return claim


@transaction.atomic
def approve(gate, public_id, roster_id=None):
    """The Member, the profile, the roster link and the claim's state, or nothing. A contact held
    elsewhere is refused with 409 contact_in_use.

    The contact the claim proved starts confirmed. The other one stays unconfirmed and is not a way to
    sign in: the member signs in with the proved one and confirms the other in Account Settings."""
    lock_admin(gate)
    claim = _pending(gate, public_id)
    entry = None
    if roster_id:
        entry = gates.row(FraternityRosterEntry, gate.site, roster_id, lock=True)
        if entry.profile_id is not None:
            raise ApiError("roster_linked", "This roster line already belongs to a member.", status=409)
    profile = provision.add_profile(
        gate.site, first_name=claim.first_name, last_name=claim.last_name, batch=claim.batch,
        email=claim.email, mobile=claim.mobile, approved_by=gate.profile,
        email_state=UNVERIFIED,
    )
    member = profile.member
    field = "email" if claim.proved_channel == PROVED_EMAIL else "mobile"
    Member.objects.filter(pk=member.pk).update(
        **{f"{field}_state": VERIFIED, f"{field}_verified_at": claim.proved_at})
    member.refresh_from_db()
    MemberContactAudit.objects.create(
        site=gate.site, member=member, kind="first_verification", field=field,
        new_masked=contacts.mask(field, getattr(member, field)), actor_type="member", actor_ref=member.pk)
    if entry is not None:
        entry.profile = profile
        entry.save(update_fields=["profile", "updated_at"])
        claim.match = entry
    if claim.password:  # without one, the member uses "Forgot password"
        FraternityPassword.objects.create(
            site=gate.site, profile=profile, password=claim.password, set_at=timezone.now())
        audit.note(gate.site, gate.profile, "password_set", profile.public_id)
    claim.state, claim.decided_at, claim.decided_by, claim.password = APPROVED, timezone.now(), gate.profile, ""
    claim.save(update_fields=["match", "state", "decided_at", "decided_by", "password", "updated_at"])
    audit.note(gate.site, gate.profile, "claim_approved", claim.public_id, member=profile.public_id,
                 roster=entry.public_id if entry else "")
    return profiles.me_out(profile)


@transaction.atomic
def reject(gate, public_id, reason):
    lock_admin(gate)
    claim = _pending(gate, public_id)
    claim.state, claim.decided_at, claim.decided_by, claim.reason = REJECTED, timezone.now(), gate.profile, reason
    claim.password = ""
    claim.save(update_fields=["state", "decided_at", "decided_by", "reason", "password", "updated_at"])
    audit.note(gate.site, gate.profile, "claim_rejected", claim.public_id)
    return claim_out(claim)
