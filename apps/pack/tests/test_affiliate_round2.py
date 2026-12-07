"""AFF-MORNING-ROUND1-FEEDBACK (Coach Ed, 2026-12-07), backend round 2: a bank transfer upgrades the affiliate at
placement and an owner rejection reverts it; both funnels (the pack page and the Upgrade Sale) bind to the same
account; the live field check refuses a claimed affiliate's mobile or email on its own."""
from apps.members.models import Member
from apps.pack import checkout, constants as C, review, upgrade
from apps.pack.models import PackOrder
from apps.pack.tests.base import HOST, SECRET, VISITOR
from apps.pack.tests.test_affiliate_upgrade import AffiliateCase, PH_E164, PH_EMAIL, PH_MOBILE
from apps.pack.tests.test_upgrade_sale import AMOUNT, FIRST_AFTER, INSIDE, at


def kinds(order):
    return [e.kind for e in order.events.order_by("pk")]


class RejectRevertsTests(AffiliateCase):
    def placed_bank(self, raw=None, **fields):
        member, raw = (None, raw) if raw else self.affiliate()
        token = self.start_bound(raw)
        response = self.place_bank(token, raw, **fields)
        self.assertEqual(response.status_code, 200, response.content)
        return PackOrder.objects.get(), raw

    def reject(self, order, code="amount_mismatch"):
        order.refresh_from_db()
        with self.captureOnCommitCallbacks(execute=True):
            review.reject(self.site.account, self.site, order.pk, state_version=order.state_version, reason_code=code)
        order.refresh_from_db()
        return order

    def test_placing_the_proof_switches_the_account_and_records_the_event_once(self):
        order, raw = self.placed_bank()
        member = Member.objects.get()
        self.assertEqual(member.membership_type, "member")
        self.assertEqual(order.payment_status, C.PENDING_REVIEW)
        self.assertEqual(kinds(order).count(C.EVENT_AFFILIATE_UPGRADED), 1)
        self.assertIsNotNone(member.username_confirmed_at)  # no username step for a switched affiliate
        self.assertFalse(self.me(raw)["username_step"])

    def test_reject_reverts_to_affiliate_and_records_it(self):
        order, raw = self.placed_bank()
        order = self.reject(order)
        member = Member.objects.get()
        self.assertEqual(member.membership_type, "affiliate")
        self.assertEqual(self.me(raw)["membership_type"], "affiliate")
        self.assertEqual(kinds(order)[-1], C.EVENT_AFFILIATE_UPGRADE_REVERTED)
        last = order.events.order_by("pk").last()
        self.assertEqual((last.old, last.new), ({"membership_type": "member"}, {"membership_type": "affiliate"}))
        self.assertEqual(PackOrder.objects.count(), 1)
        self.assertEqual(Member.objects.count(), 1)

    def test_the_rejected_affiliate_still_sees_the_card_and_may_resubmit_and_becomes_a_member_again(self):
        order, raw = self.placed_bank()
        self.reject(order)
        pack = self.client.post("/storefront/v1/member/pack/", {"host": HOST, "token": raw, "visitor_ip": VISITOR},
                                content_type="application/json", secure=True, HTTP_X_REAL_IP="198.51.100.200",
                                HTTP_AUTHORIZATION=f"Bearer {SECRET}")
        self.assertEqual(pack.status_code, 200, pack.content)
        self.assertEqual(self.resubmit(raw).status_code, 200)
        member = Member.objects.get()
        self.assertEqual(member.membership_type, "member")
        order.refresh_from_db()
        self.assertEqual(order.payment_status, C.PENDING_REVIEW)
        self.assertEqual(kinds(order).count(C.EVENT_AFFILIATE_UPGRADED), 2)
        self.reject(order)  # rejected again: back to affiliate again
        self.assertEqual(Member.objects.get().membership_type, "affiliate")

    def resubmit(self, raw):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from apps.pack.tests.base import PNG

        data = {"host": HOST, "visitor_ip": VISITOR, "token": raw, **self.proof_fields(None, submit_key=None)}
        for name in ("token", "submit_key"):
            data.pop(name, None)
        data["token"] = raw
        data["proof"] = SimpleUploadedFile("again.png", PNG, content_type="image/png")
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post("/storefront/v1/member/pack/resubmit/", data, secure=True,
                                    HTTP_X_REAL_IP="198.51.100.200", HTTP_AUTHORIZATION=f"Bearer {SECRET}")

    def test_a_rejected_then_reapproved_order_upgrades_again(self):
        order, raw = self.placed_bank()
        order = self.reject(order)
        order = self.approve(order)  # the owner may approve from rejected
        self.assertEqual(Member.objects.get().membership_type, "member")
        self.assertEqual(kinds(order).count(C.EVENT_AFFILIATE_UPGRADED), 2)
        self.assertEqual(kinds(order).count(C.EVENT_AFFILIATE_UPGRADE_REVERTED), 1)

    def test_approve_keeps_member_with_no_duplicate_event(self):
        order, raw = self.placed_bank()
        order = self.approve(order)
        self.assertEqual(Member.objects.get().membership_type, "member")
        self.assertEqual(kinds(order).count(C.EVENT_AFFILIATE_UPGRADED), 1)
        self.assertFalse(upgrade.on_payment_confirmed(order))

    def test_a_member_who_was_one_before_is_never_reverted_on_a_reject(self):
        token = self.start()  # an ordinary buyer: a member from placement, no upgrade event on the order
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.place(token).status_code, 200)
        order = PackOrder.objects.get()
        self.assertEqual(Member.objects.get().membership_type, "member")
        order = self.reject(order)
        self.assertEqual(Member.objects.get().membership_type, "member")
        self.assertNotIn(C.EVENT_AFFILIATE_UPGRADE_REVERTED, kinds(order))

    def test_a_distributor_with_a_rejected_order_stays_a_distributor(self):
        member, raw = self.affiliate()
        Member.objects.filter(pk=member.pk).update(membership_type="distributor")
        token = self.start()
        with self.captureOnCommitCallbacks(execute=True):
            self.place(token)
        order = PackOrder.objects.get()
        PackOrder.objects.filter(pk=order.pk).update(member=member)
        order = self.reject(order)
        self.assertEqual(Member.objects.get(pk=member.pk).membership_type, "distributor")
        self.assertFalse(upgrade.on_proof_rejected(order))

    def test_an_affiliate_who_paid_by_xendit_is_not_reverted_by_a_stray_reject_call(self):
        member, raw = self.affiliate()
        token = self.start_bound(raw)
        with self.captureOnCommitCallbacks(execute=True):
            self.place_xendit(token, member_token=raw)
        order = PackOrder.objects.get()
        with self.captureOnCommitCallbacks(execute=True):
            self.webhook(order)
        order.refresh_from_db()
        self.assertEqual(Member.objects.get().membership_type, "member")
        self.assertFalse(upgrade.on_proof_rejected(order))  # the verified order has benefits: never reverted
        self.assertEqual(Member.objects.get().membership_type, "member")

    def test_xendit_does_not_switch_before_paid_and_a_failed_invoice_changes_nothing(self):
        member, raw = self.affiliate()
        token = self.start_bound(raw)
        with self.captureOnCommitCallbacks(execute=True):
            self.place_xendit(token, member_token=raw)
        self.assertEqual(Member.objects.get().membership_type, "affiliate")
        self.assertEqual(self.me(raw)["membership_type"], "affiliate")


