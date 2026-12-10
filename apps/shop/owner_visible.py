"""What the Subscriber sees of the Shop orders (Coach Ed, 2026-12-03, ORDERS-ONLY-PAID; mirrors apps/pack/owner_visible.py).

A Xendit order is listed for the Subscriber only once it is paid. One where the buyer only reached the
Xendit checkout (awaiting_xendit, xendit_expired, xendit_mismatch, xendit_closed) stays in the database for
the buyer's own My Purchases and the audit trail, but is not an order the Subscriber reviews, counts or
opens. A bank-transfer (direct) order is listed as soon as it is placed. Every owner-side list and by-id
lookup of shop orders goes through `owner_visible`; the buyer's own views do not."""
from django.db.models import Q

from apps.shop import constants as C

XENDIT_UNPAID = (C.AWAITING_XENDIT, C.XENDIT_EXPIRED, C.XENDIT_MISMATCH, C.XENDIT_CLOSED)
UNPAID_XENDIT = Q(payment_method=C.XENDIT, payment_status__in=XENDIT_UNPAID)


def owner_visible(queryset):
    return queryset.exclude(UNPAID_XENDIT)
