"""A live code series never follows the member to another contact (z8uq9n2e0a). The one crossing kept is between the
member's own mobile and verified email. A code sent to two contacts signs nobody in once either is no longer the
member's (z8uq9n2fx8). Real member sign-in routes; made-up contacts only."""
from django.core import mail
from django.utils import timezone

from apps.members import hooks, sessions, signin
from apps.members.models import DistributorInvite, Member, MemberOtpChallenge, MemberSession
from apps.members.tests.test_popup_email_signin import (
    BINDING, EMAIL, HOST, OVERSEAS, PH, SECRET, PopupSigninCase,
)

B = "second@buyer.test"
PH_NEW, PH_INVITE = "+639181113333", "+639181115555"
ACCOUNT = "/storefront/v1/member/account/contact/"
OTHER = "second-browser-binding-0123456789abcdef"


class SeriesTargetTests(PopupSigninCase):
    def setUp(self):
        super().setUp()
        self.sms = []  # (target, code)
        hooks._sms_transport["deliver_code"] = lambda ch, code, category: self.sms.append((ch.target, code)) or "queued"

    def set_member(self, **fields):
        Member.objects.filter(pk=self.member.pk).update(**fields)

    def a_by_popup(self):
        self.save(new_mobile=OVERSEAS, new_email=EMAIL)

    def a_verified(self):
        self.set_member(mobile=OVERSEAS, mobile_state="pending", email=EMAIL, email_state="verified")

    def step(self, path, **body):
        """The next press after the wait; the code it emailed."""
        self.age()
        mail.outbox.clear()
        response = self.signin_post(path, **body)
        self.assertEqual(response.status_code, 200, response.content)
        return self.code() if mail.outbox else None

    def first_email(self, contact=OVERSEAS):
        mail.outbox.clear()
        self.ask(contact)
        return self.code()

    def assert_refused(self, code):
        self.assertEqual(self.signin_post("verify/", code=code).status_code, 400)

    def test_an_email_changed_by_staff_gets_a_new_code(self):
        for n, (start, path) in enumerate((s, p) for s in (self.a_by_popup, self.a_verified)
                                          for p in ("resend/", "accept-email/")):
            with self.subTest(start=start.__name__, path=path):
                self.new_order()
                start()
                old = self.first_email()
                self.save(new_email=B)
                new = self.step(path)
                self.assertEqual([m.to for m in mail.outbox], [[B]])
                self.assertNotEqual(new, old)
                self.assert_refused(old)
                self.member.refresh_from_db()
                self.assertEqual((self.member.email_state, self.member.first_signed_in_at), ("pending", None))
                self.assertFalse(MemberSession.objects.filter(member=self.member).exists())
                response = self.signin_post("verify/", code=new)
                self.assertEqual(response.status_code, 200, response.content)

    def new_order(self):
        """A fresh member, challenges and limits for the next subtest."""
        from django.core.cache import cache

        from apps.pack import constants as PC
        from apps.pack.tests.owner_base import make_order

        cache.clear()
        MemberOtpChallenge.objects.all().delete()
        Member.objects.filter(mobile=OVERSEAS).update(mobile=f"+1415555019{Member.objects.count() % 10}")
        Member.objects.filter(email__in=(EMAIL, B)).update(email=f"gone{Member.objects.count()}@buyer.test")
        self.order, _ = make_order(self.site, status=PC.VERIFIED)
        self.member = self.order.member

    def test_email_then_sms_then_another_email(self):
        """A PH member's verified email: SMS, then email A, then the email is B and verified."""
        self.set_member(mobile=PH, email=EMAIL, email_state="verified")
        self.ask(PH)
        code = self.sms[-1][1]
        self.assertEqual(self.step("accept-email/"), code)  # the normal switch keeps the code
        self.set_member(email=B)
        new = self.step("accept-email/")
        self.assertEqual([m.to for m in mail.outbox], [[B]])
        self.assertNotEqual(new, code)
        self.assert_refused(code)

    def test_verified_a_to_verified_b_by_real_routes(self):
        """Staff change the email; another browser proves B by signing in with it; the first browser resends."""
        self.a_verified()
        old = self.first_email()
        self.save(new_email=B)
        self.age()
        mail.outbox.clear()
        self.ask(binding=OTHER)
        self.assertEqual(self.signin_post("verify/", binding=OTHER, code=self.code()).status_code, 200)
        self.member.refresh_from_db()
        self.assertEqual((self.member.email, self.member.email_state), (B, "verified"))
        sessions = MemberSession.objects.filter(member=self.member).count()
        new = self.step("resend/")
        self.assertNotEqual(new, old)
        self.assert_refused(old)
        self.assertEqual(MemberSession.objects.filter(member=self.member).count(), sessions)

    def test_a_resend_to_the_same_email_keeps_the_code_and_the_guesses(self):
        for start in (self.a_by_popup, self.a_verified):
            with self.subTest(start=start.__name__):
                self.new_order()
                start()
                code = self.first_email()
                wrong = "000000" if code != "000000" else "111111"
                self.assert_refused(wrong)
                self.assert_refused(wrong)
                self.assertEqual(self.step("resend/"), code)
                self.assertEqual(MemberOtpChallenge.objects.order_by("-pk").first().attempts, 2)

    def test_ph_sms_to_verified_email_and_back_keeps_the_code_and_the_guesses(self):
        self.set_member(mobile=PH, email=EMAIL, email_state="verified")
        self.ask(PH)
        code = self.sms[-1][1]
        self.assert_refused("000000" if code != "000000" else "111111")
        self.assertEqual(self.step("accept-email/"), code)
        self.step("resend/")
        self.assertEqual(self.sms[-1], (PH, code))
        self.assertEqual(MemberOtpChallenge.objects.order_by("-pk").first().attempts, 1)

    def ph_member(self):
        self.set_member(mobile=PH, mobile_state="verified", email=EMAIL, email_state="verified")

    def claimed_invite(self):
        DistributorInvite.objects.create(site=self.site, username="dina", mobile=PH_INVITE, full_name="Dina",
                                         claimed_at=timezone.now(), claimed_member=self.member)

    def text_then_email(self, contact=PH):
        """A code texted, then the same one emailed."""
        self.ask(contact)
        code = self.sms[-1][1]
        self.assertEqual(self.step("accept-email/"), code)
        return code

    def assert_signs_nobody_in(self, code):
        before = MemberSession.objects.filter(member=self.member).count()
        response = self.signin_post("verify/", code=code)
        self.assertEqual((response.status_code, response.json().get("error", {}).get("code")), (400, "code_expired"),
                         response.content)
        self.assertEqual(MemberSession.objects.filter(member=self.member).count(), before)

    def assert_verifies(self, code):
        response = self.signin_post("verify/", code=code)
        self.assertEqual(response.status_code, 200, response.content)

    def test_a_mobile_changed_by_staff_ends_a_code_also_emailed(self):
        self.ph_member()
        code = self.text_then_email()  # the newest row is the email one, which did not change
        self.save(new_mobile=PH_NEW)
        self.assert_signs_nobody_in(code)

    def test_an_email_changed_by_staff_ends_a_code_also_texted(self):
        self.ph_member()
        code = self.text_then_email()
        self.step("resend/")  # texted again: the newest row's target does not change
        self.assertEqual(self.sms[-1], (PH, code))
        self.save(new_email=B)
        self.assert_signs_nobody_in(code)

    def test_nothing_changed_text_then_email_signs_in(self):
        self.ph_member()
        self.assert_verifies(self.text_then_email())

    def test_nothing_changed_a_claimed_invite_mobile_signs_in_after_text_then_email(self):
        self.ph_member()
        self.claimed_invite()
        code = self.text_then_email(PH_INVITE)
        self.assertEqual(self.sms[-1][0], PH)  # the account mobile, never the invite's
        self.assert_verifies(code)

    def own_change(self, kind, value):
        """The member's confirmed change from another signed-in device, through the Account settings routes."""
        _, token = sessions.create_session(self.site, self.member)

        def call(step, **fields):
            mail.outbox.clear()
            response = self.client.post(
                f"/storefront/v1/member/account/contact/{kind}/{step}/",
                {"host": HOST, "token": token, "visitor_ip": "203.0.113.51", **fields},
                content_type="application/json", secure=True, HTTP_AUTHORIZATION=f"Bearer {SECRET}",
                HTTP_X_REAL_IP="198.51.100.200")
            self.assertEqual(response.status_code, 200, response.content)
            return response.json()

        gate = call("gate/send")
        call("gate/verify", code=self.code() if gate["channel"] == "email" else self.sms[-1][1])
        self.age()
        call("new/send", value=value)
        call("new/verify", code=self.code() if kind == "email" else self.sms[-1][1])

    def test_an_own_email_change_mid_sign_in_leaves_the_next_code_working(self):
        self.ph_member()
        code = self.text_then_email()
        self.step("resend/")
        for _ in range(10):  # past the 10-minute send window (the gate code is texted to the same number)
            self.age()
        self.own_change("email", B)
        self.assert_signs_nobody_in(code)
        self.age()
        self.step("resend/")
        new = self.sms[-1][1]
        self.assertNotEqual(new, code)
        self.assert_verifies(new)

    def test_an_own_mobile_change_mid_sign_in_leaves_the_next_code_working(self):
        self.ph_member()
        code = self.text_then_email()
        self.own_change("mobile", PH_NEW)
        self.assert_signs_nobody_in(code)
        self.age()
        self.ask(PH_NEW)
        self.assertEqual(self.sms[-1][0], PH_NEW)
        self.assert_verifies(self.sms[-1][1])

    # otp._may_follow and _reusable_series: each test below fails when its one condition is removed.
    def test_a_code_emailed_to_an_old_address_is_not_texted(self):
        self.ph_member()
        code = self.text_then_email()
        self.set_member(email=B)
        self.age()
        self.assertEqual(self.signin_post("resend/").status_code, 200)
        self.assertEqual(self.sms[-1][0], PH)
        self.assertNotEqual(self.sms[-1][1], code)

    def test_a_code_texted_to_an_old_mobile_is_not_emailed(self):
        self.ph_member()
        self.claimed_invite()  # the typed number still finds the member after the account mobile changes
        self.ask(PH_INVITE)
        code = self.sms[-1][1]
        self.set_member(mobile=PH_NEW)
        self.assertNotEqual(self.step("accept-email/"), code)

    def test_an_older_send_of_the_series_is_checked_not_only_the_newest(self):
        self.ph_member()
        self.claimed_invite()
        code = self.text_then_email(PH_INVITE)  # the newest row (email) may be followed to the new mobile
        self.set_member(mobile=PH_NEW)
        self.age()
        self.assertEqual(self.signin_post("resend/").status_code, 200)
        self.assertEqual(self.sms[-1][0], PH_NEW)
        self.assertNotEqual(self.sms[-1][1], code)

    # The portal send is signin.request_code with no member_flow (its routes serve only a site that is off).
    def test_a_texted_code_is_never_sent_to_the_popup_email(self):
        self.a_by_popup()
        signin.request_code(self.site, OVERSEAS, binding_raw=BINDING)
        texted = self.sms[-1][1]
        new = self.step("resend/")
        self.assertEqual([m.to for m in mail.outbox], [[EMAIL]])
        self.assertNotEqual(new, texted)
        self.assert_refused(texted)
        self.member.refresh_from_db()
        self.assertEqual(self.member.email_state, "pending")

    def test_a_popup_email_code_is_never_texted(self):
        for changed in (False, True):  # the popup email still on the account, then replaced before the text
            with self.subTest(changed=changed):
                self.new_order()
                self.a_by_popup()
                emailed = self.first_email()
                if changed:
                    self.save(new_email=B)
                self.age()
                signin.request_code(self.site, OVERSEAS, binding_raw=BINDING)
                self.assertNotEqual(self.sms[-1][1], emailed)
                self.assert_refused(emailed)
                self.member.refresh_from_db()
                self.assertEqual(self.member.mobile_state, "pending")
