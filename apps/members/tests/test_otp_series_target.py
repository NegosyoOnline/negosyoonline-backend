"""A live code series never follows the member to another contact (z8uq9n2e0a). The one crossing kept is between the
member's own mobile and verified email. Real member sign-in routes; made-up contacts only."""
from django.core import mail

from apps.members import hooks, signin
from apps.members.models import Member, MemberOtpChallenge, MemberSession
from apps.members.tests.test_popup_email_signin import BINDING, EMAIL, OVERSEAS, PH, PopupSigninCase

B = "second@buyer.test"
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
