"""Pack placement, TWCinc `place_pack_order` steps 1-12 without a billing meter (port of
negosyoonline_sante_pack/placement.py).

One transaction under the Site row lock, keyed by UniqueConstraint(site, idempotency_key): a
replay returns the first result and writes nothing. Direct: the order exists only with its first
proof, benefits are on from placement, status pending_review. Xendit (Coach Ed, 2026-11-18): the
order is awaiting_xendit with benefits off and no registration yet; the hosted invoice is created
after commit with the site's own key (apps.pack.xendit). Amounts are the server's constants; nothing
posted except the proof fields is read. The proof file is stored BEFORE the transaction and
discarded on any rollback."""
import hashlib
import logging
import re
from dataclasses import dataclass

from django.db import transaction
from django.utils import timezone

from apps.billing import services as billing
from apps.common import private_files
from apps.common.errors import ApiError
from apps.members import contacts, promo, services as members
from apps.members.models import MemberOtpChallenge
from apps.members.otp import binding_hash
from apps.meta_ads import services as meta_ads
from apps.payments import services as payments
from apps.pack import checkout, constants as C, notices, offer, policies, portal, proofs, records, registration, upgrade, xendit
from apps.pack.models import CheckoutToken, PackOrder
from apps.sites.models import Site

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Placed:
    order: PackOrder
    replay: bool


def idempotency_key(token, submit_key):
    submit_key = (submit_key or "").strip()
    if not 1 <= len(submit_key) <= 64:
        raise ApiError("no_submit_key", C.MSG_CHECKOUT_EXPIRED, status=409)
    return hashlib.sha256(f"{token.token_hash}:{submit_key}".encode()).hexdigest()


def _replay(site, key):
    return PackOrder.objects.filter(site=site, idempotency_key=key).first()


def _next_number(site):
    """One more than the highest SMPnnnnn of this site (1 when none): a gap in the numbering never collides.
    Runs inside the site-row lock; numbers that do not match the pattern are ignored."""
    numbers = PackOrder.objects.filter(site=site, order_number__startswith="SMP").values_list(
        "order_number", flat=True)
    highest = max((int(n[3:]) for n in numbers if re.fullmatch(r"SMP\d+", n)), default=0)
    return "SMP%05d" % (highest + 1)


def _policy_version(site):
    """The store policy version shown at checkout, recorded only when a policy page is live."""
    return policies.accepted_version(site)


def _proof_challenge(site, token, raw):
    ch = None
    if token.onboarding_challenge_id and token.verified_mobile:
        ch = MemberOtpChallenge.objects.filter(
            pk=token.onboarding_challenge_id, site=site, purpose="onboarding",
            binding_hash=binding_hash(raw), target=token.verified_mobile, used_at__isnull=False,
        ).first()
    if ch is None:
        raise ApiError(
            "mobile_not_verified", C.MSG_VERIFY_FIRST, status=409,
            fields={"mobile": [C.MSG_VERIFY_FIRST]},
        )
    return ch


def _member(site, token, raw):
    contact, mobile = token.pending_contact, token.requested_mobile
    returning = checkout.match_existing(site, mobile, contact["email"])
    if returning is not None:  # placing signs the buyer in as this member, so the number must be proved first
        members.claim_onboarding_proof(site, returning, mobile=mobile, proof=_proof_challenge(site, token, raw))
        return returning
    checkout.release_abandoned(site, mobile, contact["email"])
    proof = _proof_challenge(site, token, raw) if token.verified_mobile else None
    return members.create_member(
        site, full_name=contact["full_name"], mobile=mobile, email=contact["email"],
        delivery_address=contact["delivery_address"], mobile_proof=proof,
    )


def _hold_contact(site, token, raw):
    """A Xendit order creates no member: the contact stays on the order until the payment. The same
    refusals as a member's creation come now (a contact someone holds, the number to be proved for a
    returning buyer), under the Site lock; returns the used onboarding challenge's id, or None."""
    contact, mobile = token.pending_contact, token.requested_mobile
    returning = checkout.match_existing(site, mobile, contact["email"])
    if returning is None:
        checkout.release_abandoned(site, mobile, contact["email"])  # an earlier checkout's unpaid holder
    proof = _proof_challenge(site, token, raw) if (returning is not None or token.verified_mobile) else None
    return proof.pk if proof is not None else None


