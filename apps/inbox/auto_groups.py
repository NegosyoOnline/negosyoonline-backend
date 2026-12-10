"""Store Contacts groups that fill themselves from Santé member status (AUTO-GROUPS, z8uq9mn888).

Every Santé store has four BUILT-IN groups (Members, Distributors, Executive Directors, Diamond EDs: the groups
whose `ContactGroup.auto_fill` is set), made by `ensure_builtin` while SANTE_AUTO_GROUPS_ENABLED is on. The owner
never turns them on or off. A person with a status is in exactly one built-in group, and moves when their status
changes. An owner-made group with a built-in name is taken over, never duplicated. Groups that are not linked are never touched, and nothing here reads or writes
DoNotText, InquirySmsOptOut or promo_sms_ok: a person who sent STOP stays in their group and every bulk send still
skips them at send time.

`member_changed` is the one call every trigger makes. It never fails its caller: it queues a Celery task after the
commit, and the nightly reconcile heals anything a trigger missed. Every log line holds counts and public ids only,
never a name or a mobile. The task carries a member id and a contact id, never a mobile.

Off (SANTE_AUTO_GROUPS_ENABLED unset), every function here does nothing.
"""
import logging

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q

from apps.common.phones import normalise_ph_mobile
from apps.inbox import legacy_invite_groups
from apps.inbox.models import Contact, ContactGroup
from apps.members import auto_groups as status_map
from apps.members.models import Member
from apps.operators import audit
from apps.sites import templates
from apps.sites.models import Site

log = logging.getLogger(__name__)
CHUNK = 500
NAME_MAX = 80
Through = Contact.groups.through


def enabled():
    return bool(settings.SANTE_AUTO_GROUPS_ENABLED)


def placeable(mobile):
    """True when `mobile` can be a Contact: a Philippine mobile in its stored form (+639XXXXXXXXX) that fits Contact.mobile.
    An overseas E.164 (up to 16 characters, members.0017) is not a Contact: it would be a Postgres DataError."""
    try:
        return normalise_ph_mobile(mobile) == mobile and len(mobile) <= Contact._meta.get_field("mobile").max_length
    except (ValueError, TypeError):
        return False


def only_placeable(desired):
    """`desired` ({mobile: ...}) without the numbers that cannot be Contacts. Logs a count, never a number."""
    kept = {mobile: value for mobile, value in desired.items() if placeable(mobile)}
    if len(kept) != len(desired):
        log.info("auto_groups skipped not-a-contact numbers count=%s", len(desired) - len(kept))
    return kept


def split_name(full_name):
    """(first, last): the last word is the last name; one word is a first name alone."""
    words = (full_name or "").split()
    if not words:
        return "Member", ""
    if len(words) == 1:
        return words[0][:NAME_MAX], ""
    return " ".join(words[:-1])[:NAME_MAX], words[-1][:NAME_MAX]


class Owner:
    """Whose contacts and groups a fill works on: a store (`site`) or one distributor (`member`, DIST-MY-TEAM-EXACT-COPY).
    A store's built-in groups are the groups whose `auto_fill` is set. A distributor's are the groups named like a built-in
    one (the `auto_fill` column is the store's only: a check constraint), so `linked` reads them by name."""

    def __init__(self, site=None, member=None):
        self.site, self.member = site, member

    @property
    def is_member(self):
        return self.member is not None

    @property
    def store(self):
        return self.member.site if self.is_member else self.site

    def contacts(self):
        return (Contact.objects.filter(owner_kind="member", member=self.member) if self.is_member
                else Contact.objects.filter(owner_kind="site", site=self.site))

    def groups(self):
        return (ContactGroup.objects.filter(owner_kind="member", member=self.member) if self.is_member
                else ContactGroup.objects.filter(owner_kind="site", site=self.site))

    def new_contact(self, mobile, first, last):
        if self.is_member:
            return Contact(owner_kind="member", site=self.member.site, member=self.member, mobile=mobile,
                           first_name=first, last_name=last, auto_created=True)
        return Contact(owner_kind="site", site=self.site, mobile=mobile, first_name=first, last_name=last,
                       created_by_account=self.site.account, auto_created=True)

    def linked(self):
        """{status: group} for the linked groups."""
        if not self.is_member:
            return {group.auto_fill: group for group in self.groups().exclude(auto_fill="")}
        found = {}
        for group in self.groups().order_by("pk"):
            status = status_for_name(group.name)
            if status is not None and (status not in found or _norm(group.name) == _norm(status_map.LABELS[status])):
                found[status] = group
        return found


def _owner(value):
    return value if isinstance(value, Owner) else Owner(site=value)


def linked_groups(site):
    """{status: group} for the store's own linked groups."""
    return Owner(site=site).linked()


