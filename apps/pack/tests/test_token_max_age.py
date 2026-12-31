"""A checkout token ends TOKEN_MAX_AGE after it was made, however often it is used (z8uq9n2jxd): a
used onboarding link locks the buyer's mobile only while retention keeps the link's row, so the
token the link gave must end first."""
import datetime
import time
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

from django.core import mail
from django.core.cache import cache
from django.db import transaction
from django.test import override_settings
from django.utils import timezone

from apps.common import retention
from apps.members.models import Member, MemberSession
from apps.pack import access, checkout, constants as C, review
from apps.pack.models import CheckoutToken, PackOrder, SanteRegistration
from apps.pack.tests.base import EMAIL, MOBILE
from apps.pack.tests.test_onboarding import OnboardingCase
from apps.pack.tests.xendit_base import XenditPackCase

SEVEN_DAYS = timedelta(days=7)
MOBILE_E164 = "+63" + MOBILE[1:]
HOLDER_MOBILE, HOLDER_E164 = "09179998888", "+639179998888"
BINDING = "b" * 32


class Clock:
    """Moves Django's clock, and the signer's, forward. A test mix-in: nothing is slept."""

    def setUp(self):
        self.offset = timedelta(0)
        case = self

        class Later(datetime.datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.datetime.now(tz) + case.offset

        real_time = time.time
        signing_time = SimpleNamespace(time=lambda: real_time() + case.offset.total_seconds())
        for patcher in (
            mock.patch.object(timezone, "datetime", Later),
            mock.patch("django.core.signing.time", signing_time),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        super().setUp()

    def ahead(self, **delta):
        self.offset += timedelta(**delta)
        cache.clear()  # the rate limits are not what is under test

    def ahead_to(self, moment):
        self.ahead(seconds=(moment - timezone.now()).total_seconds())


class TokenMaxAgeTests(Clock, OnboardingCase):
    def redeemed(self):
        """The holder of the emailed link opens it: the token the link gives."""
        self.placed_token()
        member = Member.objects.get()
        self.assertEqual((member.email, member.mobile_state), (EMAIL, "pending"))
        return self.open_emailed_link()

    def open_emailed_link(self):
        member = Member.objects.get()
        link = access.link_for(member, "unused.invalid").split(access.PATH)[1].rstrip("/")
        response = self.call("access/redeem/", link=link).json()
        self.assertTrue(response["redeemed"])
        return response["token"]

    def keep_using(self, token, until):
        """One use every 115 minutes, inside the 2-hour rule, up to `until`. Returns the last answer."""
        response = self.call("onboarding/state/", token=token)
        while response.status_code == 200 and timezone.now() + timedelta(minutes=115) < until:
            self.ahead(minutes=115)
            response = self.call("onboarding/state/", token=token)
        return response

    def refused(self, response, code="checkout_closed"):
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (409, code))

    @override_settings(RETENTION_ENABLED=True)
    def test_after_37_days_of_use_the_holder_cannot_take_over_the_account(self):
        token = self.redeemed()
        end = self.token_row(token).created_at + timedelta(days=37.2)
        self.keep_using(token, end)
        self.ahead_to(end)
        self.assertEqual(retention.run_all().errors, {})
        self.assertFalse(access.used(Member.objects.get()))  # the used link's row, the lock, is gone

        sent = len(self.codes)
        send = self.call("onboarding/mobile/send/", token=token, mobile=HOLDER_MOBILE)
        to_holder = [code for target, code in self.codes[sent:] if target == HOLDER_E164]
        if to_holder:
            self.call("onboarding/mobile/verify/", token=token, code=to_holder[-1])
        self.ahead(minutes=5)
        sent = len(self.codes)
        self.call("member/signin/request/", binding=BINDING, contact=HOLDER_MOBILE)
        signin_codes = self.codes[sent:]
        if signin_codes:
            self.call("member/signin/verify/", binding=BINDING, code=signin_codes[-1][1])

        self.assertEqual(
            {
                "code to the holder": bool(to_holder), "sign-in code sent": bool(signin_codes),
                "sessions": MemberSession.objects.count(), "mobile": Member.objects.get().mobile,
            },
            {"code to the holder": False, "sign-in code sent": False, "sessions": 0, "mobile": MOBILE_E164},
        )
        self.refused(send)

    def test_a_token_in_steady_use_works_until_7_days_and_is_refused_after(self):
        token = self.redeemed()
        end = self.token_row(token).created_at + SEVEN_DAYS
        self.assertEqual(self.keep_using(token, end).status_code, 200)
        self.ahead_to(end - timedelta(minutes=1))
        self.assertEqual(self.call("onboarding/state/", token=token).status_code, 200)
        self.assertEqual(self.token_row(token).expires_at, end)  # the slide stops at the limit
        self.ahead_to(end + timedelta(seconds=1))
        self.refused(self.call("onboarding/state/", token=token))

    def test_the_two_hour_rule_is_unchanged(self):
        token = self.start()
        for _ in range(2):
            self.ahead(minutes=119)
            self.assertIsNotNone(checkout.current(self.site, token))
        left = self.token_row(token).expires_at - timezone.now()
        self.assertAlmostEqual(left.total_seconds(), C.TOKEN_TTL_SECONDS, delta=60)
        self.ahead(minutes=121)
        self.assertIsNone(checkout.current(self.site, token))

    def test_placement_is_refused_after_7_days(self):
        token = self.start()
        row = self.token_row(token)
        CheckoutToken.objects.filter(pk=row.pk).update(expires_at=row.created_at + timedelta(days=30))
        self.ahead_to(row.created_at + SEVEN_DAYS)
        with transaction.atomic():
            self.assertIsNone(checkout.current(self.site, token, lock=True))
        self.refused(self.place(token), "checkout_expired")
        self.assertFalse(PackOrder.objects.exists())

    def test_a_stored_expiry_past_the_limit_does_not_keep_a_token_alive(self):
        """Tokens made before this rule may already hold a later expires_at."""
        token = self.start()
        stored = timezone.now() + timedelta(hours=2)
        CheckoutToken.objects.update(created_at=timezone.now() - SEVEN_DAYS - timedelta(seconds=1), expires_at=stored)
        for slide in (True, False):
            for lock in (True, False):
                with self.subTest(slide=slide, lock=lock), transaction.atomic():
                    self.assertIsNone(checkout.current(self.site, token, slide=slide, lock=lock))
        self.assertEqual(self.token_row(token).expires_at, stored)

    def test_a_use_never_slides_the_expiry_past_the_limit(self):
        token = self.start()
        made = timezone.now() - SEVEN_DAYS + timedelta(minutes=30)
        CheckoutToken.objects.update(created_at=made)
        self.assertEqual(checkout.current(self.site, token).expires_at, made + SEVEN_DAYS)
        self.assertEqual(self.token_row(token).expires_at, made + SEVEN_DAYS)

    def test_a_new_link_after_the_limit_opens_the_order_and_the_mobile_stays_locked(self):
        old = self.redeemed()
        self.ahead(days=8)
        self.refused(self.call("onboarding/state/", token=old))
        new = self.open_emailed_link()
        self.assertEqual(self.state(new)["order_number"], PackOrder.objects.get().order_number)
        sent = len(self.codes)
        response = self.call("onboarding/mobile/send/", token=new, mobile=HOLDER_MOBILE)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual([target for target, _ in self.codes[sent:]], [MOBILE_E164])

    def test_the_limit_ends_before_retention_can_delete_a_used_link(self):
        """A used link's row is deleted CREDENTIAL_GRACE after the link expires, and the link can
        only be opened before it expires: a longer token life would reopen the gap."""
        self.assertLess(C.TOKEN_MAX_AGE, retention.CREDENTIAL_GRACE)

    def test_a_proof_order_is_approved_after_its_token_ended(self):
        token = self.placed_token()
        self.ahead(days=8)
        self.assertIsNone(checkout.current(self.site, token, slide=False))
        order = PackOrder.objects.get()
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            review.approve(self.site.account, self.site, order.pk, state_version=order.state_version)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, C.VERIFIED)
        self.assertIsNotNone(order.benefits_active_at)
        self.assertEqual([m.to for m in mail.outbox], [[EMAIL]])


