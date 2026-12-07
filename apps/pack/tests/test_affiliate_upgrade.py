"""AFF-UPGRADE-SAME-ACCOUNT (Coach Ed, 2026-12-07): a signed-in affiliate's Membership Pack order is placed on their
own account, and the confirmed payment (bank transfer approved, or Xendit paid) changes that same Member from
affiliate to member. Never a second account; typed contacts never pay for a pack that leaves an affiliate."""
from apps.common.errors import ApiError
from apps.members import auto_groups
from apps.members import sessions
from apps.members.models import Member
from apps.pack import checkout, constants as C, review
from apps.pack.models import CheckoutToken, PackOrder
from apps.pack.tests.base import HOST, NAME, SECRET, VISITOR
from apps.pack.tests.xendit_base import XenditPackCase

PH_MOBILE, PH_E164, PH_EMAIL = "09175550101", "+639175550101", "aff.ph@legacy.test"
SG_MOBILE, SG_EMAIL = "+6591234567", "aff.sg@legacy.test"


class AffiliateCase(XenditPackCase):
    def affiliate(self, mobile=PH_E164, email=PH_EMAIL, name="Ana Legacy", email_state="pending"):
        """A claimed legacy affiliate (source distributor_claim, mobile verified), signed in: (member, raw session)."""
        member = Member.objects.create(
            site=self.site, full_name=name, mobile=mobile, email=email, source="distributor_claim",
            membership_type="affiliate", mobile_state="verified", email_state=email_state,
        )
        _, raw = sessions.create_session(self.site, member)
        return member, raw

    def bound_contact(self, raw, token="", **fields):
        """The contact step as the storefront posts it for a signed-in affiliate: typed contacts are whatever (even
        another person's), the member session is what binds."""
        body = {"full_name": "Typed Name", "mobile": "09999999999", "email": "typed@elsewhere.test",
                "enrollment_authorized": "1", "member_token": raw, **fields}
        if token:
            body["token"] = token
        return self.post("contact/", **body)

    def start_bound(self, raw):
        response = self.bound_contact(raw)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["token"]

    def me(self, raw):
        return self.client.post(
            "/storefront/v1/member/me/", {"host": HOST, "token": raw, "visitor_ip": VISITOR},
            content_type="application/json", secure=True, HTTP_X_REAL_IP="198.51.100.200",
            HTTP_AUTHORIZATION=f"Bearer {SECRET}",
        ).json()["member"]

    def place_bank(self, token, raw, **fields):
        with self.captureOnCommitCallbacks(execute=True):
            return self.place(token, member_token=raw, **fields)

    def approve(self, order):
        order.refresh_from_db()
        with self.captureOnCommitCallbacks(execute=True):
            review.approve(self.site.account, self.site, order.pk, state_version=order.state_version)
        order.refresh_from_db()
        return order