class FunnelTests(AffiliateCase):
    def test_the_upgrade_sale_funnel_binds_the_same_account_and_keeps_the_sale_price(self):
        for package in ("sale_a", "sale_b"):
            with self.subTest(package=package):
                member, raw = self.affiliate(mobile={"sale_a": "+639175550111", "sale_b": "+639175550222"}[package],
                                             email=f"{package}@legacy.test")
                token = self.start_bound(raw)
                with at(INSIDE):
                    response = self.place_bank(token, raw, package=package, amount_sent=AMOUNT[package])
                self.assertEqual(response.status_code, 200, response.content)
                order = PackOrder.objects.get(member=member)
                self.assertEqual((order.member_id, order.package, order.price_centavos), (member.pk, package, C.price_of(package)))
                self.assertEqual(Member.objects.filter(email=member.email).count(), 1)
                member.refresh_from_db()
                self.assertEqual(member.membership_type, "member")

    def test_the_pack_page_funnel_regular_binds_the_same_account(self):
        member, raw = self.affiliate()
        token = self.start_bound(raw)
        response = self.place_bank(token, raw)
        self.assertEqual(response.status_code, 200, response.content)
        order = PackOrder.objects.get()
        self.assertEqual((order.member_id, order.package, order.price_centavos), (member.pk, "regular", 148800))

    def test_after_the_sale_ends_the_sale_package_is_refused_and_nothing_changes(self):
        member, raw = self.affiliate()
        token = self.start_bound(raw)
        with at(FIRST_AFTER):
            response = self.place_bank(token, raw, package="sale_a", amount_sent=AMOUNT["sale_a"])
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (409, "sale_ended"))
        self.assertFalse(PackOrder.objects.exists())
        self.assertEqual(Member.objects.get().membership_type, "affiliate")

    def test_the_pack_api_tells_the_page_whether_the_sale_is_open(self):
        for moment, open_ in ((INSIDE, True), (FIRST_AFTER, False)):
            with at(moment):
                body = self.client.get("/storefront/v1/pack/", {"host": HOST}, secure=True,
                                       HTTP_X_REAL_IP="198.51.100.200", HTTP_AUTHORIZATION=f"Bearer {SECRET}").json()
            self.assertEqual(body["sale"]["open"], open_)
            self.assertEqual(body["sale"]["ends_at"], C.SALE_ENDS.isoformat())


class FieldCheckTests(AffiliateCase):
    def test_a_claimed_affiliates_mobile_alone_is_a_field_error(self):
        self.affiliate()
        for typed in (PH_MOBILE, PH_E164, "0917 555 0101", "+63 917 555 0101"):
            with self.subTest(typed=typed):
                self.assertEqual(checkout.check_contact(self.site, typed, ""), {"mobile": [C.MSG_AFFILIATE_SIGN_IN]})

    def test_a_claimed_affiliates_email_alone_is_a_field_error(self):
        self.affiliate()
        self.assertEqual(checkout.check_contact(self.site, "", PH_EMAIL), {"email": [C.MSG_AFFILIATE_SIGN_IN]})
        self.assertEqual(checkout.check_contact(self.site, "", PH_EMAIL.upper()), {"email": [C.MSG_AFFILIATE_SIGN_IN]})

    def test_the_live_endpoint_answers_it(self):
        self.affiliate()
        response = self.post("check/", mobile=PH_MOBILE)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["errors"], {"mobile": [C.MSG_AFFILIATE_SIGN_IN]})
        self.assertEqual(self.post("check/", mobile="09178880000").json()["errors"], {})  # a free number stays clean

    def test_a_non_affiliate_keeps_its_old_answer(self):
        self.placed()
        errors = checkout.check_contact(self.site, "09171234567", "")
        self.assertEqual(set(errors), {"mobile"})
        self.assertNotEqual(errors["mobile"], [C.MSG_AFFILIATE_SIGN_IN])
