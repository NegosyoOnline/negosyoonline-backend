"""The Santé status of a person, in one place (AUTO-GROUPS, z8uq9mn888; map approved by Coach Ed,
"Groups map OK", 2026-12-01). Which store Contacts group a person belongs in follows from it.

    a distributor with no rank, Director or Senior Director      -> distributor
    a distributor who is Executive Director, Gold ED, Platinum ED -> executive_director
    a distributor who is Diamond ED                               -> diamond_ed
    a claimed Legacy person of Type Member (no pack needed)       -> member  (MAIN-GROUP-IN-EDIT, B1)
    otherwise a verified Membership Pack (benefits_active_at set) -> member
    otherwise                                                     -> None

A distributor who also bought a pack counts as a distributor. A member whose payment is not verified
yet is in no group.
"""
from .models import DISTRIBUTOR_TYPE, DistributorInvite, Member
from .types import AFFILIATE

MEMBER, DISTRIBUTOR, EXECUTIVE_DIRECTOR, DIAMOND_ED = "member", "distributor", "executive_director", "diamond_ed"

STATUS_BY_RANK = {
    None: DISTRIBUTOR,
    "director": DISTRIBUTOR,
    "senior_director": DISTRIBUTOR,
    "executive_director": EXECUTIVE_DIRECTOR,
    "gold_ed": EXECUTIVE_DIRECTOR,
    "platinum_ed": EXECUTIVE_DIRECTOR,
    "diamond_ed": DIAMOND_ED,
}
STATUSES = (MEMBER, DISTRIBUTOR, EXECUTIVE_DIRECTOR, DIAMOND_ED)
LABELS = {
    MEMBER: "Members", DISTRIBUTOR: "Distributors", EXECUTIVE_DIRECTOR: "Executive Directors", DIAMOND_ED: "Diamond EDs",
}


def status_of(membership_type, rank, has_pack, claimed_legacy=False):
    """The status for a type, a rank code (or None), whether a pack is verified and whether the member is the
    claimed person of a Legacy row of the site. Pure."""
    if membership_type == AFFILIATE:  # a legacy affiliate is neither a Santé member nor a distributor: no group
        return None
    if membership_type == DISTRIBUTOR_TYPE:
        return STATUS_BY_RANK.get(rank, DISTRIBUTOR)  # a rank code this map does not know stays a distributor
    return MEMBER if (has_pack or claimed_legacy) else None


def has_verified_pack(member):
    from apps.pack.models import PackOrder

    return PackOrder.objects.filter(member=member, benefits_active_at__isnull=False).exists()


def status(member):
    """The status of one member, or None."""
    if member.membership_type == DISTRIBUTOR_TYPE:
        rank = (DistributorInvite.objects.filter(claimed_member=member).values_list("rank", flat=True).first())
        return status_of(member.membership_type, rank, False)
    claimed = DistributorInvite.objects.filter(claimed_member=member, site_id=member.site_id).exists()
    return status_of(member.membership_type, None, has_verified_pack(member), claimed)


def statuses_for_site(site):
    """{member id: (mobile, full_name, status)} for every member of `site` that has a status. The same
    answer as `status`, read in three queries."""
    from apps.pack.models import PackOrder

    ranks = dict(DistributorInvite.objects.filter(site=site, claimed_member__isnull=False)
                 .values_list("claimed_member_id", "rank"))  # every claimed Legacy person of the site
    packs = set(PackOrder.objects.filter(site=site, member__isnull=False, benefits_active_at__isnull=False)
                .values_list("member_id", flat=True))
    found = {}
    for pk, mobile, name, kind in Member.objects.filter(site=site, mobile_state="verified").values_list(
            "pk", "mobile", "full_name", "membership_type").iterator(chunk_size=1000):
        result = status_of(kind, ranks.get(pk), pk in packs, pk in ranks)
        if result:
            found[pk] = (mobile, name, result)
    return found
