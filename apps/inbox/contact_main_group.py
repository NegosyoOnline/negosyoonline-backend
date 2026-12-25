"""The main group of a store contact (MAIN-GROUP-IN-EDIT, z8uq9mn888; Coach Ed, 2026-12-02): the owner changes which of the
four built-in Santé groups a Legacy person is in from that person's contact edit. The choice is stored as the
invite's Type and rank (DistributorInvite.membership_type and .rank) and, when the invite is claimed, as the claimed
Member's Type (as the claim does). The groups follow through apps/members/auto_groups.py.
Shown only while MEMBERS_ENABLED is on (the switch that gates the owner distributors list) and the site is the
Santé template. Ids and codes only in logs and audit."""
from django.conf import settings
from django.db import transaction
from django.db.models import Q

from apps.common.errors import ApiError
from apps.members import auto_groups as status_map
from apps.members import services, upline
from apps.members.models import DISTRIBUTOR_TYPE, MEMBER_TYPE, DistributorInvite, Member
from apps.members.types import AFFILIATE as AFFILIATE_TYPE
from apps.operators import audit
from apps.sites import templates

CHOICES = [  # (group, [(code, label)]) in funnel order
    ("Members", [("member", "Member")]),
    ("Distributors", [("distributor", "Distributor"), ("director", "Director"), ("senior_director", "Senior Director")]),
    ("Executive Directors", [("executive_director", "Executive Director"), ("gold_ed", "Gold ED"), ("platinum_ed", "Platinum ED")]),
    ("Diamond EDs", [("diamond_ed", "Diamond ED")]),
]
LABELS = {code: label for _, options in CHOICES for code, label in options}
GROUP_OF = {code: group for group, options in CHOICES for code, _ in options}
NOTE_PACK_ONLY = "Becomes a distributor by claiming from the Legacy list"
NOTE_PENDING_CLAIM = "Applies when they claim from the Legacy list"  # z8uq9mphbm: the groups follow only a claimed invite


def _on(site):
    return bool(settings.MEMBERS_ENABLED) and site is not None and site.template == templates.SANTE


def invite_for(site, mobile):
    """The site's Legacy invite for this mobile, or None. A claimed verified member with this mobile first
    (a Member or a Distributor), else an unclaimed invite with this mobile."""
    if not _on(site) or not mobile:
        return None
    base = DistributorInvite.objects.filter(site=site).select_related("claimed_member")
    found = base.filter(claimed_member__mobile_state="verified", claimed_member__mobile=mobile).order_by("pk").first()
    return found or base.filter(claimed_member__isnull=True, mobile=mobile).order_by("pk").first()


def choice_of(invite):
    if invite.membership_type == MEMBER_TYPE:
        return "member"
    return invite.rank if invite.rank in LABELS else "distributor"


# CONTACT-PANEL-EDIT (z8uq9mtbwh, Coach Ed 2026-12-13): the main group a person is WRITTEN with is one of three kinds. A stored
# rank (Director..Diamond) is not a main group: it reads as the kind "distributor" (`kind` below) and its rank stays readable in
# `choice` / `choice_label` and the rank columns; nothing is migrated, and saving Distributor on a ranked distributor keeps the rank.
#
# CONTACT-UPDATE-FIXES-1 (Coach Ed, 2026-12-13): a fourth kind, "prospect", is the main group of everyone who is not an Affiliate, a
# Member or a Distributor (no Legacy invite and no claimed member, or a type outside the three). It is DERIVED: nothing is stored
# (no column, no migration, no backfill); a person stops reading as a prospect the moment an Affiliate/Member/Distributor
# record exists. Prospect has no rank, like Affiliate and Member.
PROSPECT = "prospect"
PROSPECT_LABEL = "Prospect"
HAS_ACCOUNT = "This person already has an account."
NOTE_PROSPECT = "Becomes a member or a distributor when they register or claim from the Legacy list"
WRITABLE = [(PROSPECT, PROSPECT_LABEL), ("affiliate", "Affiliate"), ("member", "Member"), ("distributor", "Distributor")]
WRITABLE_CODES = {code for code, _ in WRITABLE}


