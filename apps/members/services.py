"""Creating a member and the contact rules. Other apps call these functions, never the tables.

Uniqueness is per site, protected by the site row lock, a pre-check and the unique constraints. A
contact held on another live site of the same template is refused too, by pre-check only, so one
person never reaches Santé registration twice. A member never marks a contact verified by typing it; neither does a
Subscriber. There is no public sign-up: the order slice creates the member.
"""
import re

from django.conf import settings
from django.db import IntegrityError, transaction

from apps.common.errors import ApiError
from apps.operators import audit
from apps.sites.models import Site

from apps.common import throttle

from . import contacts, holds, hooks
from .types import AFFILIATE
from .models import (
    DISTRIBUTOR_RANKS, DistributorInvite,
    DISTRIBUTOR_CLAIM, DISTRIBUTOR_TYPE, FRATERNITY_CLAIM, MEMBER_TYPE, ONBOARDING, PENDING, UNVERIFIED, VERIFIED, Member, MemberAddressEvent, MemberContactAudit,
    MemberOtpChallenge,
)

ADDRESS_KEYS = ("line", "barangay", "city", "province", "zip", "landmark")  # landmark is kept apart from the street line
ADDRESS_MAX = 200
IN_USE = {"mobile": "This mobile number is already registered.", "email": "This email is already registered."}
ADDRESS_ERROR = "Enter the delivery address."
NAME_ERROR = "Enter the member's full name."
PROOF_ERROR = "Verify the mobile number first."


def enabled():
    return settings.MEMBERS_ENABLED


def _invalid(field, message, code="invalid_request"):
    return ApiError(code, "Some values are missing or invalid.", fields={field: [message]})


def contact_in_use(field, key=None):
    return ApiError("contact_in_use", IN_USE[field], status=409, fields={key or field: [IN_USE[field]]})


def contact_taken(site, field, value, *, exclude=None):
    rows = Member.objects.filter(site=site, **{field: value})
    if exclude is not None:
        rows = rows.exclude(pk=exclude.pk)
    return rows.exists()


def require_free_elsewhere(site, field, value, key=None):
    """Raises when a member of another live site of the same template holds this contact, so one
    person may be a member of a Santé store and of a fraternity. A member whose contacts were
    released never counts, and the refusal never names the site."""
    rows = Member.objects.filter(
        site__deleted_at__isnull=True, site__template=site.template, **{field: value}).exclude(site=site)
    if any(not hooks.contact_released(member) for member in rows):
        raise contact_in_use(field, key)


def address_only(data):
    """The address keys of a stored delivery_address; the saved receiver rides beside them."""
    return {k: v for k, v in (data or {}).items() if k in ADDRESS_KEYS}


def clean_address(data):
    if not isinstance(data, dict) or set(data) - set(ADDRESS_KEYS):
        raise _invalid("delivery_address", ADDRESS_ERROR, "invalid_address")
    out = {k: str(data.get(k) or "").strip() for k in ADDRESS_KEYS}
    if any(len(v) > ADDRESS_MAX for v in out.values()):  # refused, never cut short
        raise _invalid("delivery_address", ADDRESS_ERROR, "invalid_address")
    if not (out["line"] and out["city"] and out["province"]):
        raise _invalid("delivery_address", ADDRESS_ERROR, "invalid_address")
    return out


def in_use_error(exc, key="{}"):
    """The in-use refusal for the two named unique violations only (PostgreSQL names the constraint,
    SQLite the column); None for any other IntegrityError, which the caller must re-raise."""
    text = str(exc)
    if "members_member_site_mobile" in text or "members_member.mobile" in text:
        field = "mobile"
    elif "members_member_site_email" in text or "members_member.email" in text:
        field = "email"
    else:
        return None
    return contact_in_use(field, key.format(field))


