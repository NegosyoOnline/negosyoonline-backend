"""The store owner's Overview figures (ClickUp z8uq9muqqw): one pure read of a Santé site's orders.

Shared by the Command Center route (apps/members/api_owner_overview.py) and the dash route
(apps/members/api_owner_overview.py `dash_router`). Nothing is written and no money moves.

Rules: every count goes through the owner_visible() of each order kind, so an unpaid Xendit order never
counts. Money is WHOLE PESOS (centavos rounded half-up). `None` means the figure has no source yet.
Months and days are Manila time (settings.TIME_ZONE). Payload contract v2 (H69-FIX-1): no earnings, no money to watch.
"""
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db.models import Count, Sum
from django.db.models.functions import TruncDate
from django.utils import timezone

from apps.inquiries import api_owner as inbox
from apps.pack import constants as PC, order_state
from apps.pack.api_owner import FILTERS as PACK_FILTERS, REG_FILTERS
from apps.pack.models import PackOrder, PackVisit, SanteRegistration
from apps.pack.owner_visible import owner_visible as pack_visible
from apps.shop import constants as SC
from apps.shop.models import ShopOrder, ShopOrderLine
from apps.shop.owner_visible import owner_visible as shop_visible

from . import sns, sns_products
from .models import SnsProductTotal

TOP_MAX = 5


def pesos(centavos):
    """Whole pesos, half-up (centavos are never negative)."""
    return (int(centavos or 0) + 50) // 100


def _start(day, tz):
    return datetime.combine(day, time.min, tzinfo=tz)


def _in(qs, field, a, b):
    return qs.filter(**{f"{field}__gte": a, f"{field}__lt": b})


def _pct(part, whole):
    return round(part * 100 / whole, 1) if whole else None


def overview_kpis(site, now=None):
    tz = ZoneInfo(settings.TIME_ZONE)
    today = timezone.localtime(now or timezone.now(), tz).date()
    month_first = today.replace(day=1)
    next_first = (month_first + timedelta(days=32)).replace(day=1)
    last_first = (month_first - timedelta(days=1)).replace(day=1)
    m0, m1, l0 = _start(month_first, tz), _start(next_first, tz), _start(last_first, tz)

    pack = pack_visible(PackOrder.objects.filter(site=site))
    shop = shop_visible(ShopOrder.objects.filter(site=site))
    pack_paid = pack.filter(payment_status=PC.VERIFIED)
    shop_paid = shop.filter(payment_status=SC.VERIFIED)

    def sales(a, b):  # centavos of verified payments created in [a, b)
        p = _in(pack_paid, "created_at", a, b).aggregate(s=Sum("price_centavos"))["s"]
        s = _in(shop_paid, "created_at", a, b).aggregate(s=Sum("total_centavos"))["s"]
        return (p or 0) + (s or 0)

    this_sales, last_sales = sales(m0, m1), sales(l0, m0)
    change = round((this_sales - last_sales) * 100 / last_sales, 1) if last_sales else None

    placed = _in(pack, "created_at", m0, m1).count() + _in(shop, "created_at", m0, m1).count()
    new_members = _in(pack_paid, "created_at", m0, m1).count()

    ready = pack.filter(order_state.ready_to_ship_q()).count() + shop.filter(**SHOP_TO_SHIP).count()
    review = (pack.filter(payment_status=PC.PENDING_REVIEW).count()
              + shop.filter(payment_status=SC.PENDING_REVIEW).count())
    registrations = SanteRegistration.objects.filter(site=site, status__in=REG_FILTERS["to_register"]).count()
    unread = inbox.unread_out(site, None)["count"]

    shipping = (pack.filter(PACK_FILTERS["shipped"]).count()
                + shop.filter(shipped_on__isnull=False, delivered_on__isnull=True, returned_at__isnull=True).count())
    delivered = (pack.filter(delivery_confirmed_at__isnull=False, delivered_on__gte=month_first,
                             delivered_on__lt=next_first).count()
                 + shop.filter(delivered_on__gte=month_first, delivered_on__lt=next_first).count())
    # A pack order can be rejected or returned, never both (a return needs shipping, which needs a verified payment).
    rejected_rts = (_in(pack.filter(payment_status=PC.REJECTED), "created_at", m0, m1).count()
                    + _in(pack, "returned_at", m0, m1).count() + _in(shop, "returned_at", m0, m1).count())

    return {
        "gross_sales": {"amount": pesos(this_sales), "change_pct": change},
        "new_members": {"count": new_members},
        "total_orders": {"count": placed},
        "sns_last_month": sns.summary(site, now),
        "needs_action": {
            "payments_to_review": review, "member_registrations": registrations,
            "ready_to_book": ready, "unread_messages": unread,
        },
        "pipeline": {
            "awaiting_approval": review, "for_booking": ready, "shipping": shipping,
            "delivered_month": delivered, "rejected_rts_month": rejected_rts,
            "month_label": month_first.strftime("%B"), "return_rate_pct": _pct(rejected_rts, placed),
        },
        "daily_sales": _daily_sales(pack_paid, shop_paid, today, tz),
        "top_products": _top_products_block(site, pack, shop, m0, m1, month_first, last_first),
        "funnels": _funnels(site, pack, m0, m1),
    }


