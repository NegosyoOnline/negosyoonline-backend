"""A store's own contacts and groups, under /v1/sites/{site_id}/contacts/ (STORE-CONTACTS, z8uq9mj9q4):

    GET    .../status/                  -> {contacts: true, count, max}
    GET    .../?group=&q=&cursor=       -> {results: [{id, first_name, last_name, mobile_masked, groups, opted_out}],
                                            next, count}   (count: every match; ordered by name, case ignored)
    GET    .../{id}/                    -> the row and the full `mobile`; writes the audit entry `store_contact_opened`
    POST   .../                         {first_name, last_name?, mobile, groups?}  -> 201 the row
    PATCH  .../{id}/                    the same fields, all optional  -> the row
                                        PATCH also takes `main_group: code` (prospect, affiliate, member, distributor: a rank is not a main
                                        group, CONTACT-PANEL-EDIT), `username`, `sponsor_username`, `diamond_username`,
                                        saved in the same request, all or nothing (apps/inbox/contact_editor.py), the answer
                                        carrying the full `mobile` and the fresh `main_group` block; POST takes the same extras;
                                        400 when the contact's block is not editable (MAIN-GROUP-IN-EDIT, z8uq9mn888)
    GET    .../{id}/main-group/         -> {main_group: block|null}; no audit entry; 404 only for an unknown or foreign
                                        contact. GET .../{id}/ also carries `main_group`. The block is {editable: true,
                                        choice, choice_label, group, choices: [{group, options: [{code, label}]}],
                                        pending_claim} for a Legacy person (pending_claim true plus a `note` when the
                                        invite is not claimed yet: the choice sets the Legacy row only), {editable: false, choice, choice_label, group, note} for a
                                        pack-only member, else null
    DELETE .../{id}/                    -> 204
    GET    .../groups/                  -> [{id, name, count, builtin?}]  A Santé store (SANTE_AUTO_GROUPS_ENABLED on) gets
                                        four built-in groups first, in funnel order: Members, Distributors, Executive
                                        Directors, Diamond EDs (`builtin: true`; they fill themselves, and rename, delete,
                                        add and remove people are refused with `auto_group`), then the owner's own
                                        (`builtin: false`). `builtin` is absent while the switch is off (z8uq9mn888).
    POST   .../groups/                  {name}  -> 201
    PATCH  .../groups/{id}/             {name}
    DELETE .../groups/{id}/             -> 204 (the contacts stay)
    POST   .../upload/check/            {text, group?} -> {new, already, refused: [{line, reason}]}
    POST   .../upload/save/             {text, group?, expected_new} -> 201 the counts

Closed (404, status/ too) while STORE_CONTACTS_ENABLED is off or the tables are not there. The rows are
the signed-in owner's own site's: another site's id is 404, an HQ row is never reachable here and HQ
staff routes never reach these rows. A list never shows a full number. Nothing here logs or audits a
name or a number, and an uploaded file is read from the request and never stored.
"""
from ninja import Router, Schema
from pydantic import ConfigDict

from apps.common.errors import ApiError
from apps.common.ids import is_public_id
from apps.common.masking import mask_mobile
from django.db import transaction

from apps.inbox import auto_groups, contact_editor, contact_main_group, contacts, member_team
from apps.inbox.switch import store_contacts_on
from apps.inquiries.api_owner import inquiries_site


def contacts_site(request):
    """The router's sign-in step: closed while the store-contacts switch is off, then the
    inquiries owner step (the account, and the site, as the account's own)."""
    if not store_contacts_on():
        raise ApiError("not_found", "Not found.", status=404)
    return inquiries_site(request)


router = Router(tags=["store-contacts"], auth=contacts_site)


class ContactIn(Schema):
    model_config = ConfigDict(extra="forbid")
    first_name: str
    last_name: str | None = None
    mobile: str
    groups: list[str] | None = None
    # the one contact editor (CONTACT-PANEL-EDIT, z8uq9mtbwh): a store owner's save-as-contact may carry the same extras as an edit
    main_group: str | None = None  # affiliate | member | distributor
    username: str | None = None
    sponsor_username: str | None = None
    diamond_username: str | None = None


class ContactPatch(Schema):
    model_config = ConfigDict(extra="forbid")
    first_name: str | None = None
    last_name: str | None = None
    mobile: str | None = None
    groups: list[str] | None = None
    main_group: str | None = None  # prospect | affiliate | member | distributor (a rank is not a main group)
    username: str | None = None
    sponsor_username: str | None = None
    diamond_username: str | None = None