def _consume_onboarding_proof(site, mobile, proof):
    if proof is None:
        raise ApiError("mobile_proof_required", PROOF_ERROR, fields={"mobile": [PROOF_ERROR]})
    row = (
        MemberOtpChallenge.objects.select_for_update()
        .filter(pk=proof.pk, site=site, purpose="onboarding", target=mobile, used_at__isnull=False,
                member__isnull=True)
        .first()
    )
    if row is None:
        raise ApiError("mobile_not_verified", PROOF_ERROR, fields={"mobile": [PROOF_ERROR]})
    return row


def consume_claim_proof(site, mobile, proof):
    """The used `claim` challenge for this number, locked and still unattached to a member."""
    row = (
        MemberOtpChallenge.objects.select_for_update()
        .filter(pk=proof.pk, site=site, purpose="claim", requested_contact=f"claim:{mobile}", used_at__isnull=False,
                member__isnull=True)
        .first()
    )
    if row is None:
        raise ApiError("mobile_not_verified", PROOF_ERROR, fields={"mobile": [PROOF_ERROR]})
    return row


def create_member(site, *, full_name, mobile, email, delivery_address=None, source=ONBOARDING,
                  mobile_proof=None, email_state=UNVERIFIED, claim_proof=None):
    """A new member of this site, in one transaction under the site row lock. With `mobile_proof`
    (the used onboarding challenge for this number) the mobile starts verified, otherwise pending.
    The email starts unverified, as in TWCinc; pass email_state=PENDING for an email that a code may verify. The delivery address is optional
    for an onboarding member. Raises ApiError: invalid_request for a bad value, contact_in_use (409)
    when the mobile or the email is already a member here, or of another live site of the same
    template, not_found when the site is gone."""
    name = (full_name or "").strip()
    if not 1 <= len(name) <= 120:
        raise _invalid("full_name", NAME_ERROR)
    mobile = contacts.clean_mobile(mobile, international=source in (DISTRIBUTOR_CLAIM, FRATERNITY_CLAIM))  # a claim may carry E.164 (members.0017)
    email = contacts.clean_email(email)
    if source not in (ONBOARDING, DISTRIBUTOR_CLAIM, FRATERNITY_CLAIM):
        raise ValueError(f"unknown member source {source!r}")
    if (source == DISTRIBUTOR_CLAIM) != (claim_proof is not None) or (claim_proof is not None and mobile_proof is not None):
        raise ValueError("a distributor claim needs its claim proof, and only it")
    if email_state not in (PENDING, UNVERIFIED):
        raise ValueError(f"a new member's email cannot start {email_state!r}")
    address = clean_address(delivery_address) if delivery_address else {}
    with transaction.atomic():
        locked = Site.objects.select_for_update().filter(pk=site.pk, deleted_at__isnull=True).first()
        if locked is None:
            raise ApiError("not_found", "Not found.", status=404)
        if claim_proof is not None:
            proof = consume_claim_proof(locked, mobile, claim_proof)
        else:
            proof = _consume_onboarding_proof(locked, mobile, mobile_proof) if mobile_proof is not None else None
        states = {"email_state": email_state}
        if proof is not None and proof.channel == "sms":  # an email-channel claim code proves the email, not the mobile
            states.update(mobile_state=VERIFIED, mobile_verified_at=proof.used_at)
        for field, value in (("mobile", mobile), ("email", email)):
            if contact_taken(locked, field, value):
                raise contact_in_use(field)
            require_free_elsewhere(locked, field, value)
        try:
            with transaction.atomic():
                member = Member.objects.create(
                    site=locked, full_name=name, mobile=mobile, email=email,
                    delivery_address=address, source=source,
                    membership_type=DISTRIBUTOR_TYPE if source == DISTRIBUTOR_CLAIM else MEMBER_TYPE, **states,
                )
        except IntegrityError as exc:
            raise in_use_error(exc) or exc
        if proof is not None:
            MemberOtpChallenge.objects.filter(pk=proof.pk).update(member=member)
        _legacy_invite_groups(member)  # LEGACY-INVITE-GROUPS: the new account leaves flagged invite groups
    return member


