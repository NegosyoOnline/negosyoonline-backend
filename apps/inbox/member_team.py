"""A distributor's My Team, the same screen and code path as the store owner's (DIST-MY-TEAM-EXACT-COPY, Coach Ed, 2026-12-08).

The only difference is the data scope: her own contacts plus her PAID referrals (`partnership.team_members`: referred_by is her
and the order is paid, at most `partnership.MAX_ROWS`). Her referrals are real Contact rows she owns (owner_kind "member",
member her), made by `sync`, and placed in her own built-in groups (Members, Distributors, Executive Directors, Diamond EDs,
Affiliates: the same names and the same status map as the store's, `apps/members/auto_groups.py`; the fill is the store's own
`apps/inbox/auto_groups.reconcile`, parameterised by `Owner`). A referral who is already her contact is the same row.

Her built-in groups are the groups named like a built-in one: `ContactGroup.auto_fill` is the store's alone (a check constraint,
and no migration was approved), so `contacts.is_builtin` reads her groups by name.

`sync` runs when her groups or the first page of her contacts are read, so the screen is always current; it never touches another
distributor's, the store's or HQ's rows, and never reads a referral who is not hers.
"""
from django.db import transaction

from apps.inbox import auto_groups
from apps.inbox.models import Contact
from apps.members import auto_groups as status_map, partnership

NAMES = frozenset(name for names in auto_groups.TAKEOVER_NAMES.values() for name in names)


def referred(member):
    """[Member] her paid referrals, newest first (at most 200)."""
    return list(partnership.team_members(member)[:partnership.MAX_ROWS])


def mobiles(member, people=None):
    """The numbers of her paid referrals (`people`: the list `referred` already gave, to read it once per request)."""
    return {m.mobile for m in (referred(member) if people is None else people) if m.mobile}


def overseas(member, people=None):
    """[Member] her paid referrals whose number cannot be a Contact (overseas E.164, or longer than Contact.mobile). They are shown
    on her My Team as read-only rows (AFFILIATES-INTL) and are never contacts, never in her groups or a bulk audience.
    Follow-up: a migration widening Contact.mobile would make them contacts."""
    return [m for m in (referred(member) if people is None else people) if m.mobile and not auto_groups.placeable(m.mobile)]


def sync(member, people=None):
    """Make her referrals contacts of hers and put them in her built-in groups. Safe to run twice. Counts, or None while
    SANTE_AUTO_GROUPS_ENABLED is off or the site is not a Santé store."""
    if not auto_groups.enabled() or not auto_groups.is_sante(member.site) or member.site.deleted_at is not None:
        return None
    with transaction.atomic():
        auto_groups.ensure_member_builtin(member)
        people = [m for m in (referred(member) if people is None else people) if m.mobile and auto_groups.placeable(m.mobile)]
        owner = auto_groups.Owner(member=member)
        have = auto_groups._existing_mobiles(owner, [m.mobile for m in people])
        fresh = []
        for m in people:
            if m.mobile not in have:
                first, last = auto_groups.split_name(m.full_name)
                fresh.append(owner.new_contact(m.mobile, first, last))
        if fresh:  # every paid referral is a row, whether or not a status places her in a group
            Contact.objects.bulk_create(fresh, ignore_conflicts=True)
        found = status_map.statuses_for_site(member.site, member_ids=[m.pk for m in people])
        desired = {mobile: (name, status) for mobile, name, status in found.values()}
        return auto_groups.reconcile(owner, desired)
