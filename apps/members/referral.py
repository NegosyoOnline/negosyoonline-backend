"""Partner HQ referral tracking (ClickUp z8uq9mnumq, option B). Written for NegosyoOnline; no TWCinc code.

A member's referral link is `/funnel/upgrade-sale/?ref=<referral_username>`. The username is kept on
`Member.referral_username` (unique per site, ignoring case, blank allowed) and filled by `ensure_username`:
  - a distributor: the username on their claimed DistributorInvite, set at the claim. A member of the site who
    already holds that same handle keeps it (the distributor then gets none from the invite, and a conflict is
    logged with ids only; ClickUp z8uq9mph5q);
  - a member: at Mark registered, EXACTLY the Santé username the Subscriber chose (the desired or the alternate one
    of the registration, `assign_chosen`). If another member of the site holds that exact name the handle stays
    blank (the dashboard then says the link is coming soon) and a conflict is logged with ids only.
    Members registered before this shipped, with no explicit choice, are filled the first time Partner HQ loads:
    the desired username, else the alternate when another member or distributor of the site holds the first.

Attribution is the first valid touch: the visit keeps the first referrer it sees (visits.begin), the order takes it
from its linked visit, the member from their first referred order. An unknown username, another site's, an erased
member, and a buyer referring themselves (the same member, or the same mobile) are ignored without a word.
Every lookup is scoped to the site. Never log a username or a mobile.
"""
import logging

from django.db import IntegrityError, transaction

from apps.members.models import DistributorInvite, Member

USERNAME_MAX = 80

logger = logging.getLogger(__name__)


def clean(username):
    username = (username or "").strip() if isinstance(username, str) else ""
    return username if 0 < len(username) <= USERNAME_MAX else ""


def resolve(site, username):
    """The member of this site whose referral username this is (any case), or None. An erased member
    (blank name) and an unknown or other-site username give None."""
    username = clean(username)
    if not username:
        return None
    return Member.objects.filter(site=site, referral_username__iexact=username).exclude(full_name="").first()


def is_self(referrer, *, member=None, mobile=""):
    """True when the buyer is the referrer: the same member, or the same mobile number."""
    if referrer is None:
        return False
    if member is not None and member.pk == referrer.pk:
        return True
    mobile = member.mobile if member is not None else mobile
    return bool(mobile) and mobile == referrer.mobile


def _taken(site, username, member):
    """Another member holds this username, or a distributor invite of the site names it (its holder
    will claim it, or already did)."""
    if Member.objects.filter(site=site, referral_username__iexact=username).exclude(pk=member.pk).exists():
        return True
    return DistributorInvite.objects.filter(site=site, username__iexact=username).exclude(
        claimed_member=member).exists()


def _store(member, username):
    """Save the username, True if it took (a concurrent holder makes the unique index refuse it)."""
    try:
        with transaction.atomic():
            Member.objects.filter(pk=member.pk).update(referral_username=username)
    except IntegrityError:
        return False
    member.referral_username = username
    return True


def _registration(member):
    from apps.pack.models import SanteRegistration

    return SanteRegistration.objects.filter(
        site=member.site_id, member=member, registered_at__isnull=False).order_by("-registered_at").first()


def _log_conflict(member, holder):
    """Ids only: never the username or a mobile."""
    logger.warning(
        "referral username conflict, site %s, member %s, held by member %s",
        member.site.public_id, member.public_id, holder.public_id)


def assign_chosen(member, name):
    """Mark registered: the member's handle becomes EXACTLY `name` (the registration username the Subscriber
    chose), not the first free one. When another member of the site holds that exact name (any case) the handle
    is left blank and the conflict is logged; Mark registered itself still succeeds. A claimed invite names the
    handle instead (`ensure_username`). Returns the handle, or "" when there is none."""
    if DistributorInvite.objects.filter(site=member.site_id, claimed_member=member, claimed_at__isnull=False).exists():
        return ensure_username(member, log_conflict=True)
    name = clean(name)
    if not name:
        return member.referral_username
    holder = Member.objects.filter(site=member.site_id, referral_username__iexact=name).exclude(pk=member.pk).first()
    if holder is not None or not _store(member, name):
        if holder is None:
            holder = Member.objects.filter(site=member.site_id, referral_username__iexact=name).exclude(
                pk=member.pk).first() or member
        _log_conflict(member, holder)
        return member.referral_username
    return member.referral_username