def confirm_pending_mobile(site, member, challenge, *, ip=None):
    """A buyer's post-payment code. The number on file changes only here, once the code proves the
    new one (a buyer may fix a typo), so an unproven number never replaces anything. Refuses a
    number another member now holds."""
    with transaction.atomic():
        m = Member.objects.select_for_update().get(pk=member.pk, site=site)
        if m.mobile_state != PENDING:
            return m
        old = m.mobile
        m.mobile, m.mobile_state, m.mobile_verified_at = challenge.target, VERIFIED, challenge.used_at
        try:
            with transaction.atomic():
                m.save(update_fields=["mobile", "mobile_state", "mobile_verified_at", "updated_at"])
        except IntegrityError as exc:
            raise in_use_error(exc) or exc
        same = old == m.mobile
        _auto_groups(m, old)
        MemberContactAudit.objects.create(
            site=site, member=m, kind="first_verification" if same else "self_service", field="mobile",
            old_masked="" if same else contacts.mask("mobile", old),
            new_masked=contacts.mask("mobile", m.mobile), actor_type="member", actor_ref=m.pk,
            ip_advisory=(ip or "")[:45],
        )
    return m


def _legacy_invite_groups(member):
    from apps.inbox import legacy_invite_groups

    legacy_invite_groups.member_created(member)


def _auto_groups(member, old_mobile=None):
    """AUTO-GROUPS (z8uq9mn888): tell the store's auto-fill groups that a member's status or mobile changed.
    Runs after the commit and never fails the caller."""
    from apps.inbox import auto_groups

    auto_groups.member_changed(member, old_mobile)


def contacts_released(member):
    """True for a member whose contacts release_contacts gave up: the tombstone email names the
    released domain."""
    return (member.email or "").endswith("@released.invalid")


def release_contacts(site, member):
    """A checkout that ended unpaid holds no contact. The row and its orders stay, for the record,
    under contacts nobody can type, so the real owner of a mistyped number or email can buy."""
    from . import sessions
    with transaction.atomic():
        m = Member.objects.select_for_update().get(pk=member.pk, site=site)
        old = {"mobile": m.mobile, "email": m.email}
        m.mobile, m.email = f"+63900{m.pk % 10_000_000:07d}", f"released-{m.pk}@released.invalid"
        m.save(update_fields=["mobile", "email", "updated_at"])
        sessions.revoke_sessions(m, "contact_change")
        for field, value in old.items():
            MemberContactAudit.objects.create(
                site=site, member=m, kind="self_service", field=field,
                old_masked=contacts.mask(field, value),
                new_masked=contacts.mask(field, getattr(m, field)),
                actor_type="system", actor_label="Released: checkout ended unpaid",
            )
    return m


def verified_contacts(member):
    out = []
    if member.mobile_state == VERIFIED:
        out.append(("mobile", member.mobile))
    if member.email_state == VERIFIED:
        out.append(("email", member.email))
    return out


def default_channel(member):
    """Email once verified, else mobile."""
    return "email" if member.email_state == VERIFIED else "mobile"


def money_otp_targets(member):
    """For payouts: only verified contacts, default first. Pending and unverified never appear."""
    out = []
    if member.email_state == VERIFIED:
        out.append(("email", member.email))
    if member.mobile_state == VERIFIED:
        out.append(("mobile", member.mobile))
    return out


def claim_onboarding_proof(site, member, *, mobile, proof):
    """The returning buyer's new used onboarding challenge is consumed for the existing member under
    the same row lock and filter as create_member, so one challenge never backs two members or two
    orders. Call inside the caller's transaction."""
    mobile = contacts.clean_mobile(mobile)
    if mobile != member.mobile or member.site_id != site.pk:
        raise ApiError("mobile_not_verified", PROOF_ERROR, fields={"mobile": [PROOF_ERROR]})
    row = _consume_onboarding_proof(site, mobile, proof)
    MemberOtpChallenge.objects.filter(pk=row.pk, member__isnull=True).update(member=member)
    return row


# -- the member edits their own saved delivery address (TWCinc negosyoonline_storefront/addresses.py:
#    save_home_address). Future orders only: a placed order keeps its own snapshot. -----------------

