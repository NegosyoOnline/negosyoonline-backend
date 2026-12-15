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
import unicodedata

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.members.models import DistributorInvite, Member

USERNAME_MAX = 80

TAKEN = "This username is already taken."
LOCKED = "To change your username, contact your store owner."

logger = logging.getLogger(__name__)


def clean(username):
    username = (username or "").strip() if isinstance(username, str) else ""
    return username if 0 < len(username) <= USERNAME_MAX else ""


def has_control_chars(value):
    return any(unicodedata.category(ch) == "Cc" for ch in value)


def _refusal(message, field="referral_username"):
    from apps.common.errors import ApiError

    return ApiError("invalid_request", "Some values are missing or invalid.", fields={field: [message]})


def valid_name(raw):
    """The trimmed username when it is 1-80 characters without control characters, else ""."""
    name = (raw or "").strip() if isinstance(raw, str) else ""
    return name if name and len(name) <= USERNAME_MAX and not has_control_chars(name) else ""


def check_free(site, raw, *, member=None, invite=None, field="referral_username"):
    """The cleaned username, or ApiError 400 invalid_request on `field`: format, or taken by another member or by
    another person's invite. The member's own handle and invite (and `invite`, the one being claimed) never count."""
    name = valid_name(raw)
    if not name:
        raise _refusal(f"Enter a username of 1 to {USERNAME_MAX} characters.", field)
    if _taken(site.pk, name, member, invite):
        raise _refusal(TAKEN, field)
    return name


def prefill(site, member, invite):
    """The username the claim step offers: the member's existing handle, else the invite's, but only when it is a
    valid name nobody else holds; otherwise "" (never an error)."""
    name = valid_name(member.referral_username if member is not None and member.referral_username else invite.username)
    return name if name and not _taken(site.pk, name, member, invite) else ""


def is_legacy(member):
    """A Legacy distributor: the claimed member of one of the site's distributor invites."""
    return DistributorInvite.objects.filter(
        site=member.site_id, claimed_member=member, claimed_at__isnull=False).exists()


def username_step(member):
    from apps.members.types import AFFILIATE

    return member.username_confirmed_at is None and member.membership_type != AFFILIATE and is_legacy(member)


def _old_names(site, member):
    """The usernames the member's downline rows may carry: the current handle and the username of the member's own
    claimed invite(s), blanks dropped."""
    names = [member.referral_username]
    names += list(DistributorInvite.objects.filter(site=site, claimed_member=member).values_list("username", flat=True))
    return [n for n in dict.fromkeys(names) if n]


def _cascade(site, olds, new):
    """USERNAME-CASCADE (ClickUp z8uq9mq8hm): in the caller's transaction, every invite of THIS site whose
    sponsor_username or diamond_username equals one of `olds` (any case) takes `new`. Nothing else changes.
    Returns {"invites_updated": count, "invite_ids": [public ids]} (ids and counts only, never a username), or {}
    when no row changed."""
    ids = set()
    for old in olds:
        if old == new:
            continue
        for field in ("sponsor_username", "diamond_username"):
            rows = DistributorInvite.objects.filter(site=site, **{f"{field}__iexact": old}).exclude(**{field: new})
            found = list(rows.values_list("pk", "public_id"))
            if found:
                DistributorInvite.objects.filter(pk__in=[pk for pk, _ in found]).update(**{field: new})
                ids.update(public_id for _, public_id in found)
    return {"invites_updated": len(ids), "invite_ids": sorted(ids)} if ids else {}


def confirm(site, member, raw, *, via, invite=None):
    """Set the handle and stamp username_confirmed_at (the claim finish, or the confirm route). The caller holds the
    member row. Audits ids and `via` only, never the username."""
    from apps.operators import audit

    name = check_free(site, raw, member=member, invite=invite, field="username")
    try:
        with transaction.atomic():
            olds = _old_names(site, member)
            member.referral_username, member.username_confirmed_at = name, timezone.now()
            member.save(update_fields=["referral_username", "username_confirmed_at", "updated_at"])
            cascade = _cascade(site, olds, name)
    except IntegrityError:
        raise _refusal(TAKEN, "username") from None
    audit.record(None, "members_referral_username_changed", target_type="member", target_id=member.public_id,
                 detail={"site": site.public_id, "via": via, **cascade})
    return member


def assign_internal(site, member, invite):
    """An affiliate's claim (no username step): the handle is the invite's username when nobody else holds it (else
    blank, never an error) and username_confirmed_at is stamped, so no username step is ever asked of them, also
    after they upgrade to a member. The caller holds the member row. Audits ids and `via` only."""
    from apps.operators import audit

    name = valid_name(invite.username)
    if name and (_taken(site.pk, name, member, invite) or Member.objects.filter(
            site=site, referral_username__iexact=name).exclude(pk=member.pk).exists()):
        name = ""
    try:
        with transaction.atomic():
            member.referral_username = name or member.referral_username
            member.username_confirmed_at = timezone.now()
            member.save(update_fields=["referral_username", "username_confirmed_at", "updated_at"])
    except IntegrityError:
        member.referral_username = ""
        member.username_confirmed_at = timezone.now()
        member.save(update_fields=["referral_username", "username_confirmed_at", "updated_at"])
    audit.record(None, "members_referral_username_changed", target_type="member", target_id=member.public_id,
                 detail={"site": site.public_id, "via": "claim_affiliate"})
    return member


