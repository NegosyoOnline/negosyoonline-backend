"""The SNS list (ClickUp z8uq9muqqw, z8uq9mv645): the members whose CV adds up to 15 or more last month.

The Subscriber uploads the Santé dashboard order report unedited, as a .xlsx or .csv: one row per ORDER with a
Username (or Mobile) and a CV column (header names are case-insensitive, other columns are ignored). The rows are
grouped per person (Username, case-insensitive, else Mobile) and their CV is summed (a blank CV counts 0; a CV that is
not a number is a 422 naming the row). A person is on the SNS list when the total is 15 or more, matched to this
site's members first (Username, then Mobile), else to one of its legacy subscribers, an active DistributorInvite
(Username, then Mobile). An invite that is already claimed counts as its member; an unclaimed one is stored as a
legacy row (SnsListMember.invite, no member) until it is claimed, when `attach_claimed` moves the row to the member.
One row per member and per invite on a list. People under 15 are neither listed nor counted as not found. Rows with
neither Username nor Mobile (the report's totals row) are skipped.

The raw file and the values that matched nothing are never stored or echoed: the answer carries counts and the
spreadsheet row numbers that did not match. The .xlsx is read the way the J&T status file is (apps.pack.jnt_import).
"""
import csv
import io
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import transaction
from django.db.models.functions import Lower
from django.utils import timezone

from apps.common.errors import ApiError
from apps.common.phones import normalise_ph_mobile
from apps.pack import jnt_import

from . import sns_products
from .models import DistributorInvite, Member, SnsList, SnsListMember

MAX_ROWS = 5000
UNMATCHED_SHOWN = 20
SNS_CV = 15


def _bad(message):
    return ApiError("invalid_file", message, status=422)


def last_month_first(now=None):
    """The first day of last calendar month, Manila time."""
    tz = ZoneInfo(settings.TIME_ZONE)
    today = timezone.localtime(now or timezone.now(), tz).date()
    return (today.replace(day=1) - timedelta(days=1)).replace(day=1)


def month_fields(first):
    return {"month": first.strftime("%Y-%m"), "month_label": first.strftime("%B %Y")}


def _grid(name, data):
    if not data:
        raise _bad("That file is empty.")
    lowered = (name or "").lower()
    if lowered.endswith(".xlsx"):
        if data[:2] != b"PK":
            raise _bad("That is not an .xlsx file.")
        return jnt_import.read_grid(data)
    if lowered.endswith(".csv"):
        if data[:2] == b"PK" or data[:4] == b"\xd0\xcf\x11\xe0":
            raise _bad("That is not a .csv file.")
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise _bad("We could not read that file. Save it as a .csv (UTF-8) or .xlsx.")
        return list(csv.reader(io.StringIO(text)))
    raise _bad("Upload a .csv or .xlsx file.")


def _cell(row, index):
    if index is None or index >= len(row) or row[index] is None:
        return ""
    value = row[index]
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value).strip()


def _cv(text, number):
    if not text:
        return Decimal(0)
    try:
        value = Decimal(text.replace(",", ""))
    except InvalidOperation:
        value = None
    if value is None or not value.is_finite() or value < 0:
        raise _bad(f"Row {number} has a CV that is not a number.")
    return value


def parse(name, data):
    """[(first row number, username, mobile, total CV)], one per person; 422 on a bad file."""
    return _people(_grid(name, data))


def _people(grid):
    if not grid:
        raise _bad("That file is empty.")
    header = [str(c).strip().lower() if c is not None else "" for c in grid[0]]
    user_col = header.index("username") if "username" in header else None
    mobile_col = header.index("mobile") if "mobile" in header else None
    cv_col = header.index("cv") if "cv" in header else None
    if user_col is None and mobile_col is None:
        raise _bad("The first row needs a Username and/or a Mobile column.")
    if cv_col is None:
        raise _bad("The first row needs a CV column.")
    people, count = {}, 0
    for number, row in enumerate(grid[1:], start=2):
        username, mobile = _cell(row, user_col), _cell(row, mobile_col)
        if not (username or mobile):
            continue
        count += 1
        if count > MAX_ROWS:
            raise _bad(f"That file has more than {MAX_ROWS:,} rows.")
        cv = _cv(_cell(row, cv_col), number)
        key = ("u", username.lower()) if username else ("m", _mobile(mobile) or mobile)
        if key in people:
            people[key][3] += cv
        else:
            people[key] = [number, username, mobile, cv]
    return [tuple(p) for p in people.values()]