ADDRESS_THROTTLE = ("member-address", 10, 3600)  # saves per member per hour, as TWCinc LIMIT_ADDRESS
ADDRESS_LOCKED = "Your home address cannot be changed right now."
ADDRESS_REQUIRED = {"line": "Enter the street address.", "city": "Enter the city or municipality.",
                    "province": "Enter the province.",
                    "landmark": "Enter a landmark, like the barangay hall."}
ADDRESS_TOO_LONG = f"Keep this part under {ADDRESS_MAX} characters."


def address_field_errors(data):
    """Field errors for a posted address, in the checkout's wording; {} when it is acceptable. An
    unknown key is refused under `delivery_address`."""
    if not isinstance(data, dict):
        return {"delivery_address": ADDRESS_ERROR}
    errors = {}
    if set(data) - set(ADDRESS_KEYS):
        errors["delivery_address"] = ADDRESS_ERROR
    for key in ADDRESS_KEYS:
        value = str(data.get(key) or "").strip()
        if not value and key in ADDRESS_REQUIRED:
            errors[key] = ADDRESS_REQUIRED[key]
        elif len(value) > ADDRESS_MAX:
            errors[key] = ADDRESS_TOO_LONG
    return errors


def save_own_address(site, member, data, *, ip=None):
    """Save the six address keys as the member's own delivery address and write one audit row.
    Order: throttle (10 an hour), field errors (422 invalid_address), recovery hold (423
    address_locked), then the write under the member row lock. Returns the cleaned address."""
    scope, limit, window = ADDRESS_THROTTLE
    throttle.hit(scope, member.pk, limit=limit, window=window)
    errors = address_field_errors(data)
    if errors:
        raise ApiError("invalid_address", "Some values are missing or invalid.", status=422,
                       fields={key: [message] for key, message in errors.items()})
    cleaned = clean_address(data)
    with transaction.atomic():
        row = Member.objects.select_for_update().get(pk=member.pk, site=site)
        if holds.active_hold(row, "address_change") is not None:
            raise ApiError("address_locked", ADDRESS_LOCKED, status=423)
        old = address_only(row.delivery_address)
        # The saved address replaces the stored value whole; nothing else is kept beside the six keys.
        row.delivery_address = cleaned
        row.save(update_fields=["delivery_address", "updated_at"])
        MemberAddressEvent.objects.create(site=site, member=row, old=old, new=cleaned,
                                          ip_advisory=(ip or "")[:45])
    from apps.pack import address_zip  # lazy: pack imports members

    address_zip.learn_saved_address(cleaned, "member")  # after the commit; never fails the save
    return cleaned


RANKS = list(DISTRIBUTOR_RANKS)  # (code, label) in ladder order, for the owner's row and PATCH
RANK_CODES = {code for code, _ in RANKS}


def distributor_rank(member):
    """The rank of the invite this member claimed, else None (a pack member is never ranked)."""
    return (DistributorInvite.objects.filter(claimed_member=member).values_list("rank", flat=True).first()
            if member is not None else None)


def set_distributor_rank(site, invite_public_id, rank, actor):
    """Owner sets or clears (None) one distributor's display rank. Site-scoped: another site's invite is not found.
    Raises ApiError 404 not_found / 400 invalid_request. Audit holds the invite public_id and the old and new codes only."""
    if rank == "":
        rank = None  # "" and None both mean no rank
    if rank is not None and rank not in RANK_CODES:
        raise _invalid("rank", "Choose one of the listed ranks.")
    with transaction.atomic():
        invite = DistributorInvite.objects.select_for_update().filter(site=site, public_id=invite_public_id).first()
        if invite is None:
            raise ApiError("not_found", "Not found.", status=404)
        if rank is not None and invite.membership_type == AFFILIATE:
            raise _invalid("rank", "An affiliate has no rank.")
        old = invite.rank
        if old != rank:
            invite.rank = rank
            invite.save(update_fields=["rank", "updated_at"])
            audit.record(
                actor, "members_distributor_rank_changed", target_type="site", target_id=site.public_id,
                detail={"invite": invite.public_id, "old_rank": old, "new_rank": rank},
            )
            if invite.claimed_member_id:
                _auto_groups(invite.claimed_member)
    return invite


