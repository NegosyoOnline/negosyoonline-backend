"""Xendit's HTTP errors (z8uq9mymue): KEY_NOT_LIVE is a failed key; every HTTP error is logged, without
the key, the query, the external id or any body."""
from django.test import SimpleTestCase

from apps.payments import services, xendit_client
from apps.payments.models import SiteXenditCredential
from apps.payments.tests.test_xendit import KEY, XenditApiCase, xendit_on
from apps.payments.tests.xendit_http import xendit_answers

LOGGER = "apps.payments.xendit_client"
EXTERNAL_ID = "sp-7-0123456789abcdef01234567"


class ErrorMappingTests(SimpleTestCase):
    def raised(self, status, error_code=None, *, call=None, **kw):
        with xendit_answers(status, error_code, **kw), self.assertLogs(LOGGER, "WARNING") as logs:
            with self.assertRaises(xendit_client.XenditError) as caught:
                (call or (lambda: xendit_client.check_key(KEY)))()
        self.assertEqual(len(logs.records), 1)
        return caught.exception, logs.records[0].getMessage()

    def test_key_not_live_on_a_400_is_unauthorized(self):
        exc, line = self.raised(400, "KEY_NOT_LIVE")
        self.assertEqual((exc.kind, exc.status, exc.error_code), ("unauthorized", 400, "KEY_NOT_LIVE"))
        self.assertEqual(
            line, "xendit http error method=GET path=/balance status=400 error_code=KEY_NOT_LIVE kind=unauthorized",
        )

    def test_every_other_mapping_is_unchanged(self):
        cases = [
            (400, "API_VALIDATION_ERROR", "invalid"), (404, "INVOICE_NOT_FOUND_ERROR", "invalid"),
            (401, "INVALID_API_KEY", "unauthorized"), (403, "REQUEST_FORBIDDEN_ERROR", "unauthorized"),
            (429, "RATE_LIMIT_EXCEEDED", "unavailable"), (500, "SERVER_ERROR", "unavailable"),
            (503, "KEY_NOT_LIVE", "unavailable"),
        ]
        for status, error_code, kind in cases:
            with self.subTest(status=status, error_code=error_code):
                exc, line = self.raised(status, error_code)
                self.assertEqual(exc.kind, kind)
                self.assertIn(f"status={status} error_code={error_code} kind={kind}", line)

    def test_a_bad_empty_or_odd_body_is_fine_and_no_error_code_is_logged_from_it(self):
        bodies = [
            b"", b"<html>nope</html>", b"[1]", b'"KEY_NOT_LIVE"', b'{"error_code": 5}', b'{"error_code": "lower"}',
            b'{"error_code": "KEY_NOT_LIVE\\n"}', b'{"error_code": "' + b"A" * 65 + b'"}',
            b'{"pad": "' + b"x" * 100_000 + b'", "error_code": "KEY_NOT_LIVE"}', b"[" * 60_000, b"\xff\xfe\x00",
        ]
        for body in bodies:
            with self.subTest(body=body[:40]):
                exc, line = self.raised(400, body=body)
                self.assertEqual((exc.kind, exc.error_code), ("invalid", None))
                self.assertIn("status=400 error_code=None kind=invalid", line)

    def test_the_log_line_has_no_key_header_query_external_id_or_body(self):
        exc, line = self.raised(400, "KEY_NOT_LIVE", call=lambda: xendit_client.find_invoices(KEY, EXTERNAL_ID))
        self.assertIn("method=GET path=/v2/invoices status=400", line)
        for secret in (KEY, "Basic", "external_id", EXTERNAL_ID, "?", "body-text-never-logged"):
            self.assertNotIn(secret, line)

    def test_the_constructor_stays_backward_compatible(self):
        exc = xendit_client.XenditError("invalid")
        self.assertEqual((str(exc), exc.kind, exc.status, exc.error_code), ("invalid", "invalid", None, None))


@xendit_on
class SaveKeyNotLiveTests(XenditApiCase):
    def test_a_key_xendit_calls_not_live_is_refused_like_an_unauthorized_key_and_not_stored(self):
        with xendit_answers(400, "KEY_NOT_LIVE"), self.assertLogs(LOGGER, "WARNING") as logs:
            self.assertEqual(self.fields(self.put())["api_key"], [services.KEY_REJECTED])
        self.assertFalse(SiteXenditCredential.objects.exists())
        self.assertNotIn(KEY, "\n".join(logs.output))

    def test_another_400_on_save_is_still_not_reachable(self):
        with xendit_answers(400, "API_VALIDATION_ERROR"), self.assertLogs(LOGGER, "WARNING"):
            self.error(self.put(), 503, "xendit_unavailable")
        self.assertFalse(SiteXenditCredential.objects.exists())
