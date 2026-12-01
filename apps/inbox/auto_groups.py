"""Store Contacts groups that fill themselves from Santé member status (AUTO-GROUPS, z8uq9mn888).

A store owner links up to four of the store's own groups to a status (Members, Distributors, Executive
Directors, Diamond ED: `ContactGroup.auto_fill`). A person with a status is then in exactly one linked group, and
moves when their status changes. Groups that are not linked are never touched, and nothing here reads or writes
DoNotText, InquirySmsOptOut or promo_sms_ok: a person who sent STOP stays in their group and every bulk send still
skips them at send time.

`member_changed` is the one call every trigger makes. It never fails its caller: it queues a Celery task after the
commit, and the nightly reconcile heals anything a trigger missed. Every log line holds counts and public ids only,
never a name or a mobile. The task carries a member id and a contact id, never a mobile.

Off (SANTE_AUTO_GROUPS_ENABLED unset), every function here does nothing.
"""
import logging

from django.conf import settings
from django.db import transaction

from apps.inbox.models import Contact, ContactGroup
from apps.members import auto_groups as status_map
from apps.members.models import Member
from apps.sites.models import Site

log = logging.getLogger(__name__)
CHUNK = 500
NAME_MAX = 80
Through = Contact.groups.through


def enabled():
    return bool(settings.SANTE_AUTO_GROUPS_ENABLED)


def split_name(full_name):
    """(first, last): the last word is the last name; one word is a first name alone."""
    words = (full_name or "").split()
    if not words:
        return "Member", ""
    if len(words) == 1:
        return words[0][:NAME_MAX], ""
    return " ".join(words[:-1])[:NAME_MAX], words[-1][:NAME_MAX]


def linked_groups(site):
    """{status: group} for the store's own linked groups."""
    groups = ContactGroup.objects.filter(owner_kind="site", site=site).exclude(auto_fill="")
    return {group.auto_fill: group for group in groups}


def _chunks(values):
    values = list(values)
    for start in range(0, len(values), CHUNK):
        yield values[start:start + CHUNK]


def _current_pairs(group_ids, mobiles=None):
    """{(mobile, group id)} for the contacts now in the linked groups, for all of them or for `mobiles`."""
    pairs = set()
    base = Through.objects.filter(contactgroup_id__in=group_ids)
    for batch in (_chunks(mobiles) if mobiles is not None else [None]):
        rows = base if batch is None else base.filter(contact__mobile__in=batch)
        pairs.update(rows.values_list("contact__mobile", "contactgroup_id"))
    return pairs


def _existing_mobiles(site, mobiles):
    found = set()
    for batch in _chunks(mobiles):
        found.update(Contact.objects.filter(owner_kind="site", site=site, mobile__in=batch).values_list("mobile", flat=True))
    return found


def _empty_counts():
    return {"add": 0, "remove": 0, "move": 0, "create": 0}


def reconcile(site, desired, *, mobiles=None, apply=True):
    """Make the linked groups of `site` match `desired`, {mobile: (full_name, status)}.

    `mobiles` limits the check to those numbers (one member's sync); None checks every contact in a linked
    group and every number in `desired` (a fill). Returns counts: add, remove, move (a number that both
    leaves and joins), create (contacts that do not exist yet). With apply False nothing is written.
    A status with no linked group puts the person in no group."""
    linked = linked_groups(site)
    if not linked:
        return _empty_counts()
    wanted = {
        (mobile, linked[status].pk) for mobile, (_, status) in desired.items() if status in linked
    }
    current = _current_pairs([group.pk for group in linked.values()], mobiles)
    to_add, to_remove = wanted - current, current - wanted
    joining = {mobile for mobile, _ in to_add}
    missing = joining - _existing_mobiles(site, joining)
    counts = {
        "add": len(to_add), "remove": len(to_remove), "move": len(joining & {m for m, _ in to_remove}),
        "create": len(missing),
    }
    if not apply:
        return counts
    for batch in _chunks(sorted(joining | {mobile for mobile, _ in to_remove})):
        _apply_batch(site, set(batch), to_add, to_remove, desired)
    return counts


