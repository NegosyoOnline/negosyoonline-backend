"""Contacts and groups: a name kept with a Philippine mobile number until HQ staff delete it.

Every function starts from a `ContactScope` and reaches a row no other way. A list never shows
a full number; `open_contact` does, and writes the audit entry in the same transaction. No audit
entry, log line or error holds a name, a group's name or a number.
"""
import csv
import io
import re
import unicodedata
from dataclasses import dataclass

from django.db import IntegrityError, transaction
from django.db.models import Count, Q, QuerySet
from django.db.models.functions import Lower

from apps.common.errors import ApiError
from apps.common.ids import is_public_id
from apps.common.masking import mask_mobile
from apps.common.pagination import page
from apps.common.phones import normalise_mobile
from django.conf import settings

from apps.inbox import auto_groups, member_team
from apps.inbox.models import Contact, ContactGroup, DoNotText, InboxAccess
from apps.members.models import Member
from apps.accounts.services import record_event
from apps.inbox.switch import (
    SMS, contacts_on, contacts_tables_exist, dnt_tables_exist, inbox_on, store_contacts_on,
)
from apps.operators import audit

NAME_MAX = 80
GROUP_NAME_MAX = 60
QUERY_MIN = 2
MAX_GROUPS = 500
DEFAULT_PAGE, MAX_PAGE = 20, 100
MAX_GROUPS_PER_CONTACT = 50
MAX_CSV_BYTES = 1_048_576
MAX_REFUSED_SHOWN = 200
CHUNK = 500
CONTACT = "contact"
GROUP = "contact_group"
REASONS = {
    "columns": "This line has fewer than three columns.",
    "first_name": "The first name is too long or has odd characters.",
    "no_first_name": "This line has no first name.",
    "last_name": "The last name is too long.",
    "mobile": "The mobile number is not a valid mobile number.",
}


# What a store's audit entry is called, for each action an HQ staff member's is called by its own name.
STORE_EVENTS = {
    "contact_open": "store_contact_opened",
    "contact_find": "store_contact_found",
    "contact_add": "store_contact_added",
    "contact_edit": "store_contact_edited",
    "contact_delete": "store_contact_deleted",
    "contact_upload": "store_contact_uploaded",
    "contact_group_add": "store_group_added",
    "contact_group_rename": "store_group_renamed",
    "contact_group_remove": "store_group_removed",
}


@dataclass(frozen=True)
class ContactScope:
    """The rows one actor may reach. `owner_kind` is "hq" (a staff user) or "site" (a store owner's
    account, for one site). Every create, count and audit entry takes the owner from here."""

    actor: object
    contacts: QuerySet
    groups: QuerySet
    can_change: bool
    owner_kind: str = "hq"
    site: object = None
    max_contacts: int | None = None  # None: no cap (HQ and stores alike; kept for the status answer)
    nameless: bool = False  # a CSV line may be a number alone (a store's)
    member: object = None  # the distributor member of a "member" scope (DISTRIBUTOR-SMS)
    via: str = ""  # a site scope reached from the owner's Santé Dashboard: the audit label, added to each entry

    @property
    def is_site(self):
        return self.owner_kind == "site"

    @property
    def is_hq(self):
        return self.owner_kind == "hq"

    @property
    def is_member(self):
        return self.owner_kind == "member"

    @property
    def store_like(self):
        """A store's or a distributor's scope: the store's STOP list, a first name on every line, a file
        with no group allowed; never the HQ rules."""
        return self.owner_kind in ("site", "member")

    def owner(self):
        if self.is_member:
            return {"owner_kind": "member", "site": self.site, "member": self.member}
        return {"owner_kind": self.owner_kind, "site": self.site}

    def creator(self):
        if self.is_member:
            return {}  # a distributor's contact has no staff or account creator: its owner is the member
        return {"created_by_account": self.actor} if self.is_site else {"created_by": self.actor}

    def store_event(self, action, target_id="", detail=None):
        """A store's audit entry, in the caller's transaction, and True; for HQ nothing and False (the
        caller then writes the staff entry). Ids and counts only, never a name or number."""
        if self.is_member:
            return True  # no audit table takes a member as its actor: the row's owner is the record
        if not self.is_site:
            return False
        fields = dict(detail or {})
        if self.via:
            fields["via"] = self.via
        if target_id:
            fields["target"] = target_id
        record_event(self.actor, STORE_EVENTS[action], site=self.site.public_id, **fields)
        return True


