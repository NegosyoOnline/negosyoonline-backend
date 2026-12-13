"""The store owner moves a person's Sponsor or Diamond (ClickUp z8uq9mtbrq, OWNER-TRANSFER-SPONSOR-DIAMOND, Coach Ed 2026-12-13).

The rules follow the TWCinc change_sponsor service, adapted to this store's data: the new value is found by username in
the SAME store (a Legacy invite's username, else a Member's referral_username, ignoring case); the person cannot be
their own sponsor or diamond; an unchanged value is refused ("Nothing was changed."); a sponsor loop is refused by
walking the upline (50 hops at most, then the walk stops and lets the change through, as the TWCinc walk does); a Diamond
must be a Legacy invite of rank diamond_ed; a blank username clears. It changes the future only: PackOrder.referred_by,
visits, credits and past orders are never written.

Where each value is stored:
    person with a Legacy invite  sponsor -> invite.sponsor_username (+ Member.referred_by when claimed; the sponsor must then
                                 be a Member of the store); diamond -> invite.diamond_username (+ Member.diamond_username when claimed)
    member without an invite     sponsor -> Member.referred_by (a Member of the store); diamond -> Member.diamond_username
One audit entry per change: ids, field, old and new usernames and via; never a mobile or a name. Errors are ApiError 400
invalid_request with field `username` (or `reason`), 404 for a person who is not in the store."""
from django.db import transaction
from django.db.models import Q
from django.db.models.functions import Lower

from apps.common.errors import ApiError
from apps.operators import audit

from .models import DistributorInvite, Member

FIELDS = ("sponsor", "diamond")
MAX_HOPS = 50
MAX_REASON = 200
MAX_CANDIDATES = 20
DIAMOND_RANK = "diamond_ed"


def _invalid(field, message):
    return ApiError("invalid_request", "Some values are missing or invalid.", fields={field: [message]})


def _not_found():
    return ApiError("not_found", "Not found.", status=404)


def find_person(site, member_id=None, invite_id=None):
    """(member, invite) of the person, both in this store; either may be None (a member without an invite, or an
    unclaimed Legacy person). Raises 404 for a missing id or another store's person; a member's invite is the newest
    one they claimed."""
    if bool(member_id) == bool(invite_id):
        raise _invalid("member_id", "Send one of member_id or invite_id.")
    if invite_id:
        invite = DistributorInvite.objects.select_related("claimed_member").filter(site=site, public_id=invite_id).first()
        if invite is None:
            raise _not_found()
        return invite.claimed_member, invite
    member = Member.objects.filter(site=site, public_id=member_id).first()
    if member is None:
        raise _not_found()
    return member, DistributorInvite.objects.filter(site=site, claimed_member=member).order_by("-pk").first()


def _key(member, invite):
    return ("m", member.pk) if member is not None else ("i", invite.pk)


def _lookup(site, username):
    """(member, invite) for a username in this store (invite username first, then a Member's referral_username), or None."""
    name = (username or "").strip()
    invite = DistributorInvite.objects.select_related("claimed_member").filter(site=site, username__iexact=name).first()
    if invite is not None:
        return invite.claimed_member, invite
    member = Member.objects.filter(site=site, referral_username__iexact=name).exclude(referral_username="").first()
    if member is None:
        return None
    return member, DistributorInvite.objects.filter(site=site, claimed_member=member).order_by("-pk").first()


def _handle(member, invite):
    return invite.username if invite is not None else member.referral_username


def _next_sponsor(site, member, invite):
    """The (member, invite) one step up, or None: the invite's sponsor text wins (as on the cards), else Member.referred_by."""
    if invite is not None and invite.sponsor_username:
        return _lookup(site, invite.sponsor_username)
    if member is not None and member.referred_by_id:
        sponsor = member.referred_by
        return sponsor, DistributorInvite.objects.filter(site=site, claimed_member=sponsor).order_by("-pk").first()
    return None


def _would_loop(site, person_key, target):
    node = target
    for _ in range(MAX_HOPS):
        if node is None:
            return False
        if _key(*node) == person_key:
            return True
        node = _next_sponsor(site, *node)
    return False  # the walk is bounded: a very deep or already looping line does not block the change


def _current(member, invite, field):
    if invite is not None:
        return invite.sponsor_username if field == "sponsor" else invite.diamond_username
    if field == "sponsor":
        return _handle(member.referred_by, None) if member.referred_by_id else ""
    return member.diamond_username


