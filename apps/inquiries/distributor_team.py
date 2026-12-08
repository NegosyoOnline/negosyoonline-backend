"""A distributor's My Team table (DIST-MY-TEAM-ONE-TABLE, Coach Ed, 2026-12-08): one list holding her own contacts and,
read-only, the members she referred. The referred are the same people as Partner HQ's My Team
(`partnership.team_members`: referred_by is her and the order is paid), at most MAX_ROWS of them; never another
distributor's or the store's.

A referral-only row has the first and last name (the stored full name split as the auto groups split it), the MASKED
mobile only, `referral: true`, `type` ("member" or "distributor"), `read_only: true`, no groups and an opaque id that is not
a contact id, so contact detail, update, delete and compose answer 404 on it. When a referral's number is also one of her
own contacts only her contact is listed: it stays editable and gains `referral: true` and the `type`. Every contact row has
`referral`, `type` (null when not a referral) and `read_only` (false).

Order and paging: her referral-only rows first (first name, last name, id, ignoring case), then her contacts in the usual
name order. The cursor is `ref:<offset>` while it walks the referral rows, then a contact's public id, so a page that runs
out of referrals carries on with contacts. `count` is every match (referral-only rows + contacts).

Filters: `referrals` (only her referrals: referral-only rows plus her contacts sharing a referral's number), `kind`
("member" | "distributor": only the referred of that type; her other contacts have no type and are left out), `group`
(only her contacts in that group, so no referral-only rows), `q` (a name part, or a full number: a referral is found by
name or by its full number, never by part of a number)."""
import hashlib

from django.conf import settings

from apps.common.errors import ApiError
from apps.common.masking import mask_mobile
from apps.common.phones import normalise_ph_mobile
from apps.inbox import auto_groups, contacts
from apps.inbox.contacts import DEFAULT_PAGE, MAX_PAGE
from apps.members import partnership, types

PREFIX = "ref:"
KINDS = ("member", "distributor")


def _opaque(member, referred):
    key = f"dist-team:{member.pk}:{referred.pk}:{settings.SECRET_KEY}"
    return "ref_" + hashlib.sha256(key.encode()).hexdigest()[:16]


def referred(member):
    """[{id, mobile, first_name, last_name, type}] for the members she referred (paid), in name order."""
    rows = []
    for m in partnership.team_members(member)[:partnership.MAX_ROWS]:
        first, last = auto_groups.split_name(m.full_name)
        rows.append({"id": _opaque(member, m), "mobile": m.mobile, "first_name": first, "last_name": last,
                     "type": "distributor" if types.is_distributor(m) else "member"})
    rows.sort(key=lambda r: (r["first_name"].lower(), r["last_name"].lower(), r["id"]))
    return rows


def _matches(row, query):
    if not query:
        return True
    try:
        number = normalise_ph_mobile(query)
    except ValueError:
        number = None
    if number:
        return row["mobile"] == number
    needle = query.lower()
    return needle in row["first_name"].lower() or needle in row["last_name"].lower()


def listing(scope, member, *, group=None, query=None, cursor="", limit=None, referrals=False, kind=None):
    """(rows, next cursor, count): the contacts rows of `list_contacts_by_name` (full mobile never leaves), marked."""
    if kind is not None and kind not in KINDS:
        raise ApiError("invalid", "That filter is not valid.", status=422, fields={"kind": ["Use member or distributor."]})
    limit = max(1, min(limit if limit is not None else DEFAULT_PAGE, MAX_PAGE))
    text = query.strip() if isinstance(query, str) else query
    people = referred(member)
    by_mobile = {p["mobile"]: p for p in people}
    own = set(scope.contacts.filter(mobile__in=list(by_mobile)).values_list("mobile", flat=True))
    wanted = [p for p in people if kind is None or p["type"] == kind]
    only = [] if group else [p for p in wanted if p["mobile"] not in own and _matches(p, text)]
    shared = None  # her contacts to keep: all (None), or those sharing a referral's number
    if referrals or kind:
        shared = [p["mobile"] for p in wanted if p["mobile"] in own]
    start, after = 0, ""
    if cursor.startswith(PREFIX):
        digits = cursor[len(PREFIX):]
        if not (digits.isascii() and digits.isdecimal()):
            raise ApiError("invalid_cursor", "That page marker is not valid.")
        start = int(digits)
    elif cursor:
        start, after = len(only), cursor
    take = only[start:start + limit]
    room = limit - len(take)
    if room > 0:
        crows, cnext, total = contacts.list_contacts_by_name(
            scope, group=group or None, query=text or None, cursor=after, limit=room, mobiles=shared)
    else:  # the page is all referrals: only the count of her contacts, no listing (and no contact_find entry)
        found, _number = contacts._filtered(scope, group or None, text or None, shared)
        total = found.count()
        crows, cnext = [], ("x" if total else None)
    ids = [r["id"] for r in crows]
    number_of = dict(scope.contacts.filter(public_id__in=ids).values_list("public_id", "mobile"))
    rows = []
    for p in take:
        rows.append({"id": p["id"], "first_name": p["first_name"], "last_name": p["last_name"],
                     "mobile": mask_mobile(p["mobile"]), "groups": [], "referral": True, "type": p["type"],
                     "read_only": True})
    listed = contacts._opted_out((p["mobile"] for p in take), scope)
    for row, p in zip(rows, take):
        row["opted_out"] = p["mobile"] in listed
    for r in crows:
        found = by_mobile.get(number_of.get(r["id"]))
        rows.append({**r, "referral": found is not None, "type": found["type"] if found else None, "read_only": False})
    if room <= 0:
        following = f"{PREFIX}{start + limit}" if (start + limit < len(only) or total) else None
    else:
        following = cnext
    return rows, following, len(only) + total