_ADD_FIELD_ERRORS = {  # a refused category of distributor_import.clean, as the add form's field error
    "missing_username": ("username", "Enter the username."),
    "invalid_row": ("username", "A value is too long."),
    "invalid_mobile": ("mobile", "Enter a valid Philippine mobile number."),
    "unknown_rank": ("rank", "Choose one of the listed ranks."),
    "unknown_type": ("type", "Choose Member, Distributor or Affiliate."),
    "conflicting_type": ("rank", "Rank Affiliate cannot be combined with another type."),
}


def _refused_field(refused, raw_mobile):
    """(field, message) of a refused distributor_import.clean category; an invalid mobile that is clearly international
    ("+CC..." or "00CC...", not +63) is told "Enter a valid mobile number." instead of the Philippine wording."""
    field, message = _ADD_FIELD_ERRORS[refused]
    text = re.sub(r"[\s().\-]", "", raw_mobile or "")
    if refused == "invalid_mobile" and ((text.startswith("+") and not text.startswith("+63"))
                                        or (text.startswith("00") and not text.startswith("0063"))):
        message = "Enter a valid mobile number."
    return field, message


def add_distributor(site, data, actor, via=""):
    """Owner adds one distributor to the list. data: username, mobile, first_name, last_name, type, rank,
    sponsor_username, diamond_username (all text; blank type is a distributor). ApiError 400 invalid_request with field
    errors. Audit holds the invite public_id only."""
    from apps.members import distributor_import as di

    given = {k: (data.get(k) or "").strip() for k in ("username", "mobile", "first_name", "last_name", "type", "rank",
                                                      "sponsor_username", "diamond_username", "email")}
    email = contacts.clean_email(given["email"]) if given["email"] else ""  # optional; a bad one is a 400 on fields.email
    row = {"username": given["username"], "mobile": given["mobile"], "email": "", "type": given["type"],
           "rank": given["rank"], "sponsor": given["sponsor_username"], "diamond": given["diamond_username"],
           "full_name": " ".join(p for p in (given["first_name"], given["last_name"]) if p)}
    got, refused = di.clean(row)
    if refused:
        field, message = _refused_field(refused, given["mobile"])
        if refused == "invalid_row":  # the first value over its limit
            field = next((f for f, v in (("sponsor_username", given["sponsor_username"]),
                                         ("diamond_username", given["diamond_username"])) if len(v) > 80), "username")
            if len(row["full_name"]) > 120:
                field = "first_name"
        raise _invalid(field, message)
    with transaction.atomic():
        site = Site.objects.select_for_update().get(pk=site.pk)
        taken = {}
        existing = DistributorInvite.objects.filter(site=site, username__iexact=got["username"]).first()
        if existing is not None:
            taken["username"] = (["Already claimed by the distributor; not changed."] if existing.claimed_at is not None
                                 else ["This username is already in your list."])
        if DistributorInvite.objects.filter(site=site, mobile=got["mobile"]).exists():
            taken["mobile"] = ["This mobile number is already in your list."]
        if taken:
            raise ApiError("invalid_request", "Some values are missing or invalid.", fields=taken)
        invite = DistributorInvite.objects.create(
            site=site, username=got["username"], mobile=got["mobile"], full_name=got["full_name"], rank=got["rank"],
            membership_type=got["type"] or DISTRIBUTOR_TYPE, sponsor_username=got["sponsor"], diamond_username=got["diamond"],
            email=email)
        audit.record(actor, "members_distributor_added", target_type="site", target_id=site.public_id,
                     detail={"invite": invite.public_id, **({"via": via} if via else {})})
    return invite


EDIT_KEYS = ("first_name", "last_name", "mobile", "username", "rank", "sponsor_username", "diamond_username", "type", "email")
CLAIMED_MOBILE = "This member changes their mobile number in their own Account."