class BankTransferTests(AffiliateCase):
    def test_a_ph_affiliate_upgrades_on_verify_on_the_same_account(self):
        member, raw = self.affiliate()
        token = self.start_bound(raw)
        pending = self.token_row(token).pending_contact
        self.assertEqual((pending["mobile"], pending["email"], pending["member_id"]), (PH_E164, PH_EMAIL, member.pk))
        self.assertEqual(pending["full_name"], "Ana Legacy")  # their own, not what was typed
        response = self.place_bank(token, raw)
        self.assertEqual(response.status_code, 200, response.content)
        order = PackOrder.objects.get()
        self.assertEqual(order.member_id, member.pk)
        self.assertEqual(Member.objects.count(), 1)  # no second account
        member.refresh_from_db()
        self.assertEqual(member.membership_type, "member")  # switched when the proof was placed (AFF-MORNING-ROUND1-FEEDBACK)
        self.assertEqual(self.me(raw)["membership_type"], "member")
        self.assertEqual([e.kind for e in order.events.all()].count(C.EVENT_AFFILIATE_UPGRADED), 1)
        order = self.approve(order)
        member.refresh_from_db()
        self.assertEqual(member.membership_type, "member")  # the approval keeps it
        self.assertEqual((member.mobile, member.email, member.source), (PH_E164, PH_EMAIL, "distributor_claim"))
        self.assertEqual(Member.objects.count(), 1)
        self.assertEqual(order.member_id, member.pk)
        self.assertIsNotNone(order.benefits_active_at)
        self.assertEqual([e.kind for e in order.events.all()].count(C.EVENT_AFFILIATE_UPGRADED), 1)  # no second event
        me = self.me(raw)  # the same session now reads as a member: the dashboard shows the member Home
        self.assertEqual(me["membership_type"], "member")
        self.assertFalse(me["capabilities"]["affiliate"])
        self.assertEqual(auto_groups.status(member), auto_groups.MEMBER)

    def test_a_second_approval_changes_nothing_more(self):
        member, raw = self.affiliate()
        token = self.start_bound(raw)
        self.place_bank(token, raw)
        order = self.approve(PackOrder.objects.get())
        before = list(order.events.values_list("kind", flat=True))
        with self.assertRaises(ApiError):  # approving twice is refused as it always was
            self.approve(order)
        member.refresh_from_db()
        self.assertEqual(member.membership_type, "member")
        self.assertEqual(list(order.events.values_list("kind", flat=True)), before)

    def test_the_same_mobile_is_kept_and_no_proof_code_is_needed_for_a_bound_checkout(self):
        member, raw = self.affiliate()
        token = self.start_bound(raw)
        state = self.post("state/", token=token)
        self.assertEqual(state.json()["needs_code"], False)
        self.assertEqual(state.json()["mobile"], PH_E164)

    def test_a_delivery_address_may_still_be_sent(self):
        _, raw = self.affiliate()
        response = self.bound_contact(raw, delivery_address={
            "line": "1 Rizal St", "barangay": "San Antonio", "city": "Makati", "province": "Metro Manila", "zip": "1203"})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.token_row(response.json()["token"]).pending_contact["delivery_address"]["city"], "Makati")


class XenditTests(AffiliateCase):
    def test_an_overseas_affiliate_upgrades_on_the_paid_webhook_and_a_repeat_changes_nothing(self):
        member, raw = self.affiliate(mobile=SG_MOBILE, email=SG_EMAIL, email_state="verified")
        token = self.start_bound(raw)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.place_xendit(token, member_token=raw)
        self.assertEqual(response.status_code, 200, response.content)
        order = PackOrder.objects.get()
        self.assertEqual(order.member_id, member.pk)  # theirs from placement, no contact held on the order
        self.assertEqual((order.buyer_mobile, order.buyer_email), ("", ""))
        self.assertEqual(order.payment_status, C.AWAITING_XENDIT)
        member.refresh_from_db()
        self.assertEqual(member.membership_type, "affiliate")  # nothing the browser sends marks it paid
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.webhook(order).status_code, 200)
        order.refresh_from_db()
        member.refresh_from_db()
        self.assertEqual(order.payment_status, C.VERIFIED)
        self.assertEqual(member.membership_type, "member")
        self.assertEqual(Member.objects.count(), 1)
        self.assertEqual(self.me(raw)["membership_type"], "member")
        kinds = [e.kind for e in order.events.all()]
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.webhook(order).status_code, 200)  # Xendit redelivers
        order.refresh_from_db()
        self.assertEqual([e.kind for e in order.events.all()], kinds)
        self.assertEqual(kinds.count(C.EVENT_AFFILIATE_UPGRADED), 1)
        self.assertEqual(PackOrder.objects.count(), 1)

    def test_a_ph_affiliate_also_upgrades_through_xendit(self):
        member, raw = self.affiliate()
        token = self.start_bound(raw)
        with self.captureOnCommitCallbacks(execute=True):
            self.place_xendit(token, member_token=raw)
        order = PackOrder.objects.get()
        with self.captureOnCommitCallbacks(execute=True):
            self.webhook(order)
        member.refresh_from_db()
        self.assertEqual(member.membership_type, "member")