def kind_options(has_account=True):
    """The four main-group options in order. Prospect carries `disabled: true` (and `disabled_note`) for a person who already has
    an Affiliate/Member/Distributor record, who can no longer be a prospect; every option carries the `disabled` flag."""
    out = []
    for c, l in WRITABLE:
        option = {"code": c, "label": l, "disabled": c == PROSPECT and has_account}
        if option["disabled"]:
            option["disabled_note"] = HAS_ACCOUNT
        out.append(option)
    return out


def kind_of_invite(invite):
    """"affiliate" | "member" | "distributor" for a Legacy invite and its claimed member (a rank reads as distributor)."""
    return _kind_of(_shown(invite, invite.claimed_member))


def _options():
    return [{"group": group, "options": [{"code": c, "label": l} for c, l in options]} for group, options in CHOICES]


def block(invite, site=None):
    choice = choice_of(invite)
    data = {
        "editable": True, "choice": choice, "choice_label": LABELS[choice], "group": GROUP_OF[choice],
        "choices": _options(), "pending_claim": invite.claimed_member_id is None,
        "invite_id": invite.public_id,  # for the owner's rank route
        "member_id": invite.claimed_member.public_id if invite.claimed_member_id else None,  # for the username route
        "username": invite.claimed_member.referral_username if invite.claimed_member_id else invite.username,
        "kind": kind_of_invite(invite), "kinds": kind_options(),
    }
    data["kind_label"] = dict(WRITABLE)[data["kind"]]
    data["rank"] = choice if data["kind"] == "distributor" else None  # a rank is meaningful for a Distributor only
    data["upline"] = upline.read(site or invite.site, invite.claimed_member, invite)  # Sponsor and Diamond (z8uq9mtbrq)
    if data["pending_claim"]:  # an unclaimed invite sets the Legacy row only; the groups move once it is claimed
        data["note"] = NOTE_PENDING_CLAIM
    return data


AFFILIATE = "affiliate"  # a legacy affiliate (MY-TEAM-AFFILIATE-FILTER): the Ranks chip says "Affiliate"; never a main-group choice
AFFILIATE_LABEL = "Affiliate"


def label_of(code):
    """The Ranks chip text for a choice code ("" for none)."""
    return AFFILIATE_LABEL if code == AFFILIATE else LABELS.get(code, "")


def _shown(invite, member=None):
    """The choice the Ranks chip shows for an invite (and its claimed member): "affiliate" for an affiliate (the member's own type
    first, so an upgraded affiliate shows what they are now), else `choice_of`."""
    if member is not None and member.membership_type == AFFILIATE:
        return AFFILIATE
    if (member is None or member.membership_type == AFFILIATE) and invite.membership_type == AFFILIATE:
        return AFFILIATE
    return choice_of(invite)


def mobiles_by_choice(site, claimed_only=False, only=None, with_typed=False):
    """{mobile: choice code} for every person of a Santé store that has a status: the same answer as `main_group` for each
    number (a claimed verified member's invite first, else an unclaimed invite, else a pack-only Member), read in a few
    queries for the My Team Rank filter (MY-TEAM filters, Coach Ed, 2026-12-04). {} when the screen is not on.
    `claimed_only` (MYTEAM-CLAIMED-ONLY, Coach Ed 2026-12-05) leaves out unclaimed Legacy invites: only claimed verified
    members and pack-only Members remain. `only` (a distributor's team: her referrals' numbers) reads just those people."""
    if not _on(site):
        return {}
    found = {}
    base = DistributorInvite.objects.filter(site=site)
    if only is not None:
        only = list(only)
        base = base.filter(Q(mobile__in=only) | Q(claimed_member__mobile__in=only))
    invites = list(base.select_related("claimed_member").order_by("pk"))
    for invite in invites:
        if not claimed_only and invite.claimed_member_id is None and invite.mobile:
            found.setdefault(invite.mobile, _shown(invite))
    for invite in invites:
        member = invite.claimed_member
        if member is not None and member.mobile_state == "verified" and member.mobile:
            found[member.mobile] = _shown(invite, member)
    for mobile, _name, status in status_map.statuses_for_site(site, mobiles=only).values():
        if status == status_map.MEMBER and mobile and mobile not in found:
            found[mobile] = "member"
        elif status == status_map.AFFILIATE_STATUS and mobile and mobile not in found:
            found[mobile] = AFFILIATE
        elif with_typed and mobile and mobile not in found:
            # `with_typed` (the main-group derivation `kinds_for`): any other status is a distributor type with no Legacy invite
            # (e.g. the store owner's own member). The Ranks tag leaves it out, as it always has.
            found[mobile] = "distributor"
    if only is not None:
        found = {m: c for m, c in found.items() if m in set(only)}
    return found


