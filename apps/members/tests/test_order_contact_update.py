"""ORDERS-LOCAL-FEEDBACK-5 (Coach Ed, 2026-12-06): the store side sets the order member's email and mobile so the
new member can sign in. Owner (dash and owner-app routes), and the distributor or referring member the order is
credited to (sales route)."""
import re

from django.core import mail
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from apps.members import contacts, hooks, recovery, sessions
from apps.members.models import Member, MemberContactAudit, MemberSecurityHold
from apps.members.tests.test_owner_orders import HOST, SECRET, OwnerOrdersCase
from apps.members.tests.test_owner_routes import new_member
from apps.pack import access, constants as PC
from apps.pack.models import PackOrder
from apps.pack.tests.owner_base import make_order
from apps.pack.tests.test_onboarding import ADDRESS, DETAILS
from apps.pack.tests.test_onboarding_link import unfinished_order
from apps.sante.tests.agreement_helpers import make_master, make_operator, published

SALES = "/storefront/v1/member/sales/"
OVERSEAS, OVERSEAS_2 = "+14155550123", "+14155550124"  # made-up (555-01xx)
NOT_FOUND = {"error": {"code": "not_found", "message": "Not found."}}


@override_settings(PACK_ENABLED=True, PACK_SHIPPING_ENABLED=True, MEMBERS_ENABLED=True, STOREFRONT_ENABLED=True,
                   STOREFRONT_SERVER_SECRET=SECRET)