def edit_distributor(site, invite_public_id, data, actor, via="", contact_actor=None):
    """Owner edits one list row (data keys: first_name, last_name, mobile, username, rank, sponsor_username,
    diamond_username; an OMITTED key keeps the current value, a blank mobile keeps the mobile, rank "" clears the rank,
    a blank username/sponsor/diamond follows Add: username is required, sponsor/diamond blank clears). Same validation
    and field errors as add_distributor (distributor_import.clean; field keys are the request keys); username unique per
    site case-insensitively and mobile unique per site, each with the row's own allowed. UNCLAIMED row: every field is
    editable; a username change cascades in the same transaction (referral._cascade: the site's invites whose
    sponsor_username/diamond_username equal the old username, any case, take the new one). CLAIMED row: name, rank,
    sponsor and diamond are editable; a username change also moves the claimed Member's referral_username through
    referral._change_username (same checks and cascade, field error key `username`), and a mobile that differs from the
    current one is an OWNER OVERRIDE, like a changed email (z8uq9mw4py): it goes through recovery.update_contact
    (audited, pending until the member verifies it, 24-hour hold, sessions revoked, notice to the previous verified
    contacts), `contact_actor` = (actor_type, actor_ref, actor_label) is its audit actor (required for that); the invite's
    mobile/email follow. Its refusals answer 400 fields.mobile / fields.email. A
    rank change goes through set_distributor_rank (audit, claimed member's auto-groups). Raises ApiError 404 not_found
    (missing or another site's invite). A save that changes nothing answers the row and writes no audit entry. Audit
    members_distributor_edited holds the invite public_id, the changed model field names, via, and for a cascade
    invites_updated/invite_ids: never a username, mobile or name."""
    from apps.members import distributor_import as di
    from apps.members import referral

    given = {k: (data[k] or "").strip() for k in EDIT_KEYS if k in data and data[k] is not None}
    with transaction.atomic():
        site = Site.objects.select_for_update().get(pk=site.pk)
        invite = DistributorInvite.objects.select_for_update().filter(site=site, public_id=invite_public_id).first()
        if invite is None:
            raise ApiError("not_found", "Not found.", status=404)
        claimed = invite.claimed_at is not None
        member = invite.claimed_member if claimed else None
        keep_mobile = not given.get("mobile")  # omitted or blank: keep the current number
        if "first_name" in given or "last_name" in given:
            full_name = " ".join(p for p in (given.get("first_name", ""), given.get("last_name", "")) if p)
        else:
            full_name = invite.full_name
        current_type = invite.membership_type  # the row's own type (a claimed Member may have kept a higher one)
        # Rank carries the affiliate/distributor choice (LEGACY-SUBSCRIBERS-ONE-PAGE): Affiliate -> type affiliate; any
        # other rank (or a cleared one) on an unclaimed affiliate row -> distributor. An explicit `type` still wins
        # (and a conflicting one is refused by clean). A claimed row never changes type.
        rank_is_affiliate = "rank" in given and di._rank_key(given["rank"]) == di.AFFILIATE_RANK
        if given.get("type"):
            row_type = given["type"]
        elif "rank" in given and not claimed:
            row_type = AFFILIATE if rank_is_affiliate else (DISTRIBUTOR_TYPE if current_type == AFFILIATE else current_type)
        else:
            row_type = current_type
        if claimed and "rank" in given:
            if rank_is_affiliate and current_type != AFFILIATE:
                raise _invalid("rank", "A claimed row keeps its type.")
            if given["rank"] and not rank_is_affiliate and current_type == AFFILIATE:
                raise _invalid("rank", "An affiliate has no rank.")
        row = {"username": given.get("username", invite.username),
               "mobile": invite.mobile if keep_mobile else given["mobile"], "email": "",
               "type": row_type,
               "rank": given["rank"] if "rank" in given else (invite.rank or (di.AFFILIATE_RANK if current_type == AFFILIATE else "")),
               "sponsor": given.get("sponsor_username", invite.sponsor_username),
               "diamond": given.get("diamond_username", invite.diamond_username), "full_name": full_name}
        got, refused = di.clean(row)
        if refused:
            field, message = _refused_field(refused, row["mobile"])
            if refused == "invalid_row":  # the first value over its limit
                field = next((f for f, v in (("sponsor_username", row["sponsor"]), ("diamond_username", row["diamond"]))
                              if len(v) > 80), "username")
                if len(full_name) > 120:
                    field = "first_name"
            raise _invalid(field, message)
        taken = {}
        if got["username"] != invite.username:
            if not claimed:  # a claimed row's name is checked by referral._change_username below
                other = DistributorInvite.objects.filter(site=site, username__iexact=got["username"]).exclude(pk=invite.pk).first()
                if other is not None:
                    taken["username"] = (["Already claimed by the distributor; not changed."] if other.claimed_at is not None
                                         else ["This username is already in your list."])
        contact_change = {}  # a claimed row's owner override: field -> new value (recovery.update_contact)
        if claimed and member is None:  # a claimed row with no Member to carry the change (legacy data): the old refusals
            if not keep_mobile and got["mobile"] != invite.mobile:
                taken["mobile"] = [CLAIMED_MOBILE]
        elif claimed:
            if not keep_mobile and got["mobile"] not in (member.mobile, invite.mobile):  # the list entry or the member's: no change
                contact_change["mobile"] = got["mobile"]
                if DistributorInvite.objects.filter(site=site, mobile=got["mobile"]).exclude(pk=invite.pk).exists():
                    taken["mobile"] = ["This mobile number is already in your list."]
        elif not keep_mobile and got["mobile"] != invite.mobile:
            if DistributorInvite.objects.filter(site=site, mobile=got["mobile"]).exclude(pk=invite.pk).exists():
                taken["mobile"] = ["This mobile number is already in your list."]
        if claimed and given.get("type") and got["type"] != (member.membership_type if member else invite.membership_type):
            taken["type"] = ["A claimed row keeps its type."]
        new_email = invite.email
        if "email" in given:
            new_email = contacts.clean_email(given["email"]) if given["email"] else ""  # "" clears; a bad one is a 400 on fields.email
            if claimed and member is None:
                if new_email != invite.email:
                    taken["email"] = ["A claimed row keeps its email."]
            elif claimed:
                shown = claimed_email(invite)  # what the row showed: the member's email, else the list entry
                if new_email not in (shown, invite.email):
                    if not new_email:
                        taken["email"] = ["A claimed row keeps its email."]
                    else:
                        contact_change["email"] = new_email
                new_email = invite.email  # the invite follows the member after update_contact below
        if taken:
            raise ApiError("invalid_request", "Some values are missing or invalid.", fields=taken)
        old_username = invite.username
        cascade, handle_audit, changed = {}, None, []
        if claimed and got["username"] != old_username:
            # CLAIMED-FIELDS (Manager 2026-12-07): the member's handle moves with the row, through the owner username code
            # (same checks, same cascade over the member's handle and invite username), all in this transaction.
            try:
                member_row, handle_changed, cascade = referral._change_username(
                    site, member.pk, got["username"], only_blank=False, cascade=True)
            except ApiError as exc:
                if exc.status == 400 and "referral_username" in (exc.fields or {}):
                    raise ApiError("invalid_request", "Some values are missing or invalid.",
                                   fields={"username": exc.fields["referral_username"]}) from None
                raise
            if handle_changed:
                handle_audit = member_row.public_id
            else:  # the handle already is the new name: still move the invite's old name's downline
                cascade = referral._cascade(site, [old_username], got["username"])
        for field, value in (("full_name", got["full_name"]), ("mobile", invite.mobile if claimed else got["mobile"]),
                             ("username", got["username"]), ("sponsor_username", got["sponsor"]),
                             ("diamond_username", got["diamond"]),
                             ("membership_type", invite.membership_type if claimed else got["type"] or invite.membership_type),
                             ("email", new_email)):
            if getattr(invite, field) != value:
                setattr(invite, field, value)
                changed.append(field)
        if changed:
            invite.save(update_fields=[*changed, "updated_at"])
            if "username" in changed and not claimed:
                cascade = referral._cascade(site, [old_username], got["username"])
        if handle_audit:
            audit.record(None, "members_referral_username_changed", target_type="member", target_id=handle_audit,
                         detail={"site": site.public_id, "via": "owner", **cascade})
        if got["rank"] != (invite.rank or None):
            set_distributor_rank(site, invite_public_id, got["rank"], actor)  # audited, refreshes a claimed member's groups
            invite.refresh_from_db(fields=["rank"])
            changed.append("rank")
        if contact_change:
            _override_member_contact(site, invite, member, contact_change, contact_actor)
            changed.extend(f for f in ("mobile", "email") if f in contact_change)
        if changed:
            audit.record(actor, "members_distributor_edited", target_type="site", target_id=site.public_id,
                         detail={"invite": invite.public_id, "fields": changed, **({"via": via} if via else {}), **cascade})
    return invite


