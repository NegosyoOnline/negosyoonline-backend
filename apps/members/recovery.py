"""Store-side contact update (ORDERS-LOCAL-FEEDBACK-5; it replaced the Subscriber's checklist recovery). The store
owner, or the distributor / referring member an order is credited to, sets the order member's email and/or mobile;
the new value is stored pending verification. Saving starts the 24-hour hold, revokes every session and notifies
the previous verified contacts, naming the hold end. The checklist helpers below are kept for their tests and
models; no route calls them any more."""
import logging
import re
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.common.errors import ApiError
from apps.common.masking import mask_email
from apps.common.phones import is_ph_mobile, normalise_ph_mobile
from apps.common import throttle
from apps.common.throttle import hit
from apps.operators import audit as operator_audit
from apps.operators.models import OperatorAuditEntry

from . import contacts, holds, hooks, messaging, services as members, sessions
from .models import Member, MemberContactAudit, MemberRecoveryCheck

logger = logging.getLogger(__name__)

CHECK_TTL = timedelta(minutes=15)
ITEM_KEYS = ("full_name", "delivery_address", "pack_order_number", "payout_last4")
APPLICABLE = ("full_name", "delivery_address")  # the order slice adds pack_order_number, the payout slice payout_last4
ANSWERS = frozenset({"matched", "not_matched"})
PASS_RULES = {"all_applicable_matched":
              lambda items: all(v == "matched" for v in items.values() if v != "not_applicable_yet")}  # 
PASS_RULE = "all_applicable_matched"  # OQ-2; another ruling adds its rule to PASS_RULES and names it here
SAME = {"mobile": "This is already the member's mobile number.", "email": "This is already the member's email."}


_extra_items = {}  # key -> applicable_for(member) -> bool (pack_order_number, payout_last4)


_references = {}  # key -> reference(member), shown to the Subscriber for an applicable item; never compared


def register_checklist_item(key, applicable_for, reference=None):
    if key not in ITEM_KEYS or key in APPLICABLE:
        raise ValueError(f"unknown or always-applicable checklist item {key!r}")
    _extra_items[key] = applicable_for
    if reference is None:
        _references.pop(key, None)
    else:
        _references[key] = reference


def applicable_for(member):
    return tuple(APPLICABLE) + tuple(k for k in ITEM_KEYS if k in _extra_items and _extra_items[k](member))


def checklist_items(member=None):
    keys = applicable_for(member) if member is not None else APPLICABLE
    out = []
    for k in ITEM_KEYS:
        item = {"key": k, "applicable": k in keys}
        if member is not None and k in keys and k in _references:
            item["reference"] = _references[k](member)
        out.append(item)
    return out


def search(qs, q):
    q = (q or "").strip()
    try:
        return qs.filter(mobile=normalise_ph_mobile(q)).order_by("full_name", "pk")
    except ValueError:
        pass
    if "@" in q:
        return qs.filter(email=q.lower()).order_by("full_name", "pk")
    if len(q) >= 2:
        words = q.split()
        whole = qs
        for word in words:  # every word a whole name word, in any order: "kit1 affiliate" is Kit1 Affiliate, not Kit10
            whole = whole.filter(full_name__iregex=r"(^|\s)" + re.escape(word) + r"(\s|$)")
        if whole.exists():
            return whole.order_by("full_name", "pk")
        for word in words:  # else every word partly in the name, in any order ("kit1 aff")
            qs = qs.filter(full_name__icontains=word)
        return qs.order_by("full_name", "pk")
    return qs.none()


def is_closed(member):
    """A member whose account was disposed (retention) or who no longer holds their contacts."""
    from .retention import _placeholder_mobile

    return member.mobile == _placeholder_mobile(member) or hooks.contact_released(member)


def assert_open(member):
    if is_closed(member):
        raise ApiError("member_closed", "This member's account is closed.", status=409)


POPUP_EMAIL_ACTION = "members_popup_email_set"  # OVERSEAS-POPUP-EMAIL-CODE (z8uq9n2e0a)
# OVERSEAS-POPUP-EMAIL-STAFF-ONLY: the popup actors that are store staff (pack.review.subscriber_actor, the dash and
# owner-app routes). The referring member ("member") and any other actor get no mark and no retype.
POPUP_STAFF_ACTORS = ("subscriber",)


def _latest_email_audit(member):
    """The member's last written email change (by pk: two rows may carry the same time)."""
    return MemberContactAudit.objects.filter(site_id=member.site_id, member=member, field="email").order_by("-pk").first()