FUNNEL = status_map.STATUSES  # Members, Distributors, Executive Directors, Diamond EDs
TAKEOVER_NAMES = {  # the names (lower case, trimmed) of an owner-made group that is taken over, best match first
    status_map.MEMBER: ("members",),
    status_map.DISTRIBUTOR: ("distributors",),
    status_map.EXECUTIVE_DIRECTOR: ("executive directors",),
    status_map.DIAMOND_ED: ("diamond eds", "diamond ed"),
    status_map.AFFILIATE_STATUS: ("affiliates", "affiliate"),
}


def status_for_name(name):
    """The status whose built-in group is called `name` (case and spaces ignored), or None."""
    wanted = _norm(name)
    for status, names in TAKEOVER_NAMES.items():
        if wanted in names:
            return status
    return None


def is_sante(site):
    return site is not None and site.template == templates.SANTE


def _norm(name):
    return " ".join((name or "").lower().split())


def _take_over(site, group, status):
    """Make `group` the built-in for `status` and give it the built-in name when no other group has it."""
    label = status_map.LABELS[status]
    try:
        with transaction.atomic():
            group.auto_fill = status
            if group.name != label and not ContactGroup.objects.filter(
                    owner_kind="site", site=site, name__iexact=label).exclude(pk=group.pk).exists():
                group.name = label
            group.save(update_fields=["auto_fill", "name", "updated_at"])
    except IntegrityError:  # another request took it between the read and the save
        return False
    return True


def _unique_mine(others, group):
    """`group`'s name with " (mine)" added (a counter when that is taken), within the 60 characters of a group name."""
    taken = {_norm(g.name) for g in others}
    for count in range(1, 100):
        tail = " (mine)" if count == 1 else f" (mine {count})"
        name = group.name.strip()[:60 - len(tail)].rstrip() + tail
        if _norm(name) not in taken:
            return name
    return f"Group {group.pk} (mine)"


def _step_aside(owner, group):
    """An owner's own group named like a built-in is never taken over (Affiliates, a distributor's groups): it is renamed
    "<name> (mine)", keeping its contacts, so the built-in can be created fresh."""
    group.name = _unique_mine(list(owner.groups().exclude(pk=group.pk)), group)
    group.save(update_fields=["name", "updated_at"])


def _create(site, status):
    try:
        with transaction.atomic():
            ContactGroup.objects.create(owner_kind="site", site=site, name=status_map.LABELS[status], auto_fill=status)
    except IntegrityError:  # made by another request, or the name is held by a group built-in for another status
        return False
    return True


def ensure_builtin(site):
    """Make sure a Santé store has its four built-in groups. Takes over an owner-made group named like one (case
    and spaces ignored, "Diamond ED" or "Diamond EDs"), otherwise creates it. Safe to run twice and from two
    requests at once (the one-auto_fill-per-site constraint decides). True when it took over or created
    anything. Does nothing, and returns False, while the switch is off or for a store that is not Santé."""
    if not enabled() or not is_sante(site) or site.deleted_at is not None:
        return False
    changed = False
    have = set(ContactGroup.objects.filter(owner_kind="site", site=site).exclude(auto_fill="").values_list("auto_fill", flat=True))
    if len(have) == len(FUNNEL):
        return False
    plain = list(ContactGroup.objects.filter(owner_kind="site", site=site, auto_fill="").order_by("pk"))
    for status in FUNNEL:
        if status in have:
            continue
        taken = None
        if status == status_map.AFFILIATE_STATUS:  # a new built-in: an owner-made "Affiliates" is renamed, never taken over
            try:
                with transaction.atomic():
                    for group in [g for g in plain if _norm(g.name) in TAKEOVER_NAMES[status]]:
                        plain.remove(group)
                        _step_aside(Owner(site=site), group)
                        audit.record(None, "auto_group_owner_group_renamed", target_type="site", target_id=site.public_id,
                                     detail={"group": group.public_id, "status": status})
            except IntegrityError:
                continue
            changed = _create(site, status) or changed
            continue
        for wanted in TAKEOVER_NAMES[status]:
            taken = next((group for group in plain if _norm(group.name) == wanted), None)
            if taken is not None:
                break
        if taken is not None:
            plain.remove(taken)
            changed = _take_over(site, taken, status) or changed
        else:
            changed = _create(site, status) or changed
    if changed:
        log.info("auto_groups builtin site=%s", site.public_id)
    return changed


