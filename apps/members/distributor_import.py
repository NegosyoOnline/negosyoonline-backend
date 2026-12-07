"""Reading and loading the owner's distributor list (ClickUp z8uq9mn1qg BE-1, z8uq9mn1t8 OWN-1): one shared place for the
`members_import_distributors` command and the owner's add / CSV upload API.

Two CSV layouts, told apart by the header line:
  old (the command's): username, mobile, name, email, rank   (a headerless file is read this way too)
  TWCinc roster:       username, mobile, email, account_type, sponsor_username  (a header naming account_type; port of
                       /Users/edgeronilla/Dev/twcinc/app/accounts/services/legacy_roster.py; account_type affiliate or distributor)
  new (the owner's):   username, mobile, first_name, last_name, type, rank, sponsor_username, diamond_username
                       (a header naming first_name is the new layout; columns are found by their header, any order)
                       Rank "Affiliate" (any case or spacing) means type affiliate with no rank; a Type column that
                       says anything else beside it refuses the row (conflicting_type)
A row is upserted by (site, lower(username)); a claimed row is never touched. Blank rank, type, sponsor or diamond
on an existing row keeps what it has; a new row's blank type is a distributor. Sponsor and diamond are tracking
text as given (stripped): never checked against a rank or against the list, which may be partial. Nothing here
logs or returns a username or a mobile except the caller's own row."""
import csv
import io

from django.utils import timezone

from apps.common.errors import ApiError
from apps.common.phones import normalise_mobile
from apps.members import contacts
from apps.members.models import DISTRIBUTOR_RANKS, DISTRIBUTOR_TYPE, MEMBER_TYPE, DistributorInvite
from apps.members.types import AFFILIATE

USERNAME_MAX, NAME_MAX = 80, 120
MAX_ROWS = 5000
CATEGORIES = ("new", "updated", "unchanged", "already_claimed", "invalid_mobile", "invalid_row", "missing_username",
              "duplicate_in_file", "mobile_used_by_another_invite", "invalid_email", "unknown_rank", "unknown_type",
              "duplicate_mobile", "skipped_type", "conflicting_type")
QUIET = ("new", "updated", "unchanged", "skipped_type")  # counted, but no line numbers listed
REASONS = {  # a short message for each refused line of the owner's upload
    "already_claimed": "Already claimed by the distributor; it cannot be changed.",
    "invalid_mobile": "Invalid mobile number.",
    "invalid_row": "A value is too long.",
    "missing_username": "Missing username.",
    "duplicate_in_file": "Duplicate username in this file.",
    "mobile_used_by_another_invite": "Mobile used by another distributor.",
    "unknown_rank": "Unknown rank.",
    "unknown_type": "Unknown type (use Member, Distributor or Affiliate).",
    "duplicate_mobile": "Same mobile as an earlier row in this file; fix it in Edit.",
    "conflicting_type": "Rank Affiliate and Type disagree; leave Type blank or set it to Affiliate.",
}
TYPES = {"member": MEMBER_TYPE, "distributor": DISTRIBUTOR_TYPE, "affiliate": AFFILIATE}
FILTER_TYPES = (AFFILIATE, DISTRIBUTOR_TYPE)  # a load may be restricted to one of these
_KEYS = ("username", "mobile", "full_name", "email", "type", "rank", "sponsor", "diamond")
_OLD = ("username", "mobile", "name", "email", "rank")  # the old positional layout
_HEADERS = {
    "username": "username", "mobile": "mobile", "first_name": "first", "last_name": "last", "name": "name",
    "email": "email", "type": "type", "account_type": "type", "rank": "rank", "sponsor_username": "sponsor", "sponsor": "sponsor",
    "diamond_username": "diamond", "diamond": "diamond",
}


AFFILIATE_RANK = "affiliate"  # the Rank value that means type affiliate (never a DISTRIBUTOR_RANKS code)


def _rank_key(text):
    return " ".join(text.lower().replace("_", " ").split())


