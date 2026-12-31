"""Membership Pack constants, carried over from TWCinc's negosyoonline_sante_pack/constants.py.

Money is integer centavos. The wording is TWCinc's, character for character, except the
support contact, which is each Subscriber's own (Subscribers are separate businesses)."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

PRICE_CENTAVOS = 148800  # PHP 1,488.00, the regular price, frozen on every order row

# The Upgrade Sale (Coach Ed, SALE-DECISIONS-ANSWER, 2026-12-02): packages A and B at their own prices until
# the end of Dec 31, Manila time. A code constant, no switch: after SALE_ENDS only `regular` is on offer.
REGULAR, SALE_A, SALE_B = "regular", "sale_a", "sale_b"
SALE_ENDS = datetime(2027, 1, 1, 0, 0, tzinfo=ZoneInfo("Asia/Manila"))  # exclusive
# code: (price centavos, item line, retail centavos or None). The DB check pack_order_package_price
# repeats the three prices; change both together.
PACKAGES = {
    REGULAR: (148800, "Santé Membership Package · 2 Boxes With Stevia, 20 Sachets", None),
    SALE_A: (138800, "Package A · 3 Boxes Santé Barley 10's", 222000),
    SALE_B: (168800, "Package B · 1 Canister with Stevia", 280000),
}
SALE_PACKAGES = (SALE_A, SALE_B)
# The funnel a visit came through, and so a prospect's source (PARTNER-UI-UPDATE-1-FIX-1).
FUNNEL_PAGE, FUNNEL_SALE = "pack_page", "upgrade_sale"
FUNNEL_CHOICES = [(FUNNEL_PAGE, "Membership Pack page"), (FUNNEL_SALE, "Upgrade Sale")]


def funnel_named(value):
    """A funnel key stored on an order: a known one, else blank (not said)."""
    return value if value in (FUNNEL_PAGE, FUNNEL_SALE) else ""


def funnel_key(order_funnel, package, visit_funnel):
    """The funnel the reports show: the order's own, else Upgrade Sale for package A or B, else the visit's,
    else the Pack page. Blank or None means not said."""
    if order_funnel:
        return order_funnel
    if package in SALE_PACKAGES:
        return FUNNEL_SALE
    return funnel_of(visit_funnel)


def funnel_of(value):
    """A funnel key from a client: a known one, else the Pack page (an old client never fails)."""
    return value if value in (FUNNEL_PAGE, FUNNEL_SALE) else FUNNEL_PAGE
PACKAGE_CHOICES = [(REGULAR, "Regular"), (SALE_A, "Upgrade Sale, Package A"), (SALE_B, "Upgrade Sale, Package B")]
MSG_SALE_ENDED = "The Upgrade Sale ended on December 31. The Membership Pack is ₱1,488."
MSG_UNKNOWN_PACKAGE = "Choose a package."

# The January canister offer (z8uq9mywgt, 2026-12-31): from JANUARY_STARTS, while the site's count lasts
# (apps/pack/offer.py), the `regular` package is one canister and a free shaker at the same price. An order
# keeps what it was sold as in `PackOrder.contents`; blank is the package's own line, as before.
JANUARY_STARTS = datetime(2027, 1, 1, 0, 0, tzinfo=ZoneInfo("Asia/Manila"))
CONTENTS_CANISTER = "canister_shaker"  # the stored value, and the public word for it
CONTENTS_BOXES = "boxes"  # the public word for a blank one
CANISTER_ITEM = "Santé Membership Package · 1 Canister with Stevia (200g) + FREE Shaker"
CANISTER_RETAIL_CENTAVOS = 280000  # the canister; the shaker has no value
MSG_OFFER_CHANGED = "The offer has changed. Please review your order before you place it."
SANTE_MEMBER_ID_LABEL = "Your Santé member ID (if you have one)"


def sale_clock():
    """The clock the sale window is read against (one place, so a test can move it)."""
    from django.utils import timezone

    return timezone.now()


def sale_open(now):
    return now < SALE_ENDS


def price_of(package):
    return PACKAGES[package][0]


def item_of(package, contents=""):
    """The item line of an order (its own `package` and `contents`)."""
    if contents == CONTENTS_CANISTER:
        return CANISTER_ITEM
    return PACKAGES.get(package, PACKAGES[REGULAR])[1]


def contents_word(contents):
    """An order's `contents` as the public answers say it."""
    return CONTENTS_CANISTER if contents == CONTENTS_CANISTER else CONTENTS_BOXES