class SessionBindingTests(AffiliateCase):
    def test_placing_a_bound_checkout_without_the_session_is_an_expired_checkout(self):
        member, raw = self.affiliate()
        token = self.start_bound(raw)
        response = self.place(token)  # no member_token
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"]["code"], "checkout_expired")
        self.assertFalse(PackOrder.objects.exists())

    def test_another_members_session_cannot_place_it(self):
        _, raw = self.affiliate()
        other, other_raw = self.affiliate(mobile="+639175550202", email="other@legacy.test", name="Bea Other")
        token = self.start_bound(raw)
        response = self.place(token, member_token=other_raw)
        self.assertEqual(response.json()["error"]["code"], "checkout_expired")
        self.assertFalse(PackOrder.objects.exists())

    def test_a_signed_in_member_or_distributor_keeps_the_anonymous_checkout(self):
        for kind in ("member", "distributor"):
            with self.subTest(kind=kind):
                n = 7 if kind == "member" else 8
                member, raw = self.affiliate(mobile=f"+63917555030{n}", email=f"{kind}@legacy.test")
                Member.objects.filter(pk=member.pk).update(membership_type=kind)
                response = self.bound_contact(raw, mobile=PH_MOBILE.replace("0101", f"09{n}{n}"), email=f"typed{n}@buyer.test", full_name="Typed Buyer")
                self.assertEqual(response.status_code, 200, response.content)
                pending = self.token_row(response.json()["token"]).pending_contact
                self.assertNotIn("member_id", pending)
                self.assertEqual(pending["email"], f"typed{n}@buyer.test")  # what was typed, not the signed-in member's

    def test_a_dead_session_is_the_anonymous_checkout(self):
        response = self.bound_contact("not-a-session")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertNotIn("member_id", self.token_row(response.json()["token"]).pending_contact)

    def test_an_anonymous_checkout_is_unchanged_end_to_end(self):
        token, body = self.placed()
        order = PackOrder.objects.get()
        self.assertEqual(order.member.membership_type, "member")
        self.assertEqual(order.member.source, "onboarding")
        self.assertEqual(Member.objects.count(), 1)


class TypedContactTests(AffiliateCase):
    def test_typed_contacts_of_an_affiliate_without_the_session_are_refused_with_a_sign_in_message(self):
        member, _ = self.affiliate(mobile=PH_E164, email=PH_EMAIL)
        response = self.contact(full_name=NAME, mobile=PH_MOBILE, email=PH_EMAIL)  # both match: the returning-member path
        self.assertEqual(response.status_code, 409, response.content)
        error = response.json()["error"]
        self.assertEqual(error["code"], "affiliate_sign_in")
        self.assertIn("Sign in", error["message"])
        self.assertFalse(CheckoutToken.objects.exists())
        self.assertFalse(PackOrder.objects.exists())
        member.refresh_from_db()
        self.assertEqual(member.membership_type, "affiliate")

    def test_the_check_marks_both_contacts_the_same_way(self):
        self.affiliate(mobile=PH_E164, email=PH_EMAIL)
        errors = checkout.check_contact(self.site, PH_MOBILE, PH_EMAIL)
        self.assertEqual(set(errors), {"mobile", "email"})

    def test_a_token_that_slipped_in_before_cannot_place_for_an_affiliate(self):
        """A pending contact written with the affiliate's contacts by any other path is refused at placement too."""
        member, raw = self.affiliate()
        token = self.start()  # a fresh buyer
        row = self.token_row(token)
        row.pending_contact = {**row.pending_contact, "mobile": PH_E164, "email": PH_EMAIL}
        row.save(update_fields=["pending_contact"])
        response = self.place(token)
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()["error"]["code"], "affiliate_sign_in")
        self.assertFalse(PackOrder.objects.exists())