RANK_LOOKUP = {}
for _code, _label in DISTRIBUTOR_RANKS:
    RANK_LOOKUP[_rank_key(_code)] = _code
    RANK_LOOKUP[_rank_key(_label)] = _code


def _header_key(cell):
    return "_".join(cell.strip().lower().replace("-", " ").split())


def row_mobile(raw):
    """THE importer's mobile normaliser (one place): E.164, a Philippine number as +639XXXXXXXXX and an overseas one as
    +CC... (members.0017). ValueError for anything else, including a corrupt +63 number."""
    return normalise_mobile(raw)


def _empty():
    return dict.fromkeys(_KEYS, "")


def parse(reader):
    """(line number, row dict) per data line of a csv reader; the header decides the layout. Blank lines are skipped."""
    columns = None  # header-mapped columns of the new layout
    for number, cells in enumerate(reader, start=1):
        if not any(c.strip() for c in cells):
            continue
        cells = [c.strip() for c in cells]
        if number == 1 and cells[0].lower() == "username":
            names = [_HEADERS.get(_header_key(c)) for c in cells]
            if "first" in names or "last" in names or "type" in names:
                columns = names
            continue
        row = _empty()
        if columns is None:
            for key, value in zip(_OLD, cells):
                row["full_name" if key == "name" else key] = value
        else:
            parts = {}
            for key, value in zip(columns, cells):
                if key and key not in parts:
                    parts[key] = value
            row.update({k: parts.get(k, "") for k in ("username", "mobile", "email", "type", "rank", "sponsor", "diamond")})
            row["full_name"] = " ".join(p for p in (parts.get("first", ""), parts.get("last", "")) if p) or parts.get("name", "")
        yield number, row


def parse_text(text):
    """Rows of an uploaded file's text. ApiError for a file that is not a CSV or has too many rows."""
    try:
        rows = list(parse(csv.reader(io.StringIO(text.removeprefix("﻿")))))
    except csv.Error:
        raise ApiError("invalid_file", "The file could not be read as a CSV file.") from None
    if len(rows) > MAX_ROWS:
        raise ApiError("file_too_large", f"The file has more than {MAX_ROWS} rows.", status=413)
    return rows


def clean(row):
    """(cleaned dict, None) or (None, refused category). The email is cleaned apart: see `email_of`."""
    username, name = row["username"], row["full_name"]
    if not username:
        return None, "missing_username"
    if len(username) > USERNAME_MAX or len(name) > NAME_MAX or len(row["sponsor"]) > USERNAME_MAX \
            or len(row["diamond"]) > USERNAME_MAX:
        return None, "invalid_row"
    try:
        mobile = row_mobile(row["mobile"])
    except ValueError:
        mobile = ""
    if not mobile or not mobile.isascii():
        return None, "invalid_mobile"
    rank, rank_affiliate = None, False
    if row["rank"]:
        if _rank_key(row["rank"]) == AFFILIATE_RANK:
            rank_affiliate = True  # Rank "Affiliate" is a UI / API / file value only: stored as type affiliate, no rank
        else:
            rank = RANK_LOOKUP.get(_rank_key(row["rank"]))
            if rank is None:
                return None, "unknown_rank"
    kind = ""
    if row["type"]:
        kind = TYPES.get(row["type"].strip().lower())
        if kind is None:
            return None, "unknown_type"
    if rank_affiliate:
        if kind and kind != AFFILIATE:
            return None, "conflicting_type"
        kind = AFFILIATE
    if kind == AFFILIATE:
        rank = None  # an affiliate has no rank
    return {"username": username, "mobile": mobile, "full_name": name, "rank": rank, "type": kind,
            "sponsor": row["sponsor"], "diamond": row["diamond"]}, None


BATCH = 500  # rows per bulk INSERT / UPDATE