class GroupIn(Schema):
    model_config = ConfigDict(extra="forbid")
    name: str


class UploadIn(Schema):
    model_config = ConfigDict(extra="forbid")
    text: str
    group: str | None = None


class UploadSave(UploadIn):
    expected_new: int


def _scope(request):
    scope = contacts.site_scope(request.account, request.inquiry_site)
    if scope is None:  # switched off between the sign-in step and here
        raise ApiError("not_found", "Not found.", status=404)
    return scope


def _not_found():
    return ApiError("not_found", "Not found.", status=404)


def _list_row(row):
    row = dict(row)
    row["mobile_masked"] = row.pop("mobile")
    return row


# Shared by the dash routes below and the owner's Santé Dashboard routes (apps/members/api_owner_contacts.py):
# each takes the scope and plain values and gives the answer, so both surfaces answer the same.

def status_out(scope):
    return {"contacts": True, "count": scope.contacts.count(), "max": scope.max_contacts}


def upload_check_out(scope, text, group):
    answer = contacts.check_upload(scope, text, group)
    return {"new": answer["new"], "already": answer["existing"], "refused": answer["refused"]}


def _extra_members(scope, team, group, q, mobiles, also_mobiles):
    """AFFILIATES-INTL: a distributor's paid referrals whose number cannot be a Contact (overseas E.164, over 13 characters), as the
    members they are, after the same filters as the contacts (a group never holds them; a kind, rank or "My referrals" filter,
    and the search by name, part of the number, username or email, do). Newest-first order is not kept: by name, as the contacts."""
    if not scope.is_member or group:
        return []
    from apps.members.models import Member

    people = member_team.overseas(scope.member, team)
    if mobiles is not None:
        allowed = {m["mobile"] if isinstance(m, dict) else m for m in mobiles}
        people = [m for m in people if m.mobile in allowed]
    query = q.strip() if isinstance(q, str) else ""
    kind = contact_main_group.search_label(query)  # CONTACT-UPDATE-FIXES-2: a main-group label keeps the overseas members of that group
    if kind and people and contact_main_group.group_filter(scope.site, kind) is not None:
        have = contact_main_group.mobiles_by_choice(scope.site, only=[m.mobile for m in people])
        people = [m for m in people if (contact_main_group._kind_of(have[m.mobile]) == kind if m.mobile in have else kind == "prospect")]
        query = ""
    if query and people:
        needle = query.lower()
        digits = "".join(ch for ch in query if ch.isdigit()).removeprefix("0") if not query.strip("+- 0123456789") else ""
        matched = set()
        if also_mobiles is not None:
            matched = set(Member.objects.filter(pk__in=[m.pk for m in people]).filter(also_mobiles).values_list("pk", flat=True))
        kept = []
        for m in people:
            first, last = auto_groups.split_name(m.full_name)
            if (needle in first.lower() or needle in last.lower() or (len(digits) >= contacts.QUERY_MIN and digits in m.mobile)
                    or m.pk in matched):
                kept.append(m)
        people = kept
    people.sort(key=lambda m: (auto_groups.split_name(m.full_name)[0].lower(), auto_groups.split_name(m.full_name)[1].lower(), m.pk))
    return people


def _extra_row(m, choices, opted_out, owner_member_id=None):
    first, last = auto_groups.split_name(m.full_name)
    code = choices.get(m.mobile, "")
    return {
        "id": m.public_id,  # a member id: never a contact id, so contact detail, update and delete answer 404
        "first_name": first, "last_name": last, "mobile": m.mobile, "mobile_masked": mask_mobile(m.mobile),
        "groups": [], "opted_out": m.mobile in opted_out, "rank": code, "rank_label": contact_main_group.label_of(code),
        "can_delete": False, "person_id": None if m.pk == owner_member_id else m.public_id, "can_deactivate": m.pk != owner_member_id,
        "is_inactive": m.deactivated_at is not None, "read_only": True,  # not a Contact: no edit, no delete, never in a group or a bulk audience
    }


