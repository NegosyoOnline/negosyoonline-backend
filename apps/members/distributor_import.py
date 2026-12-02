"""Reading and loading the owner's distributor list (ClickUp z8uq9mn1qg BE-1, z8uq9mn1t8 OWN-1): one shared place for the
`members_import_distributors` command and the owner's add / CSV upload API.

Two CSV layouts, told apart by the header line:
  old (the command's): username, mobile, name, email, rank   (a headerless file is read this way too)
  new (the owner's):   username, mobile, first_name, last_name, type, rank, sponsor_username, diamond_username
                       (a header naming first_name is the new layout; columns are found by their header, any order)
A row is upserted by (site, lower(username)); a claimed row is never touched. Blank rank, type, sponsor or diamond
on an existing row keeps what it has; a new row's blank type is a distributor. Sponsor and diamond are tracking
text as given (stripped): never checked against a rank or against the list, which may be partial. Nothing here
logs or returns a username or a mobile except the caller's own row."""
import csv
import io

from apps.common.errors import ApiError
from apps.common.phones import normalise_ph_mobile
from apps.members import contacts
from apps.members.models import DISTRIBUTOR_RANKS, DISTRIBUTOR_TYPE, MEMBER_TYPE, DistributorInvite

USERNAME_MAX, NAME_MAX = 80, 120
MAX_ROWS = 5000
CATEGORIES = ("new", "updated", "unchanged", "already_claimed", "invalid_mobile", "invalid_row", "missing_username",
              "duplicate_in_file", "mobile_used_by_another_invite", "invalid_email", "unknown_rank", "unknown_type")
QUIET = ("new", "updated", "unchanged")  # counted, but no line numbers listed
REASONS = {  # a short message for each refused line of the owner's upload
    "already_claimed": "Already claimed by the distributor; it cannot be changed.",
    "invalid_mobile": "Invalid mobile number.",
    "invalid_row": "A value is too long.",
    "missing_username": "Missing username.",
    "duplicate_in_file": "Duplicate username in this file.",
    "mobile_used_by_another_invite": "Mobile used by another distributor.",
    "unknown_rank": "Unknown rank.",
    "unknown_type": "Unknown type (use Member or Distributor).",
}
TYPES = {"member": MEMBER_TYPE, "distributor": DISTRIBUTOR_TYPE}
_KEYS = ("username", "mobile", "full_name", "email", "type", "rank", "sponsor", "diamond")
_OLD = ("username", "mobile", "name", "email", "rank")  # the old positional layout
_HEADERS = {
    "username": "username", "mobile": "mobile", "first_name": "first", "last_name": "last", "name": "name",
    "email": "email", "type": "type", "rank": "rank", "sponsor_username": "sponsor", "sponsor": "sponsor",
    "diamond_username": "diamond", "diamond": "diamond",
}


def _rank_key(text):
    return " ".join(text.lower().replace("_", " ").split())


RANK_LOOKUP = {}
for _code, _label in DISTRIBUTOR_RANKS:
    RANK_LOOKUP[_rank_key(_code)] = _code
    RANK_LOOKUP[_rank_key(_label)] = _code


def _header_key(cell):
    return "_".join(cell.strip().lower().replace("-", " ").split())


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
            if "first" in names or "last" in names:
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
        mobile = normalise_ph_mobile(row["mobile"])
    except ValueError:
        mobile = ""
    if not mobile or not mobile.isascii():
        return None, "invalid_mobile"
    rank = None
    if row["rank"]:
        rank = RANK_LOOKUP.get(_rank_key(row["rank"]))
        if rank is None:
            return None, "unknown_rank"
    kind = ""
    if row["type"]:
        kind = TYPES.get(row["type"].strip().lower())
        if kind is None:
            return None, "unknown_type"
    return {"username": username, "mobile": mobile, "full_name": name, "rank": rank, "type": kind,
            "sponsor": row["sponsor"], "diamond": row["diamond"]}, None


def load(site, rows, counts, lines):
    """Upsert the rows into the site (call inside a transaction). `counts` and `lines` are filled by category."""
    def note(category, number):
        counts[category] += 1
        lines[category].append(number)

    seen = set()
    for number, row in rows:
        got, refused = clean(row)
        if refused:
            note(refused, number)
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
        invite = DistributorInvite.objects.select_for_update().filter(site=site, username__iexact=username).first()
        if invite is not None and invite.claimed_at is not None:
            note("already_claimed", number)
            continue
        clash = DistributorInvite.objects.filter(site=site, mobile=mobile)
        if invite is not None:
            clash = clash.exclude(pk=invite.pk)
        if clash.exists():
            note("mobile_used_by_another_invite", number)
            continue
        if invite is None:
            DistributorInvite.objects.create(
                site=site, username=username, mobile=mobile, full_name=got["full_name"], email=email, rank=got["rank"],
                membership_type=got["type"] or DISTRIBUTOR_TYPE, sponsor_username=got["sponsor"],
                diamond_username=got["diamond"])
            note("new", number)
            continue
        want = {"mobile": mobile, "full_name": got["full_name"] or invite.full_name, "email": email or invite.email,
                "rank": got["rank"] or invite.rank, "membership_type": got["type"] or invite.membership_type,
                "sponsor_username": got["sponsor"] or invite.sponsor_username,
                "diamond_username": got["diamond"] or invite.diamond_username}
        changed = [f for f, v in want.items() if getattr(invite, f) != v]
        if not changed:
            note("unchanged", number)
            continue
        for f in changed:
            setattr(invite, f, want[f])
        invite.save(update_fields=changed + ["updated_at"])
        note("updated", number)


def new_tallies():
    return dict.fromkeys(CATEGORIES, 0), {name: [] for name in CATEGORIES}