def peso_text(centavos):
    """₱1,488 for a whole-peso amount, ₱1,488.50 otherwise."""
    return f"₱{centavos / 100:,.0f}" if centavos % 100 == 0 else f"₱{centavos / 100:,.2f}"


def packages_open(now):
    """The packages a buyer may choose now: all three inside the sale window, only regular after it."""
    return [REGULAR, *SALE_PACKAGES] if sale_open(now) else [REGULAR]
CURRENCY = "PHP"
PAYMENT_METHOD = "direct"  # bank or e-wallet transfer with proof; never COD
XENDIT = "xendit"  # a Xendit hosted invoice, the site's own key (Coach Ed, 2026-11-18)
METHODS = (PAYMENT_METHOD, XENDIT)
CARD_LABEL, EWALLET_LABEL, NOT_RECORDED_LABEL = "Credit / Debit Card", "E-Wallet", "Card / E-wallet (not recorded)"
# Xendit's payment_channel for an e-wallet -> the name the Subscriber reads.
EWALLET_NAMES = {"GCASH": "GCash", "PAYMAYA": "Maya", "MAYA": "Maya", "GRABPAY": "GrabPay", "SHOPEEPAY": "ShopeePay"}
CARD_METHODS = ("CREDIT_CARD", "DEBIT_CARD", "CARD", "CARDS")


def payment_channel_label(order):
    """Where a paid Xendit order was paid from (Coach Ed, 2026-12-03, XENDIT-CHANNEL-SHOWN); "" for a direct order."""
    if order.payment_method != XENDIT:
        return ""
    method, channel = order.xendit_paid_method, order.xendit_paid_channel
    if not method:
        return NOT_RECORDED_LABEL if order.payment_status == VERIFIED else ""
    if method in CARD_METHODS:
        return CARD_LABEL
    if method == "EWALLET":
        name = EWALLET_NAMES.get(channel) or channel.replace("_", " ").title()
        return f"{EWALLET_LABEL} \u00b7 {name}" if name else EWALLET_LABEL
    return method.replace("_", " ").title()


METHOD_LABELS = {PAYMENT_METHOD: "Bank or e-wallet transfer", XENDIT: "Credit / Debit Card / GCash / Maya"}
MAX_AMOUNT_CENTAVOS = 9999999  # PHP 99,999.99

PENDING_REVIEW, REJECTED, VERIFIED = "pending_review", "rejected", "verified"
# A Xendit order is `awaiting_xendit` until Xendit confirms it (webhook or server-side read); a paid one
# is `verified` (payment_method "xendit", paid_at set), so shipping, registration and the member panel
# read it like any verified order. `xendit_mismatch`: Xendit reported another amount or currency.
AWAITING_XENDIT, XENDIT_EXPIRED, XENDIT_MISMATCH = "awaiting_xendit", "xendit_expired", "xendit_mismatch"
# `xendit_closed` (z8uq9mbbkk, Coach Ed 2026-12-06): the Subscriber closed a payment problem as not
# accepted. Terminal, not live (the buyer may order again), hidden like the other unpaid statuses; only
# apps.pack.resolution moves an order into it, and nothing moves it out.
XENDIT_CLOSED = "xendit_closed"
PAYMENT_STATUSES = [
    (PENDING_REVIEW, "Under review"), (REJECTED, "Needs attention"), (VERIFIED, "Verified"),
    (AWAITING_XENDIT, "Waiting for payment"), (XENDIT_EXPIRED, "Payment not completed"),
    (XENDIT_MISMATCH, "Under review"), (XENDIT_CLOSED, "Closed"),
]
LIVE_STATUSES = (PENDING_REVIEW, REJECTED, VERIFIED, AWAITING_XENDIT, XENDIT_MISMATCH)
XENDIT_UNPAID = (AWAITING_XENDIT, XENDIT_EXPIRED, XENDIT_MISMATCH, XENDIT_CLOSED)  # a Xendit order whose onboarding stays closed
INVOICE_SECONDS = 24 * 3600
EXTERNAL_PREFIX = "np-"  # np-{site row id}-{24 hex}: our own reference at Xendit
RETURN_PATH = "/funnel/membership-pack/checkout/return/"
# The signed reference to one order in that address (?o=, apps.pack.return_ref).
RETURN_REF_SECONDS, RETURN_REF_MAX_LENGTH = 7 * 24 * 3600, 300
# Lookups by reference per IP: a page asks every 3 seconds 20 times, and one mobile carrier IP serves many buyers.
RETURN_REF_IP_LIMIT = ("pack-return-ref-ip", 3000, 600)
MSG_PAYMENT_PENDING = "Your payment is not confirmed yet."
MSG_INVOICE_BUSY = "Payment is being prepared. Please try again shortly."
INVOICE_RETRY_LIMIT = ("pack-invoice-retry", 5, 3600)