class OrderContactUpdateTests(OwnerOrdersCase):
    def setUp(self):
        super().setUp()
        self.order, _ = make_order(self.site, status=PC.VERIFIED)
        self.member = self.order.member
        Member.objects.filter(pk=self.member.pk).update(email_state="verified", mobile_state="verified")
        self.member.refresh_from_db()
        self.old_email, self.old_mobile = self.member.email, self.member.mobile
        mail.outbox.clear()

    def dash_contact(self, order=None, **body):
        return self.post(f"/v1/sites/{self.site_id}/pack/orders/{(order or self.order).public_id}/contact/", body)

    def app(self, order=None, token=None, **body):
        return self.o(f"pack/orders/{(order or self.order).public_id}/contact/", token=token, **body)

    def sales(self, order=None, token=None, **body):
        order = order or self.order
        data = {"host": HOST, "token": token or self.buyer_token, **body}
        return self.client.post(f"{SALES}{order.public_id}/contact/", data, content_type="application/json",
                                secure=True, HTTP_AUTHORIZATION=f"Bearer {SECRET}", HTTP_X_REAL_IP="198.51.100.200")

    def credit(self, member, order=None):
        PackOrder.objects.filter(pk=(order or self.order).pk).update(referred_by=member)

    def err(self, response, status, code):
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (status, code), response.content)
        return response.json()["error"]

    def assert_saved(self, response, actor_type, actor_label, **new):
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.member.refresh_from_db()
        self.assertEqual(set(body), {"email", "mobile", "email_state", "mobile_state", "saved_message"})
        self.assertEqual((body["email"], body["mobile"]), (self.member.email, self.member.mobile))
        self.assertIn("24-hour security hold", body["saved_message"])
        for field, value in new.items():
            self.assertEqual((getattr(self.member, field), getattr(self.member, f"{field}_state"),
                              getattr(self.member, f"{field}_verified_at")), (value, "pending", None))
        audits = MemberContactAudit.objects.filter(member=self.member)
        self.assertEqual(sorted(audits.values_list("field", flat=True)), sorted(new))
        for audit in audits:
            self.assertEqual((audit.kind, audit.actor_type, audit.actor_label), ("subscriber_recovery", actor_type, actor_label))
            self.assertIsNone(audit.recovery_check)
        self.assertEqual(MemberSecurityHold.objects.filter(member=self.member, kind="recovery").count(), 1)
        return body

    def test_owner_on_the_dash_route(self):
        session, _ = sessions.create_session(self.site, self.member)
        res = self.dash_contact(new_email="New@Buyer.test", new_mobile="09181112222")
        body = self.assert_saved(res, "subscriber", self.site.account.email, email="new@buyer.test", mobile="+639181112222")
        self.assertEqual((body["email_state"], body["mobile_state"]), ("pending", "pending"))
        session.refresh_from_db()
        self.assertEqual(session.revoke_reason, "recovery")
        notice = mail.outbox[-1]  # the prior verified email is told
        self.assertEqual(notice.to, [self.old_email])
        self.assertNotIn("new@buyer.test", notice.body)

    def test_owner_on_the_app_route_with_the_owner_label(self):
        res = self.app(new_email="app@buyer.test")
        self.assert_saved(res, "subscriber", "Olive Owner (Santé Dashboard)", email="app@buyer.test")
        self.member.refresh_from_db()
        self.assertEqual(self.member.mobile, self.old_mobile)

    def test_distributor_credited_and_referring_member_credited(self):
        referrer = new_member(self.site, name="Rey Referrer")
        for who, token in ((self.buyer, self.buyer_token), (referrer, sessions.create_session(self.site, referrer)[1])):
            with self.subTest(who=who.full_name):
                order, _ = make_order(self.site, status=PC.VERIFIED)
                self.credit(who, order)
                m = order.member
                res = self.sales(order, token, new_email=f"{who.pk}@buyer.test")
                self.assertEqual(res.status_code, 200, res.content)
                m.refresh_from_db()
                self.assertEqual((m.email, m.email_state), (f"{who.pk}@buyer.test", "pending"))
                audit = MemberContactAudit.objects.get(member=m)
                self.assertEqual((audit.actor_type, audit.actor_ref, audit.actor_label),
                                 ("member", who.pk, contacts.mask("mobile", who.mobile)))

    def test_a_referrer_set_email_is_never_confirmed_through_the_emailed_link(self):
        """z8uq9n2jbu: the link opens the address and details steps, and proves nothing about the email."""
        operator = make_operator()
        make_master(operator)
        version = published(operator)
        referrer = new_member(self.site, name="Rey Referrer")
        order = unfinished_order(self.site)
        self.credit(referrer, order)
        buyer = order.member
        cache.clear()
        typed = "rey.other@buyer.test"
        set_email = self.sales(order, sessions.create_session(self.site, referrer)[1], new_email=typed)
        self.assertEqual(set_email.status_code, 200, set_email.content)
        sent = self.post(f"/v1/sites/{self.site_id}/pack/orders/{order.public_id}/onboarding-link/", {})
        self.assertEqual((sent.status_code, sent.json()["sent_to"]), (200, typed), sent.content)

        def funnel(path, **fields):
            return self.client.post(
                "/storefront/v1/" + path, {"host": HOST, "visitor_ip": "203.0.113.50", **fields},
                content_type="application/json", secure=True, HTTP_AUTHORIZATION=f"Bearer {SECRET}",
                HTTP_X_REAL_IP="198.51.100.200")

        redeemed = funnel("access/redeem/", link=access.signed_id(access.open_link(buyer))).json()
        self.assertTrue(redeemed["redeemed"])
        token = redeemed["token"]

        mails = len(mail.outbox)
        send = funnel("onboarding/email/send/", token=token)
        code = re.search(r"code is (\d{6})", mail.outbox[-1].body) if len(mail.outbox) > mails else None
        verify = funnel("onboarding/email/verify/", token=token, code=code[1] if code else "123456")
        buyer.refresh_from_db()
        self.assertEqual((buyer.email, buyer.email_state), (typed, "pending"))
        self.assertIsNone(buyer.email_verified_at)
        self.assertEqual((send.status_code, verify.status_code), (404, 404))
        self.assertEqual(len(mail.outbox), mails)

        # the link still does its job after the referrer's correction
        self.assertEqual(funnel("onboarding/state/", token=token).json()["step"], "address")
        self.assertEqual(funnel("onboarding/address/", token=token, **ADDRESS).json()["step"], "details")
        done = funnel("onboarding/details/", token=token, agreement_version_id=str(version.pk), **DETAILS)
        self.assertEqual((done.status_code, done.json()["step"]), (200, "done"), done.content)
        buyer.refresh_from_db()
        self.assertEqual(buyer.email_state, "pending")

    def test_not_credited_or_not_theirs_is_the_plain_404(self):
        res = self.sales()  # the order is credited to nobody
        self.assertEqual((res.status_code, res.json()), (404, NOT_FOUND))
        self.credit(self.owner)
        res = self.sales(new_email="x@buyer.test")  # credited to someone else
        self.assertEqual((res.status_code, res.json()), (404, NOT_FOUND))
        self.assertIn(self.sales(order=self.order, new_email="x@buyer.test", token="garbage").status_code, (401, 404))
        # a non-owner member on the owner-app route, and a stranger's order id
        self.credit(self.buyer)
        self.assertEqual(self.app(token=self.buyer_token, new_email="x@buyer.test").status_code, 404)
        self.assertEqual(self.o("pack/orders/pko_missing/contact/", new_email="x@buyer.test").status_code, 404)
        self.member.refresh_from_db()
        self.assertEqual(self.member.email, self.old_email)
        self.assertFalse(MemberContactAudit.objects.exists())

    def test_another_sites_order_is_404_on_every_surface(self):
        ben_site, ben_order, *_ = self.ben()
        self.assertEqual(self.dash_contact(ben_order, new_email="x@buyer.test").status_code, 404)
        self.assertEqual(self.app(ben_order, new_email="x@buyer.test").status_code, 404)
        PackOrder.objects.filter(pk=ben_order.pk).update(referred_by=self.buyer)
        self.assertEqual(self.sales(ben_order, new_email="x@buyer.test").status_code, 404)

    def test_an_order_with_no_member_is_404(self):
        PackOrder.objects.filter(pk=self.order.pk).update(
            member=None, payment_method=PC.XENDIT, xendit_external_id="ext-1", payment_status=PC.VERIFIED)
        self.assertEqual(self.dash_contact(new_email="x@buyer.test").status_code, 404)

    def test_nothing_to_change_and_invalid_and_same_contact_are_422_with_fields(self):
        self.err(self.dash_contact(), 422, "nothing_to_change")
        self.err(self.dash_contact(new_email="  ", new_mobile=""), 422, "nothing_to_change")
        error = self.err(self.dash_contact(new_email="not-an-email"), 422, "invalid_request")
        self.assertIn("new_email", error["fields"])
        error = self.err(self.dash_contact(new_mobile="123"), 422, "invalid_request")
        self.assertIn("new_mobile", error["fields"])
        error = self.err(self.dash_contact(new_email=self.old_email.upper()), 422, "same_contact")
        self.assertIn("new_email", error["fields"])
        error = self.err(self.app(new_mobile=self.old_mobile.replace("+63", "0")), 422, "same_contact")
        self.assertIn("new_mobile", error["fields"])
        self.assertFalse(MemberContactAudit.objects.exists())
        self.assertFalse(MemberSecurityHold.objects.exists())

    def test_a_contact_in_use_is_refused_with_its_field(self):
        taken = new_member(self.site, email="taken@buyer.test", mobile="+639179990000")
        error = self.err(self.dash_contact(new_email="taken@buyer.test"), 409, "contact_in_use")
        self.assertIn("new_email", error["fields"])
        error = self.err(self.app(new_mobile=taken.mobile), 409, "contact_in_use")
        self.assertIn("new_mobile", error["fields"])
        self.member.refresh_from_db()
        self.assertEqual((self.member.email, self.member.mobile), (self.old_email, self.old_mobile))
        self.assertFalse(MemberContactAudit.objects.exists())

    def test_a_closed_member_is_409(self):
        from apps.members.retention import _placeholder_mobile
        Member.objects.filter(pk=self.member.pk).update(mobile=_placeholder_mobile(self.member))
        self.err(self.dash_contact(new_email="x@buyer.test"), 409, "member_closed")
        self.credit(self.buyer)
        self.err(self.sales(new_email="x@buyer.test"), 409, "member_closed")

    def test_unknown_body_key_is_refused(self):
        self.assertEqual(self.dash_contact(new_email="x@buyer.test", extra="1").status_code, 400)
        self.assertEqual(self.app(new_email="x@buyer.test", extra="1").status_code, 400)

    def test_the_update_limit_is_per_actor(self):
        old = recovery.UPDATE_LIMIT
        recovery.UPDATE_LIMIT = ("members-contact-update", 1, 86400)
        self.addCleanup(setattr, recovery, "UPDATE_LIMIT", old)
        cache.clear()
        self.assertEqual(self.dash_contact(new_email="a@buyer.test").status_code, 200)
        self.err(self.dash_contact(new_email="b@buyer.test"), 429, "rate_limited")

    def test_a_blank_field_keeps_the_existing_value(self):
        self.assert_saved(self.dash_contact(new_mobile="09171234567", new_email=""), "subscriber", "ana@example.test",
                          mobile="+639171234567")
        self.assertEqual(self.member.email, self.old_email)

    def test_a_blank_mobile_keeps_the_existing_mobile(self):
        self.assert_saved(self.dash_contact(new_email="only@buyer.test", new_mobile="  "), "subscriber", "ana@example.test",
                          email="only@buyer.test")
        self.assertEqual(self.member.mobile, self.old_mobile)

    def test_failed_attempts_do_not_use_up_the_limit(self):
        cache.clear()
        for _ in range(21):
            self.err(self.dash_contact(), 422, "nothing_to_change")
            self.err(self.dash_contact(new_email="not-an-email"), 422, "invalid_request")
        self.assertEqual(self.dash_contact(new_email="fine@buyer.test").status_code, 200)

    def test_twenty_successes_then_the_next_is_429(self):
        cache.clear()
        for i in range(20):
            self.assertEqual(self.dash_contact(new_email=f"ok{i}@buyer.test").status_code, 200)
        self.err(self.dash_contact(new_email="late@buyer.test"), 429, "rate_limited")

    def test_the_order_detail_carries_the_members_full_email_on_all_three_surfaces(self):
        self.credit(self.buyer)
        for detail in (self.get(f"/v1/sites/{self.site_id}/pack/orders/{self.order.public_id}/").json(),
                       self.o(f"pack/orders/{self.order.public_id}/").json()):
            self.assertEqual(detail["member_contact"], {
                "name": self.member.full_name, "email": self.old_email, "mobile": self.old_mobile,
                "email_state": "verified", "mobile_state": "verified", "has_signed_in": False, "can_update": True})
        data = {"host": HOST, "token": self.buyer_token}
        res = self.client.post(f"{SALES}{self.order.public_id}/", data, content_type="application/json", secure=True,
                               HTTP_AUTHORIZATION=f"Bearer {SECRET}", HTTP_X_REAL_IP="198.51.100.200")
        member = res.json()["member"]
        self.assertEqual((member["email"], member["mobile"], member["email_state"], member["mobile_state"]),
                         (self.old_email, self.old_mobile, "verified", "verified"))
        self.dash_contact(new_email="after@buyer.test")
        after = self.get(f"/v1/sites/{self.site_id}/pack/orders/{self.order.public_id}/").json()["member_contact"]
        self.assertEqual((after["email"], after["email_state"]), ("after@buyer.test", "pending"))