def popup_email_signin(site, member):
    """True when the member sign-in may email a code to this member's PENDING email: the account mobile is overseas
    and store staff's order "Update contact" popup made the member's latest email change (its operator audit row names
    that contact audit row). Every other pending or unverified email is False. The member sign-in and the
    distributor claim (claim.py) ask."""
    if (member.site_id != site.pk or member.email_state != "pending" or is_ph_mobile(member.mobile)
            or member.deactivated_at is not None or is_closed(member)):
        return False
    change = _latest_email_audit(member)
    # The masked address must still be the one that change wrote (a later write that left no audit row).
    if change is None or change.new_masked != contacts.mask("email", member.email):
        return False
    mark = (OperatorAuditEntry.objects
            .filter(action=POPUP_EMAIL_ACTION, target_type="member", target_id=member.public_id)
            .order_by("-pk").first())
    if mark is None:
        return False
    detail = mark.detail
    return (isinstance(detail, dict) and set(detail) == {"site", "member", "order", "audit"}
            and detail["site"] == site.public_id and detail["member"] == member.public_id and bool(detail["order"])
            and type(detail["audit"]) is int and detail["audit"] == change.pk)


def record_checklist(account, site, member, submitted):
    applicable = applicable_for(member)
    if set(submitted) != set(applicable) or any(v not in ANSWERS for v in submitted.values()):
        raise ApiError("invalid_items", "Answer each checklist item that applies.", status=422)
    items = {k: (submitted[k] if k in applicable else "not_applicable_yet") for k in ITEM_KEYS}
    passed = PASS_RULES[PASS_RULE](items)  # the named constant decides
    now = timezone.now()
    return MemberRecoveryCheck.objects.create(site=site, member=member, actor_account_id=account.pk,
                                              actor_email_masked=mask_email(account.email), items=items,
                                              passed=passed, created_at=now, expires_at=now + CHECK_TTL)


_follow_ups = []  # (run(member), says(member)) of a later slice, for a member the recovery leaves with no code to type
NEXT_SIGN_IN = "The new contact must be verified at the member's next sign-in."


def register_follow_up(run, says):
    """run(member) happens after the commit and the notice; says(member) is the sentence the Subscriber reads in
    place of the sign-in one, or None for the default."""
    _follow_ups.append((run, says))


def saved_message(hold, member=None):
    sentences = [s for s in (says(member) for _, says in _follow_ups) if s] if member is not None else []
    return ("Saved. The member's sessions have ended. A 24-hour security hold runs until "
            f"{holds.display(hold.ends_at)}. {sentences[0] if sentences else NEXT_SIGN_IN}")


UPDATE_LIMIT = ("members-contact-update", 20, 86400)  # per actor per day (the checklist route allowed 5 for the owner)


def contact_update_out(member, hold):
    """The answer of the store-side contact update: the member's full contacts (the store side sees them, as it
    does the buyer's order details) and what happens next."""
    return {"email": member.email, "mobile": member.mobile, "email_state": member.email_state,
            "mobile_state": member.mobile_state, "saved_message": saved_message(hold, member)}


def member_has_signed_in(member_id):
    return Member.objects.filter(pk=member_id, first_signed_in_at__isnull=False).exists()


def update_order_member_contact(site, order, *, new_mobile, new_email, actor_type, actor_ref, actor_label, ip=None,
                                only_never_signed_in=False):
    """The store side (owner, or the distributor / referring member the order is credited to) sets the order's
    member's email and/or mobile so the new member can sign in (ClickUp z8uq9mq7zv, ORDERS-LOCAL-FEEDBACK-5). The
    caller found `order` under its own visibility rule; 404 when the order has no member. `only_never_signed_in`
    (the member-sales route, Coach Ed ORDERS-OPEN-ANSWERS (4), 2026-12-06): a member who has signed in is refused
    with 409 `member_signed_in`, before the rate-limit check, so a refused attempt counts for nothing."""
    if order.member_id is None:
        raise ApiError("not_found", "Not found.", status=404)
    from apps.pack import constants as PC, order_state

    if not order_state.contact_update_allowed(order):
        raise ApiError("order_shipped", PC.MSG_CONTACT_SHIPPED, status=409)
    if only_never_signed_in and member_has_signed_in(order.member_id):
        raise ApiError("member_signed_in", "This member has already signed in, so only they can change their sign-in details.",
                       status=409)
    actor_key = f"{actor_type}:{actor_ref}"
    throttle.check(UPDATE_LIMIT[0], actor_key, limit=UPDATE_LIMIT[1])  # only successful updates count
    result = update_contact(site, order.member_id, new_mobile=new_mobile, new_email=new_email, actor_type=actor_type,
                            actor_ref=actor_ref, actor_label=actor_label, ip=ip, international=True, popup_order=order)
    if result is None:
        raise ApiError("not_found", "Not found.", status=404)
    throttle.tally(UPDATE_LIMIT[0], actor_key, window=UPDATE_LIMIT[2])
    return contact_update_out(*result)