def load(site, rows, counts, lines, only_type=None):
    """Upsert the rows into the site (call inside a transaction). `counts` and `lines` are filled by category.

    Bulk: the site's invites are read once (and row-locked) into dicts, every check runs in memory in file order, and
    the writes go out in batches. The results are those of handling the rows one by one: `owner_of` is the mobile book
    as the database would stand after the rows before this one, so a mobile taken, moved to or freed earlier in the
    same file is seen exactly so. A username is handled once (a repeat is refused), so an invite is changed at most
    once. `only_type` ("affiliate" or "distributor") restricts the load to that type: a row of another type is counted
    as skipped_type and not read further (a row with no type is a distributor). The first row with a mobile
    loads; a later row of the file with the same mobile is refused as duplicate_mobile. The unique (site, mobile) index is checked per row, so a write that takes a mobile freed by a pending update
    waits until that update is flushed."""
    def note(category, number):
        counts[category] += 1
        lines[category].append(number)

    by_name, owner_of = {}, {}
    for invite in DistributorInvite.objects.select_for_update().filter(site=site):
        by_name[invite.username.lower()] = invite
        owner_of[invite.mobile] = invite
    new_rows, changed_rows, freed = [], [], set()  # pending writes; mobiles freed by the pending updates
    fields = set()

    def flush():
        if changed_rows:
            DistributorInvite.objects.bulk_update(changed_rows, sorted(fields | {"updated_at"}), batch_size=BATCH)
        if new_rows:
            DistributorInvite.objects.bulk_create(new_rows, batch_size=BATCH)
        new_rows.clear()
        changed_rows.clear()
        freed.clear()
        fields.clear()

    seen, file_mobiles = set(), set()
    for number, row in rows:
        got, refused = clean(row)
        if refused:
            note(refused, number)
            continue
        if only_type and (got["type"] or DISTRIBUTOR_TYPE) != only_type:
            note("skipped_type", number)
            continue
        username, mobile = got["username"], got["mobile"]
        if username.lower() in seen:
            note("duplicate_in_file", number)
            continue
        seen.add(username.lower())
        email = ""
        if row["email"]:
            try:
                email = contacts.clean_email(row["email"])
            except ApiError:
                note("invalid_email", number)  # the row still goes in, without the email
        invite = by_name.get(username.lower())
        if invite is not None and invite.claimed_at is not None:
            note("already_claimed", number)
            continue
        holder = owner_of.get(mobile)
        if holder is not None and holder is not invite:
            note("duplicate_mobile" if mobile in file_mobiles else "mobile_used_by_another_invite", number)
            continue
        file_mobiles.add(mobile)
        if invite is None:
            if mobile in freed:
                flush()
            invite = DistributorInvite(
                site=site, username=username, mobile=mobile, full_name=got["full_name"], email=email, rank=got["rank"],
                membership_type=got["type"] or DISTRIBUTOR_TYPE, sponsor_username=got["sponsor"],
                diamond_username=got["diamond"])
            by_name[username.lower()] = invite
            owner_of[mobile] = invite
            new_rows.append(invite)
            note("new", number)
            continue
        # A real rank with no type moves an affiliate row to distributor (Rank carries the choice, LEGACY-SUBSCRIBERS-ONE-PAGE).
        new_type = got["type"] or (DISTRIBUTOR_TYPE if got["rank"] and invite.membership_type == AFFILIATE
                                   else invite.membership_type)
        want = {"mobile": mobile, "full_name": got["full_name"] or invite.full_name, "email": email or invite.email,
                "rank": None if new_type == AFFILIATE else (got["rank"] or invite.rank),
                "membership_type": new_type,
                "sponsor_username": got["sponsor"] or invite.sponsor_username,
                "diamond_username": got["diamond"] or invite.diamond_username}
        changed = [f for f, v in want.items() if getattr(invite, f) != v]
        if not changed:
            note("unchanged", number)
            continue
        if "mobile" in changed:
            if mobile in freed:
                flush()
            freed.add(invite.mobile)
            del owner_of[invite.mobile]
            owner_of[mobile] = invite
        for f in changed:
            setattr(invite, f, want[f])
        invite.updated_at = timezone.now()
        fields.update(changed)
        changed_rows.append(invite)
        note("updated", number)
    flush()


def new_tallies():
    return dict.fromkeys(CATEGORIES, 0), {name: [] for name in CATEGORIES}