class XenditAfterTheTokenLimitTests(Clock, XenditPackCase):
    def test_a_payment_confirmed_after_the_token_ended_completes_the_order(self):
        token, _, order = self.placed_xendit()
        self.ahead(days=8)
        self.assertIsNone(checkout.current(self.site, token, slide=False))
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.webhook(order)
        self.assertEqual(response.status_code, 200, response.content)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, C.VERIFIED)
        self.assertIsNotNone(order.benefits_active_at)
        self.assertEqual(order.member.email, EMAIL)
        self.assertEqual(SanteRegistration.objects.get().status, "awaiting_buyer_details")
        self.assertEqual([m.to for m in mail.outbox], [[EMAIL]])

    def test_the_signed_order_reference_still_answers_after_the_token_ended(self):
        """The reference lasts 7 days from the placement, so it outlives the token by the time the
        buyer took to place."""
        token = self.start()
        made = self.token_row(token).created_at
        self.ahead(minutes=90)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.place_xendit(token).status_code, 200)
        ref = self.invoice_of(PackOrder.objects.get())["success_redirect_url"].split("?o=")[1]
        CheckoutToken.objects.update(expires_at=made + timedelta(days=30))  # as if in steady use
        self.ahead_to(made + SEVEN_DAYS + timedelta(minutes=30))
        response = self.status(token, order_ref=ref)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual((response.json()["via"], response.json()["payment_status"]), ("ref", "waiting"))