def set_upline(site, field, username, *, member_id=None, invite_id=None, reason="", via=""):
    """Set (or clear, username "") the person's Sponsor or Diamond. Returns the person's upline read (see `read`)."""
    if field not in FIELDS:
        raise _invalid("field", "Choose sponsor or diamond.")
    wanted = (username or "").strip()
    reason = (reason or "").strip()
    if len(reason) > MAX_REASON:
        raise _invalid("reason", f"Keep the reason to {MAX_REASON} characters.")
    if len(wanted) > 80:
        raise _invalid("username", "A value is too long.")
    label = "sponsor" if field == "sponsor" else "Diamond"
    with transaction.atomic():
        person_member, person_invite = find_person(site, member_id, invite_id)
        if person_invite is not None:
            person_invite = DistributorInvite.objects.select_for_update().get(pk=person_invite.pk)
        if person_member is not None:
            person_member = Member.objects.select_for_update().get(pk=person_member.pk)
        person_key = _key(person_member, person_invite)
        old = _current(person_member, person_invite, field)
        target = None
        new_text = ""
        if wanted:
            target = _lookup(site, wanted)
            if target is None:
                raise _invalid("username", f"No member or distributor in your store has the username “{wanted}”.")
            if _key(*target) == person_key or (person_invite is not None and target[1] is not None and target[1].pk == person_invite.pk):
                raise _invalid("username", f"A person cannot be their own {label}.")
            new_text = _handle(target[0], target[1])
            if field == "diamond" and (target[1] is None or target[1].rank != DIAMOND_RANK):
                raise _invalid("username", "The Diamond must be a Diamond ED.")
            if field == "sponsor":
                if person_member is not None and target[0] is None:
                    raise _invalid("username", "That distributor has not claimed their account yet, so they cannot be a sponsor here.")
                if _would_loop(site, person_key, target):
                    raise _invalid("username", "That would put this person above their own sponsor.")
        effective = read(site, person_member, person_invite)["diamond_username"] if field == "diamond" else old
        same_text = new_text.lower() in {(old or "").lower(), (effective or "").lower()}
        same_member = field != "sponsor" or person_member is None or (
            person_member.referred_by_id == (target[0].pk if target and target[0] is not None else None))
        if same_text and same_member:
            raise _invalid("username", "Nothing was changed.")
        if field == "sponsor":
            if person_invite is not None:
                person_invite.sponsor_username = new_text
                person_invite.save(update_fields=["sponsor_username", "updated_at"])
            if person_member is not None:
                person_member.referred_by = target[0] if target else None
                person_member.save(update_fields=["referred_by", "updated_at"])
        else:
            if person_invite is not None:
                person_invite.diamond_username = new_text
                person_invite.save(update_fields=["diamond_username", "updated_at"])
            if person_member is not None:
                person_member.diamond_username = new_text
                person_member.save(update_fields=["diamond_username", "updated_at"])
        audit.record(
            None, "members_upline_changed", reason=reason,
            target_type="member" if person_member is not None else "invite",
            target_id=person_member.public_id if person_member is not None else person_invite.public_id,
            detail={"site": site.public_id, "field": field, "old": (effective or "") if field == "diamond" else (old or ""), "new": new_text,
                    **({"invite": person_invite.public_id} if person_invite is not None else {}),
                    **({"via": via} if via else {})},
        )
    return read(site, person_member, person_invite)


def read(site, member, invite):
    """{sponsor_username, sponsor_name, diamond_username, diamond_name} as the registration card shows them: the stored value
    when set, else the derived one. It is pack.api_owner.sponsor_diamonds run for this one person (a Legacy invite wins; a
    member's own Member.diamond_username comes before the diamond derived from the sponsor). "" / None when none."""
    from types import SimpleNamespace

    from apps.pack.api_owner import sponsor_diamonds

    if member is None and invite is None:
        return {"sponsor_username": "", "sponsor_name": None, "diamond_username": "", "diamond_name": None}
    subject = member if member is not None else SimpleNamespace(pk=-1, referred_by_id=None, referred_by=None, diamond_username="")
    info = sponsor_diamonds(site, [subject], legacy={subject.pk: invite} if invite is not None else None)[subject.pk]
    return {"sponsor_username": info["sponsor_username"] or "", "sponsor_name": info["sponsor_name"],
            "diamond_username": info["diamond_username"] or "", "diamond_name": info["diamond_name"]}


def candidates(site, field, q, *, member_id=None, invite_id=None):
    """[{username, name, rank_label}] (at most 20) the owner may pick for this person: the store's Legacy people and members
    by name or username, never the person; a Diamond only of rank diamond_ed; a sponsor of a member only someone with an
    account (a claimed invite or a Member)."""
    from apps.inbox import contact_main_group as cmg

    if field not in FIELDS:
        raise _invalid("field", "Choose sponsor or diamond.")
    person_member, person_invite = find_person(site, member_id, invite_id)
    person_key = _key(person_member, person_invite)
    q = (q or "").strip()[:80]
    invites = DistributorInvite.objects.select_related("claimed_member").filter(site=site)
    if q:
        invites = invites.filter(Q(username__icontains=q) | Q(full_name__icontains=q))
    if field == "diamond":
        invites = invites.filter(rank=DIAMOND_RANK)
    elif person_member is not None:
        invites = invites.filter(claimed_member__isnull=False)
    rows = []
    for inv in invites.order_by(Lower("full_name"), "pk")[: MAX_CANDIDATES + 2]:
        if _key(inv.claimed_member, inv) == person_key:
            continue
        rows.append({"username": inv.username, "name": inv.full_name or (inv.claimed_member.full_name if inv.claimed_member_id else ""),
                     "rank_label": cmg.label_of(cmg._shown(inv, inv.claimed_member))})
    if field == "sponsor" and len(rows) < MAX_CANDIDATES:
        members = Member.objects.filter(site=site).exclude(referral_username="").exclude(distributor_invites__isnull=False)
        if q:
            members = members.filter(Q(referral_username__icontains=q) | Q(full_name__icontains=q))
        for m in members.order_by(Lower("full_name"), "pk")[: MAX_CANDIDATES + 1]:
            if _key(m, None) != person_key:
                rows.append({"username": m.referral_username, "name": m.full_name, "rank_label": cmg.label_of("member")})
    return {"results": rows[:MAX_CANDIDATES]}
