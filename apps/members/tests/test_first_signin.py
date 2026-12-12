"""First sign-in of an onboarding member whose mobile is still pending (ClickUp z8uq9mt8kh): the SMS code goes to
the pending number, and the code AND the date of birth on the Santé form open the session and verify the mobile."""
from datetime import date

from django.core import mail

from apps.members import hooks
from apps.members.models import Member, MemberOtpChallenge, MemberSession
from apps.members.tests.base import BINDING, EMAIL, MOBILE, MembersTestCase, OTHER_BINDING
from apps.pack import constants as C
from apps.pack.models import PackOrder, SanteRegistration
from apps.storefront.tests.base import HOST, SECRET

DOB = date(1990, 5, 17)


class FirstSigninTests(MembersTestCase):
    def setUp(self):
        super().setUp()
        self.sent = []
        hooks.register_sms_transport(
            available=lambda: True, precheck=None,
            deliver_code=lambda ch, code, category: (self.sent.append((ch.target, code)) or "queued"),
        )
        self.addCleanup(hooks._sms_transport.clear)
        self.addCleanup(hooks._sign_in_sms_first.clear)
        Member.objects.filter(pk=self.member.pk).update(source="onboarding", mobile_state="pending")
        self.member.refresh_from_db()

    def register(self, member=None, dob=DOB):
        member = member or self.member
        order = PackOrder.objects.create(
            site=member.site, member=member, order_number=f"SMF{member.pk:05d}", price_centavos=C.PRICE_CENTAVOS,
            buyer_name=member.full_name, payment_status=C.VERIFIED, idempotency_key=f"f{member.pk}")
        return SanteRegistration.objects.create(
            site=member.site, member=member, pack_order=order, status="ready_to_register", date_of_birth=dob)

    def verify(self, code, **extra):
        return self.post("signin/verify/", code=code, **extra)

    def test_right_code_and_right_dob_signs_in_and_verifies_the_mobile(self):
        self.register()
        self.assertEqual(self.request_code(MOBILE).status_code, 200)
        self.assertEqual((len(self.sent), len(mail.outbox)), (1, 0))
        response = self.verify(self.sent[0][1], birth_date="1990-05-17")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["token"])
        self.assertTrue(response.json()["member"]["mobile_verified"])
        self.member.refresh_from_db()
        self.assertEqual(self.member.mobile_state, "verified")
        self.assertEqual(MemberSession.objects.count(), 1)

    def test_right_code_and_wrong_or_missing_dob_is_refused_generically_and_counts_an_attempt(self):
        self.register()
        self.request_code(MOBILE)
        code = self.sent[0][1]
        wrong_code = self.verify("000000" if code != "000000" else "111111", birth_date="1990-05-17")
        for extra in ({"birth_date": "1990-05-18"}, {}):
            response = self.verify(code, **extra)
            self.assertEqual(response.status_code, wrong_code.status_code)
            self.assertEqual(response.json(), wrong_code.json())  # no hint about which part was wrong
        self.assertEqual(MemberOtpChallenge.objects.get().attempts, 3)
        self.assertEqual(MemberSession.objects.count(), 0)
        self.member.refresh_from_db()
        self.assertEqual(self.member.mobile_state, "pending")

    def test_wrong_dob_attempts_burn_the_code_at_the_same_limit(self):
        self.register()
        self.request_code(MOBILE)
        code = self.sent[0][1]
        for _ in range(5):
            self.verify(code, birth_date="2000-01-01")
        response = self.verify(code, birth_date="1990-05-17")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(MemberSession.objects.count(), 0)

    def test_a_verified_mobile_needs_no_dob(self):
        self.register()
        Member.objects.filter(pk=self.member.pk).update(mobile_state="verified")
        self.request_code(MOBILE)
        response = self.verify(self.sent[0][1])
        self.assertEqual(response.status_code, 200, response.content)

    def test_no_dob_on_record_sends_no_sms(self):
        self.register(dob=None)
        response = self.request_code(MOBILE)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.sent, [])
        self.age_challenges()
        self.assertEqual(self.post("signin/resend/").status_code, 200)
        self.assertEqual(self.sent, [])

    def test_a_pending_member_with_no_registration_at_all_sends_no_sms(self):
        self.request_code(MOBILE)
        self.assertEqual(self.sent, [])

    def test_a_verified_holder_wins_over_a_pending_one(self):
        from apps.members.models import DistributorInvite

        self.register()
        other = self.new_member(email="claimed@buyer.test", mobile="09175550777", name="Claimed Member")
        Member.objects.filter(pk=other.pk).update(mobile_state="verified")
        DistributorInvite.objects.create(
            site=self.site, username="claimed1", full_name="Claimed Member", mobile="+639171234567", claimed_member=other,
            claimed_at=other.created_at)
        self.request_code(MOBILE)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][0], "+639175550777")  # the verified claimant is texted, the pending holder never
        self.member.refresh_from_db()
        self.assertEqual(self.member.mobile_state, "pending")

    def test_a_decoy_number_and_a_pending_number_answer_alike(self):
        self.register()
        known = self.request_code(MOBILE)
        unknown = self.request_code("09175550999", binding=OTHER_BINDING)
        self.assertEqual(known.status_code, unknown.status_code)