@override_settings(PACK_ENABLED=True, PACK_SHIPPING_ENABLED=True, MEMBERS_ENABLED=True, STOREFRONT_ENABLED=True,
                   STOREFRONT_SERVER_SECRET=SECRET)
class ContactUpdateClosedOnceShippedTests(OwnerOrdersCase):
    """ORDERS-LOCAL-FEEDBACK-6 rule 5: no contact update once the order is shipped, delivered or returned."""

    dash_contact, app, sales, credit, err = (OrderContactUpdateTests.dash_contact, OrderContactUpdateTests.app,
                                             OrderContactUpdateTests.sales, OrderContactUpdateTests.credit,
                                             OrderContactUpdateTests.err)

    def setUp(self):
        super().setUp()
        self.order, _ = make_order(self.site, status=PC.VERIFIED)

    def make(self, state):
        from django.utils import timezone
        order, _ = make_order(self.site, status=PC.VERIFIED, shipped=state != "ready", delivered=state == "delivered")
        if state == "returned":
            PackOrder.objects.filter(pk=order.pk).update(returned_at=timezone.now())
        self.credit(self.buyer, order)
        return order

    def test_refused_on_every_surface_for_shipped_delivered_and_returned(self):
        for state in ("shipped", "delivered", "returned"):
            order = self.make(state)
            m = order.member
            old = (m.email, m.mobile)
            with self.subTest(state=state):
                for res in (self.dash_contact(order, new_email="late@buyer.test"),
                            self.app(order, new_email="late@buyer.test"),
                            self.sales(order, new_email="late@buyer.test")):
                    error = self.err(res, 409, "order_shipped")
                    self.assertEqual(error["message"],
                                     "This order has shipped, so the buyer's details can no longer be updated.")
                m.refresh_from_db()
                self.assertEqual((m.email, m.mobile), old)
        self.assertFalse(MemberContactAudit.objects.exists())

    def test_allowed_before_shipping_and_the_flag_says_so(self):
        order = self.make("ready")
        detail = self.get(f"/v1/sites/{self.site_id}/pack/orders/{order.public_id}/").json()
        self.assertIs(detail["contact_update_allowed"], True)
        self.assertIs(detail["member_contact"]["can_update"], True)
        self.assertEqual(self.dash_contact(order, new_email="ok@buyer.test").status_code, 200)

    def test_the_flag_is_false_in_the_owner_and_member_details_once_shipped(self):
        for state, flag in (("ready", True), ("shipped", False), ("delivered", False), ("returned", False)):
            order = self.make(state)
            with self.subTest(state=state):
                dash = self.get(f"/v1/sites/{self.site_id}/pack/orders/{order.public_id}/").json()
                app = self.o(f"pack/orders/{order.public_id}/").json()
                for d in (dash, app):
                    self.assertIs(d["contact_update_allowed"], flag)
                    self.assertIs(d["member_contact"]["can_update"], flag)
                data = {"host": HOST, "token": self.buyer_token}
                sales = self.client.post(f"{SALES}{order.public_id}/", data, content_type="application/json", secure=True,
                                         HTTP_AUTHORIZATION=f"Bearer {SECRET}", HTTP_X_REAL_IP="198.51.100.200").json()
                self.assertIs(sales["contact_update_allowed"], flag)

    # --- ORDERS-OPEN-ANSWERS (4), Coach Ed 2026-12-06: the referrer updates only a member who never signed in ---
    def mark_signed_in(self, member):
        Member.objects.filter(pk=member.pk).update(first_signed_in_at=timezone.now())

    def sales_detail(self, order):
        data = {"host": HOST, "token": self.buyer_token}
        return self.client.post(f"{SALES}{order.public_id}/", data, content_type="application/json", secure=True,
                                HTTP_AUTHORIZATION=f"Bearer {SECRET}", HTTP_X_REAL_IP="198.51.100.200").json()

    def test_referrer_is_refused_for_a_signed_in_member_with_no_change_and_no_tally(self):
        order = self.make("ready")
        m = order.member
        self.mark_signed_in(m)
        old = (m.email, m.mobile)
        old_limit = recovery.UPDATE_LIMIT
        recovery.UPDATE_LIMIT = ("members-contact-update", 1, 86400)
        self.addCleanup(setattr, recovery, "UPDATE_LIMIT", old_limit)
        cache.clear()
        for _ in range(3):  # a refused attempt is never counted, so it never turns into a 429
            self.err(self.sales(order, new_email="late@buyer.test"), 409, "member_signed_in")
        m.refresh_from_db()
        self.assertEqual((m.email, m.mobile), old)
        self.assertFalse(MemberContactAudit.objects.exists())
        other = self.make("ready")  # the one allowed update of this actor is still unspent
        self.assertEqual(self.sales(other, new_email="ok@buyer.test").status_code, 200)

    def test_referrer_flag_is_false_for_a_signed_in_member_and_true_for_a_never_signed_in_one(self):
        order = self.make("ready")
        self.assertIs(self.sales_detail(order)["contact_update_allowed"], True)
        self.mark_signed_in(order.member)
        self.assertIs(self.sales_detail(order)["contact_update_allowed"], False)

    def test_owner_may_still_update_a_signed_in_member(self):
        order = self.make("ready")
        self.mark_signed_in(order.member)
        for res in (self.dash_contact(order, new_email="own1@buyer.test"), self.app(order, new_email="own2@buyer.test")):
            self.assertEqual(res.status_code, 200, res.content)
        detail = self.get(f"/v1/sites/{self.site_id}/pack/orders/{order.public_id}/").json()
        self.assertIs(detail["contact_update_allowed"], True)


