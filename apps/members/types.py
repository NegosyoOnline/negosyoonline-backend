"""Membership type helpers. BE-2 and the storefront import `is_distributor` from here.

AFFILIATE (Coach Ed, 2026-12-07, LEGACY-AFFILIATES-AND-AFFILIATE-SHOP): a legacy TWC affiliate is its own kind, never a
Santé member or distributor. The value lives in this one constant; it joins Member/DistributorInvite.membership_type
choices with a choices-only migration that waits for Coach Ed's OK (.claude/pending/0016_membership_type_affiliate.patch).
Choices are not enforced by the database, so storing the value works before that migration. Nothing in these paths runs
full_clean on membership_type; one that did would refuse "affiliate" until the choices change lands."""
from apps.common.errors import ApiError
from apps.members.models import DISTRIBUTOR_TYPE

AFFILIATE = "affiliate"


def is_distributor(member) -> bool:
    return member is not None and getattr(member, "membership_type", None) == DISTRIBUTOR_TYPE


def is_affiliate(member) -> bool:
    return member is not None and getattr(member, "membership_type", None) == AFFILIATE


def refuse_affiliate(member):
    """Member-only features: an affiliate gets 403 `affiliate_not_allowed` (the backend enforces it, not only the UI).
    Affiliates keep sign-in, Account, username and their own orders."""
    if is_affiliate(member):
        raise ApiError("affiliate_not_allowed", "This is not available for your account.", status=403)
    return member