REJECTION_REASONS = [
    # {amount} is the order's own price, filled in by reason_label
    ("amount_mismatch", "Amount does not match {amount}."),
    ("payment_not_found", "Payment not found in the receiving account."),
    ("proof_unreadable", "Proof is unreadable or incomplete."),
    ("reference_mismatch", "Reference number is missing or does not match."),
    ("wrong_account", "Payment was sent to the wrong account."),
    ("other", "Other, with a mandatory written explanation."),
]
REASON_LABELS = dict(REJECTION_REASONS)


def reason_label_for(label, order):
    """A label template (as REASON_LABELS holds it) with this order's amount filled in."""
    if "{amount}" in label:
        label = label.format(amount=peso_text(order.price_centavos))
    return label


def reason_label(code, order=None):
    """The label a buyer or owner reads; the amount is the order's own frozen price."""
    label = REASON_LABELS.get(code, "")
    if "{amount}" in label:
        label = label.format(amount=peso_text(order.price_centavos if order is not None else PRICE_CENTAVOS))
    return label
EXPLAIN_REASON = "Explain the reason."
MSG_PAYMENT_WRONG_STATUS = "This payment cannot be changed now."
MSG_ORDER_STALE = "This order changed. Reload it and try again."
MSG_CHOOSE_REASON = "Choose a reason."
MSG_NOT_REJECTED = "A new proof can be sent only after the store asks for one."