def kinds_for(site, mobiles):
    """{mobile: "prospect" | "affiliate" | "member" | "distributor"} for every number in `mobiles`: THE answer behind the main group a
    store row shows, its `can_delete` and its Set inactive (one source, so they cannot disagree). An unclaimed Legacy invite counts
    (as in `block_for_site`), unlike the My Team rank tag, which is claimed-only by its own ruling (MYTEAM-TAG-CLAIMED-ONLY)."""
    mobiles = {m for m in mobiles if m}
    have = mobiles_by_choice(site, only=mobiles, with_typed=True) if mobiles else {}
    return {m: (_kind_of(have[m]) if m in have else PROSPECT) for m in mobiles}


def label_for(site, mobile, team):
    """CONTACT-PANEL-GROUP (z8uq9mxvz6): the main group label a distributor's Inbox panel says for one of her contacts, or None
    while the screen is off. Only a number in `team` (her own referrals) is looked up: anyone else reads as Prospect, as in her
    Kind filter, so she learns nothing of the store's other members."""
    if not _on(site):
        return None
    return dict(WRITABLE)[kinds_for(site, [mobile] if mobile in team else []).get(mobile, PROSPECT)]


def prospect_mobiles(site, mobiles):
    """The subset of `mobiles` whose derived main group is Prospect (no Affiliate, Member or Distributor record): behind a
    distributor's and the owner's `can_delete` and their delete (PROSPECT-CONTACT-OWNER-AND-DELETE). A store with no main-group
    screen has no other group, so every number is then a prospect."""
    return {m for m, kind in kinds_for(site, mobiles).items() if kind == PROSPECT}


def people_for(site, mobiles):
    """{mobile: (person public id, inactive, is_store_owner)} for the non-prospect numbers among `mobiles`: the id the owner's Set inactive and
    Reactivate take (a claimed person's member id, an unclaimed Legacy invite's invite id, or a pack-only member's id). Same
    precedence as `block_for_site`. {} when the screen is off. One read, no per-row query."""
    mobiles = {m for m in mobiles if m}
    if not mobiles or not _on(site):
        return {}
    found = {}
    invites = list(DistributorInvite.objects.filter(site=site).filter(Q(mobile__in=mobiles) | Q(claimed_member__mobile__in=mobiles))
                   .select_related("claimed_member").order_by("pk"))
    for invite in invites:
        if invite.claimed_member_id is None and invite.mobile in mobiles:
            found.setdefault(invite.mobile, (invite.public_id, invite.deactivated_at is not None, False))
    for invite in invites:
        member = invite.claimed_member
        if member is not None and member.mobile_state == "verified" and member.mobile in mobiles:
            found[member.mobile] = (member.public_id, member.deactivated_at is not None, member.pk == site.owner_member_id)
    for member in Member.objects.filter(site=site, mobile__in=mobiles, mobile_state="verified"):
        found.setdefault(member.mobile, (member.public_id, member.deactivated_at is not None, member.pk == site.owner_member_id))
    return found


def mobiles_by_status(site, only=None):
    """{mobile: choice code} for exactly the people the built-in group counts count (MYTEAM-FILTER-COUNT-BUG, z8uq9mq871):
    `auto_groups.statuses_for_site`, so an unclaimed Legacy invite never appears. Status member -> "member"; a distributor
    status -> the rank on the person's claimed invite, or "distributor" when there is none; an affiliate status -> "affiliate".
    {} when the screen is not on. `only`: just those numbers (a distributor's own team)."""
    if not _on(site):
        return {}
    invites = DistributorInvite.objects.filter(site=site, claimed_member__isnull=False)
    if only is not None:
        only = list(only)
        invites = invites.filter(claimed_member__mobile__in=only)
    ranks = dict(invites.values_list("claimed_member_id", "rank"))
    found = {}
    for pk, (mobile, _name, status) in status_map.statuses_for_site(site, mobiles=only).items():
        if not mobile:
            continue
        rank = ranks.get(pk)
        if status == status_map.MEMBER:
            found[mobile] = "member"
        elif status == status_map.AFFILIATE_STATUS:
            found[mobile] = AFFILIATE
        else:
            found[mobile] = rank if rank in LABELS else "distributor"
    return found


