from django.test import SimpleTestCase, override_settings

from apps.domains.providers.base import ProviderError
from apps.notifications import email_transport as et
from apps.notifications.email_transport import OutEmail, ResendBackend


def msg(**kw):
    base = dict(from_addr="promo@mail.example.test", from_name="Shop", to="a@b.test", subject="S", text="T")
    base.update(kw)
    return OutEmail(**base)


class FakeTests(SimpleTestCase):
    def setUp(self):
        et.clear_outbox()

    def test_default_is_fake_and_keeps_outbox(self):
        r = et.send(msg())
        self.assertTrue(r.ok)
        self.assertEqual(len(et.outbox), 1)

    def test_batch(self):
        rs = et.send_batch([msg(), msg(to="c@d.test")])
        self.assertEqual([r.ok for r in rs], [True, True])
        self.assertEqual(len(et.outbox), 2)

    def test_batch_over_100_refused(self):
        with self.assertRaises(ValueError):
            et.send_batch([msg()] * 101)

    def test_header_injection_refused(self):
        self.assertEqual(et.send(msg(subject="a\nBcc: x")).error_code, "invalid")
        self.assertEqual(len(et.outbox), 0)

    @override_settings(EMAIL_MARKETING_TRANSPORT="bogus")
    def test_unknown_transport_sends_nothing_real(self):
        self.assertIsInstance(et.backend(), et.FakeBackend)

    @override_settings(EMAIL_REPLY_DOMAIN="reply.test")
    def test_reply_to(self):
        self.assertEqual(et.reply_to_for("abc"), "r+abc@reply.test")
        self.assertEqual(et.reply_to_for(""), "")

    @override_settings(EMAIL_PROMO_FROM_ADDRESS="p@m.test", EMAIL_PROMO_FROM_NAME="N", EMAIL_REPLY_FROM_ADDRESS="r@x.test")
    def test_identities_differ(self):
        self.assertEqual(et.promo_identity(), ("p@m.test", "N"))
        self.assertNotEqual(et.promo_identity()[0], et.reply_identity()[0])


class ResendTests(SimpleTestCase):
    def setUp(self):
        self.calls = []
        et.MIN_SECONDS_BETWEEN_REQUESTS = 0

    def backend(self, status=200, data=None):
        def http(method, url, headers, body):
            self.calls.append((method, url, headers, body))
            return status, data if data is not None else {"id": "re_1"}

        return ResendBackend(http=http, key="k")

    def test_send_posts_with_headers(self):
        b = self.backend()
        r = b.send(msg(reply_to="r+t@x.test", headers={"List-Unsubscribe": "<https://u>"}, tags={"batch": "1"}))
        self.assertEqual((r.ok, r.provider_id), (True, "re_1"))
        method, url, headers, body = self.calls[0]
        self.assertEqual((method, url), ("POST", "https://api.resend.com/emails"))
        self.assertEqual(headers["Authorization"], "Bearer k")
        self.assertEqual(body["to"], ["a@b.test"])
        self.assertEqual(body["from"], '"Shop" <promo@mail.example.test>')
        self.assertEqual(body["reply_to"], "r+t@x.test")
        self.assertEqual(body["headers"], {"List-Unsubscribe": "<https://u>"})
        self.assertEqual(body["tags"], [{"name": "batch", "value": "1"}])

    def test_batch(self):
        b = self.backend(data={"data": [{"id": "1"}, {"id": "2"}]})
        rs = b.send_batch([msg(), msg()])
        self.assertEqual([r.provider_id for r in rs], ["1", "2"])
        self.assertEqual(self.calls[0][1], "https://api.resend.com/emails/batch")
        self.assertEqual(len(self.calls[0][3]), 2)

    def test_batch_bad_shape(self):
        rs = self.backend(data={"data": [{"id": "1"}]}).send_batch([msg(), msg()])
        self.assertEqual([r.error_code for r in rs], ["bad_response"] * 2)

    def test_errors(self):
        self.assertEqual(self.backend(status=429).send(msg()).error_code, "rate_limited")
        self.assertEqual(self.backend(status=503).send(msg()).error_code, "unavailable")
        self.assertEqual(self.backend(status=422).send(msg()).error_code, "rejected")

    def test_no_key(self):
        self.assertEqual(ResendBackend(http=lambda *a: (200, {}), key="").send(msg()).error_code, "not_configured")

    def test_provider_error_and_exception(self):
        def boom(*a):
            raise ProviderError("unavailable", retryable=True)

        self.assertEqual(ResendBackend(http=boom, key="k").send(msg()).error_code, "unavailable")

        def boom2(*a):
            raise RuntimeError("x")

        self.assertEqual(ResendBackend(http=boom2, key="k").send(msg()).error_code, "unavailable")