def site_scope(account, site, via=""):
    """What a store owner's account may reach on `site`, or None while the store-contacts switch
    is off or the tables are not there. The caller has already found the site as the account's.
    `via` is the audit label of the Santé Dashboard (the owner's own calls there), "" on the dash."""
    if not store_contacts_on():
        return None
    return ContactScope(
        actor=account,
        contacts=Contact.objects.filter(owner_kind="site", site=site),
        groups=ContactGroup.objects.filter(owner_kind="site", site=site),
        can_change=True,
        owner_kind="site",
        site=site,
        nameless=True,
        via=via,
    )


def member_scope(member):
    """What one distributor member may reach (DISTRIBUTOR-SMS, z8uq9mn1r8): their own contacts and groups on
    their Santé site and no others, never the store's, HQ's or another distributor's. None while the contact
    tables are not there or when `member` is not a distributor. The caller has already found the member
    as the signed-in session's."""
    from apps.members.types import is_distributor

    if not contacts_tables_exist() or not is_distributor(member):
        return None
    return ContactScope(
        actor=member,
        contacts=Contact.objects.filter(owner_kind="member", member=member),
        groups=ContactGroup.objects.filter(owner_kind="member", member=member),
        can_change=True,
        owner_kind="member",
        site=member.site,
        nameless=True,
        member=member,
    )


def contact_scope(actor):
    """What this actor may reach, or None: while either switch is off, while the tables are not
    there, and for anyone without an inbox access row."""
    if not (inbox_on() and contacts_on() and contacts_tables_exist()):
        return None
    if actor is None or not (actor.is_authenticated and actor.is_active and actor.is_staff):
        return None
    # Only can_send is read: a model query would select can_bulk, a column that exists only
    # once inbox.0003 is applied, and the code is released before it.
    can_send = InboxAccess.objects.filter(operator=actor, platform=SMS).values_list("can_send", flat=True).first()
    if can_send is None:
        return None
    return ContactScope(
        actor=actor,
        contacts=Contact.objects.filter(owner_kind="hq"),
        groups=ContactGroup.objects.filter(owner_kind="hq"),
        can_change=can_send,
    )


def _may_change(scope):
    if not scope.can_change:
        raise ApiError("forbidden", "You may not change contacts.", status=403)


def _invalid(**fields):
    return ApiError(
        "invalid_request", "Some values are missing or invalid.",
        fields={name: [message] for name, message in fields.items()},
    )


def _text(value, *, maximum, required):
    """The stripped text, or None when it is not acceptable."""
    if not isinstance(value, str):
        return None if required or value is not None else ""
    value = value.strip()
    if len(value) > maximum or (required and not value):
        return None
    if any(unicodedata.category(character).startswith("C") for character in value):
        return None
    return value


def _opted_out(numbers, scope=None):
    """The numbers among `numbers` on the do-not-text list (for a store's scope, that store's own
    STOP list). Empty, with no query, while the table does not exist (inbox.0003 not applied)."""
    numbers = list(numbers)
    if scope is not None and scope.store_like:
        return _store_opted_out(scope.site, numbers)
    if not numbers or not dnt_tables_exist():
        return set()
    found = set()
    for start in range(0, len(numbers), CHUNK):
        found.update(
            DoNotText.objects.filter(platform=SMS, mobile__in=numbers[start:start + CHUNK])
            .values_list("mobile", flat=True)
        )
    return found


def _store_opted_out(site, numbers):
    """The numbers among `numbers` that sent this store STOP (SMS-OWNER's per-store list)."""
    from apps.inquiries.models import InquirySmsOptOut

    found = set()
    for start in range(0, len(numbers), CHUNK):
        found.update(
            InquirySmsOptOut.objects.filter(site=site, mobile__in=numbers[start:start + CHUNK])
            .values_list("mobile", flat=True)
        )
    return found


def _row(contact, *, full=False, opted_out=()):
    groups = sorted(contact.groups.all(), key=lambda group: group.name.lower())
    return {
        "id": contact.public_id,
        "first_name": contact.first_name,
        "last_name": contact.last_name,
        "mobile": contact.mobile if full else mask_mobile(contact.mobile),
        "groups": [{"id": group.public_id, "name": group.name} for group in groups],
        "opted_out": contact.mobile in opted_out,
    }