def _mobile(value):
    try:
        return normalise_ph_mobile(value)
    except ValueError:
        return None


def _find(qs, username, mobile, user_field, mobile_field):
    """The first row of `qs` whose username (case-insensitive), else whose normalised PH mobile, equals the given."""
    found = None
    if username:
        found = (qs.annotate(low=Lower(user_field)).filter(low=username.lower()).first())
    if found is None and mobile:
        e164 = _mobile(mobile)
        if e164:
            found = qs.filter(**{mobile_field: e164}).first()
    return found


def upload(site, name, data, now=None):
    """Replace this site's list for last month.
    Answers {month, month_label, matched, matched_legacy, not_found, unmatched_rows, products}."""
    grid = _grid(name, data)
    people = _people(grid)
    rows = [p for p in people if p[3] >= SNS_CV]
    first = last_month_first(now)
    members = Member.objects.filter(site=site)
    invites = DistributorInvite.objects.filter(site=site, deactivated_at__isnull=True)
    matched, legacy, missing = set(), set(), []
    for number, username, mobile, _cv_total in rows:
        member = _find(members, username, mobile, "referral_username", "mobile")
        if member is not None:
            matched.add(member.pk)
            continue
        invite = _find(invites, username, mobile, "username", "mobile")
        if invite is None:
            missing.append(number)
        elif invite.claimed_member_id:
            matched.add(invite.claimed_member_id)
        else:
            legacy.add(invite.pk)
    months, unreadable = sns_products.aggregate(grid, _cell, first)
    with transaction.atomic():
        distinct = sns_products.store(site, months, now)
        SnsList.objects.filter(site=site, month=first).delete()
        sns = SnsList.objects.create(site=site, month=first, rows=len(rows), unmatched=len(missing))
        SnsListMember.objects.bulk_create(
            [SnsListMember(sns_list=sns, member_id=pk) for pk in sorted(matched)]
            + [SnsListMember(sns_list=sns, invite_id=pk) for pk in sorted(legacy)])
    return {**month_fields(first), "matched": len(matched), "matched_legacy": len(legacy), "not_found": len(missing),
            "unmatched_rows": missing[:UNMATCHED_SHOWN],
            "products": {"months": sorted(m.strftime("%Y-%m") for m in months),
                         "month_labels": [m.strftime("%B %Y") for m in sorted(months)],
                         "items": distinct, "unreadable": unreadable}}


def current(site, now=None):
    first = last_month_first(now)
    return first, SnsList.objects.filter(site=site, month=first).first()


def summary(site, now=None):
    """The Overview tile: {month, month_label, count, uploaded_at}; count and uploaded_at are null until uploaded."""
    first, sns = current(site, now)
    return {**month_fields(first), "count": sns.members.count() if sns else None,
            "uploaded_at": sns.uploaded_at.isoformat() if sns else None}


def listing(site, now=None):
    """Names on the list: members, then unclaimed legacy subscribers ("legacy": true), ordered by name."""
    first, sns = current(site, now)
    items = []
    if sns:
        items = [{"name": m.full_name, "username": m.referral_username, "legacy": False}
                 for m in Member.objects.filter(sns_entries__sns_list=sns)]
        items += [{"name": i.full_name, "username": i.username, "legacy": True}
                  for i in DistributorInvite.objects.filter(
                      sns_entries__sns_list=sns, sns_entries__member__isnull=True)]
        items.sort(key=lambda item: (item["name"].lower(), item["username"].lower()))
    return {**month_fields(first), "uploaded_at": sns.uploaded_at.isoformat() if sns else None, "items": items}


def attach_claimed(invite, member):
    """An invite was just claimed by `member`: its unclaimed SNS rows move to the member. Where the member is already
    on that list the invite's row is deleted instead (no duplicate). Call inside the claim's transaction."""
    for entry in SnsListMember.objects.filter(invite=invite, member__isnull=True):
        if SnsListMember.objects.filter(sns_list_id=entry.sns_list_id, member=member).exists():
            entry.delete()
        else:
            entry.member = member
            entry.save(update_fields=["member"])
