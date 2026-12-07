"""An affiliate becomes a Santé member on the SAME account (AFF-UPGRADE-SAME-ACCOUNT, Coach Ed, 2026-12-07).

The pack order of a signed-in affiliate is placed on their own Member (apps.pack.checkout.bound_for_place), never a
second account. When the payment is confirmed (a bank transfer approved in apps.pack.review, a Xendit payment in
apps.pack.xendit.confirm_paid) the Member's `membership_type` changes affiliate -> member in the same transaction and
the order, its history and the member's username, contacts and sessions stay. Nothing else of a new member is set here:
a new buyer's account gets no other state at payment either (the benefits are the order's own `benefits_active_at`)."""
from apps.members.models import MEMBER_TYPE, Member
from apps.members.types import AFFILIATE
from apps.pack import constants as C


def on_payment_confirmed(order):
    """True when this call changed the type. Idempotent: a member, a distributor or an order without a member is
    left alone, so a repeated webhook or approval changes nothing. Call inside the caller's transaction, before the
    auto-groups refresh."""
    if not order.member_id:
        return False
    member = Member.objects.select_for_update().filter(pk=order.member_id, site_id=order.site_id).first()
    if member is None or member.membership_type != AFFILIATE:
        return False
    member.membership_type = MEMBER_TYPE
    member.save(update_fields=["membership_type", "updated_at"])
    if order.member is not None:  # the order's cached member must not feed a stale type to what runs next
        order.member.membership_type = MEMBER_TYPE
    order.add_event(C.EVENT_AFFILIATE_UPGRADED, old={"membership_type": AFFILIATE}, new={"membership_type": MEMBER_TYPE})
    return True