ONLY_OWNER_REMOVES = "Only the store owner can remove this person."
USE_SET_INACTIVE = "Use Set inactive for this person."


def _prospects(scope, mobiles):
    """The numbers (of `mobiles`) a viewer may delete: all of them, except that a member or distributor scope may delete only a
    prospect (derived main group; PROSPECT-CONTACT-OWNER-AND-DELETE)."""
    from apps.inbox import contact_main_group

    return contact_main_group.prospect_mobiles(scope.site, mobiles)


def _mark_can_delete(scope, items, rows):
    """`can_delete` on each row for this viewer: a member or distributor may delete a Prospect only, and the store owner too
    (an Affiliate, Member or Distributor is never deleted, only set inactive: OWNER-REMOVE-ANSWERS); HQ is unchanged. A store
    row also carries `main_group_kind` / `main_group_label` (from the same answer as `can_delete`), and, for a person with a
    record, `person_id` (what Set inactive / Reactivate take), `is_inactive` and `can_deactivate` (false for the store owner's
    own row, whose `person_id` is null: the owner can never be set inactive)."""
    restricted = scope.is_member or scope.is_site
    mobiles = [c.mobile for c in items]
    kinds = None
    people = {}
    if restricted:
        from apps.inbox import contact_main_group

        kinds = contact_main_group.kinds_for(scope.site, mobiles)
        if scope.is_site:
            people = contact_main_group.people_for(scope.site, mobiles)
    for contact, row in zip(items, rows):
        kind = kinds.get(contact.mobile) if kinds is not None else None
        row["can_delete"] = True if kind is None else kind == "prospect"
        if scope.is_site:
            row["main_group_kind"] = kind
            row["main_group_label"] = contact_main_group.PROSPECT_LABEL if kind == "prospect" else kind.capitalize()
            person = people.get(contact.mobile) if kind != "prospect" else None  # a prospect has no person to set inactive
            owner_row = bool(person and person[2])
            row["person_id"] = person[0] if person and not owner_row else None
            row["is_inactive"] = bool(person and person[1])
            row["can_deactivate"] = bool(person) and not owner_row
    return rows


AUTO_NOTE = "{name} fills itself from your Santé members."
AUTO_PEOPLE = "You can't add or remove people here."
AUTO_RENAME = "You can't rename it."
AUTO_DELETE = "You can't delete it."


def auto_on():
    """AUTO-GROUPS (z8uq9mn888): while SANTE_AUTO_GROUPS_ENABLED is off, a linked group is an ordinary group."""
    return bool(settings.SANTE_AUTO_GROUPS_ENABLED)


def member_builtin(member_or_id):
    """{group id: status} for a distributor's built-in groups: exactly the group `Owner.linked` picks for each status."""
    member = member_or_id if hasattr(member_or_id, "pk") else Member(pk=member_or_id)
    return {group.pk: status for status, group in auto_groups.Owner(member=member).linked().items()}


def is_builtin(group, picked=None):
    """A store's built-in group is one with `auto_fill` set; a distributor's is the one group `Owner.linked` picks for a status
    (DIST-MY-TEAM-EXACT-COPY). `picked` ({group id: status}, `member_builtin`) saves the query when many groups are asked."""
    if group.auto_fill:
        return True
    if group.owner_kind != "member" or auto_groups.status_for_name(group.name) is None:
        return False
    return group.pk in (member_builtin(group.member_id) if picked is None else picked)


def _linked(group):
    return auto_on() and is_builtin(group)


def _auto_error(group, tail=AUTO_PEOPLE):
    return ApiError("auto_group", AUTO_NOTE.format(name=group.name) + (f" {tail}" if tail else ""))


def _group_row(group, count, scope=None, picked=None):
    row = {"id": group.public_id, "name": group.name, "count": count}
    if scope is not None and scope.store_like and not scope.is_hq and auto_on():
        row["builtin"] = is_builtin(group, picked)  # a built-in group fills itself; the owner cannot change it
    return row


def _group_by_id(scope, group_id):
    group = scope.groups.filter(public_id=group_id).first() if is_public_id(group_id, "grp") else None
    if group is None:
        raise ApiError("not_found", "Not found.", status=404, event="object_not_found", reason="missing")
    return group