EVENT_PLACED = "placed"
EVENT_SHIPMENT_RECORDED, EVENT_SHIPMENT_CORRECTED, EVENT_DELIVERED = (
    "shipment_recorded", "shipment_corrected", "delivered",
)
EVENT_RETURNED = "returned"
EVENT_ADDRESS_ADDED = "address_added"
# The owner emailed the buyer the onboarding link (z8uq9mqc4b). Deliberately not in ORDER_EVENT_KINDS: adding it
# there changes the field's choices and needs a (state-only) migration, which is Coach Ed's call.
EVENT_ONBOARDING_LINK_SENT = "onboarding_link_sent"
# An affiliate's pack payment was confirmed and the same account became a member (AFF-UPGRADE-SAME-ACCOUNT). Not in ORDER_EVENT_KINDS either: no migration.
EVENT_AFFILIATE_UPGRADED = "affiliate_upgraded"
# The owner rejected the bank proof of an affiliate's upgrade order and the account went back to affiliate (AFF-MORNING-ROUND1-FEEDBACK). Also outside ORDER_EVENT_KINDS (no migration).
EVENT_AFFILIATE_UPGRADE_REVERTED = "affiliate_upgrade_reverted"
EVENT_XENDIT_PAID, EVENT_XENDIT_EXPIRED, EVENT_XENDIT_MISMATCH, EVENT_XENDIT_SUPERSEDED = (
    "xendit_paid", "xendit_expired", "xendit_mismatch", "xendit_paid_superseded",
)
# One order event per payment-problem action (z8uq9mbbkk), next to its PackPaymentResolution row.
(EVENT_PROBLEM_RECHECKED, EVENT_PROBLEM_ACCEPTED, EVENT_PROBLEM_CONTACT_FIXED, EVENT_PROBLEM_CLOSED,
 EVENT_PROBLEM_LATE_REFUNDED) = (
    "xendit_rechecked", "xendit_accepted", "xendit_contact_fixed", "xendit_closed", "xendit_late_refunded",
)
ORDER_EVENT_KINDS = [
    (EVENT_PLACED, "Placed"), (EVENT_SHIPMENT_RECORDED, "Shipment recorded"),
    (EVENT_SHIPMENT_CORRECTED, "Shipment corrected"), (EVENT_DELIVERED, "Delivered"),
    (EVENT_RETURNED, "Returned to sender"), (EVENT_ADDRESS_ADDED, "Shipping details added"),
    (EVENT_XENDIT_PAID, "Paid with Xendit"), (EVENT_XENDIT_EXPIRED, "Xendit payment expired"),
    (EVENT_XENDIT_MISMATCH, "Xendit amount mismatch"), (EVENT_XENDIT_SUPERSEDED, "Late Xendit payment"),
    (EVENT_PROBLEM_RECHECKED, "Xendit checked again"), (EVENT_PROBLEM_ACCEPTED, "Payment accepted"),
    (EVENT_PROBLEM_CONTACT_FIXED, "Buyer contact fixed, payment accepted"),
    (EVENT_PROBLEM_CLOSED, "Payment closed"), (EVENT_PROBLEM_LATE_REFUNDED, "Late payment refunded"),
]

# Shipment by hand (PK-SHIP). The courier list is TWCinc's (negosyoonline_orders/models.py), a draft
# until Coach Ed confirms it; the words are TWCinc's fulfillment.py.
COURIER_OTHER = "other"
COURIERS = [
    ("lbc", "LBC"), ("jnt", "J&T Express"), ("flash", "Flash Express"), ("ninjavan", "Ninja Van"),
    ("2go", "2GO"), ("grab", "Grab"), ("lalamove", "Lalamove"), (COURIER_OTHER, "Other"),
]
COURIER_LABELS = dict(COURIERS)
# J&T Express Philippines public tracking page (its "trajectoryQuery" route reads the waybillNo query
# parameter). One constant, used by the pack and shop shipped emails; no API call.
JNT_COURIER, JNT_LABEL = "jnt", "J&T Express"
JNT_TRACKING_URL = "https://www.jtexpress.ph/trajectoryQuery?waybillNo={tracking}"


def jnt_tracking_url(courier, tracking):
    """The J&T public tracking link for `courier` (the pack code or the shop label) and `tracking`; "" for any other courier."""
    from urllib.parse import quote

    tracking = (tracking or "").strip()
    if tracking and (courier or "").strip().lower() in (JNT_COURIER, JNT_LABEL.lower()):
        return JNT_TRACKING_URL.format(tracking=quote(tracking, safe=""))
    return ""
NOT_SHIPPED, SHIPPED, DELIVERED, RETURNED = "not_shipped", "shipped", "delivered", "returned"
MSG_CONTACT_SHIPPED = "This order has shipped, so the buyer's details can no longer be updated."
MSG_NOT_SHIPPABLE = "Shipping opens after the payment is verified."
MSG_REGISTRATION_PENDING = "Register the member before booking the courier."
MSG_MISSING_ADDRESS = "The buyer hasn't given a delivery address yet."
MSG_ALREADY_SHIPPED = "The shipment is already recorded."
MSG_NOT_SHIPPED = "Record the shipment first."
MSG_DELIVERED_FINAL = "Delivery is confirmed; the shipment can no longer change."
MSG_ALREADY_DELIVERED = "Delivery is already confirmed."
MSG_ALREADY_RETURNED = "This order is already marked returned to sender."
MSG_RETURNED_FINAL = "The order is returned to sender; the shipment can no longer change."
MSG_CHECK_SHIPMENT = "Check the highlighted fields."
MSG_SHIP = {
    "courier": "Choose the courier.", "courier_other_name": "Enter the courier name.",
    "tracking_number": "Enter the tracking number.",
    "shipped_on": "Enter a shipped date that is not in the future.",
    "delivered_on": "Enter a delivery date on or after the shipped date and not in the future.",
}
ACTOR_TYPES = [
    ("member", "Member"), ("subscriber", "Subscriber"), ("operator", "Operator"), ("system", "System"),
]

