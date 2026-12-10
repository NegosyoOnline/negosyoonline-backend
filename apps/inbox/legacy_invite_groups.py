"""LEGACY-INVITE-GROUPS (z8uq9mry2j): a store contact group flagged `drop_members` loses every contact whose mobile
matches a Member of the same site, so the "come and log in to the new dashboard" text never reaches someone who already
has an account.

Only the link between the contact and the flagged group is removed; the Contact row and its other groups stay. Every
removal is logged (LegacyInviteRemoval: group, contact, member, when, source) so it can be undone. Any Member row of the
site counts, whatever its mobile verification state. The flag is set only by the inbox_legacy_invite_groups command.

The trigger and nightly entry points (`drop_for_member`, `drop_for_site`) never raise into their caller and are safe to
run twice. Log lines hold counts and public ids only, never a number.
"""
import logging

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.common.phones import normalise_mobile
from apps.inbox.models import Contact, ContactGroup, LegacyInviteRemoval
from apps.members.models import Member

log = logging.getLogger(__name__)
Through = Contact.groups.through
TAIL = 7  # a number's last digits narrow the candidate contacts before the exact (normalised) match


def normalised(mobile):
    """E.164 of a stored number in any format, or None when it is not a number."""
    try:
        return normalise_mobile(mobile)
    except (ValueError, TypeError):
        return None


def flagged_groups(site):
    return ContactGroup.objects.filter(owner_kind="site", site=site, drop_members=True)


def has_flagged(site):
    return flagged_groups(site).exists()


def _member_map(site, only=None):
    """{normalised mobile: member pk} for the members of `site` (or just `only`)."""
    found = {}
    rows = Member.objects.filter(site=site)
    if only is not None:
        rows = rows.filter(pk=only.pk)
    for pk, mobile in rows.order_by("-pk").values_list("pk", "mobile"):
        key = normalised(mobile)
        if key:
            found[key] = pk
    return found


def _tail(mobile):
    digits = "".join(c for c in mobile if c.isdigit())
    return digits[-TAIL:]


def plan(site, groups, members):
    """[(group, contact id, member pk)] still in a group of `groups` that match `members` ({normalised mobile: member pk}).
    Writes nothing."""
    if not members:
        return []
    tails = {_tail(m) for m in members}
    group_ids = [g.pk for g in groups]
    found = []
    seen = set()
    rows = Through.objects.filter(contactgroup_id__in=group_ids, contact__site=site, contact__owner_kind="site")
    if len(members) <= 50:  # a trigger: only the candidates that end the same way are read
        query = Q()
        for tail in tails:
            query |= Q(contact__mobile__endswith=tail)
        rows = rows.filter(query)
    for contact_id, group_id, mobile in rows.order_by("contactgroup_id", "contact_id").values_list(
            "contact_id", "contactgroup_id", "contact__mobile"):
        member_pk = members.get(normalised(mobile))
        if member_pk is not None and (contact_id, group_id) not in seen:
            seen.add((contact_id, group_id))
            found.append((group_id, contact_id, member_pk))
    by_pk = {g.pk: g for g in groups}
    return [(by_pk[g], c, m) for g, c, m in found]


def _remove(found, source):
    """Take the links out and log each one that was really there. Returns how many were removed."""
    removed = 0
    for group, contact_id, member_pk in found:
        with transaction.atomic():
            deleted, _ = Through.objects.filter(contact_id=contact_id, contactgroup_id=group.pk).delete()
            if deleted:
                LegacyInviteRemoval.objects.create(group=group, contact_id=contact_id, member_id=member_pk, source=source)
                removed += 1
    return removed


def counts(site, groups):
    """[(group, before, to_remove, after)] for the dry run and the report; writes nothing."""
    members = _member_map(site)
    todo = {}
    for group, _, _ in plan(site, groups, members):
        todo[group.pk] = todo.get(group.pk, 0) + 1
    rows = []
    for group in groups:
        before = Through.objects.filter(contactgroup_id=group.pk).count()
        rows.append((group, before, todo.get(group.pk, 0), before - todo.get(group.pk, 0)))
    return rows


def drop_for_site(site, source="nightly", groups=None):
    """The sweep over every flagged group of `site` (or `groups`). Returns the number removed. Never raises."""
    try:
        groups = list(groups) if groups is not None else list(flagged_groups(site))
        if not groups:
            return 0
        removed = _remove(plan(site, groups, _member_map(site)), source)
        if removed:
            log.info("legacy_invite_groups removed site=%s source=%s count=%s", site.public_id, source, removed)
        return removed
    except Exception as error:
        log.warning("legacy_invite_groups failed error=%s", type(error).__name__)
        return 0


def drop_for_member(member):
    """The trigger: one member of a store changed or was created. Never raises."""
    try:
        groups = list(flagged_groups(member.site))
        if not groups:
            return 0
        removed = _remove(plan(member.site, groups, _member_map(member.site, only=member)), "trigger")
        if removed:
            log.info("legacy_invite_groups removed site=%s source=trigger count=%s", member.site.public_id, removed)
        return removed
    except Exception as error:
        log.warning("legacy_invite_groups failed error=%s", type(error).__name__)
        return 0


def member_created(member):
    """A new Member row: take the contact out of the flagged groups after the commit. Never raises; the nightly pass heals a miss."""
    try:
        if has_flagged(member.site):
            transaction.on_commit(lambda: drop_for_member(member))
    except Exception as error:
        log.warning("legacy_invite_groups member_created failed error=%s", type(error).__name__)


def undo_groups(site, picked=None):
    """The groups an undo covers: `picked`, or every group of `site` with removals not yet undone plus every flagged one."""
    if picked:
        return list(picked)
    with_rows = LegacyInviteRemoval.objects.filter(group__site=site, undone_at__isnull=True).values_list("group_id", flat=True)
    return list(ContactGroup.objects.filter(owner_kind="site", site=site).filter(
        Q(pk__in=list(with_rows)) | Q(drop_members=True)).order_by("pk"))


def undo(site, since=None, apply=True, groups=None):
    """Put back the logged removals (since a time when given) of `groups` (see undo_groups) and clear their flag, so the
    next trigger or nightly pass does not remove them again; one transaction per group. Returns
    [(group, to restore, was flagged)]. Writes nothing when apply is False."""
    result = []
    now = timezone.now()
    for group in undo_groups(site, groups):
        rows = LegacyInviteRemoval.objects.filter(group=group, undone_at__isnull=True)
        if since is not None:
            rows = rows.filter(removed_at__gte=since)
        rows = list(rows)
        result.append((group, len(rows), group.drop_members))
        if not apply:
            continue
        with transaction.atomic():
            for row in rows:
                Through.objects.get_or_create(contact_id=row.contact_id, contactgroup_id=group.pk)
                row.undone_at = now
                row.save(update_fields=["undone_at"])
            if group.drop_members:
                ContactGroup.objects.filter(pk=group.pk).update(drop_members=False, updated_at=now)
    return result