def update_contact(site, member_id, *, new_mobile=None, new_email=None, actor_type, actor_ref, actor_label, ip=None,
                   international=False, notify_on_commit=False, popup_order=None):
    """(member, hold), or None when the member is not this site's. No checklist: who may call it is the caller's
    gate. The new value is pending until the member verifies it at their next sign-in. `international` (the order
    contact update, ORDER-CONTACT-COUNTRY, and the Legacy subscribers owner override, z8uq9mw4py) also takes an E.164
    overseas mobile; without it the mobile must be Philippine. `notify_on_commit` (a caller inside its own transaction) sends the notice and runs the
    follow-ups only once the outermost transaction commits, so a rolled-back edit notifies nobody.

    `popup_order` (the order "Update contact" popup only, z8uq9n2e0a) counts only from store staff
    (POPUP_STAFF_ACTORS), never from the referring member's popup: an email saved there is marked in the operator audit
    log, in this transaction, so the member sign-in can email an overseas member's code to it while it is pending; and
    the member's own UNCONFIRMED email may be typed again when the resulting mobile is overseas."""
    if actor_type not in POPUP_STAFF_ACTORS:
        popup_order = None
    wanted = {}
    try:
        if (new_mobile or "").strip():
            wanted["mobile"] = contacts.clean_mobile(new_mobile, "new_mobile", international=international)
        if (new_email or "").strip():
            wanted["email"] = contacts.clean_email(new_email, "new_email")
    except ApiError as exc:  # an invalid value is a 422 with its field here (the shared cleaner answers 400)
        exc.status = 422
        raise
    if not wanted:
        raise ApiError("nothing_to_change", "Nothing to change: enter a new email or mobile, or leave both as they are.", status=422)
    now = timezone.now()
    with transaction.atomic():
        m = Member.objects.select_for_update().filter(pk=member_id, site=site).first()
        if m is None:
            return None
        assert_open(m)
        for field, value in wanted.items():
            retyped = (field == "email" and popup_order is not None and m.email_state != "verified"
                       and not is_ph_mobile(wanted.get("mobile", m.mobile)))
            if value == getattr(m, field) and not retyped:
                raise ApiError("same_contact", SAME[field], status=422, fields={f"new_{field}": [SAME[field]]})
            if members.contact_taken(site, field, value, exclude=m):
                raise members.contact_in_use(field, f"new_{field}")
            members.require_free_elsewhere(site, field, value, f"new_{field}")
        prior = members.verified_contacts(m)
        olds = {field: getattr(m, field) for field in wanted}
        update = ["updated_at"]
        for field, value in wanted.items():
            setattr(m, field, value)
            setattr(m, f"{field}_state", "pending")
            setattr(m, f"{field}_verified_at", None)
            update += [field, f"{field}_state", f"{field}_verified_at"]
        try:
            with transaction.atomic():
                m.save(update_fields=update)
        except IntegrityError as exc:
            raise members.in_use_error(exc, "new_{}") or exc
        audits = [MemberContactAudit.objects.create(
            site=site, member=m, kind="subscriber_recovery", field=field, old_masked=contacts.mask(field, olds[field]),
            new_masked=contacts.mask(field, wanted[field]), actor_type=actor_type, actor_ref=actor_ref,
            actor_label=(actor_label or "")[:254], ip_advisory=(ip or "")[:45])
            for field in wanted]
        if popup_order is not None and "email" in wanted:
            operator_audit.record(
                None, "members_popup_email_set", target_type="member", target_id=m.public_id,
                detail={"site": site.public_id, "member": m.public_id, "order": popup_order.public_id,
                        "audit": next(a.pk for a in audits if a.field == "email")})
        hold = holds.start_recovery_hold(m, audits[0], now=now)
        sessions.revoke_sessions(m, "recovery", now=now)
    def after():
        messaging.send_contact_notice(site, audits[0], kind="recovery", prior_verified=prior, hold_end=hold.ends_at)
        for run, _ in list(_follow_ups):
            try:
                run(m)
            except Exception:  # noqa: BLE001 - the update is committed; a later slice's follow-up never fails it
                logger.exception("member contact update follow-up failed")

    if notify_on_commit:
        transaction.on_commit(after)
    else:
        after()
    return m, hold