def listing_out(scope, group, q, cursor, limit, mobiles=None, full_mobile=False, also_mobiles=None, team=None):
    """`full_mobile` (only the owner's Santé Dashboard route, MY-TEAM-CONTACTS-COLUMNS) adds the stored number
    as `mobile` next to `mobile_masked`, plus `rank` and `rank_label`; the dash route never sets it and stays masked.
    `team` (a distributor's `member_team.referred`, read once per request) is passed through, not read again."""
    rows, following, total = contacts.list_contacts_by_name(
        scope, group=group or None, query=q, cursor=cursor or "", limit=limit, mobiles=mobiles, full=full_mobile,
        also_mobiles=also_mobiles, team=team,
    )
    if full_mobile:
        # RANKS-CHIP-ACTUAL-RANK (Coach Ed, 2026-12-04): each row also carries the person's Santé `rank` (choice code) and
        # `rank_label`, from ONE lookup per request; "" for a person without a status.
        # a distributor's rows: the status of her own referrals only, never another store member's
        if scope.is_member and team is None:
            team = member_team.referred(scope.member)
        # MYTEAM-TAG-CLAIMED-ONLY: the tags follow the counters and filters, claimed people only (no unclaimed invite is tagged)
        choices = contact_main_group.mobiles_by_choice(
            scope.site, claimed_only=True, only=member_team.mobiles(scope.member, team) if scope.is_member else None)
        results = [
            {**_list_row(row), "mobile": row["mobile"], "mobile_masked": mask_mobile(row["mobile"]),
             "rank": choices.get(row["mobile"], ""), "rank_label": contact_main_group.label_of(choices.get(row["mobile"], ""))}
            for row in rows
        ]
        extra = _extra_members(scope, team, group, q, mobiles, also_mobiles)
        if extra:  # after the contacts, on the last page; they count
            total += len(extra)
            if following is None:
                shown = contacts._opted_out([m.mobile for m in extra], scope)
                results += [_extra_row(m, choices, shown, scope.site.owner_member_id) for m in extra]
    else:
        results = [_list_row(row) for row in rows]
    return {"results": results, "next": following, "count": total}


def team_list_out(scope, group, q, cursor, limit, kind=None, rank=None, referred=None, team=None):
    """The My Team list, the same for the store owner and for a distributor (DIST-MY-TEAM-EXACT-COPY): `scope` is the store's or
    hers. `referred` (None for no filter) is the numbers of "My referrals". `kind` (member | distributor | affiliate, exclusive) and `rank`
    are ANDed with it, the group and the search. For a distributor the kinds, ranks and the username search read only her own referrals'
    numbers, so a contact of hers who is someone else's member shows no status."""
    from django.db.models import Q

    if scope.is_member and team is None:
        team = member_team.referred(scope.member)  # read once for the whole request
    only = member_team.mobiles(scope.member, team) if scope.is_member else None
    mobiles = referred
    if kind or rank:
        ranked = set(contact_main_group.mobiles_matching(scope.site, kind or None, rank or None, only=only))
        if mobiles is None:
            mobiles = ranked
        else:
            ranked &= {m["mobile"] if isinstance(m, dict) else m for m in mobiles}
            mobiles = ranked
    # MYTEAM-SEARCH-USERNAME (Coach Ed, 2026-12-05): the search also finds a member by username or email.
    also = contact_main_group.mobiles_by_username_or_email(scope.site, q)
    if also is not None and only is not None:
        also &= Q(mobile__in=list(only))
    return listing_out(scope, group, q, cursor, limit, mobiles, full_mobile=True, also_mobiles=also, team=team)


def _editor_row(scope, row):
    """The saved contact for the editor: the list row and the full `mobile`, because the saver owns this contact (the store owner's
    own, or the distributor's own, as the detail read has it; `scope.contacts` is only ever the caller's). A store owner's answer
    also carries the fresh `main_group` block; a distributor's has none."""
    row = _list_row(row)
    mobile = scope.contacts.filter(public_id=row["id"]).values_list("mobile", flat=True).first()
    row = {**row, "mobile": mobile}
    if scope.is_site:
        row["main_group"] = contact_main_group.main_group(scope, mobile)
    return row


def add_out(scope, data):
    data, extras = contact_editor.split(data)
    if not extras:
        return _editor_row(scope, contacts.add_contact(scope, data))
    with transaction.atomic():
        row = contacts.add_contact(scope, data)
        mobile = scope.contacts.filter(public_id=row["id"]).values_list("mobile", flat=True).first()
        contact_editor.apply(scope, mobile, extras)
    return _editor_row(scope, row)


def open_out(scope, contact_id):
    row = contacts.open_contact(scope, contact_id)
    if row is None:
        raise _not_found()
    return {**row, "mobile_masked": mask_mobile(row["mobile"]),
            "main_group": contact_main_group.main_group(scope, row["mobile"])}


