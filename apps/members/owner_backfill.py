"""One-off backfill of past direct prospects to the store owner (plan section 12, ClickUp z8uq9mptyy, slice S0b).
Written for NegosyoOnline; no TWCinc code.

Only rows of ONE site with no referrer today change, and only to `site.owner_member`:
  visits  : PackVisit.referrer null, landed before the link (later visits are covered at read time, section 11),
            the owner's own visits skipped (the same mobile rule as the owner's Prospects list), and a visit whose
            order carries another member's referral skipped;
  orders  : PackOrder.referred_by null and no other member's referral on a linked visit, the owner's own orders
            skipped (`referral.is_self`);
  members : Member.referred_by null, not the owner, not erased, not the owner by `referral.is_self`.
Every changed row is logged in `sites.OwnerAttributionBackfill` (ids only) under a run id, so `revert` can set exactly
those rows back to null, and only where they still point to the owner. Nothing here reads or writes billing, credits,
commissions or payouts. Never log or print a name, email or mobile.
"""
import uuid

from django.db import transaction
from django.db.models import Exists, OuterRef, Q

from apps.members import owner_link, partnership, referral
from apps.members.models import Member
from apps.pack.models import PackOrder, PackVisit
from apps.sites.models import OwnerAttributionBackfill, Site

CHUNK = 500
# kind -> (model, the referrer field)
KINDS = {"visit": (PackVisit, "referrer"), "order": (PackOrder, "referred_by"), "member": (Member, "referred_by")}


class BackfillRefused(Exception):
    """The run cannot start. The message holds no personal data."""


def owner_for(site):
    """The linked, not erased owner of this site, or BackfillRefused."""
    owner = owner_link.owner_of(site)
    if owner is None or site.owner_member_linked_at is None:
        raise BackfillRefused("This site has no owner link; nothing was changed.")
    if not owner.full_name:
        raise BackfillRefused("The linked owner is erased; nothing was changed.")
    return owner


def _visits(site, owner):
    own = partnership._tail(owner.mobile)
    rows = PackVisit.objects.filter(site=site, referrer__isnull=True, landed_at__lt=site.owner_member_linked_at)
    rows = rows.filter(Q(order__isnull=True) | Q(order__referred_by__isnull=True) | Q(order__referred_by=owner))
    out = []
    for visit in rows.select_related("order", "order__member").order_by("pk").iterator():
        if own and partnership._is_own(visit, own):
            continue
        out.append(visit.pk)
    return out


def _orders(site, owner):
    other_referral = PackVisit.objects.filter(order=OuterRef("pk"), referrer__isnull=False).exclude(referrer=owner)
    rows = (PackOrder.objects.filter(site=site, referred_by__isnull=True).exclude(Exists(other_referral))
            .select_related("member").order_by("pk"))
    return [o.pk for o in rows.iterator() if not referral.is_self(owner, member=o.member, mobile=o.buyer_mobile)]


def _members(site, owner):
    rows = Member.objects.filter(site=site, referred_by__isnull=True).exclude(full_name="").exclude(pk=owner.pk)
    return [m.pk for m in rows.order_by("pk").iterator() if not referral.is_self(owner, member=m)]


def _plan(site, owner):
    return {"visit": _visits(site, owner), "order": _orders(site, owner), "member": _members(site, owner)}


def plan(site):
    """{kind: [ids]} the rows an apply would change now. Reads only."""
    return _plan(site, owner_for(site))


def apply(site_pk):
    """Set the planned rows to the owner and log each, in one transaction. Returns (run_id, {kind: [ids]})."""
    run_id = str(uuid.uuid4())
    changed = {kind: [] for kind in KINDS}
    with transaction.atomic():
        site = Site.objects.select_for_update(of=("self",)).select_related("owner_member").get(pk=site_pk)
        owner = owner_for(site)
        for kind, ids in _plan(site, owner).items():
            model, field = KINDS[kind]
            for i in range(0, len(ids), CHUNK):
                # Re-read under lock: a row that got a referrer meanwhile is left alone and not logged.
                free = list(model.objects.select_for_update().filter(
                    pk__in=ids[i:i + CHUNK], site=site, **{f"{field}__isnull": True}).values_list("pk", flat=True))
                model.objects.filter(pk__in=free).update(**{field: owner})
                OwnerAttributionBackfill.objects.bulk_create(
                    [OwnerAttributionBackfill(site=site, kind=kind, object_id=pk, run_id=run_id) for pk in free])
                changed[kind].extend(sorted(free))
    return run_id, changed


def revert(site_pk, run_id):
    """Set back to null the rows this run logged that still point to the site's owner and are not also logged by
    a later run. The log is append-only and is kept. Returns {kind: [ids]} reverted."""
    reverted = {kind: [] for kind in KINDS}
    with transaction.atomic():
        site = Site.objects.select_for_update(of=("self",)).select_related("owner_member").get(pk=site_pk)
        owner = owner_link.owner_of(site)
        if owner is None:
            raise BackfillRefused("This site has no owner link, so rows cannot be matched to the owner; nothing was changed.")
        logged = list(OwnerAttributionBackfill.objects.filter(site=site, run_id=run_id).order_by("pk"))
        if not logged:
            raise BackfillRefused("No such run for this site; nothing was changed.")
        for kind, (model, field) in KINDS.items():
            mine = [row for row in logged if row.kind == kind]
            for i in range(0, len(mine), CHUNK):
                chunk = mine[i:i + CHUNK]
                later = set(OwnerAttributionBackfill.objects.filter(
                    site=site, kind=kind, object_id__in=[r.object_id for r in chunk],
                    pk__gt=min(r.pk for r in chunk)).exclude(run_id=run_id).values_list("object_id", flat=True))
                ids = [r.object_id for r in chunk if r.object_id not in later]
                back = list(model.objects.select_for_update().filter(
                    pk__in=ids, site=site, **{field: owner}).values_list("pk", flat=True))
                model.objects.filter(pk__in=back).update(**{field: None})
                reverted[kind].extend(sorted(back))
    return reverted