def _groups_from(scope, ids):
    if ids is None:
        return []
    if not isinstance(ids, list) or len(ids) > MAX_GROUPS_PER_CONTACT or not all(isinstance(i, str) for i in ids):
        raise _invalid(groups="Choose groups from the list.")
    ids = list(dict.fromkeys(ids))
    found = list(scope.groups.filter(public_id__in=ids))
    if len(found) != len(ids):
        raise _invalid(groups="Choose groups from the list.")
    return found


def _clean(data, first_required=True):
    first = _text(data.get("first_name"), maximum=NAME_MAX, required=first_required)
    last = _text(data.get("last_name"), maximum=NAME_MAX, required=False)
    problems = {}
    if first is None:
        problems["first_name"] = "Enter a first name of up to 80 characters."
    if last is None:
        problems["last_name"] = "Enter a last name of up to 80 characters."
    mobile = None
    try:
        mobile = normalise_mobile(data.get("mobile") if isinstance(data.get("mobile"), str) else "")
    except ValueError as problem:
        problems["mobile"] = str(problem)
    if problems:
        raise _invalid(**problems)
    return first, last, mobile


def _already(existing):
    return ApiError(
        "already_exists", "That number is already a contact.", status=409,
        fields={"contact": existing.public_id},
    )


def _digits(query):
    """A match on part of a number when the query is only digits (and spaces, dashes, a plus):
    the digits as typed, with a leading 0 read as the +63 of the stored number."""
    if query.strip("+- 0123456789"):
        return Q(pk__in=[])
    digits = "".join(ch for ch in query if ch.isdigit())
    if digits.startswith("0"):
        digits = digits[1:]
    return Q(mobile__contains=digits) if len(digits) >= QUERY_MIN else Q(pk__in=[])


def _words(query):
    """Every whitespace-separated word of `query` must be in the first or the last name, in any order and any
    case, so "Kit1 Affiliate" and "Affiliate Kit1" both find the contact Kit1 Affiliate."""
    match = Q()
    for word in query.split():
        match &= Q(first_name__icontains=word) | Q(last_name__icontains=word)
    return match


def _whole_words(query):
    """Every word of `query` equals a whole word of the first or the last name (any order, any case): "kit1
    affiliate" is Kit1 Affiliate and not Kit10 Affiliate."""
    match = Q()
    for word in query.split():
        pattern = r"(^|\s)" + re.escape(word) + r"(\s|$)"
        match &= Q(first_name__iregex=pattern) | Q(last_name__iregex=pattern)
    return match


def _filtered(scope, group, query, mobiles=None, also_mobiles=None, team=None):
    """(the contacts in `group` that match `query`, the number searched for or None). `mobiles`, when
    given, keeps only the contacts with one of those numbers (the owner's "My referrals"). `also_mobiles` (MYTEAM-SEARCH-USERNAME, a Q on mobile built from
    subqueries, or None) adds the contacts it matches to a text (non-number) match: the My Team search by username or email."""
    contacts = scope.contacts
    if mobiles is not None:
        contacts = contacts.filter(mobile__in=mobiles)
    if group:
        contacts = contacts.filter(groups=_group_by_id(scope, group))
    number = None
    if query is not None:
        if not isinstance(query, str):
            raise _invalid(query="Enter a name or a full mobile number.")
        query = query.strip()
    label = None
    if query and scope.store_like and scope.site is not None:
        # CONTACT-UPDATE-FIXES-2: "prospect", "members"... as the whole query filters by main group (this viewer's own contacts only)
        from apps.inbox import contact_main_group

        kind = contact_main_group.search_label(query)
        if kind:
            label = contact_main_group.group_filter(
                scope.site, kind, only=member_team.mobiles(scope.member, team) if scope.is_member else None)
    if label is not None:
        contacts = contacts.filter(label)
    elif query:
        try:
            number = normalise_mobile(query)
        except ValueError:
            number = None
        if number:
            contacts = contacts.filter(mobile=number)
        elif QUERY_MIN <= len(query) <= NAME_MAX:
            exact = _whole_words(query)
            # When some contacts match every typed word as a whole word, only those; else the partial match.
            names = exact if contacts.filter(exact).exists() else _words(query)
            text = names | _digits(query)
            if also_mobiles is not None:
                text |= also_mobiles
            contacts = contacts.filter(text)
        else:
            raise _invalid(query="Type at least 2 letters or a full number.")
    return contacts, number