# The agreement popup's words and the enrollment authorization, recorded with the order
# (Coach Ed 2026-10-31). The enrollment words are his exact wording.
ENROLLMENT_TEXT_VERSION = "2026-10-31"
ENROLLMENT_AUTHORIZATION = (
    "I understand that this package includes an application for Santé International membership, "
    "and I authorize the submission of my registration information to Santé International for "
    "enrollment, subject to the applicable privacy notice."
)
MSG_AGREEMENT_UNAVAILABLE = "Membership checkout is not available right now. Please check back soon."
MSG_AGREEMENT_REQUIRED = "Please review and agree to the Membership Terms to continue."
MSG_AGREEMENT_CHANGED = (
    "The Membership Terms were updated. Your details are saved. Please review and agree to continue."
)
MSG_ENROLLMENT_REQUIRED = "Please tick this box to continue."
MSG_NOT_AVAILABLE = "Membership Pack checkout is not available yet."
MSG_PAYMENT_UNAVAILABLE = "Payment is not available right now."
MSG_CHECKOUT_EXPIRED = "This checkout has expired. Please start again."
MSG_NO_CONTACT = "Enter your details first."
MSG_NAME = "Enter your full name."
MSG_VERIFY_FIRST = "Verify your mobile number first."
MSG_CHECK_FIELDS = "Check the highlighted fields."
# AFF-UPGRADE-SAME-ACCOUNT (Coach Ed, 2026-12-07): an affiliate becomes a Santé member on the SAME account, only from their signed-in session.
MSG_AFFILIATE_SIGN_IN = "These contacts belong to an affiliate account. Sign in, then choose Become a Santé member on your dashboard."
MSG_ORDER_IN_PROGRESS = "You already have a Membership Pack order in progress. Open it under Orders."

# Contact and checkout limits, TWCinc's numbers (onboarding.py): (scope, limit, window seconds).
CONTACT_IP_LIMIT = ("pack-contact-ip", 20, 3600)
CONTACT_TOKEN_LIMIT = ("pack-contact-token", 10, 3600)
CHECK_IP_LIMIT = ("pack-check-ip", 60, 3600)
# The Membership Pack page visitor (PackVisit): a new visit per IP, any event per IP, and per visit.
VISIT_IP_LIMIT = ("pack-visit-ip", 60, 3600)
VISIT_EVENT_IP_LIMIT = ("pack-visit-event-ip", 600, 3600)
VISIT_REF_LIMIT = ("pack-visit-ref", 200, 3600)
VISIT_CONTACT_LIMIT = ("pack-visit-contact", 60, 3600)

# The checkout token slides: every use pushes its expiry two hours on (TWCinc checkout.TTL).
TOKEN_TTL_SECONDS = 2 * 3600
# And it ends this long after it was made, however often it is used (z8uq9n2jxd). It must end before
# retention deletes a used onboarding link's row (retention.CREDENTIAL_GRACE), the lock on the mobile.
TOKEN_MAX_AGE = timedelta(days=7)

# The proof file. TWCinc allows 10 MB. Here the proof travels browser -> storefronts route
# handler on Vercel -> Django, and a Vercel Function request body is capped at 4.5 MB (Vercel
# docs, "Vercel Functions limitations", checked 2026-11-12), so the cap is 4 MB.
PROOF_MAX_BYTES = 4 * 1024 * 1024
PROOF_FOLDER = "sante/proofs/site-{}"