ASSIGNED = {"assigned_desired": "desired_username", "assigned_alternate": "alternate_username"}


def _assigned_name(member, reg):
    """The registration username the Subscriber chose at Mark registered (recorded as the T11+ event's
    reason_code), or None for a member registered before the choice was recorded."""
    from apps.pack.models import SanteRegistrationEvent

    code = SanteRegistrationEvent.objects.filter(
        site=member.site_id, registration=reg, edge="T11+", reason_code__in=list(ASSIGNED)).order_by(
        "-created_at", "-pk").values_list("reason_code", flat=True).first()
    return None if code is None else clean(getattr(reg, ASSIGNED[code]))


def ensure_username(member, log_conflict=False):
    """The member's referral username, set now when it can be. Returns it, or "" when there is none (yet).
    Never raises over a taken name. A conflict is logged only when `log_conflict` (the claim), never on a
    plain Partner HQ load. A member whose Mark registered recorded a choice can only ever get that exact
    name (blank while another member holds it); the desired-else-alternate fill is for members registered
    before the choice was recorded."""
    invite = DistributorInvite.objects.filter(
        site=member.site_id, claimed_member=member, claimed_at__isnull=False).first()
    if invite is not None:  # a claimed invite (distributor, or member type) names the handle
        name = invite.username.strip()[:USERNAME_MAX]
        if name and member.referral_username != name:
            holder = Member.objects.filter(site=member.site_id, referral_username__iexact=name).exclude(
                pk=member.pk).first()
            if holder is not None:
                # A member already holds this handle: they keep it, the invite gives this one none.
                if log_conflict:
                    _log_conflict(member, holder)
            else:
                _store(member, name)
        return member.referral_username
    if member.referral_username:
        return member.referral_username
    reg = _registration(member)
    if reg is None:
        return ""
    chosen = _assigned_name(member, reg)
    if chosen is not None:  # Santé's own choice: that exact name or none, never another
        if chosen and not Member.objects.filter(site=member.site_id, referral_username__iexact=chosen).exclude(
                pk=member.pk).exists():
            _store(member, chosen)
        return member.referral_username
    for name in (reg.desired_username, reg.alternate_username):
        name = clean(name)
        if name and not _taken(member.site_id, name, member) and _store(member, name):
            break
    return member.referral_username


def direct_owner(order):
    """The store owner member a direct order (no valid referrer) falls back to (plan section 11), or None:
    there is no link, the owner is erased, or the owner is the buyer. Never overwrites an existing referrer."""
    from apps.members import owner_link

    if order.referred_by_id is not None:
        return None
    owner = owner_link.owner_of(order.site)
    if owner is None or not owner.full_name or is_self(owner, member=order.member, mobile=order.buyer_mobile):
        return None
    return owner


def attach_referrer(order):
    """After an order is placed with a visit: the visit's referrer becomes the order's `referred_by`, and
    the order's member takes it too. Never raises (the order is already placed); returns the referrer or None."""
    from apps.pack.models import PackOrder, PackVisit

    visit = PackVisit.objects.filter(site=order.site_id, order=order, referrer__isnull=False).select_related(
        "referrer").first()
    referrer = visit.referrer if visit is not None else order.referred_by
    if referrer is None or referrer.site_id != order.site_id or not referrer.full_name:
        referrer = direct_owner(order)  # no valid referrer: a direct arrival goes to the linked store owner
    if referrer is None:
        return None
    member = order.member
    if is_self(referrer, member=member, mobile=order.buyer_mobile):
        return None
    if order.referred_by_id is None:
        PackOrder.objects.filter(pk=order.pk, referred_by__isnull=True).update(referred_by=referrer)
        order.referred_by = referrer
    if member is not None:
        apply_to_member(order, member)
    return referrer


def apply_to_member(order, member):
    """The member takes the order's referrer if they have none: the first referred order, never overwritten."""
    referrer = order.referred_by
    if referrer is None or member.referred_by_id is not None or is_self(referrer, member=member):
        return False
    if not Member.objects.filter(pk=member.pk, referred_by__isnull=True).update(referred_by=referrer):
        return False
    member.referred_by = referrer
    return True