def list_contacts(scope, *, group=None, query=None, cursor=None, limit=None):
    contacts, number = _filtered(scope, group, query)
    with transaction.atomic():
        items, following = page(
            contacts.prefetch_related("groups"), limit=limit, cursor=cursor or "", prefix="cont"
        )
        if number:
            if not scope.store_event("contact_find", detail={"found": len(items)}):
                audit.record(scope.actor, "contact_find", target_type=CONTACT, detail={"found": len(items)})
    listed = _opted_out((contact.mobile for contact in items), scope)
    return [_row(contact, opted_out=listed) for contact in items], following


def list_contacts_by_name(scope, *, group=None, query=None, cursor=None, limit=None, mobiles=None, full=False,
                          also_mobiles=None, team=None):
    """(rows, next cursor, count of every match): ordered by first name, last name, then id, ignoring
    case. The cursor is the public id of the last row returned."""
    if scope.is_member and not cursor and auto_on():
        member_team.sync(scope.member, team)  # a distributor's referrals are rows of her My Team (DIST-MY-TEAM-EXACT-COPY)
    contacts, number = _filtered(scope, group, query, mobiles, also_mobiles, team)
    contacts = contacts.annotate(first_key=Lower("first_name"), last_key=Lower("last_name"))
    total = contacts.count()
    limit = max(1, min(limit if limit is not None else DEFAULT_PAGE, MAX_PAGE))
    ordered = contacts.order_by("first_key", "last_key", "pk")
    if cursor:
        last = ordered.filter(public_id=cursor).first() if is_public_id(cursor, "cont") else None
        if last is None:
            raise ApiError("invalid_cursor", "That page marker is not valid.")
        ordered = ordered.filter(
            Q(first_key__gt=last.first_key)
            | Q(first_key=last.first_key, last_key__gt=last.last_key)
            | Q(first_key=last.first_key, last_key=last.last_key, pk__gt=last.pk)
        )
    with transaction.atomic():
        items = list(ordered.prefetch_related("groups")[: limit + 1])
        more = len(items) > limit
        items = items[:limit]
        if number:
            if not scope.store_event("contact_find", detail={"found": len(items)}):
                audit.record(scope.actor, "contact_find", target_type=CONTACT, detail={"found": len(items)})
    listed = _opted_out((contact.mobile for contact in items), scope)
    rows = _mark_can_delete(scope, items, [_row(contact, full=full, opted_out=listed) for contact in items])
    return rows, (items[-1].public_id if more else None), total


def open_contact(scope, contact_id):
    contact = (
        scope.contacts.filter(public_id=contact_id).prefetch_related("groups").first()
        if is_public_id(contact_id, "cont") else None
    )
    if contact is None:
        return None
    if not scope.store_event("contact_open", contact.public_id):
        audit.record(scope.actor, "contact_open", target_type=CONTACT, target_id=contact.public_id)
    return _mark_can_delete(scope, [contact], [_row(contact, full=True, opted_out=_opted_out([contact.mobile], scope))])[0]


def _lock_site(scope):
    """Serialise a store's writes that compare a count or a list of numbers with what is stored, so two at once see the same list."""
    if scope.is_member:
        type(scope.member).objects.select_for_update().filter(pk=scope.member.pk).first()
    elif scope.is_site:
        type(scope.site).objects.select_for_update().filter(pk=scope.site.pk).first()


def add_contact(scope, data):
    _may_change(scope)
    first, last, mobile = _clean(data)
    groups = _groups_from(scope, data.get("groups"))
    for group in groups:
        if _linked(group):
            raise _auto_error(group)
    with transaction.atomic():
        _lock_site(scope)
        existing = scope.contacts.filter(mobile=mobile).first()
        if existing:
            raise _already(existing)
        try:
            with transaction.atomic():
                contact = Contact.objects.create(
                    first_name=first, last_name=last, mobile=mobile, **scope.owner(), **scope.creator()
                )
        except IntegrityError:
            raise _already(scope.contacts.get(mobile=mobile))
        contact.groups.set(groups)
        if not scope.store_event("contact_add", contact.public_id, {"groups": len(groups)}):
            audit.record(scope.actor, "contact_add", target_type=CONTACT, target_id=contact.public_id, detail={"groups": len(groups)})
    saved = Contact.objects.prefetch_related("groups").get(pk=contact.pk)
    return _row(saved, opted_out=_opted_out([saved.mobile], scope))


