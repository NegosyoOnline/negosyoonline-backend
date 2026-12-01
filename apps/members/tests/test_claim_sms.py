"""The distributor claim code through the REAL members SMS transport (no mock of deliver_code):
a claim challenge is one queued code text to the invite mobile, and that code verifies."""
import re
from unittest import mock

from django.test import override_settings

from apps.members import messaging, sms as member_sms
from apps.members.models import DistributorInvite, MemberOtpChallenge
from apps.members.tests.base import BINDING
from apps.members.tests.test_sms import MemberSmsTestCase
from apps.notifications import sms
from apps.notifications.models import SmsMessage
from apps.notifications.tests.base import set_policy

MOBILE = "+639170000001"
TYPED = "09170000001"


@override_settings(DISTRIBUTOR_CLAIM_ENABLED=True)
class ClaimSmsTests(MemberSmsTestCase):
    def setUp(self):
        super().setUp()
        self.texts = []
        real = member_sms.send_sms

        def spy(**kwargs):  # the real send function runs; the spy only keeps the text it was handed
            self.texts.append(kwargs["text"])
            return real(**kwargs)

        patcher = mock.patch.object(member_sms, "send_sms", spy)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.invite = DistributorInvite.objects.create(
            site=self.site, username="TWC_Dist1", mobile=MOBILE, full_name="Dina Distributor", email="dina@example.test")

    def claim(self, path, **fields):
        fields.setdefault("binding", BINDING)
        return self.post("claim/" + path, **fields)

    def ask(self, username="twc_dist1", mobile=TYPED):
        return self.claim("request/", username=username, mobile=mobile)

    def code_in(self, text):
        return re.search(r"code is (\d{6})", text).group(1)

    def test_a_claim_request_queues_one_code_text_to_the_invite_mobile(self):
        self.assertEqual(self.ask().status_code, 200)
        message = SmsMessage.objects.get()
        self.assertEqual((message.purpose, message.category, message.priority, message.recipient, message.status),
                         ("member_claim_code", "code", sms.Priority.CODE, MOBILE, "queued"))
        self.assertEqual(message.site_id, self.site.pk)
        ch = MemberOtpChallenge.objects.get(purpose="claim")
        self.assertEqual((ch.channel, ch.sms_message_id, ch.delivery == "held"), ("sms", message.pk, False))
        self.assertIsNone(ch.superseded_at)

    def test_the_text_has_the_store_name_the_code_and_no_link(self):
        self.ask()
        self.assertEqual(len(self.texts), 1)
        body = self.texts[0]
        self.assertEqual(body, messaging.otp_sms_body(self.site, self.code_in(body), "claim"))
        self.assertIn(self.site.display_name, body)
        self.assertIn("distributor code", body)
        self.assertNotIn("http", body.lower())
        self.assertFalse(sms.text_problem(body))

    def test_the_texted_code_verifies(self):
        self.ask()
        code = self.code_in(self.texts[0])
        response = self.claim("verify/", code=code)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn("ticket", response.json())

    def test_resend_queues_a_second_code_text_with_the_same_purpose_and_the_same_code(self):
        self.ask()
        self.age_challenges()
        self.assertEqual(self.claim("resend/").status_code, 200)
        _, second = SmsMessage.objects.order_by("pk")
        self.assertEqual((second.purpose, second.category, second.recipient), ("member_claim_code", "code", MOBILE))
        self.assertEqual(self.code_in(self.texts[0]), self.code_in(self.texts[1]))
        self.assertEqual(self.claim("verify/", code=self.code_in(self.texts[1])).status_code, 200)

    def test_a_decoy_sends_no_text_and_an_unknown_mobile_neither(self):
        self.ask(username="wrong")
        self.ask(username="twc_dist1", mobile="09170009999")
        self.assertEqual(SmsMessage.objects.count(), 0)

    def test_the_offer_email_branch_is_never_taken_for_a_claim(self):
        # A refused text (the SMS pause) answers paused, never offer_email: a claim has no member to email.
        policy = sms.policy()
        from apps.notifications.tests.base import set_policy
        set_policy(sending_stopped=True)
        response = self.ask()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(SmsMessage.objects.count(), 0)
        self.assertNotIn("offer_email", response.content.decode())