KINDS = ("member", "distributor", AFFILIATE)


def _kind_of(code):
    return AFFILIATE if code == AFFILIATE else ("member" if code == "member" else "distributor")


def mobiles_matching(site, kind=None, rank=None, only=None):
    """The numbers (of people the group counts count, see `mobiles_by_status`) whose choice is `rank` (one of LABELS),
    and/or whose `kind` is "member" (choice member), "affiliate" (a legacy affiliate: never also a member or a distributor) or
    "distributor" (every other choice). Raises 400 for a code that is not listed."""
    if kind is not None and kind not in KINDS:
        raise ApiError("invalid_request", "Some values are missing or invalid.", fields={"kind": ["Choose member, distributor or affiliate."]})
    if rank is not None and rank not in LABELS:
        raise ApiError("invalid_request", "Some values are missing or invalid.", fields={"rank": ["Choose one of the listed ranks."]})
    out = []
    for mobile, code in mobiles_by_status(site, only).items():
        if rank is not None and code != rank:
            continue
        if kind is not None and _kind_of(code) != kind:
            continue
        out.append(mobile)
    return out


SEARCH_LABELS = {"prospect": PROSPECT, "prospects": PROSPECT, "affiliate": AFFILIATE, "affiliates": AFFILIATE,
                 "member": "member", "members": "member", "distributor": "distributor", "distributors": "distributor"}


def search_label(query):
    """CONTACT-UPDATE-FIXES-2 (z8uq9mtbwh, Coach Ed 2026-12-13): the main group a Contacts search names, or None. A query that, trimmed
    and ignoring case, is a main-group label (singular or plural) filters by main group instead of by name or number."""
    return SEARCH_LABELS.get(query.strip().lower()) if isinstance(query, str) else None


def group_filter(site, kind, only=None):
    """A `Q` on a contact's `mobile` for the people whose main group is `kind` (from `search_label`), by the same derivation as the
    contact editor (`block_for_site`: `mobiles_by_choice` with unclaimed Legacy invites). Distributor includes every rank. A prospect
    is anyone with no such record (nothing stored). None while the screen is off (no main groups are known: the caller searches by
    name). `only` (a distributor's team numbers) limits the people read, so her contacts that are someone else's members read as
    prospects, as in her Kind filter."""
    if not _on(site):
        return None
    known = mobiles_by_choice(site, only=only, with_typed=True)
    if kind == PROSPECT:
        return ~Q(mobile__in=list(known))
    return Q(mobile__in=[m for m, code in known.items() if _kind_of(code) == kind])


def mobiles_by_username_or_email(site, query):
    """MYTEAM-SEARCH-USERNAME (Coach Ed, 2026-12-05): a `Q` on a contact's `mobile` that matches this site's people whose
    username (a claimed or unclaimed Legacy invite's, or a Member's referral username) or email contains `query`, ignoring
    case. The numbers stay in the database as subqueries (a broad query on a store with ~55k invites would otherwise be tens
    of thousands of Python values). None for a query that is empty, a mobile number, or outside 2..80 characters, and when
    the screen is not on. Used only by the My Team search."""
    from apps.common.phones import normalise_ph_mobile

    query = query.strip() if isinstance(query, str) else ""
    if not 2 <= len(query) <= 80 or not _on(site):
        return None
    try:
        normalise_ph_mobile(query)
        return None
    except ValueError:
        pass
    invites = DistributorInvite.objects.filter(site=site).filter(Q(username__icontains=query) | Q(email__icontains=query))
    members = Member.objects.filter(site=site).filter(Q(referral_username__icontains=query) | Q(email__icontains=query))
    return (Q(mobile__in=invites.exclude(mobile="").values("mobile"))
            | Q(mobile__in=invites.filter(claimed_member__isnull=False).exclude(claimed_member__mobile="")
                .values("claimed_member__mobile"))
            | Q(mobile__in=members.exclude(mobile="").values("mobile")))


def _pack_only_member(site, mobile):
    member = Member.objects.filter(site=site, mobile=mobile, mobile_state="verified").first()
    if member is None or member.membership_type == DISTRIBUTOR_TYPE or not status_map.has_verified_pack(member):
        return None
    return member