def edit_contact(scope, contact_id, data, partial=False, require_first_on_edit=False):
    """The changed contact, or None when there is no such contact. With `partial`, a field that is
    missing from `data` keeps its value (a PATCH); otherwise all of them are replaced.
    With `require_first_on_edit` (the store owner route), every edit must end with a first name,
    so a number-only contact cannot be saved again until one is given."""
    _may_change(scope)
    if not partial:
        first, last, mobile = _clean(data)
        groups = _groups_from(scope, data.get("groups"))
    with transaction.atomic():
        contact = (
            scope.contacts.select_for_update().filter(public_id=contact_id).first()
            if is_public_id(contact_id, "cont") else None
        )
        if contact is None:
            return None
        if partial:
            merged = {
                "first_name": contact.first_name, "last_name": contact.last_name, "mobile": contact.mobile,
                **{key: data[key] for key in ("first_name", "last_name", "mobile") if key in data},
            }
            # a number-only contact (from a CSV file) stays without a name until one is given
            first, last, mobile = _clean(merged, first_required=(
                require_first_on_edit or bool(contact.first_name) or "first_name" in data
            ))
            groups = (
                _groups_from(scope, data["groups"]) if "groups" in data else list(contact.groups.all())
            )
        other = scope.contacts.filter(mobile=mobile).exclude(pk=contact.pk).first()
        if other:
            raise _already(other)
        if auto_on():  # a linked group's people are the system's: only what the contact has now may stay
            now = {group.pk: group for group in contact.groups.all()}
            for group in [*groups, *now.values()]:
                if is_builtin(group) and (group.pk in now) != (group.pk in {g.pk for g in groups}):
                    raise _auto_error(group)
        changed = [
            name for name, value in (("first_name", first), ("last_name", last), ("mobile", mobile))
            if getattr(contact, name) != value
        ]
        if set(contact.groups.values_list("pk", flat=True)) != {group.pk for group in groups}:
            changed.append("groups")
        if changed:
            contact.first_name, contact.last_name, contact.mobile = first, last, mobile
            try:
                with transaction.atomic():
                    contact.save()
            except IntegrityError:  # another contact took the number between the check and the save
                other = Contact.objects.filter(mobile=mobile, **scope.owner()).exclude(pk=contact.pk).first()
                if other is None:
                    raise
                raise _already(other) from None
            contact.groups.set(groups)
            if not scope.store_event("contact_edit", contact.public_id, {"changed": changed, "groups": len(groups)}):
                audit.record(scope.actor, "contact_edit", target_type=CONTACT, target_id=contact.public_id, detail={"changed": changed, "groups": len(groups)})
    saved = Contact.objects.prefetch_related("groups").get(pk=contact.pk)
    return _row(saved, opted_out=_opted_out([saved.mobile], scope))


def delete_contact(scope, contact_id):
    """True when deleted, None when there is no such contact."""
    _may_change(scope)
    with transaction.atomic():
        contact = (
            scope.contacts.select_for_update().filter(public_id=contact_id).first()
            if is_public_id(contact_id, "cont") else None
        )
        if contact is None:
            return None
        if auto_on():
            linked = next((g for g in contact.groups.all() if is_builtin(g)), None)
            if linked is not None:
                raise ApiError("auto_group", "This person is one of your Santé members, so the contact can't be deleted here.")
        if scope.is_member and contact.mobile not in _prospects(scope, [contact.mobile]):
            raise ApiError("forbidden", ONLY_OWNER_REMOVES, status=403)
        if scope.is_site and contact.mobile not in _prospects(scope, [contact.mobile]):
            raise ApiError("forbidden", USE_SET_INACTIVE, status=403)
        groups = contact.groups.count()
        contact.delete()
        if not scope.store_event("contact_delete", contact.public_id, {"groups": groups}):
            audit.record(scope.actor, "contact_delete", target_type=CONTACT, target_id=contact.public_id, detail={"groups": groups})
    return True


