"""Membership type helpers. BE-2 and the storefront import `is_distributor` from here."""
from apps.members.models import DISTRIBUTOR_TYPE


def is_distributor(member) -> bool:
    return member is not None and getattr(member, "membership_type", None) == DISTRIBUTOR_TYPE
