"""An affiliate becomes a Santé member on the SAME account (AFF-UPGRADE-SAME-ACCOUNT, Coach Ed, 2026-12-07).

The pack order of a signed-in affiliate is placed on their own Member (apps.pack.checkout.bound_for_place), never a
second account. When the payment is confirmed (a bank transfer approved in apps.pack.review, a Xendit payment in
apps.pack.xendit.confirm_paid) the Member's `membership_type` changes affiliate -> member in the same transaction and
the order, its history and the member's username, contacts and sessions stay. Nothing else of a new member is set here:
a new buyer's account gets no other state at payment either (the benefits are the order's own `benefits_active_at`)."""
from django.db.models import Q
from django.utils import timezone

from apps.members.models import MEMBER_TYPE, Member
from apps.members.types import AFFILIATE
from apps.pack import constants as C
from apps.pack.models import PackOrder


def _auto_groups(member):
    from apps.inbox import auto_groups  # the member's group follows the type; never fails the caller

    auto_groups.member_changed(member)


def last_switch(order):
    """The latest of the order's upgrade / revert events (kind), or None. The order itself is the proof that the
    account was an affiliate before it: no new field."""
    event = order.events.filter(kind__in=(C.EVENT_AFFILIATE_UPGRADED, C.EVENT_AFFILIATE_UPGRADE_REVERTED)).order_by("-pk").first()
    return event.kind if event is not None else None


def _switch_to_member(order, member, *, actor_type="system", actor_ref=None, actor_label=""):
    member.membership_type = MEMBER_TYPE
    fields = ["membership_type", "updated_at"]
    if member.username_confirmed_at is None:  # an affiliate never chose a Santé username: no username step after the upgrade
        member.username_confirmed_at = timezone.now()
        fields.append("username_confirmed_at")
    member.save(update_fields=fields)
    if order.member is not None:  # the order's cached member must not feed a stale type to what runs next
        order.member.membership_type = MEMBER_TYPE
    order.add_event(C.EVENT_AFFILIATE_UPGRADED, old={"membership_type": AFFILIATE}, new={"membership_type": MEMBER_TYPE},
                    actor_type=actor_type, actor_ref=actor_ref, actor_label=actor_label)


def on_proof_placed(order, *, actor_type="system", actor_ref=None, actor_label=""):
    """A BANK TRANSFER order of a signed-in affiliate was placed (or its proof re-sent after a rejection): the same
    Member becomes a member right now, in the caller's transaction (Coach Ed, AFF-MORNING-ROUND1-FEEDBACK: a paid
    subscriber is nearly never bogus). The owner's approval then keeps it (on_payment_confirmed is a no-op), a
    rejection reverts it (on_proof_rejected). A Xendit order waits for its payment instead. True when the type changed."""
    if not order.member_id or order.payment_method != C.PAYMENT_METHOD:
        return False
    member = Member.objects.select_for_update().filter(pk=order.member_id, site_id=order.site_id).first()
    if member is None or member.membership_type != AFFILIATE:
        return False
    _switch_to_member(order, member, actor_type=actor_type, actor_ref=actor_ref, actor_label=actor_label)
    _auto_groups(member)
    return True


def on_proof_rejected(order):
    """The owner rejected this order's bank proof: the account goes back to affiliate, but ONLY when this order carries
    the upgrade event (the proof that the prior type was affiliate), the type is still member and the member has no other
    order that is verified or has benefits. Never reverts a member or distributor who was one before. True when reverted."""
    if not order.member_id or last_switch(order) != C.EVENT_AFFILIATE_UPGRADED:
        return False
    member = Member.objects.select_for_update().filter(pk=order.member_id, site_id=order.site_id).first()
    if member is None or member.membership_type != MEMBER_TYPE:
        return False
    others = PackOrder.objects.filter(member=member).exclude(pk=order.pk)
    if others.filter(Q(benefits_active_at__isnull=False) | Q(payment_status=C.VERIFIED)).exists() or order.benefits_active_at:
        return False
    member.membership_type = AFFILIATE
    member.save(update_fields=["membership_type", "updated_at"])
    if order.member is not None:
        order.member.membership_type = AFFILIATE
    order.add_event(C.EVENT_AFFILIATE_UPGRADE_REVERTED, old={"membership_type": MEMBER_TYPE}, new={"membership_type": AFFILIATE})
    _auto_groups(member)
    return True


def on_payment_confirmed(order):
    """True when this call changed the type. Idempotent: a member, a distributor or an order without a member is
    left alone, so a repeated webhook or approval changes nothing. Call inside the caller's transaction, before the
    auto-groups refresh."""
    if not order.member_id:
        return False
    member = Member.objects.select_for_update().filter(pk=order.member_id, site_id=order.site_id).first()
    if member is None or member.membership_type != AFFILIATE:
        return False
    _switch_to_member(order, member)
    return True