def list_groups(scope):
    """The groups, with a Santé store's four built-in groups first in funnel order (Members, Distributors,
    Executive Directors, Diamond EDs), then the owner's own by name. Making a store's built-in groups
    happens here, the first time it is listed (AUTO-GROUPS, z8uq9mn888)."""
    if scope.is_site and auto_on() and auto_groups.ensure_builtin(scope.site):
        transaction.on_commit(lambda: auto_groups.queue_fill(scope.site.pk))
    if scope.is_member and auto_on():
        member_team.sync(scope.member)  # her referrals are in her built-in groups before the counts are read
    groups = list(scope.groups.annotate(count=Count("contacts")).order_by(Lower("name"), "pk"))
    picked = member_builtin(scope.member) if scope.is_member and auto_on() else None
    if scope.store_like and auto_on():
        order = {status: place for place, status in enumerate(auto_groups.FUNNEL)}
        groups.sort(key=lambda group: order.get(group.auto_fill or (picked or {}).get(group.pk), len(order)))  # stable: the owner's stay by name
    return [_group_row(group, group.count, scope, picked) for group in groups[:MAX_GROUPS]]


def _group_name(data):
    name = _text(data.get("name"), maximum=GROUP_NAME_MAX, required=True)
    if name is None:
        raise _invalid(name="Enter a name of up to 60 characters.")
    return name


def _name_taken(existing):
    return ApiError(
        "already_exists", "A group with that name already exists.", status=409,
        fields={"group": existing.public_id},
    )


def _kept_name(scope, name):
    """A distributor's built-in groups are known by name, so she may not make or rename a group to one of those names. The
    store's built-ins are marked by `auto_fill`, not by name, so the owner's behaviour is unchanged."""
    if scope.is_member and auto_on() and auto_groups.status_for_name(name) is not None:
        raise _invalid(name="That name is kept for a built-in group.")


def add_group(scope, data):
    _may_change(scope)
    name = _group_name(data)
    _kept_name(scope, name)
    with transaction.atomic():
        if scope.groups.filter(auto_fill="").count() >= MAX_GROUPS:
            raise ApiError("group_limit", "There are as many groups as there can be.")
        existing = scope.groups.filter(name__iexact=name).first()
        if existing:
            raise _name_taken(existing)
        try:
            with transaction.atomic():
                group = ContactGroup.objects.create(name=name, **scope.owner())
        except IntegrityError:
            raise _name_taken(scope.groups.get(name__iexact=name))
        if not scope.store_event("contact_group_add", group.public_id):
            audit.record(scope.actor, "contact_group_add", target_type=GROUP, target_id=group.public_id)
    return _group_row(group, 0, scope)


def rename_group(scope, group_id, data):
    _may_change(scope)
    name = _group_name(data)
    _kept_name(scope, name)
    with transaction.atomic():
        group = _group_by_id(scope, group_id)
        group = scope.groups.select_for_update().get(pk=group.pk)
        if _linked(group):
            raise _auto_error(group, AUTO_RENAME)
        existing = scope.groups.filter(name__iexact=name).exclude(pk=group.pk).first()
        if existing:
            raise _name_taken(existing)
        group.name = name
        group.save()
        if not scope.store_event("contact_group_rename", group.public_id):
            audit.record(scope.actor, "contact_group_rename", target_type=GROUP, target_id=group.public_id)
        count = group.contacts.count()
    return _group_row(group, count, scope)


def remove_group(scope, group_id):
    _may_change(scope)
    with transaction.atomic():
        group = _group_by_id(scope, group_id)
        group = scope.groups.select_for_update().get(pk=group.pk)
        if _linked(group):
            raise _auto_error(group, AUTO_DELETE)
        held = group.contacts.count()
        group.delete()
        if not scope.store_event("contact_group_remove", group.public_id, {"contacts": held}):
            audit.record(scope.actor, "contact_group_remove", target_type=GROUP, target_id=group.public_id, detail={"contacts": held})


# The CSV upload ---------------------------------------------------------------------------


def _data_lines(text, nameless=False):
    """(line number, row) for each data line. The header row and blank lines are dropped here;
    columns after the third are never looked at again. With `nameless`, a line of one column is
    a number alone."""
    reader = csv.reader(io.StringIO(text.removeprefix("﻿")))
    for number, row in enumerate(reader, start=1):
        if not any(cell.strip() for cell in row):
            continue
        if number == 1 and len(row) >= 3 and not any(character.isdigit() for character in row[2]):
            continue
        if number == 1 and nameless and len(row) == 1 and not any(character.isdigit() for character in row[0]):
            continue
        yield number, row