def _placed_new(pay_method, promo_sms_ok):
    """The placed event's detail. A yes to promotional texts rides on it so a Xendit order, whose
    member comes at payment, can apply it then (apps/pack/buyer.py)."""
    new = {"method": pay_method}
    if promo_sms_ok and promo.enabled():
        new["promo_sms"] = promo.PROMO_SMS_VERSION
    return new


def place_pack_order(site, token, raw, *, submit_key, data=None, upload=None, ip=None, meta=None, pay_method=C.PAYMENT_METHOD, promo_sms_ok=False,
                     package=C.REGULAR, sante_member_id="", member_token="", contents="", funnel=""):
    key = idempotency_key(token, submit_key)
    first = _replay(site, key)
    if first is not None:
        return Placed(first, True)
    if pay_method not in C.METHODS:
        raise ApiError("method_unavailable", C.MSG_PAYMENT_UNAVAILABLE, status=409)  # never COD
    portal.require_sale_open()  # L45, before any file is stored
    package = package or C.REGULAR
    if package not in C.PACKAGES:
        raise ApiError("invalid_package", C.MSG_UNKNOWN_PACKAGE, status=422, fields={"package": [C.MSG_UNKNOWN_PACKAGE]})
    sante_member_id = (sante_member_id or "").strip()
    if sante_member_id and not registration.SANTE_ID_RE.fullmatch(sante_member_id):
        raise ApiError(
            "invalid_sante_member_id", C.MSG_CHECK_FIELDS, status=422,
            fields={"sante_member_id": [registration.SANTE_ID_ERROR]},
        )
    if package in C.SALE_PACKAGES and not C.sale_open(C.sale_clock()):  # again under the lock; here nothing is stored yet
        raise ApiError("sale_ended", C.MSG_SALE_ENDED, status=409)
    if not token.pending_contact:
        raise ApiError("no_contact", C.MSG_NO_CONTACT, status=409)
    records.require_current(token)  # a held agreement only; before any file is stored, so a refused order leaves nothing behind
    records.require_enrollment(token)
    by_xendit = pay_method == C.XENDIT
    proof = None if by_xendit else proofs.clean(site, data or {}, upload)
    file_key = "" if by_xendit else _store(site, proof)
    try:
        with transaction.atomic():
            locked = Site.objects.select_for_update().get(pk=site.pk)
            again = _replay(locked, key)
            if again is not None:
                transaction.on_commit(lambda: private_files.discard(file_key))
                return Placed(again, True)
            if locked.deleted_at or locked.operator_hold or not billing.position(locked).storefront_served:
                # The storefront's own refusal, asked again under the lock: a request that passed it
                # and then lost service (sweep, cancellation, due date, operator hold) creates nothing.
                raise ApiError("not_found", "Not found.", status=404)
            if by_xendit:
                usable = payments.methods_available(locked)["xendit"]
            else:
                usable = payments.any_method(locked) and payments.active_accounts(locked).filter(
                    pk=proof.account.pk
                ).exists()
            if not usable:
                raise ApiError("method_unavailable", C.MSG_PAYMENT_UNAVAILABLE, status=409)
            tok = CheckoutToken.objects.select_for_update().get(pk=token.pk, site=locked)
            if tok.order_ref:
                raise ApiError("checkout_used", C.MSG_CHECKOUT_EXPIRED, status=409)
            clock = C.sale_clock()  # the server's clock under the lock, for the sale window and the January offer
            # `contents` is what the buyer was shown. Refused when the offer is no longer that; nothing is written.
            # A page that says nothing shows the 2-box pack: it gets one and takes nothing from the count.
            if contents and contents != offer.contents_now(locked, clock):
                raise ApiError("offer_changed", C.MSG_OFFER_CHANGED, status=409)
            sold = C.CONTENTS_CANISTER if contents == C.CONTENTS_CANISTER and package == C.REGULAR else ""
            version, accepted_at = records.require_current(tok, lock=True)  # the second check, under the locks
            enrolled_at = records.require_enrollment(tok)
            bound = checkout.bound_for_place(locked, tok, member_token)  # a signed-in affiliate's own account, or None
            if bound is not None:  # AFF-UPGRADE-SAME-ACCOUNT: the order is theirs from placement, both methods; the pack payment upgrades them (apps/pack/upgrade.py)
                member, challenge_id = bound, None
            else:
                member, challenge_id = (None, _hold_contact(locked, tok, raw)) if by_xendit else (_member(locked, tok, raw), None)
            now = timezone.now()
            if package in C.SALE_PACKAGES and not C.sale_open(clock):  # decided under the lock, by the server's clock
                raise ApiError("sale_ended", C.MSG_SALE_ENDED, status=409)
            order = PackOrder.objects.create(
                site=locked, member=member, order_number=_next_number(locked),
                price_centavos=C.price_of(package), package=package, contents=sold, funnel=C.funnel_named(funnel),
                sante_member_id=sante_member_id, buyer_name=tok.pending_contact["full_name"],
                delivery_address=tok.pending_contact["delivery_address"], payment_method=pay_method,
                payment_status=C.AWAITING_XENDIT if by_xendit else C.PENDING_REVIEW,
                benefits_active_at=None, idempotency_key=key,  # benefits come on only at verify (1100430000578068)
                policy_version=_policy_version(locked),
                xendit_external_id=xendit.new_external_id(locked) if by_xendit else None,
                buyer_mobile=tok.requested_mobile if by_xendit and member is None else "",
                buyer_email=tok.pending_contact["email"] if by_xendit and member is None else "",
                onboarding_challenge_id=challenge_id,
            )
            if sold and not offer.take(locked):  # in the order's own transaction: a refusal takes nothing
                raise ApiError("offer_changed", C.MSG_OFFER_CHANGED, status=409)
            order.add_event(
                C.EVENT_PLACED, new=_placed_new(pay_method, promo_sms_ok), actor_type="member",
                actor_ref=member.pk if member else None,
                actor_label=contacts.mask("mobile", member.mobile if member else order.buyer_mobile),
            )
            if member is not None and promo_sms_ok:
                promo.opt_in_from_order(order, member)  # a yes only; never clears (z8uq9mbreu)
            if version is not None:  # posted by an older storefront; otherwise accepted at the details step
                records.write_acceptance(order, version, accepted_at)
            if bound is not None and not by_xendit:  # a bank transfer: the same account is a member as soon as the proof is placed (AFF-MORNING-ROUND1-FEEDBACK)
                upgrade.on_proof_placed(order, actor_type="member", actor_ref=member.pk)
            if not by_xendit:
                registration.activate(order, now)  # T1 (a Xendit order's T1 comes with its payment)
            records.write_enrollment(order, enrolled_at)
            tok.order_ref, tok.pending_contact = order.pk, {}  # cleared after placement
            tok.save(update_fields=["order_ref", "pending_contact"])
            if not by_xendit:
                submission = proofs.write(order, proof, file_key, seq=1, ip=ip)
                notices.after_commit(notices.order_received, order.pk)
                notices.after_commit(notices.review_needed, submission.pk)
            meta_ads.after_placement(order, meta, ip)  # Meta AddPaymentInfo, with consent only; never fails the order
    except BaseException:
        private_files.discard(file_key)
        raise
    if by_xendit:
        try:
            order = xendit.ensure_invoice(order.pk)  # after commit; a failure leaves the order awaiting, Try again
        except ApiError:
            logger.warning("pack xendit invoice not created site=%s order=%s", site.pk, order.pk)
            order.refresh_from_db()
    return Placed(order, False)


def _store(site, proof):
    """The proof file, stored before the transaction. A store that cannot take it refuses the order."""
    try:
        return private_files.save(
            C.PROOF_FOLDER.format(site.pk), proof.content, proof.content_type
        )
    except private_files.StoreError:
        raise ApiError(
            "store_unavailable", "We could not save your proof. Please try again shortly.", status=503
        ) from None