def _daily_sales(pack_paid, shop_paid, today, tz, days=30):
    """The last `days` Manila days ending today: verified sales by created day (TWCinc _daily_series)."""
    start = today - timedelta(days=days - 1)
    a, b = _start(start, tz), _start(today + timedelta(days=1), tz)
    centavos = {}
    for qs, field in ((pack_paid, "price_centavos"), (shop_paid, "total_centavos")):
        rows = (_in(qs, "created_at", a, b).annotate(day=TruncDate("created_at", tzinfo=tz))
                .values("day").annotate(total=Sum(field)))
        for row in rows:
            centavos[row["day"]] = centavos.get(row["day"], 0) + (row["total"] or 0)
    out = [{"date": (start + timedelta(days=i)).isoformat(),
            "amount": pesos(centavos.get(start + timedelta(days=i), 0))} for i in range(days)]
    peak = max(d["amount"] for d in out)
    for d in out:
        d["pct"] = int(d["amount"] * 100 / peak) if peak else 0
    return {"days": out, "start": start.isoformat(), "total": sum(d["amount"] for d in out)}


FUNNEL_NAMES = {PC.FUNNEL_PAGE: "Preferred Pack", PC.FUNNEL_SALE: "Upgrade Sale"}


def _funnels(site, pack, m0, m1):
    """Aggregate PackVisit counts for the month, per funnel. Counted once per visitor (one row each)."""
    out = []
    for key in (PC.FUNNEL_PAGE, PC.FUNNEL_SALE):
        visits = _in(PackVisit.objects.filter(site=site, funnel=key), "landed_at", m0, m1)
        landing = visits.count()
        if key == PC.FUNNEL_SALE and not landing:
            continue
        checkout = visits.filter(checkout_started_at__isnull=False).count()
        purchased = visits.filter(order__isnull=False, order__in=pack).count()
        out.append({"key": key, "name": FUNNEL_NAMES[key], "landing": landing, "checkout": checkout,
                    "purchased": purchased, "landing_to_purchased_pct": _pct(purchased, landing),
                    "checkout_to_purchased_pct": _pct(purchased, checkout)})
    return out


# The J&T export's Shop set (apps/shop/api_owner.py FILTERS["to_ship"]).
SHOP_TO_SHIP = {"payment_status": SC.VERIFIED, "shipped_on__isnull": True}


def _top_products(site, pack, shop, m0, m1):
    totals = {}  # name -> [units, centavos]; a shop product is keyed by its id, a package by its name
    lines = (ShopOrderLine.objects.filter(
        order__in=_in(shop.filter(payment_status=SC.VERIFIED), "created_at", m0, m1))
        .values("product_id", "name").annotate(units=Sum("quantity"), sales=Sum("line_charged_centavos")))
    for row in lines:
        entry = totals.setdefault(("shop", row["product_id"], row["name"]), [0, 0])
        entry[0] += row["units"]
        entry[1] += row["sales"]
    packs = (_in(pack.filter(payment_status=PC.VERIFIED), "created_at", m0, m1)
             .values("package", "contents").annotate(units=Count("pk"), sales=Sum("price_centavos")))
    for row in packs:
        name = PC.item_of(row["package"], row["contents"])
        totals[("pack", row["package"], name)] = [row["units"], row["sales"]]
    items = [{"name": key[2], "units": u, "sales": pesos(c)} for key, (u, c) in totals.items()]
    items.sort(key=lambda i: (-i["units"], -i["sales"], i["name"]))
    return items[:TOP_MAX]


def _top_products_block(site, pack, shop, m0, m1, month_first, last_first):
    """The uploaded SNS file's SKU totals for the newest of this month and last (this month first), else the
    verified orders' figures (ClickUp z8uq9mvk4d)."""
    for first in (month_first, last_first):
        rows = list(SnsProductTotal.objects.filter(site=site, month=first))
        if not rows:
            continue
        rows.sort(key=lambda r: (-r.units, -r.orders, r.name))
        estimate = sns_products.PESO_RULE == "estimate"
        items = []
        for r in rows[:TOP_MAX]:
            item = {"name": r.name, "units": r.units, "orders": r.orders}
            if estimate:
                item.update(sales=pesos(r.amount_centavos), estimate=True)
            items.append(item)
        return {"items": items, "source": "sns", **sns.month_fields(first),
                "uploaded_at": max(r.uploaded_at for r in rows).isoformat()}
    return {"items": _top_products(site, pack, shop, m0, m1), "source": "orders"}


def payload(site, now=None):
    return {"store": {"name": site.display_name}, "kpis": overview_kpis(site, now)}