def ensure_member_builtin(member):
    """A distributor's own built-in groups (DIST-MY-TEAM-EXACT-COPY): the same names as the store's, made together. A group of hers
    that already has a built-in name before they exist is hers, never taken over: it is renamed "<name> (mine)" with its
    contacts and a fresh built-in is created. True when it created them. Nothing while the switch is off or the site is not Santé."""
    if not enabled() or not is_sante(member.site) or member.site.deleted_at is not None:
        return False
    owner = Owner(member=member)
    if len(owner.linked()) == len(FUNNEL):
        return False
    try:
        with transaction.atomic():
            for group in owner.groups().order_by("pk"):
                if status_for_name(group.name) is not None:
                    _step_aside(owner, group)
            for status in FUNNEL:
                ContactGroup.objects.create(owner_kind="member", site=member.site, member=member, name=status_map.LABELS[status])
    except IntegrityError:  # made by another request
        return False
    return True


def queue_fill(site_id):
    from apps.inbox import tasks

    try:
        tasks.fill_site_groups.delay(site_id)
    except Exception:  # the nightly reconcile fills it
        pass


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


def _existing_mobiles(owner, mobiles):
    found = set()
    for batch in _chunks(mobiles):
        found.update(owner.contacts().filter(mobile__in=batch).values_list("mobile", flat=True))
    return found


def _empty_counts():
    return {"add": 0, "remove": 0, "move": 0, "create": 0}


def reconcile(site, desired, *, mobiles=None, apply=True):
    """Make the linked groups of `site` (a Site, or an `Owner`: one distributor's own) match `desired`, {mobile: (full_name, status)}.

    `mobiles` limits the check to those numbers (one member's sync); None checks every contact in a linked
    group and every number in `desired` (a fill). Returns counts: add, remove, move (a number that both
    leaves and joins), create (contacts that do not exist yet). With apply False nothing is written.
    A status with no linked group puts the person in no group."""
    site = _owner(site)
    linked = site.linked()
    if not linked:
        return _empty_counts()
    desired = only_placeable(desired)  # an overseas or too-long number is never a Contact row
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
        known = dict(site.contacts().filter(mobile__in=batch).values_list("mobile", "pk"))
        new = []
        for mobile in sorted({m for m, _ in to_add if m in batch} - set(known)):
            first, last = split_name(desired[mobile][0])
            new.append(site.new_contact(mobile, first, last))
        if new:
            Contact.objects.bulk_create(new, ignore_conflicts=True)
            known = dict(site.contacts().filter(mobile__in=batch).values_list("mobile", "pk"))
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
    if site is not None and site.deleted_at is None and apply:
        legacy_invite_groups.drop_for_site(site, "nightly")  # flagged legacy-invite groups; independent of the switch
    if not enabled() or site is None or site.deleted_at is not None:
        return None
    ensure_builtin(site)
    if not linked_groups(site):
        return _empty_counts()
    return reconcile(site, desired_for_site(site), apply=apply)


def reconcile_all():
    """The nightly pass: every store that has a linked group. Returns the summed counts, or None while off."""
    if not enabled():
        for site in Site.objects.filter(deleted_at__isnull=True, pk__in=list(
                ContactGroup.objects.filter(owner_kind="site", drop_members=True).values_list("site_id", flat=True))):
            legacy_invite_groups.drop_for_site(site, "nightly")
        return None
    total = _empty_counts()
    ids = ContactGroup.objects.filter(owner_kind="site").filter(~Q(auto_fill="") | Q(drop_members=True)).values_list("site_id", flat=True).distinct()
    sites = Site.objects.filter(deleted_at__isnull=True).filter(Q(pk__in=list(ids)) | Q(template=templates.SANTE))
    sites_done = 0
    for site in sites.select_related("account"):
        try:
            counts = reconcile_site(site)
        except Exception as error:  # one store's failure never stops the others; the next night tries again
            log.warning("auto_groups reconcile failed site=%s error=%s", site.public_id, type(error).__name__)
            continue
        sites_done += 1
        for key, value in (counts or {}).items():
            total[key] += value
    log.info("auto_groups reconcile sites=%s %s", sites_done, " ".join(f"{k}={v}" for k, v in total.items()))
    return total


def sync_member(member_id, old_contact_id=None):
    """Put one member's contact in the right linked group (the task body). Safe to run twice."""
    member = Member.objects.select_related("site__account").filter(pk=member_id).first()
    if member is None or member.site.deleted_at is not None:
        return None
    legacy_invite_groups.drop_for_member(member)  # flagged legacy-invite groups; independent of the switch, never raises
    if not enabled():
        return None
    site = member.site
    ensure_builtin(site)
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
        if member is None or getattr(member, "pk", None) is None:
            return
        if not enabled() and not legacy_invite_groups.has_flagged(member.site):
            return
        old_contact_id = None
        if enabled() and old_mobile and old_mobile != member.mobile:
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
