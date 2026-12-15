"""The store owner's Overview figures (ClickUp z8uq9muqqw): one pure read of a Santé site's orders.

Shared by the Command Center route (apps/members/api_owner_overview.py) and the dash route
(apps/members/api_owner_overview.py `dash_router`). Nothing is written and no money moves.

Rules: every count goes through the owner_visible() of each order kind, so an unpaid Xendit order never
counts. Money is WHOLE PESOS (centavos rounded half-up). `None` means the figure has no source yet.
Months and weeks are Manila time (settings.TIME_ZONE), weeks Sunday to Saturday (apps/pack/dashboard.py).
"""
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db.models import Count, Q, Sum
from django.utils import timezone

from apps.pack import constants as PC, order_state
from apps.pack.api_owner import FILTERS as PACK_FILTERS, REG_FILTERS
from apps.pack.models import PackOrder, SanteRegistration
from apps.pack.owner_visible import owner_visible as pack_visible
from apps.shop import constants as SC
from apps.shop.models import ShopOrder, ShopOrderLine
from apps.shop.owner_visible import owner_visible as shop_visible

TOP_MAX = 5


def pesos(centavos):
    """Whole pesos, half-up (centavos are never negative)."""
    return (int(centavos or 0) + 50) // 100


def _start(day, tz):
    return datetime.combine(day, time.min, tzinfo=tz)


def _in(qs, field, a, b):
    return qs.filter(**{f"{field}__gte": a, f"{field}__lt": b})


def overview_kpis(site, now=None):
    tz = ZoneInfo(settings.TIME_ZONE)
    today = timezone.localtime(now or timezone.now(), tz).date()
    month_first = today.replace(day=1)
    next_first = (month_first + timedelta(days=32)).replace(day=1)
    last_first = (month_first - timedelta(days=1)).replace(day=1)
    m0, m1, l0 = _start(month_first, tz), _start(next_first, tz), _start(last_first, tz)
    d0, d1 = _start(today, tz), _start(today + timedelta(days=1), tz)
    sunday = today - timedelta(days=(today.weekday() + 1) % 7)

    pack = pack_visible(PackOrder.objects.filter(site=site))
    shop = shop_visible(ShopOrder.objects.filter(site=site))

    def sales(a, b):  # centavos of verified payments created in [a, b)
        p = _in(pack.filter(payment_status=PC.VERIFIED), "created_at", a, b).aggregate(s=Sum("price_centavos"))["s"]
        s = _in(shop.filter(payment_status=SC.VERIFIED), "created_at", a, b).aggregate(s=Sum("total_centavos"))["s"]
        return (p or 0) + (s or 0)

    this_sales, last_sales = sales(m0, m1), sales(l0, m0)
    change = round((this_sales - last_sales) * 100 / last_sales, 1) if last_sales else None

    def placed(a, b):
        return _in(pack, "created_at", a, b).count() + _in(shop, "created_at", a, b).count()

    backlog_pack = pack.filter(order_state.ready_to_ship_q())
    backlog_shop = shop.filter(**SHOP_TO_SHIP)
    backlog = backlog_pack.count() + backlog_shop.count()

    review_pack = pack.filter(payment_status=PC.PENDING_REVIEW)
    review_shop = shop.filter(payment_status=SC.PENDING_REVIEW)
    review = review_pack.count() + review_shop.count()
    review_centavos = ((review_pack.aggregate(s=Sum("price_centavos"))["s"] or 0)
                       + (review_shop.aggregate(s=Sum("total_centavos"))["s"] or 0))

    registrations = SanteRegistration.objects.filter(site=site, status__in=REG_FILTERS["to_register"]).count()

    weekly = [placed(_start(sunday + timedelta(days=i), tz), _start(sunday + timedelta(days=i + 1), tz))
              for i in range(7)]

    shipping = (pack.filter(PACK_FILTERS["shipped"]).count()
                + shop.filter(shipped_on__isnull=False, delivered_on__isnull=True, returned_at__isnull=True).count())
    delivered = (pack.filter(delivery_confirmed_at__isnull=False, delivered_on__gte=month_first,
                             delivered_on__lt=next_first).count()
                 + shop.filter(delivered_on__gte=month_first, delivered_on__lt=next_first).count())

    return {
        "verified_sales": {"amount": pesos(this_sales), "change_pct": change},
        "orders_placed": {"month": placed(m0, m1), "today": placed(d0, d1)},
        "fulfillment_backlog": {"count": backlog},
        "member_earnings_owed": {"amount": None},
        "needs_action": {
            "payments_to_review": review, "ready_to_fulfill": backlog,
            "withdrawals_to_pay": None, "member_registrations": registrations,
        },
        "monitoring": {
            "weekly": weekly, "week_total": sum(weekly), "for_booking": backlog, "for_pickup": None,
            "shipping": shipping, "delivered": delivered,
        },
        "money_to_watch": {
            "payment_proofs": {"orders": review, "amount": pesos(review_centavos)},
            "cod_remittance": {"orders": None, "amount": None},
            "pending_member_earnings": {"amount": None},
        },
        "top_products": {"items": _top_products(site, pack, shop, m0, m1)},
        "traffic": None,
    }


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
             .values("package").annotate(units=Count("pk"), sales=Sum("price_centavos")))
    for row in packs:
        totals[("pack", row["package"], PC.item_of(row["package"]))] = [row["units"], row["sales"]]
    items = [{"name": key[2], "units": u, "sales": pesos(c)} for key, (u, c) in totals.items()]
    items.sort(key=lambda i: (-i["units"], -i["sales"], i["name"]))
    return items[:TOP_MAX]


def payload(site, now=None):
    return {"store": {"name": site.display_name}, "kpis": overview_kpis(site, now)}