@override_settings(PACK_ENABLED=True, PACK_SHIPPING_ENABLED=True, MEMBERS_ENABLED=True, STOREFRONT_ENABLED=True,
                   STOREFRONT_SERVER_SECRET=SECRET)
class OverseasOrderContactTests(OwnerOrdersCase):
    """ORDER-CONTACT-COUNTRY (Coach Ed, 2026-12-31): the order popup also takes an overseas mobile (E.164)."""

    dash_contact, app, sales, credit, err, assert_saved = (
        OrderContactUpdateTests.dash_contact, OrderContactUpdateTests.app, OrderContactUpdateTests.sales,
        OrderContactUpdateTests.credit, OrderContactUpdateTests.err, OrderContactUpdateTests.assert_saved)

    def setUp(self):
        super().setUp()
        self.order, _ = make_order(self.site, status=PC.VERIFIED)
        self.member = self.order.member
        Member.objects.filter(pk=self.member.pk).update(email_state="verified", mobile_state="verified")
        self.member.refresh_from_db()
        self.old_email, self.old_mobile = self.member.email, self.member.mobile
        mail.outbox.clear()

    def routes(self):
        self.credit(self.buyer)  # for the sales route
        return (("dash", self.dash_contact), ("app", self.app), ("sales", self.sales))

    def assert_nothing_saved(self):
        self.member.refresh_from_db()
        self.assertEqual((self.member.email, self.member.mobile), (self.old_email, self.old_mobile))
        self.assertFalse(MemberContactAudit.objects.exists())
        self.assertFalse(MemberSecurityHold.objects.exists())

    def test_an_overseas_mobile_is_saved_as_e164_and_pending_on_all_three_routes(self):
        self.credit(self.buyer)
        for route, typed, stored in (("dash_contact", "+1 (415) 555-0123", OVERSEAS),
                                     ("app", "001 415 555 0124", OVERSEAS_2),
                                     ("sales", "+14155550125", "+14155550125")):
            with self.subTest(route=route):
                order, _ = make_order(self.site, status=PC.VERIFIED)
                self.credit(self.buyer, order)
                res = getattr(self, route)(order, new_mobile=typed)
                self.assertEqual(res.status_code, 200, res.content)
                m = order.member
                m.refresh_from_db()
                self.assertEqual((m.mobile, m.mobile_state, m.mobile_verified_at), (stored, "pending", None))
                self.assertEqual(res.json()["mobile"], stored)

    def test_the_hold_notice_audit_and_session_ending_apply_to_an_overseas_save(self):
        session, _ = sessions.create_session(self.site, self.member)
        res = self.dash_contact(new_mobile=OVERSEAS)
        self.assert_saved(res, "subscriber", self.site.account.email, mobile=OVERSEAS)
        session.refresh_from_db()
        self.assertEqual(session.revoke_reason, "recovery")
        self.assertEqual(mail.outbox[-1].to, [self.old_email])
        self.assertNotIn(OVERSEAS, mail.outbox[-1].body)

    def test_the_daily_limit_counts_overseas_saves(self):
        cache.clear()
        for i in range(20):
            self.assertEqual(self.dash_contact(new_mobile=f"+141555501{i:02d}").status_code, 200)
        self.err(self.dash_contact(new_mobile=OVERSEAS), 429, "rate_limited")

    def test_philippine_forms_are_stored_as_before_on_all_three_routes(self):
        for route, send in self.routes():
            for i, typed in enumerate(("0918 111 2220", "9181112221", "639181112222", "+63 (918) 111-2223",
                                       "0063 918 111 2224")):
                with self.subTest(route=route, typed=typed):
                    Member.objects.filter(pk=self.member.pk).update(mobile=self.old_mobile)
                    cache.clear()
                    res = send(new_mobile=typed)
                    if typed.startswith("0063"):  # never a Philippine input form, before or now
                        error = self.err(res, 422, "invalid_request")
                        self.assertIn("new_mobile", error["fields"])
                        continue
                    self.assertEqual(res.status_code, 200, res.content)
                    self.assertEqual(res.json()["mobile"], f"+63918111222{i}")

    def test_an_invalid_overseas_or_philippine_number_is_422_and_saves_nothing(self):
        for route, send in self.routes():
            for typed in ("+1 415", "+0123456789", "+1234567890123456", "14155550123", "+63 2 8123 4567",
                          "+63 817 111 2222"):
                with self.subTest(route=route, typed=typed):
                    error = self.err(send(new_mobile=typed), 422, "invalid_request")
                    self.assertIn("new_mobile", error["fields"])
        self.assert_nothing_saved()

    def test_an_overseas_number_held_by_another_member_is_refused(self):
        new_member(self.site, email="abroad@buyer.test", mobile=OVERSEAS)
        for route, send in self.routes():
            with self.subTest(route=route):
                error = self.err(send(new_mobile=OVERSEAS), 409, "contact_in_use")
                self.assertIn("new_mobile", error["fields"])
        self.assert_nothing_saved()

    def test_a_signed_in_member_is_still_refused_on_the_sales_route(self):
        self.credit(self.buyer)
        Member.objects.filter(pk=self.member.pk).update(first_signed_in_at=timezone.now())
        self.err(self.sales(new_mobile=OVERSEAS), 409, "member_signed_in")
        self.assert_nothing_saved()

    # --- what such a member then gets at sign-in (the real member route) ---
    def sign_in_after(self, **saved):
        texts = []
        hooks.register_sms_transport(available=lambda: True, precheck=None,
                                     deliver_code=lambda ch, code, category: texts.append(ch.target) or "queued")
        self.addCleanup(hooks._sms_transport.clear)
        self.assertEqual(self.dash_contact(**saved).status_code, 200)
        mail.outbox.clear()  # the change notice
        data = {"host": HOST, "binding": "browser-binding-0123456789abcdef", "contact": saved["new_mobile"],
                "visitor_ip": "203.0.113.50"}
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post("/storefront/v1/member/signin/request/", data, content_type="application/json",
                                   secure=True, HTTP_AUTHORIZATION=f"Bearer {SECRET}", HTTP_X_REAL_IP="198.51.100.200")
        self.assertEqual(res.status_code, 200, res.content)
        return res.json(), texts

    # OVERSEAS-POPUP-EMAIL-CODE (z8uq9n2e0a) replaced "no_email" for an email typed here; the rest is in
    # test_popup_email_signin.py.
    def test_never_signed_in_with_an_overseas_mobile_and_a_typed_email_is_sent_the_code_by_email(self):
        body, texts = self.sign_in_after(new_mobile=OVERSEAS, new_email="abroad@buyer.test")
        self.assertEqual((body["next"], texts, [m.to for m in mail.outbox]),
                         ("code_sent", [], [["abroad@buyer.test"]]))

    def test_signed_in_before_with_an_overseas_mobile_and_a_typed_email_is_sent_the_code_by_email(self):
        Member.objects.filter(pk=self.member.pk).update(first_signed_in_at=timezone.now())
        body, texts = self.sign_in_after(new_mobile=OVERSEAS, new_email="abroad@buyer.test")
        self.assertEqual((body["next"], texts, [m.to for m in mail.outbox]),
                         ("code_sent", [], [["abroad@buyer.test"]]))

    def test_an_overseas_mobile_with_the_email_left_verified_is_sent_the_code_by_email(self):
        body, texts = self.sign_in_after(new_mobile=OVERSEAS)
        self.assertEqual((body["next"], texts, [m.to for m in mail.outbox]), ("code_sent", [], [[self.old_email]]))