def main_group(scope, mobile):
    """The block for a store (owner_kind "site") contact's full mobile, or None (not a store scope, or the screen is off). A person
    with no Affiliate/Member/Distributor record reads as the kind "prospect" (see PROSPECT)."""
    if not scope.is_site or not _on(scope.site):
        return None
    return block_for_site(scope.site, mobile)


def block_for_site(site, mobile):
    """`main_group` for a store and a number (the Inbox thread uses it too): the editor's block, never None while the screen is on."""
    if not _on(site):
        return None
    invite = invite_for(site, mobile)
    if invite is not None:
        return block(invite, site)
    pack = _pack_only_member(site, mobile)
    if pack is not None:
        return {"invite_id": None, "member_id": pack.public_id, "username": pack.referral_username, "editable": False,
                "choice": "member", "choice_label": "Member", "group": "Members", "note": NOTE_PACK_ONLY,
                "kind": "member", "kind_label": "Member", "kinds": kind_options(), "rank": None,
                "upline": upline.read(site, pack, None)}
    member = Member.objects.filter(site=site, mobile=mobile, mobile_state="verified").first() if mobile else None
    held = mobiles_by_choice(site, only=[mobile], with_typed=True).get(mobile) if member is not None else None
    if held:  # a verified member whose type is Distributor or Affiliate with no Legacy invite: not a prospect, nothing to edit
        kind = _kind_of(held)
        return {"invite_id": None, "member_id": member.public_id, "username": member.referral_username or "", "editable": False,
                "choice": held, "choice_label": LABELS.get(held, "Affiliate"), "group": GROUP_OF.get(held, "Affiliates"),
                "note": NOTE_PACK_ONLY, "kind": kind, "kind_label": dict(WRITABLE)[kind], "kinds": kind_options(), "rank": None,
                "upline": upline.read(site, member, None)}
    return {"invite_id": None, "member_id": member.public_id if member is not None else None,
            "username": (member.referral_username or "") if member is not None else "",
            "editable": False, "choice": "", "choice_label": "", "group": "", "note": NOTE_PROSPECT,
            "kind": PROSPECT, "kind_label": PROSPECT_LABEL, "kinds": kind_options(has_account=False), "rank": None,
            "upline": upline.read(site, member, None)}


def validate(scope, mobile, code):
    """The invite to change, or an ApiError 400 for a code that is unknown or a person whose group is fixed."""
    if code not in WRITABLE_CODES:
        raise ApiError("invalid_request", "Some values are missing or invalid.",
                       fields={"main_group": ["Choose Prospect, Affiliate, Member or Distributor."]})
    if code == PROSPECT:  # reached only for a person who is not a prospect (a prospect asked for prospect is a no-op)
        raise ApiError("invalid_request", "Some values are missing or invalid.", fields={"main_group": [HAS_ACCOUNT]})
    invite = invite_for(scope.site, mobile) if scope.is_site else None
    if invite is None:
        raise ApiError("invalid_request", "Some values are missing or invalid.", fields={
            "main_group": ["This person's main group can't be changed here."]})
    return invite


def apply(site, invite_id, code):
    """Write the choice (affiliate, member or distributor; call inside the caller's transaction). Type on the invite (the rank
    is cleared when the kind changes; the same kind, e.g. Distributor on a Director, changes nothing and keeps the rank) and on
    the claimed member, one audit entry (ids and codes only), then the auto groups follow."""
    new_type = {"member": MEMBER_TYPE, "affiliate": AFFILIATE_TYPE}.get(code, DISTRIBUTOR_TYPE)
    with transaction.atomic():
        invite = DistributorInvite.objects.select_for_update(of=("self",)).select_related("claimed_member").get(pk=invite_id, site=site)
        if kind_of_invite(invite) == code:
            return invite
        old_type, old_rank = invite.membership_type, invite.rank
        invite.membership_type, invite.rank = new_type, None
        invite.save(update_fields=["membership_type", "rank", "updated_at"])
        member = invite.claimed_member
        if member is not None and member.membership_type != new_type:
            member.membership_type = new_type
            member.save(update_fields=["membership_type", "updated_at"])
        audit.record(
            None, "members_distributor_main_group_changed", target_type="site", target_id=site.public_id,
            detail={"invite": invite.public_id, "old_type": old_type, "new_type": new_type,
                    "old_rank": old_rank, "new_rank": None},
        )
        if member is not None:
            services._auto_groups(member)
    return invite
