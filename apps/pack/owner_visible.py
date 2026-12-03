"""What the Subscriber sees of the Membership Pack orders (Coach Ed, 2026-12-03, ORDERS-ONLY-PAID).

A Xendit order is listed for the Subscriber only once it is paid. One where the buyer only reached the
Xendit checkout (awaiting_xendit, xendit_expired, xendit_mismatch) stays in the database for the
funnel, the prospects, recovery and the audit trail, but is not an order the Subscriber reviews,
counts or opens. A bank-transfer order is listed as soon as it is placed. Every owner-side list,
count and by-id lookup of pack orders goes through `owner_visible`."""
from django.db.models import Q

from apps.pack import constants as C

UNPAID_XENDIT = Q(payment_method=C.XENDIT, payment_status__in=C.XENDIT_UNPAID)


def owner_visible(queryset):
    return queryset.exclude(UNPAID_XENDIT)
