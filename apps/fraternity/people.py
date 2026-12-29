"""What an admin does to people. Every change is audited, and every one that could remove an admin
takes the site row lock first and checks the acting admin again under it (locks.py), so two admins
cannot take each other out at once."""
from django.db import transaction
from django.utils import timezone

from apps.common.errors import ApiError
from apps.fraternity import account, audit, gates, profiles
from apps.fraternity.locks import lock_admin
from apps.fraternity.models import (
    ACTIVE, ADMIN, APPROVED, PENDING, REJECTED, ROLES, SUSPENDED, FraternityBatchChange, FraternityProfile,
)
from apps.members import sessions
from apps.members.models import DEACTIVATED, Member

LAST_ADMIN = "This is the only active admin. Make another member an admin first."
DECIDED = "This request was already decided."


def decided():
    return ApiError("already_decided", DECIDED, status=409)


def locked_profile(site, public_id):
    profile = gates.row(FraternityProfile, site, public_id, lock=True, no_key=True)
    profile.member = Member.objects.select_for_update(no_key=True).get(pk=profile.member_id, site=site)
    return profile


def _keep_an_admin(profile):
    if profile.role != ADMIN or profile.status != ACTIVE:
        return
    others = FraternityProfile.objects.filter(
        site_id=profile.site_id, role=ADMIN, status=ACTIVE, member__deactivated_at__isnull=True).exclude(pk=profile.pk)
    if not others.exists():
        raise ApiError("last_admin", LAST_ADMIN, status=409)


@transaction.atomic
def correct(gate, public_id, data):
    """A data correction. A batch corrected here closes the person's own pending request."""
    lock_admin(gate)
    profile = locked_profile(gate.site, public_id)
    cleaned = account.clean_person(data)
    changed = sorted(key for key, value in cleaned.items() if value != getattr(profile, key))
    account.save_person(profile, {key: cleaned[key] for key in changed})
    if "batch" in changed:
        FraternityBatchChange.objects.filter(profile=profile, state=PENDING).update(
            state=REJECTED, decided_at=timezone.now(), decided_by=gate.profile, updated_at=timezone.now())
    if changed:
        audit.note(gate.site, gate.profile, "member_corrected", profile.public_id, fields=changed)
    return profiles.me_out(profile)


@transaction.atomic
def set_role(gate, public_id, role):
    if role not in dict(ROLES):
        raise ApiError("invalid_request", "Some values are missing or invalid.",
                       fields={"role": ["Choose member or admin."]})
    lock_admin(gate)
    profile = locked_profile(gate.site, public_id)
    if profile.role != role:
        if role != ADMIN:
            _keep_an_admin(profile)
        old, profile.role = profile.role, role
        profile.save(update_fields=["role", "updated_at"])
        audit.note(gate.site, gate.profile, "role_changed", profile.public_id, old=old, new=role)
    return profiles.me_out(profile)


@transaction.atomic
def suspend(gate, public_id, reason):
    """The profile, the Member and every session change together or not at all."""
    lock_admin(gate)
    profile = locked_profile(gate.site, public_id)
    if profile.status != SUSPENDED:
        _keep_an_admin(profile)
        now = timezone.now()
        profile.status, profile.status_reason = SUSPENDED, reason
        profile.save(update_fields=["status", "status_reason", "updated_at"])
        Member.objects.filter(pk=profile.member_id).update(deactivated_at=now, updated_at=now)
        ended = sessions.revoke_sessions(profile.member, DEACTIVATED)
        audit.note(gate.site, gate.profile, "member_suspended", profile.public_id, sessions_ended=ended)
    return profiles.me_out(profile)


@transaction.atomic
def restore(gate, public_id, reason):
    lock_admin(gate)
    profile = locked_profile(gate.site, public_id)
    if profile.status == SUSPENDED:
        profile.status, profile.status_reason = ACTIVE, reason
        profile.save(update_fields=["status", "status_reason", "updated_at"])
        Member.objects.filter(pk=profile.member_id).update(deactivated_at=None, updated_at=timezone.now())
        audit.note(gate.site, gate.profile, "member_restored", profile.public_id)
    return profiles.me_out(profile)


@transaction.atomic
def decide_batch(gate, public_id, approve):
    lock_admin(gate)
    row = gates.row(FraternityBatchChange, gate.site, public_id, lock=True)
    if row.state != PENDING:
        raise decided()
    if approve:
        profile = locked_profile(gate.site, row.profile.public_id)
        profile.batch = row.to_batch
        profile.save(update_fields=["batch", "updated_at"])
    row.state, row.decided_at, row.decided_by = APPROVED if approve else REJECTED, timezone.now(), gate.profile
    row.save(update_fields=["state", "decided_at", "decided_by", "updated_at"])
    audit.note(gate.site, gate.profile, "batch_change_approved" if approve else "batch_change_rejected",
                 row.public_id, member=row.profile.public_id)