# Santé registration (PK7): only the edges up to the member signing in are carried (T1, T3, T4;
# T8 arrives with the Subscriber's approval). The statuses are TWCinc's full list so a later slice
# adds edges without a migration.
REG_STATUSES = (
    "awaiting_buyer_details", "waiting_for_accept", "ready_to_register", "in_registration",
    "submitted_on_sante", "needs_buyer_action", "blocked", "retry_wait", "possible_existing_member",
    "registered", "cancelled",
)
REG_STATUS_CHOICES = [(s, s.replace("_", " ").capitalize()) for s in REG_STATUSES]
PAYMENT_OK = (VERIFIED,)

# The "Santé account created" email (PackRegisteredNotice): pending until the first try, failed
# while it is being retried, then sent or gave_up.
NOTICE_PENDING, NOTICE_SENT, NOTICE_FAILED, NOTICE_GAVE_UP = "pending", "sent", "failed", "gave_up"
NOTICE_STATUSES = (NOTICE_PENDING, NOTICE_SENT, NOTICE_FAILED, NOTICE_GAVE_UP)
NOTICE_STATUS_CHOICES = [(s, s.replace("_", " ").capitalize()) for s in NOTICE_STATUSES]

MSG_TERMS_NOT_ON_RECORD = (
    "We could not find your agreement to the Membership Terms for this order. Please contact the store."
)
# Throttles of the onboarding and access steps, TWCinc's numbers (onboarding.py, site_views.py,
# access.py): (scope, limit, window seconds).
SEND_IP_LIMIT = ("pack-otp-ip", 10, 3600)
TOKEN_SEND_LIMIT = ("pack-otp-token", 5, 3600)
ACCESS_IP_LIMIT = ("pack-access-ip", 20, 3600)
RENEW_LIMIT = ("pack-access-renew", 3, 3600)


# Payment problems the Subscriber resolves (z8uq9mbbkk). Cases: M1 a wrong amount or currency, M2 the right
# amount but the buyer's contact is taken, L a late payment (an xendit_paid_superseded event, order unchanged).
CASE_AMOUNT, CASE_CONTACT, CASE_LATE = "amount_mismatch", "contact_conflict", "late_payment"
CASES = [(CASE_AMOUNT, "Wrong amount"), (CASE_CONTACT, "Buyer contact taken"), (CASE_LATE, "Late payment")]
ACTION_RECHECKED, ACTION_ACCEPTED, ACTION_CONTACT_FIXED = "rechecked", "accepted_as_paid", "contact_fixed_accepted"
ACTION_CLOSED_REFUNDED, ACTION_CLOSED_NOT_COLLECTED, ACTION_LATE_REFUNDED = (
    "closed_refunded", "closed_not_collected", "late_refunded",
)
RESOLUTION_ACTIONS = [
    (ACTION_RECHECKED, "Checked Xendit again"), (ACTION_ACCEPTED, "Accepted as paid"),
    (ACTION_CONTACT_FIXED, "Buyer contact fixed, accepted"), (ACTION_CLOSED_REFUNDED, "Closed: refunded in Xendit"),
    (ACTION_CLOSED_NOT_COLLECTED, "Closed: not collected"), (ACTION_LATE_REFUNDED, "Late payment refunded in Xendit"),
]
CLOSE_OUTCOMES = {"refunded": ACTION_CLOSED_REFUNDED, "not_collected": ACTION_CLOSED_NOT_COLLECTED}
PROBLEM_REASON_MIN, PROBLEM_REASON_MAX, PROBLEM_REFERENCE_MAX = 10, 500, 100
MSG_PROBLEM_REASON = "Write a reason of at least 10 characters."
MSG_PROBLEM_REFERENCE = "Enter the Xendit reference."
MSG_PROBLEM_WRONG_CASE = "That action does not apply to this payment problem."
MSG_PROBLEM_STILL_CONFLICT = "The buyer's mobile or email is still used by another member. Fix the buyer's contact first."
MSG_XENDIT_UNAVAILABLE = "Xendit could not be reached. Try again in a moment."
