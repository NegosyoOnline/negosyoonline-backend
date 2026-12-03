"""The main group of a store contact (MAIN-GROUP-IN-EDIT, z8uq9mn888; Coach Ed, 2026-12-02): the owner changes which of the
four built-in Santé groups a Legacy person is in from that person's contact edit. The choice is stored as the
invite's Type and rank (DistributorInvite.membership_type and .rank) and, when the invite is claimed, as the claimed
Member's Type (as the claim does). The groups follow through apps/members/auto_groups.py.
Shown only while MEMBERS_ENABLED is on (the switch that gates the owner distributors list) and the site is the
Santé template. Ids and codes only in logs and audit."""
from django.conf import settings
from django.db import transaction

from apps.common.errors import ApiError
from apps.members import auto_groups as status_map
from apps.members import services
from apps.members.models import DISTRIBUTOR_TYPE, MEMBER_TYPE, DistributorInvite, Member
from apps.operators import audit
from apps.sites import templates

CHOICES = [  # (group, [(code, label)]) in funnel order
    ("Members", [("member", "Member")]),
    ("Distributors", [("distributor", "Distributor"), ("director", "Director"), ("senior_director", "Senior Director")]),
    ("Executive Directors", [("executive_director", "Executive Director"), ("gold_ed", "Gold ED"), ("platinum_ed", "Platinum ED")]),
    ("Diamond EDs", [("diamond_ed", "Diamond ED")]),
]
LABELS = {code: label for _, options in CHOICES for code, label in options}
GROUP_OF = {code: group for group, options in CHOICES for code, _ in options}
NOTE_PACK_ONLY = "Becomes a distributor by claiming from the Legacy list"
NOTE_PENDING_CLAIM = "Applies when they claim from the Legacy list"  # z8uq9mphbm: the groups follow only a claimed invite


def _on(site):
    return bool(settings.MEMBERS_ENABLED) and site is not None and site.template == templates.SANTE


def invite_for(site, mobile):
    """The site's Legacy invite for this mobile, or None. A claimed verified member with this mobile first
    (a Member or a Distributor), else an unclaimed invite with this mobile."""
    if not _on(site) or not mobile:
        return None
    base = DistributorInvite.objects.filter(site=site).select_related("claimed_member")
    found = base.filter(claimed_member__mobile_state="verified", claimed_member__mobile=mobile).order_by("pk").first()
    return found or base.filter(claimed_member__isnull=True, mobile=mobile).order_by("pk").first()


def choice_of(invite):
    if invite.membership_type == MEMBER_TYPE:
        return "member"
    return invite.rank if invite.rank in LABELS else "distributor"


def _options():
    return [{"group": group, "options": [{"code": c, "label": l} for c, l in options]} for group, options in CHOICES]


def block(invite):
    choice = choice_of(invite)
    data = {
        "editable": True, "choice": choice, "choice_label": LABELS[choice], "group": GROUP_OF[choice],
        "choices": _options(), "pending_claim": invite.claimed_member_id is None,
    }
    if data["pending_claim"]:  # an unclaimed invite sets the Legacy row only; the groups move once it is claimed
        data["note"] = NOTE_PENDING_CLAIM
    return data


def _pack_only_member(site, mobile):
    member = Member.objects.filter(site=site, mobile=mobile, mobile_state="verified").first()
    if member is None or member.membership_type == DISTRIBUTOR_TYPE or not status_map.has_verified_pack(member):
        return None
    return member


def main_group(scope, mobile):
    """The block for a store (owner_kind "site") contact's full mobile, or None."""
    if not scope.is_site or not _on(scope.site):
        return None
    invite = invite_for(scope.site, mobile)
    if invite is not None:
        return block(invite)
    if _pack_only_member(scope.site, mobile) is not None:
        return {"editable": False, "choice": "member", "choice_label": "Member", "group": "Members", "note": NOTE_PACK_ONLY}
    return None


def validate(scope, mobile, code):
    """The invite to change, or an ApiError 400 for a code that is unknown or a person whose group is fixed."""
    if code not in LABELS:
        raise ApiError("invalid_request", "Some values are missing or invalid.",
                       fields={"main_group": ["Choose one of the listed groups."]})
    invite = invite_for(scope.site, mobile) if scope.is_site else None
    if invite is None:
        raise ApiError("invalid_request", "Some values are missing or invalid.", fields={
            "main_group": ["This person's main group can't be changed here."]})
    return invite


def apply(site, invite_id, code):
    """Write the choice (call inside the caller's transaction). Type and rank on the invite, the Type on the claimed
    member, one audit entry (ids and codes only), then the auto groups follow."""
    new_type = MEMBER_TYPE if code == "member" else DISTRIBUTOR_TYPE
    new_rank = code if code in services.RANK_CODES else None
    with transaction.atomic():
        invite = DistributorInvite.objects.select_for_update(of=("self",)).select_related("claimed_member").get(pk=invite_id, site=site)
        old_type, old_rank = invite.membership_type, invite.rank
        if (old_type, old_rank) == (new_type, new_rank) and (
                invite.claimed_member is None or invite.claimed_member.membership_type == new_type):
            return invite
        invite.membership_type, invite.rank = new_type, new_rank
        invite.save(update_fields=["membership_type", "rank", "updated_at"])
        member = invite.claimed_member
        if member is not None and member.membership_type != new_type:
            member.membership_type = new_type
            member.save(update_fields=["membership_type", "updated_at"])
        audit.record(
            None, "members_distributor_main_group_changed", target_type="site", target_id=site.public_id,
            detail={"invite": invite.public_id, "old_type": old_type, "new_type": new_type,
                    "old_rank": old_rank, "new_rank": new_rank},
        )
        if member is not None:
            services._auto_groups(member)
    return invite