def confirm_own(site, member_pk, raw):
    """POST members/me/username/confirm: once, for a Legacy member whose username is not confirmed yet."""
    from apps.common.errors import ApiError

    with transaction.atomic():
        row = Member.objects.select_for_update().filter(pk=member_pk, site=site).first()
        if row is None or not row.full_name:
            raise ApiError("not_found", "Not found.", status=404)
        if not username_step(row):
            raise ApiError("username_locked", LOCKED, status=403)
        return confirm(site, row, raw, via="confirm")


def _change_username(site, member_pk, raw, *, only_blank, cascade=False):
    """The one write behind both username routes. Trimmed, 1-80 characters, no control characters; unique per
    site ignoring case, also against a distributor invite of the site that is unclaimed or claimed by someone else.
    Raises ApiError 400 invalid_request with field `referral_username` (the taken answer included), 403
    username_locked when `only_blank` and a handle is already set, 404 for a member of another site (or erased).
    Returns (member row, changed, cascade result or {}); the callers audit (ids only, never the username)."""
    from apps.common.errors import ApiError
    def refuse(message):
        return ApiError("invalid_request", "Some values are missing or invalid.",
                        fields={"referral_username": [message]})

    with transaction.atomic():
        row = Member.objects.select_for_update().filter(pk=member_pk, site=site).first()
        if row is None or not row.full_name:
            raise ApiError("not_found", "Not found.", status=404)
        if only_blank and row.referral_username:
            raise ApiError("username_locked", LOCKED, status=403)
        name = (raw or "").strip() if isinstance(raw, str) else ""
        if not name or len(name) > USERNAME_MAX or has_control_chars(name):
            raise refuse(f"Enter a username of 1 to {USERNAME_MAX} characters.")
        if row.referral_username == name:
            return row, False, {}
        if _taken(site.pk, name, row):
            raise refuse(TAKEN)
        result = {}
        try:
            with transaction.atomic():
                olds = _old_names(site, row) if cascade else []
                row.referral_username = name
                row.save(update_fields=["referral_username", "updated_at"])
                if cascade:
                    result = _cascade(site, olds, name)
        except IntegrityError:
            raise refuse(TAKEN) from None
    return row, True, result


def set_username(site, member, raw):
    """The member sets their own handle, only while it is blank (USERNAME-SET-ONCE, Coach Ed 2026-12-05)."""
    from apps.operators import audit

    row, changed, _ = _change_username(site, member.pk, raw, only_blank=True)
    if changed:
        audit.record(None, "members_referral_username_changed", target_type="member", target_id=row.public_id,
                     detail={"site": site.public_id, "via": "account"})
    return row


def owner_set_username(site, member_public_id, raw):
    """The store owner changes the handle of a member of the site, whatever it is now."""
    member = Member.objects.filter(site=site, public_id=member_public_id).first()
    if member is None:
        from apps.common.errors import ApiError
        raise ApiError("not_found", "Not found.", status=404)
    from apps.operators import audit

    row, changed, cascade = _change_username(site, member.pk, raw, only_blank=False, cascade=True)
    if changed:
        audit.record(None, "members_referral_username_changed", target_type="member",
                     target_id=row.public_id, detail={"site": site.public_id, "via": "owner", **cascade})
    return row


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


def _taken(site, username, member, invite=None):
    """Another member holds this username, or a distributor invite of the site names it (its holder
    will claim it, or already did). `member` (may be None) and `invite` are the asker's own and never count."""
    members = Member.objects.filter(site=site, referral_username__iexact=username)
    invites = DistributorInvite.objects.filter(site=site, username__iexact=username)
    if member is not None:
        members, invites = members.exclude(pk=member.pk), invites.exclude(claimed_member=member)
    if invite is not None:
        invites = invites.exclude(pk=invite.pk)
    return members.exists() or invites.exists()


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
    name = clean(name).lower()  # Santé usernames are lowercase only; a registration saved earlier may be mixed case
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

    row = SanteRegistrationEvent.objects.filter(
        site=member.site_id, registration=reg, edge="T11+", reason_code__in=[*ASSIGNED, "assigned_other"]).order_by(
        "-created_at", "-pk").values_list("reason_code", "note").first()
    if row is None:
        return None
    code, note = row
    if code == "assigned_other":  # typed at Mark registered: kept as the event note
        return clean(note).lower()
    return clean(getattr(reg, ASSIGNED[code])).lower()


def ensure_username(member, log_conflict=False):
    """The member's referral username, set now when it can be. Returns it, or "" when there is none (yet).
    Never raises over a taken name. A conflict is logged only when `log_conflict` (the claim), never on a
    plain Partner HQ load. A member whose Mark registered recorded a choice can only ever get that exact
    name (blank while another member holds it); the desired-else-alternate fill is for members registered
    before the choice was recorded."""
    invite = DistributorInvite.objects.filter(
        site=member.site_id, claimed_member=member, claimed_at__isnull=False).first()
    if invite is not None:  # a claimed invite (distributor, or member type) names the handle, but only a BLANK one:
        # a handle the member set (or kept) is never replaced by the invite's username (z8uq9mq7x3).
        name = invite.username.strip()[:USERNAME_MAX]
        if name and not member.referral_username:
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
        name = clean(name).lower()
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
