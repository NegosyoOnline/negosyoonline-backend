"""Resuming a paid order's onboarding (ClickUp z8uq9mqc4b): the onboarding step a member is on, the order
a redeemed access link resumes, and the store owner's "Email onboarding link" action. The link is the
existing secure order-access link (access.py), emailed only to the member's current email."""
from django.db import transaction

from apps.common import throttle
from apps.common.errors import ApiError
from apps.members.contacts import mask
from apps.pack import access, constants as C, notices, order_state, panels
from apps.pack.models import SanteRegistration

# The owner's own limit, per order: (scope, limit, window seconds). The buyer's own renew button keeps its
# per-member limit (C.RENEW_LIMIT); the owner's send does not spend it.
OWNER_LINK_LIMIT = ("pack-onboarding-link-order", 3, 3600)
MSG_RATE = "The onboarding link was already sent 3 times in the last hour. Please wait before sending it again."
MSG_NOT_PAID = "The onboarding link can be sent only after the payment is verified."
MSG_COMPLETE = "This buyer has already finished onboarding."
MSG_NO_EMAIL = "This buyer has no email on file. Update the buyer's email first."
MSG_MOBILE_CONFIRMED = (
    "This buyer's mobile number is already confirmed, so the emailed link does not apply. "
    "The buyer can sign in on the store with an SMS code to continue."
)
MSG_NO_HOST = "This store has no web address yet, so the link cannot be built."
MSG_NOT_SENT = "The email could not be sent. Please try again."


def step(member, order):
    """The first onboarding step still open (ClickUp z8uq9mt8kh): 1 delivery address, 2 Santé form, 3 SMS and email
    codes, then done. The codes come last, so a buyer who cannot verify has still given the address and the form."""
    if not order_state.has_delivery_details(order):  # the same gate as submit_details, shipping and Needs attention
        return "address"
    reg = SanteRegistration.objects.filter(member=member).first()
    if reg is None or (reg.details_confirmed_at is None and reg.status in panels.DETAILS_OPEN):
        return "details"
    if member.mobile_state == "pending" or member.email_state != "verified":
        return "verify"
    return "done"


def _paid(order):
    return order.payment_status == C.VERIFIED and order.returned_at is None


def unfinished(order):
    """A paid order whose buyer still has to give the delivery address and/or the Santé registration details
    (or confirm a contact, which the same flow asks for last)."""
    return order.member is not None and step(order.member, order) != "done"


def availability(order):
    """{available, reason, message}: whether the owner may email the onboarding link for this order, and why not."""
    def no(reason, message):
        return {"available": False, "reason": reason, "message": message}

    member = order.member
    if order.payment_status != C.VERIFIED or order.returned_at is not None or member is None:
        return no("not_paid", MSG_NOT_PAID)
    if not unfinished(order):
        return no("complete", MSG_COMPLETE)
    if not (member.email or "").strip():
        return no("no_email", MSG_NO_EMAIL)
    if not access.applies(member):
        return no("mobile_confirmed", MSG_MOBILE_CONFIRMED)
    return {"available": True, "reason": "", "message": ""}


def send_for_owner(site, order, *, actor_type, actor_ref, actor_label):
    """Emails the secure link to the order member's current email. Never an address from the request."""
    status = availability(order)
    if not status["available"]:
        raise ApiError(status["reason"], status["message"], status=409)
    member = order.member
    if not notices.host_for(site):
        raise ApiError("no_store_host", MSG_NO_HOST, status=409)
    try:
        scope, limit, window = OWNER_LINK_LIMIT
        throttle.hit(scope, order.pk, limit=limit, window=window)
    except ApiError as exc:
        raise ApiError("rate_limited", MSG_RATE, status=429) from exc
    try:
        with transaction.atomic():
            sent = notices.access_link(member, limited=False)
    except Exception as exc:  # noqa: BLE001 - the mail layer's own failure; the owner may try again
        raise ApiError("email_not_sent", MSG_NOT_SENT, status=502) from exc
    if sent is None:
        raise ApiError("no_store_host", MSG_NO_HOST, status=409)
    order.add_event(
        C.EVENT_ONBOARDING_LINK_SENT, new={"to": mask("email", member.email)},
        actor_type=actor_type, actor_ref=actor_ref, actor_label=(actor_label or "")[:254],
    )
    return {"sent": True, "sent_to": member.email}
