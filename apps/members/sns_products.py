"""Product totals from the uploaded Santé order report (ClickUp z8uq9mvk4d).

The same grid the SNS list reads (apps/members/sns.py) also carries "Sales Details": one cell per ORDER such as
"Santé Barley Canister (200g) with Stevia 3+1, Boost Coffee (15gms x 10 sachets) 4+1". Each item is
"<name with size> <N>+<M>" and items are separated by ", ". The cell is split with a regex anchored on the N+M
suffix, so a comma inside a name survives. A cell that does not parse is only counted (never stored).

A SKU is the FULL item text including its N+M suffix (Coach Ed, 2026-12-17: "it is per SKU, not per product"):
"... with Stevia 3+1" and "... with Stevia 3+2" are two rows and are never merged. Each item occurrence counts one
package of that SKU; "orders" counts the distinct orders that hold it.

Only aggregates are kept (SnsProductTotal): no member, username, order id or row data. Amount and CV are given per
ORDER, so a per-SKU peso figure exists only as an estimate (PESO_RULE).
"""
import re
import unicodedata
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.utils import timezone

# One-place switches (ClickUp z8uq9mvk4d, GATES decision).
# PESO_RULE: "none" keeps packages and order counts only (Amount and CV stored as 0); "estimate" splits the order's
# Amount (and CV) equally across its items (one package each), the parts summing to the order's figure.
PESO_RULE = "none"

SKIP_WORDS = ("cancel", "refund", "void", "fail", "unpaid")
_ITEM = re.compile(r"\s*(?P<sku>\S.*?\s+\d+\s*\+\s*\d+)\s*(?:,\s*|$)")


def parse_items(text):
    """[SKU text] for a Sales Details cell (whitespace squashed, N+M suffix kept), or None when it does not parse."""
    text = (text or "").strip()
    items, pos = [], 0
    while pos < len(text):
        found = _ITEM.match(text, pos)
        if not found:
            return None
        items.append(" ".join(found["sku"].split()))
        pos = found.end()
    return items or None


def fold(name):
    """Casefold, accent fold (Santé = Sante) and whitespace squash, for name matching."""
    plain = unicodedata.normalize("NFKD", name or "")
    plain = "".join(c for c in plain if not unicodedata.combining(c))
    return re.sub(r"\s*\+\s*", "+", " ".join(plain.casefold().split()))


def parse_date(value):
    """The date of a Date cell, or None when blank, unreadable or ambiguous (xlsx datetimes are Manila time)."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    found = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})(?:[ T].*)?", text)
    if not found:
        return None
    a, b, year = int(found[1]), int(found[2]), int(found[3])
    options = set()
    for month, day in ((a, b), (b, a)):  # MM/DD/YYYY, then DD/MM/YYYY
        try:
            options.add(date(year, month, day))
        except ValueError:
            pass
    return options.pop() if len(options) == 1 else None


def split(total, weights):
    """Split an integer total across the weights, in proportion, so that the parts sum to the total."""
    whole = sum(weights)
    if not whole:
        return [0] * len(weights)
    parts = [total * w // whole for w in weights]
    order = sorted(range(len(weights)), key=lambda i: (-(total * weights[i] - parts[i] * whole), i))
    for i in order[: total - sum(parts)]:
        parts[i] += 1
    return parts


def _money(text):
    try:
        value = Decimal(str(text).replace(",", "").strip() or "0")
    except InvalidOperation:
        return 0
    return int((value * 100).to_integral_value()) if value.is_finite() and value > 0 else 0


def _hundredths(text):
    return _money(text)  # CV in hundredths, the same rounding


def aggregate(grid, cell, fallback_month):
    """Totals per month from the report grid.

    Returns ({month first day: {SKU text: [packages, orders, centavos, cv hundredths]}}, unreadable cells).
    `cell(row, index)` is sns._cell; a file with no Sales Details column gives nothing.
    """
    header = [str(c).strip().lower() if c is not None else "" for c in grid[0]] if grid else []

    def col(name):
        return header.index(name) if name in header else None

    sales_col = col("sales details")
    if sales_col is None:
        return {}, 0
    user_col, mobile_col = col("username"), col("mobile")
    order_col, amount_col, cv_col = col("order id"), col("amount"), col("cv")
    status_cols = (col("order status"), col("payment status"))
    date_col = col("date")
    months, seen, unreadable = {}, set(), 0
    for row in grid[1:]:
        if not (cell(row, user_col) or cell(row, mobile_col)):
            continue  # the report's totals row
        status = " ".join(cell(row, c) for c in status_cols if c is not None).casefold()
        if any(word in status for word in SKIP_WORDS):
            continue
        order_id = cell(row, order_col)
        if order_id and order_id.casefold() in seen:
            continue
        items = parse_items(cell(row, sales_col))
        if items is None:
            unreadable += 1
            continue
        if order_id:
            seen.add(order_id.casefold())
        raw = row[date_col] if date_col is not None and date_col < len(row) else None
        day = parse_date(raw)
        month = day.replace(day=1) if day else fallback_month
        if PESO_RULE == "estimate":
            pesos = split(_money(cell(row, amount_col)), [1] * len(items))
            cvs = split(_hundredths(cell(row, cv_col)), [1] * len(items))
        else:
            pesos, cvs = [0] * len(items), [0] * len(items)
        bucket = months.setdefault(month, {})
        counted = set()
        for name, p, c in zip(items, pesos, cvs):
            key = fold(name)
            entry = bucket.setdefault(key, [name, 0, 0, 0, 0])  # first-seen text, packages, orders, centavos, cv
            entry[1] += 1
            entry[3] += p
            entry[4] += c
            if key not in counted:
                entry[2] += 1
                counted.add(key)
    return {m: {e[0]: e[1:] for e in bucket.values()} for m, bucket in months.items()}, unreadable


def store(site, months, now=None):
    """Replace this site's totals for every month the file covers; answers the count of distinct SKUs."""
    from .models import SnsProductTotal

    uploaded_at = now or timezone.now()
    names = set()
    with transaction.atomic():
        SnsProductTotal.objects.filter(site=site, month__in=list(months)).delete()
        rows = []
        for month, bucket in months.items():
            for name, (units, orders, centavos, cv) in bucket.items():
                names.add(fold(name))
                rows.append(SnsProductTotal(
                    site=site, month=month, name=name, units=units, orders=orders,
                    amount_centavos=centavos, cv=Decimal(cv) / 100, uploaded_at=uploaded_at))
        SnsProductTotal.objects.bulk_create(rows)
    return len(names)