def read_file(text, nameless=False, first_required=False):
    """Sort the file's lines. Reads no table. Returns (people, refused, repeated, lines):
    people {mobile: (first, last)} with the first line winning; refused [(line, reason)];
    repeated, the lines whose number came earlier; lines, every data line. With `first_required`
    (a store's file), a line with no first name is refused and the rest still count."""
    if not isinstance(text, str):
        raise _invalid(csv="Choose a CSV file.")
    if len(text.encode("utf-8")) > MAX_CSV_BYTES:
        raise ApiError("file_too_large", "The file is over 1 MB.", status=413)
    people, refused, repeated, lines = {}, [], 0, 0
    try:
        for number, row in _data_lines(text, nameless):
            lines += 1
            if nameless and len(row) == 1:
                row = ["", "", row[0]]  # a number alone: the contact has no name
            if len(row) < 3:
                refused.append((number, REASONS["columns"]))
                continue
            first = _text(row[0], maximum=NAME_MAX, required=False)
            last = _text(row[1], maximum=NAME_MAX, required=False)
            if first is None:
                refused.append((number, REASONS["first_name"]))
                continue
            if first_required and not first:
                refused.append((number, REASONS["no_first_name"]))
                continue
            if last is None:
                refused.append((number, REASONS["last_name"]))
                continue
            try:
                mobile = normalise_mobile(row[2])
            except ValueError:
                refused.append((number, REASONS["mobile"]))
                continue
            if mobile in people:
                repeated += 1
                if not any(people[mobile]) and (first or last):
                    people[mobile] = (first, last)  # the first line with a name gives the name
            else:
                people[mobile] = (first, last)
    except csv.Error:
        raise ApiError("invalid_file", "The file could not be read as a CSV file.")
    return people, refused, repeated, lines


def _in_contacts(scope, mobiles):
    """The numbers among `mobiles` that are already contacts."""
    mobiles, found = list(mobiles), set()
    for start in range(0, len(mobiles), CHUNK):
        found.update(scope.contacts.filter(mobile__in=mobiles[start:start + CHUNK]).values_list("mobile", flat=True))
    return found


def _upload_group(scope, group_id):
    if group_id is None and scope.store_like:
        return None  # a store (or a distributor) may save a file's numbers with no group
    if not isinstance(group_id, str):
        raise _invalid(group="Choose a group.")
    group = _group_by_id(scope, group_id)
    if _linked(group):
        raise _auto_error(group)
    return group


def check_upload(scope, text, group_id):
    """What a save would do. Saves nothing and writes no audit entry."""
    _may_change(scope)
    _upload_group(scope, group_id)
    people, refused, repeated, lines = read_file(text, scope.nameless, scope.store_like)
    existing = _in_contacts(scope, people)
    return {
        "lines": lines,
        "new": len(people) - len(existing),
        "existing": len(existing),
        "already_opted_out": len(_opted_out(people, scope)),
        "repeated": repeated,
        "refused": [{"line": number, "reason": reason} for number, reason in refused[:MAX_REFUSED_SHOWN]],
        "refused_count": len(refused),
    }


def save_upload(scope, text, group_id, expected_new):
    _may_change(scope)
    if isinstance(expected_new, bool) or not isinstance(expected_new, int):
        raise _invalid(expected_new="Check the file again.")
    with transaction.atomic():
        _lock_site(scope)
        group = _upload_group(scope, group_id)
        if group is not None:
            group = scope.groups.select_for_update().get(pk=group.pk)
        people, refused, repeated, lines = read_file(text, scope.nameless, scope.store_like)
        existing = _in_contacts(scope, people)
        new = [mobile for mobile in people if mobile not in existing]
        if len(new) != expected_new:
            raise ApiError(
                "changed",
                "The file or the list of contacts is not as it was when it was checked. Check it again.",
                status=409,
            )
        Contact.objects.bulk_create(
            [
                Contact(
                    first_name=people[mobile][0], last_name=people[mobile][1],
                    mobile=mobile, **scope.owner(), **scope.creator(),
                )
                for mobile in new
            ],
            ignore_conflicts=True,
        )
        everyone = list(people)
        for start in range(0, len(everyone) if group is not None else 0, CHUNK):
            group.contacts.add(*scope.contacts.filter(mobile__in=everyone[start:start + CHUNK]))
        counts = {
            "lines": lines, "added": len(new), "existing": len(existing),
            "refused": len(refused), "repeated": repeated,
        }
        if not scope.store_event("contact_upload", group.public_id if group else "", counts):
            audit.record(scope.actor, "contact_upload", target_type=GROUP, target_id=group.public_id if group else "", detail=counts)
    return counts
