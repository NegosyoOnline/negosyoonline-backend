"""The SNS list (ClickUp z8uq9muqqw, H69-FIX-1): the members who ordered 15 CV last month, uploaded by the Subscriber
as a .csv or .xlsx with a Username and/or Mobile column and matched to this site's members only.

The raw file and the values that matched nothing are never stored or echoed: the answer carries counts and the
spreadsheet row numbers that did not match. The .xlsx is read the way the J&T status file is (apps.pack.jnt_import).
"""
import csv
import io
from datetime import timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import transaction
from django.db.models.functions import Lower
from django.utils import timezone

from apps.common.errors import ApiError
from apps.common.phones import normalise_ph_mobile
from apps.pack import jnt_import

from .models import Member, SnsList, SnsListMember

MAX_ROWS = 5000
UNMATCHED_SHOWN = 20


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


def parse(name, data):
    """[(row number, username, mobile)] for every non-blank data row; 422 on a bad file."""
    grid = _grid(name, data)
    if not grid:
        raise _bad("That file is empty.")
    header = [str(c).strip().lower() if c is not None else "" for c in grid[0]]
    user_col = header.index("username") if "username" in header else None
    mobile_col = header.index("mobile") if "mobile" in header else None
    if user_col is None and mobile_col is None:
        raise _bad("The first row needs a Username and/or a Mobile column.")
    rows = []
    for number, row in enumerate(grid[1:], start=2):
        username, mobile = _cell(row, user_col), _cell(row, mobile_col)
        if username or mobile:
            rows.append((number, username, mobile))
    if len(rows) > MAX_ROWS:
        raise _bad(f"That file has more than {MAX_ROWS:,} rows.")
    return rows


def _mobile(value):
    try:
        return normalise_ph_mobile(value)
    except ValueError:
        return None


def upload(site, name, data, now=None):
    """Replace this site's list for last month. Answers {month, month_label, matched, not_found, unmatched_rows}."""
    rows = parse(name, data)
    first = last_month_first(now)
    members = Member.objects.filter(site=site)
    matched, missing = set(), []
    for number, username, mobile in rows:
        found = None
        if username:
            found = (members.annotate(low=Lower("referral_username"))
                     .filter(low=username.lower()).values_list("pk", flat=True).first())
        if found is None and mobile:
            e164 = _mobile(mobile)
            if e164:
                found = members.filter(mobile=e164).values_list("pk", flat=True).first()
        if found is None:
            missing.append(number)
        else:
            matched.add(found)
    with transaction.atomic():
        SnsList.objects.filter(site=site, month=first).delete()
        sns = SnsList.objects.create(site=site, month=first, rows=len(rows), unmatched=len(missing))
        SnsListMember.objects.bulk_create([SnsListMember(sns_list=sns, member_id=pk) for pk in sorted(matched)])
    return {**month_fields(first), "matched": len(matched), "not_found": len(missing),
            "unmatched_rows": missing[:UNMATCHED_SHOWN]}


def current(site, now=None):
    first = last_month_first(now)
    return first, SnsList.objects.filter(site=site, month=first).first()


def summary(site, now=None):
    """The Overview tile: {month, month_label, count, uploaded_at}; count and uploaded_at are null until uploaded."""
    first, sns = current(site, now)
    return {**month_fields(first), "count": sns.members.count() if sns else None,
            "uploaded_at": sns.uploaded_at.isoformat() if sns else None}


def listing(site, now=None):
    first, sns = current(site, now)
    items = []
    if sns:
        items = [{"name": m.full_name, "username": m.referral_username}
                 for m in Member.objects.filter(sns_entries__sns_list=sns).order_by("full_name", "pk")]
    return {**month_fields(first), "uploaded_at": sns.uploaded_at.isoformat() if sns else None, "items": items}
