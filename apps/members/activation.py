"""Set a member inactive and reactivate (z8uq9mtbwh, item 5; store owner only, done by Coach Ed's rulings log entry
MEMBER-SET-INACTIVE). Inactive means one thing: the person cannot sign in or claim, and the sessions she had are revoked. Nothing
else changes: orders, referral-link crediting and the downline stay exactly as they are (those questions are held for Coach Ed).
An invite that is not claimed yet can be set inactive too; it then cannot be claimed. Each change writes one audit entry (ids only)."""
from django.db import transaction
from django.utils import timezone

from apps.common.errors import ApiError
from apps.members import sessions
from apps.members.models import DEACTIVATED, DistributorInvite, Member
from apps.operators import audit

MESSAGE = "This account is inactive. Please contact the store owner."


def refused():
    return ApiError("member_inactive", MESSAGE, status=403)


def _target(site, public_id):
    """(member or None, invites): a member of the site, or an invite of the site (its claimed member is then the target)."""
    member = Member.objects.select_for_update().filter(site=site, public_id=public_id).first()
    if member is not None:
        return member, list(DistributorInvite.objects.select_for_update().filter(site=site, claimed_member=member))
    invite = DistributorInvite.objects.select_for_update().filter(site=site, public_id=public_id).first()
    if invite is None:
        raise ApiError("not_found", "Not found.", status=404)
    if invite.claimed_member_id is not None:
        member = Member.objects.select_for_update().get(pk=invite.claimed_member_id)
        return member, list(DistributorInvite.objects.select_for_update().filter(site=site, claimed_member=member))
    return None, [invite]


def _answer(member, invites):
    rows = [member] if member is not None else invites
    return {"id": (member or invites[0]).public_id, "inactive": rows[0].deactivated_at is not None,
            "deactivated_at": rows[0].deactivated_at.isoformat() if rows[0].deactivated_at else None}


OWNER_MESSAGE = "You can't set the store owner as inactive."


def set_inactive(site, public_id, account, *, via="owner"):
    """Idempotent. Revokes the member's sessions. Returns the new state. The store owner's own member is refused (403)."""
    with transaction.atomic():
        member, invites = _target(site, public_id)
        if member is not None and member.pk == site.owner_member_id:
            raise ApiError("forbidden", OWNER_MESSAGE, status=403)
        now = timezone.now()
        changed = False
        for row in ([member] if member is not None else []) + invites:
            if row.deactivated_at is None:
                row.deactivated_at, row.deactivated_by = now, account
                row.save(update_fields=["deactivated_at", "deactivated_by"] + (["updated_at"] if hasattr(row, "updated_at") else []))
                changed = True
        revoked = sessions.revoke_sessions(member, DEACTIVATED, now=now) if member is not None else 0
        if changed:
            audit.record(None, "members_member_set_inactive", target_type="member" if member is not None else "invite",
                         target_id=(member or invites[0]).public_id,
                         detail={"site": site.public_id, "via": via, "sessions_revoked": revoked})
        return _answer(member, invites)


def reactivate(site, public_id, account, *, via="owner"):
    """Idempotent. Sessions revoked at deactivation stay revoked: she signs in again."""
    with transaction.atomic():
        member, invites = _target(site, public_id)
        changed = False
        for row in ([member] if member is not None else []) + invites:
            if row.deactivated_at is not None:
                row.deactivated_at, row.deactivated_by = None, None
                row.save(update_fields=["deactivated_at", "deactivated_by"] + (["updated_at"] if hasattr(row, "updated_at") else []))
                changed = True
        if changed:
            audit.record(None, "members_member_reactivated", target_type="member" if member is not None else "invite",
                         target_id=(member or invites[0]).public_id, detail={"site": site.public_id, "via": via})
        return _answer(member, invites)