class LiveOrderTests(AffiliateCase):
    def test_an_affiliate_with_an_unpaid_pack_order_cannot_start_a_second(self):
        member, raw = self.affiliate()
        token = self.start_bound(raw)
        with self.captureOnCommitCallbacks(execute=True):
            self.place_xendit(token, member_token=raw)  # an unpaid Xendit order: still an affiliate
        response = self.bound_contact(raw)  # a new checkout
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()["error"]["code"], "order_in_progress")
        self.assertEqual(PackOrder.objects.count(), 1)

    def test_two_bound_checkouts_opened_before_either_placed_make_one_order(self):
        member, raw = self.affiliate()
        first, second = self.start_bound(raw), self.start_bound(raw)
        self.assertEqual(self.place_bank(first, raw).status_code, 200)
        response = self.place_bank(second, raw, submit_key="key-2")
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()["error"]["code"], "order_in_progress")
        self.assertEqual(PackOrder.objects.count(), 1)

    def test_a_replay_of_the_same_post_returns_the_first_order(self):
        _, raw = self.affiliate()
        token = self.start_bound(raw)
        first = self.place_bank(token, raw)
        again = self.place_bank(token, raw)
        self.assertEqual(again.json(), {**first.json(), "replay": True})
        self.assertEqual(PackOrder.objects.count(), 1)

    def test_an_expired_xendit_order_does_not_block_a_new_one(self):
        member, raw = self.affiliate()
        token = self.start_bound(raw)
        with self.captureOnCommitCallbacks(execute=True):
            self.place_xendit(token, member_token=raw)
        PackOrder.objects.update(payment_status=C.XENDIT_EXPIRED)
        again = self.bound_contact(raw)
        self.assertEqual(again.status_code, 200, again.content)


class UnaffectedTests(AffiliateCase):
    def test_an_existing_member_or_distributor_order_never_changes_type(self):
        for kind in ("member", "distributor"):
            with self.subTest(kind=kind):
                n = "1" if kind == "member" else "2"
                member, raw = self.affiliate(mobile=f"+63917555999{n}", email=f"{kind}@kept.test")
                Member.objects.filter(pk=member.pk).update(membership_type=kind)
                token, _, order = self.placed_xendit(mobile=f"0917111222{n}", email=f"{kind}@buyer.test")
                with self.captureOnCommitCallbacks(execute=True):
                    self.webhook(order)
                member.refresh_from_db()
                self.assertEqual(member.membership_type, kind)  # a different person paid; this member is untouched
                self.assertNotIn(C.EVENT_AFFILIATE_UPGRADED, [e.kind for e in order.events.all()])

    def test_an_order_of_a_distributor_that_is_approved_stays_a_distributor(self):
        from apps.pack import upgrade
        member, _ = self.affiliate(mobile="+639175558888", email="dist@kept.test")
        Member.objects.filter(pk=member.pk).update(membership_type="distributor")
        _, _, order = self.placed_xendit(mobile="09173334444", email="other@buyer.test")
        PackOrder.objects.filter(pk=order.pk).update(member=member)
        order.refresh_from_db()
        self.assertFalse(upgrade.on_payment_confirmed(order))
        member.refresh_from_db()
        self.assertEqual(member.membership_type, "distributor")


class AffiliateMatchBeforeInUseTests(AffiliateCase):
    def test_an_affiliate_with_a_live_order_still_gets_the_sign_in_message(self):
        member, raw = self.affiliate()
        with self.captureOnCommitCallbacks(execute=True):
            self.place_xendit(self.start_bound(raw), member_token=raw)  # a live, unpaid pack order
        response = self.contact(full_name=NAME, mobile=PH_MOBILE, email=PH_EMAIL)
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()["error"]["code"], "affiliate_sign_in")

    def test_an_email_only_or_mobile_only_match_of_an_affiliate_gets_it_too(self):
        self.affiliate()
        for fields in ({"mobile": "09998887777", "email": PH_EMAIL}, {"mobile": PH_MOBILE, "email": "new@buyer.test"}):
            with self.subTest(fields=fields):
                response = self.contact(full_name=NAME, **fields)
                self.assertEqual(response.status_code, 409, response.content)
                self.assertEqual(response.json()["error"]["code"], "affiliate_sign_in")

    def test_check_marks_both_fields_for_an_affiliate_with_a_live_order(self):
        member, raw = self.affiliate()
        with self.captureOnCommitCallbacks(execute=True):
            self.place_xendit(self.start_bound(raw), member_token=raw)
        errors = checkout.check_contact(self.site, PH_MOBILE, PH_EMAIL)
        self.assertEqual(set(errors), {"mobile", "email"})
        self.assertEqual(errors["mobile"], [C.MSG_AFFILIATE_SIGN_IN])

    def test_a_non_affiliate_with_a_live_order_keeps_contact_in_use(self):
        self.placed()
        response = self.contact()
        self.assertEqual(response.json()["error"]["code"], "contact_in_use")