def claimed_email(invite):
    """The email a claimed row shows and an edit compares to: the claimed Member's, else the list entry's."""
    member = invite.claimed_member
    return (member.email if member is not None and member.email else invite.email) or ""


def _override_member_contact(site, invite, member, change, contact_actor):
    """The owner's override of a claimed row's mobile and/or email (z8uq9mw4py): recovery.update_contact (pending until
    the member verifies, 24-hour hold, every session revoked, notice to the previous verified contacts, audit row kind
    subscriber_recovery), then the invite follows the member. Call inside the edit's transaction, after the other writes."""
    from apps.members import recovery

    keys = {"mobile": "new_mobile", "email": "new_email"}
    contact_actor = contact_actor or ("system", None, "Legacy subscribers edit")
    try:
        recovery.update_contact(site, member.pk, new_mobile=change.get("mobile"), new_email=change.get("email"),
                                actor_type=contact_actor[0], actor_ref=contact_actor[1], actor_label=contact_actor[2],
                                international=True, notify_on_commit=True)
    except ApiError as exc:
        fields = {f: msgs for k, msgs in (exc.fields or {}).items() for f, key in keys.items() if k == key}
        if not fields:  # e.g. member_closed: put it on the field(s) being changed
            fields = {f: [exc.message] for f in change}
        raise ApiError("invalid_request", "Some values are missing or invalid.", fields=fields) from None
    member.refresh_from_db(fields=["mobile", "email"])
    invite.mobile = member.mobile if "mobile" in change else invite.mobile
    invite.email = member.email if "email" in change else invite.email
    invite.save(update_fields=["mobile", "email", "updated_at"])


def import_distributors(site, text, actor, shown=200, via=""):
    """Owner uploads a CSV (the file's text) in one atomic call. Returns {counts: {new, updated, unchanged, refused},
    refused: [{line, reason}] (the first `shown`), refused_count}. Audit holds the counts only."""
    from apps.members import distributor_import as di

    if not isinstance(text, str):
        raise _invalid("text", "Choose a CSV file.")
    if len(text.encode("utf-8")) > 1_048_576:
        raise ApiError("file_too_large", "The file is over 1 MB.", status=413)
    rows = di.parse_text(text)
    counts, lines = di.new_tallies()
    with transaction.atomic():
        site = Site.objects.select_for_update().get(pk=site.pk)
        di.load(site, rows, counts, lines)
        refused = sorted((n, di.REASONS[c]) for c in di.REASONS for n in lines[c])
        answer = {"new": counts["new"], "updated": counts["updated"], "unchanged": counts["unchanged"],
                  "refused": len(refused)}
        audit.record(actor, "members_distributors_imported", target_type="site", target_id=site.public_id,
                     detail={"counts": answer, "rows": len(rows), **({"via": via} if via else {})})
    return {"counts": answer, "refused": [{"line": n, "reason": r} for n, r in refused[:shown]]}
