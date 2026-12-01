"""The Santé rank on a store contact (z8uq9mn888): the owner changes a distributor's rank from that person's
contact. The rank lives on DistributorInvite.rank; set_distributor_rank (apps/members/services.py) writes it.
Shown only while MEMBERS_ENABLED is on (the switch that gates the owner distributors list) and the site is the
Santé template. Ids only in logs and audit."""
from django.conf import settings

from apps.members import services
from apps.members.models import DistributorInvite
from apps.sites import templates


def _on(site):
    return bool(settings.MEMBERS_ENABLED) and site is not None and site.template == templates.SANTE


def invite_for(site, mobile):
    """The site's Santé distributor invite for this mobile, or None. A claimed verified distributor member
    with this mobile first, else an unclaimed invite with this mobile."""
    if not _on(site) or not mobile:
        return None
    base = DistributorInvite.objects.filter(site=site).select_related("claimed_member")
    found = base.filter(
        claimed_member__membership_type="distributor", claimed_member__mobile_state="verified",
        claimed_member__mobile=mobile,
    ).order_by("pk").first()
    return found or base.filter(claimed_member__isnull=True, mobile=mobile).order_by("pk").first()


def block(invite):
    labels = dict(services.RANKS)
    return {
        "invite_id": invite.public_id,
        "rank": invite.rank or None,
        "rank_label": labels.get(invite.rank) if invite.rank else None,
        "ranks": [{"code": c, "label": l} for c, l in services.RANKS],
    }


def sante_rank(scope, mobile):
    """The block for a store (owner_kind "site") contact's full mobile, or None."""
    if not scope.is_site:
        return None
    invite = invite_for(scope.site, mobile)
    return block(invite) if invite else None
