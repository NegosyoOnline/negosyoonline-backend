"""INBOX-SMS-306-APP-UPDATE: an Inbox text may run to 306 plain characters, and goes only to a
phone whose app (0.3.0 or later) sends it in parts. Every other purpose stays one SMS."""
from apps.notifications import sms
from apps.notifications.models import SmsMessage
from apps.notifications.services import send_sms
from apps.notifications.tests.base import MOBILE, SmsTestCase, fallback, online_phone
from apps.sites.tests.base import make_account, make_site

INBOX_PURPOSES = ("inbox_reply", "inbox_compose", "store_reply", "store_compose")


class LongTextTests(SmsTestCase):
    def setUp(self):
        super().setUp()
        self.site = make_site(make_account())
        self.phone = online_phone(app_version="0.3.0")

    def send(self, purpose, text):
        fields = {"to": MOBILE, "purpose": purpose, "text": text}
        if purpose.startswith("store_"):
            fields["site"] = self.site
        return send_sms(**fields)

    def test_versions_are_compared_as_numbers(self):
        parse = sms.parse_version
        self.assertGreater(parse("0.10.0"), parse("0.3.0"))
        self.assertGreaterEqual(parse("0.3"), sms.MIN_MULTIPART_VERSION)
        self.assertGreaterEqual(parse("1.0.0"), sms.MIN_MULTIPART_VERSION)
        self.assertLess(parse("0.2.0"), sms.MIN_MULTIPART_VERSION)
        for unknown in ("", "fake", "0.3.0.1", None):
            self.assertIsNone(parse(unknown))

    def test_a_200_character_inbox_text_to_a_current_phone_is_one_queued_text(self):
        for purpose in INBOX_PURPOSES:
            with self.subTest(purpose=purpose):
                result = self.send(purpose, "x" * 200)
                self.assertEqual(result.outcome, sms.QUEUED)
                self.assertEqual(sms.take_text(result.message), "x" * 200)

    def test_306_is_the_most_an_inbox_text_may_have(self):
        for purpose in INBOX_PURPOSES:
            with self.subTest(purpose=purpose):
                self.assertEqual(self.send(purpose, "x" * 306).outcome, sms.QUEUED)
                with self.assertRaises(ValueError):
                    self.send(purpose, "x" * 307)
        self.assertEqual(SmsMessage.objects.count(), 4)

    def test_a_long_text_to_an_older_or_unknown_phone_is_refused_with_the_update_message(self):
        for version in ("0.2.0", "", "fake"):
            with self.subTest(version=version):
                self.phone.app_version = version
                self.phone.save(update_fields=["app_version"])
                result = self.send("inbox_reply", "x" * 200)
                self.assertEqual((result.outcome, result.reason), (sms.REFUSED, sms.APP_UPDATE_NEEDED))
                self.assertEqual(result.message.status, SmsMessage.Status.REFUSED)
                self.assertIsNone(sms.take_text(result.message))

    def test_160_or_less_goes_to_any_phone(self):
        for version in ("0.2.0", "", "fake"):
            self.phone.app_version = version
            self.phone.save(update_fields=["app_version"])
            for purpose in INBOX_PURPOSES:
                with self.subTest(version=version, purpose=purpose):
                    self.assertEqual(self.send(purpose, "x" * 160).outcome, sms.QUEUED)

    def test_every_other_purpose_still_refuses_161(self):
        others = [name for name in sms.PURPOSES if name not in INBOX_PURPOSES]
        self.assertIn("inbox_bulk", others)
        for purpose in others:
            with self.subTest(purpose=purpose):
                with self.assertRaises(ValueError):
                    send_sms(to=MOBILE, purpose=purpose, text="x" * 161, site=self.site, fallback=fallback())
                self.assertEqual(sms.max_length_for(purpose), 160)
        self.assertEqual(sms.max_length_for("inbox_reply"), 306)

    def test_the_rules_for_plain_characters_and_links_are_unchanged(self):
        for text in ("x" * 200 + " é€", "x" * 200 + " see example.com"):
            with self.subTest(text=text[-20:]), self.assertRaises(ValueError):
                self.send("inbox_reply", text)