def edit_out(scope, contact_id, data):
    """`data` holds only the keys the caller sent (the dash's exclude_unset dump). One request saves the contact's own fields and,
    for a store owner, the main group (affiliate | member | distributor), username, Sponsor and Diamond of the same person
    (apps/inbox/contact_editor.py): all or nothing, every field error in one 400 `fields{}`."""
    data, extras = contact_editor.split(data)
    for name in ("first_name", "mobile"):
        if name in data and data[name] is None:
            raise ApiError(
                "invalid_request", "Some values are missing or invalid.",
                fields={name: ["Enter a value."]},
            )
    if "last_name" in data and data["last_name"] is None:
        data["last_name"] = ""
    contact = scope.contacts.filter(public_id=contact_id).first() if is_public_id(contact_id, "cont") else None
    if contact is None:
        raise _not_found()
    old_mobile = contact.mobile
    done = {}

    def write():
        row = contacts.edit_contact(scope, contact_id, data, partial=True, require_first_on_edit=True)
        if row is None:
            raise _not_found()
        done["row"] = row

    with transaction.atomic():
        contact_editor.apply(scope, old_mobile, extras, write)
    return _editor_row(scope, done["row"])


def main_group_out(scope, contact_id):
    """The main-group block of one contact, or null. No audit entry (the detail read audits; this is read on select)."""
    contact = scope.contacts.filter(public_id=contact_id).first() if is_public_id(contact_id, "cont") else None
    if contact is None:
        raise _not_found()
    return {"main_group": contact_main_group.main_group(scope, contact.mobile)}


def remove_out(scope, contact_id):
    if contacts.delete_contact(scope, contact_id) is None:
        raise _not_found()


# Static paths come before the {id} paths, so "groups" and "status" are never read as an id.


@router.get("/sites/{site_id}/contacts/status/")
def status(request, site_id: str):
    return status_out(_scope(request))


@router.get("/sites/{site_id}/contacts/groups/")
def groups_list(request, site_id: str):
    return contacts.list_groups(_scope(request))


@router.post("/sites/{site_id}/contacts/groups/", response={201: dict})
def groups_add(request, site_id: str, payload: GroupIn):
    return 201, contacts.add_group(_scope(request), payload.model_dump())


@router.patch("/sites/{site_id}/contacts/groups/{group_id}/")
def groups_rename(request, site_id: str, group_id: str, payload: GroupIn):
    return contacts.rename_group(_scope(request), group_id, payload.model_dump())


@router.delete("/sites/{site_id}/contacts/groups/{group_id}/", response={204: None})
def groups_remove(request, site_id: str, group_id: str):
    contacts.remove_group(_scope(request), group_id)
    return 204, None


@router.post("/sites/{site_id}/contacts/upload/check/")
def upload_check(request, site_id: str, payload: UploadIn):
    return upload_check_out(_scope(request), payload.text, payload.group)


@router.post("/sites/{site_id}/contacts/upload/save/", response={201: dict})
def upload_save(request, site_id: str, payload: UploadSave):
    return 201, contacts.save_upload(_scope(request), payload.text, payload.group, payload.expected_new)


@router.get("/sites/{site_id}/contacts/")
def listing(request, site_id: str, group: str | None = None, q: str | None = None,
            cursor: str | None = None, limit: int | None = None):
    return listing_out(_scope(request), group, q, cursor, limit)


@router.post("/sites/{site_id}/contacts/", response={201: dict})
def add(request, site_id: str, payload: ContactIn):
    return 201, add_out(_scope(request), payload.model_dump())


@router.get("/sites/{site_id}/contacts/{contact_id}/")
def open_one(request, site_id: str, contact_id: str):
    return open_out(_scope(request), contact_id)


@router.patch("/sites/{site_id}/contacts/{contact_id}/")
def edit(request, site_id: str, contact_id: str, payload: ContactPatch):
    return edit_out(_scope(request), contact_id, payload.model_dump(exclude_unset=True))


@router.get("/sites/{site_id}/contacts/{contact_id}/main-group/")
def get_main_group(request, site_id: str, contact_id: str):
    return main_group_out(_scope(request), contact_id)


@router.delete("/sites/{site_id}/contacts/{contact_id}/", response={204: None})
def remove(request, site_id: str, contact_id: str):
    remove_out(_scope(request), contact_id)
    return 204, None