def _apply_batch(site, batch, to_add, to_remove, desired):
    with transaction.atomic():
        known = dict(Contact.objects.filter(owner_kind="site", site=site, mobile__in=batch).values_list("mobile", "pk"))
        new = []
        for mobile in sorted({m for m, _ in to_add if m in batch} - set(known)):
            first, last = split_name(desired[mobile][0])
            new.append(Contact(
                owner_kind="site", site=site, mobile=mobile, first_name=first, last_name=last,
                created_by_account=site.account, auto_created=True,
            ))
        if new:
            Contact.objects.bulk_create(new, ignore_conflicts=True)
            known = dict(Contact.objects.filter(owner_kind="site", site=site, mobile__in=batch).values_list("mobile", "pk"))
        for mobile, group_id in sorted(p for p in to_remove if p[0] in batch):
            if mobile in known:
                Through.objects.filter(contact_id=known[mobile], contactgroup_id=group_id).delete()
        Through.objects.bulk_create(
            [Through(contact_id=known[mobile], contactgroup_id=group_id)
             for mobile, group_id in sorted(p for p in to_add if p[0] in batch) if mobile in known],
            ignore_conflicts=True,
        )


def desired_for_site(site):
    """{mobile: (full_name, status)} for every member of the site that has a status."""
    return {mobile: (name, status) for mobile, name, status in status_map.statuses_for_site(site).values()}


def reconcile_site(site, *, apply=True):
    """Check and fix every linked group of one store against its members. Counts, or None while off."""
    if not enabled() or site is None or site.deleted_at is not None:
        return None
    if not linked_groups(site):
        return _empty_counts()
    return reconcile(site, desired_for_site(site), apply=apply)


def reconcile_all():
    """The nightly pass: every store that has a linked group. Returns the summed counts, or None while off."""
    if not enabled():
        return None
    total, sites = _empty_counts(), 0
    ids = ContactGroup.objects.filter(owner_kind="site").exclude(auto_fill="").values_list("site_id", flat=True).distinct()
    for site in Site.objects.filter(pk__in=list(ids), deleted_at__isnull=True).select_related("account"):
        try:
            counts = reconcile_site(site)
        except Exception as error:  # one store's failure never stops the others; the next night tries again
            log.warning("auto_groups reconcile failed site=%s error=%s", site.public_id, type(error).__name__)
            continue
        sites += 1
        for key, value in (counts or {}).items():
            total[key] += value
    log.info("auto_groups reconcile sites=%s %s", sites, " ".join(f"{k}={v}" for k, v in total.items()))
    return total


def sync_member(member_id, old_contact_id=None):
    """Put one member's contact in the right linked group (the task body). Safe to run twice."""
    if not enabled():
        return None
    member = Member.objects.select_related("site__account").filter(pk=member_id).first()
    if member is None or member.site.deleted_at is not None:
        return None
    site = member.site
    linked = linked_groups(site)
    if not linked:
        return _empty_counts()
    if old_contact_id:
        Through.objects.filter(
            contact_id=old_contact_id, contactgroup_id__in=[g.pk for g in linked.values()],
            contact__site=site,
        ).delete()
    result = status_map.status(member) if member.mobile_state == "verified" else None  # an unproven number is not placed
    desired = {member.mobile: (member.full_name, result)} if result else {}
    return reconcile(site, desired, mobiles={member.mobile})


def _queue(member_id, old_contact_id):
    from apps.inbox import tasks

    try:
        tasks.sync_member_groups.delay(member_id, old_contact_id)
    except Exception as error:  # the nightly reconcile heals it
        log.warning("auto_groups queue failed error=%s", type(error).__name__)


def member_changed(member, old_mobile=None):
    """Call after anything that can change a member's status or mobile. Runs after the commit through Celery.
    Never raises. `old_mobile`: the number the member had, when it changed."""
    try:
        if not enabled() or member is None or getattr(member, "pk", None) is None:
            return
        old_contact_id = None
        if old_mobile and old_mobile != member.mobile:
            old_contact_id = Contact.objects.filter(
                owner_kind="site", site_id=member.site_id, mobile=old_mobile,
            ).values_list("pk", flat=True).first()
        member_id = member.pk
        transaction.on_commit(lambda: _queue(member_id, old_contact_id))
    except Exception as error:
        log.warning("auto_groups member_changed failed error=%s", type(error).__name__)


def members_with_mobiles(site, mobiles):
    """Call member_changed for the members of `site` who hold one of `mobiles` (new distributor rows)."""
    try:
        if not enabled() or not mobiles:
            return
        for member in Member.objects.filter(site=site, mobile__in=list(mobiles)):
            member_changed(member)
    except Exception as error:
        log.warning("auto_groups members_with_mobiles failed error=%s", type(error).__name__)


def member_left(member):
    """The member row is about to be deleted: the contact leaves the linked groups; the contact row stays."""
    try:
        if not enabled():
            return
        linked = linked_groups(member.site)
        if not linked:
            return
        Through.objects.filter(
            contact__owner_kind="site", contact__site_id=member.site_id, contact__mobile=member.mobile,
            contactgroup_id__in=[g.pk for g in linked.values()],
        ).delete()
    except Exception as error:
        log.warning("auto_groups member_left failed error=%s", type(error).__name__)
