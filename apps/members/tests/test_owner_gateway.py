"""PARTNER-UI-UPDATE-1-FIX-2 (F6): the store owner's SMS Gateway routes of the Santé Dashboard,
/storefront/v1/member/owner/sms-gateway/... They give the dash's answers and errors, behind the S0 owner gate,
as the site's Account. Every name and number is made up."""
import re
from unittest import mock

from django.core import mail
from django.core.cache import cache
from django.test import override_settings

from apps.accounts.models import AccountAuditEvent, AccountMobile
from apps.members import sessions
from apps.members.tests.base import NOT_FOUND
from apps.members.tests.test_owner_inbox import BASE, HOST, OwnerInboxCase
from apps.members.tests.test_owner_link import link
from apps.notifications import sms
from apps.notifications.models import SmsDevice

TAILS = ("", "register/", "rotate/", "disable/", "step-up/")


@override_settings(SMS_SITE_LINES_ENABLED=True, ACCOUNT_EMAIL_CHANGE_HARDENED=True,
                   SMS_GATEWAY_PUBLIC_URL="http://127.0.0.1:8000")
class OwnerGatewayCase(OwnerInboxCase):
    def setUp(self):
        super().setUp()
        self.has_line = mock.patch.object(sms, "site_has_line", return_value=True)
        self.has_line.start()
        self.addCleanup(self.has_line.stop)
        self.fields = {"": {}, "register/": {}, "rotate/": {"step_up_code": "123456"}, "disable/": {},
                       "step-up/": {"channel": "email", "purpose": "sms_line_rotate"}}

    def g(self, tail, **kw):
        return self.o("sms-gateway/" + tail, **kw)

    def code(self):
        mail.outbox.clear()
        cache.clear()
        r = self.g("step-up/", channel="email", purpose="sms_line_rotate")
        self.assertEqual(r.status_code, 200, r.content)
        return re.search(r"\b(\d{6})\b", mail.outbox[-1].body).group(1)

    def test_every_route_is_404_for_everyone_but_the_linked_owner(self):
        ben_site, ben_token = self.ben()
        for label, kw in {"signed out": {"token": ""}, "garbage": {"token": "nope"},
                          "non-owner member": {"token": self.buyer_token}, "another site's owner": {"token": ben_token},
                          "unknown host": {"host": "nowhere.negosyotest.com"}}.items():
            for tail in TAILS:
                with self.subTest(case=label, route=tail):
                    r = self.g(tail, **kw, **self.fields[tail])
                    self.assertEqual((r.status_code, r.json()), (404, NOT_FOUND))
        link(self.site, None)
        for tail in TAILS:
            r = self.g(tail, **self.fields[tail])
            self.assertEqual(r.status_code, 404, tail)
        self.assertFalse(SmsDevice.objects.filter(site__isnull=False).exists())

    def test_closed_while_the_line_or_a_switch_is_off(self):
        self.has_line.stop()
        with mock.patch.object(sms, "site_has_line", return_value=False):
            for tail in TAILS:
                self.assertEqual(self.g(tail, **self.fields[tail]).status_code, 404, tail)
        self.has_line.start()
        with override_settings(SMS_SITE_LINES_ENABLED=False):
            for tail in TAILS:
                self.assertEqual(self.g(tail, **self.fields[tail]).status_code, 404, tail)

    def test_read_register_disable_and_the_errors(self):
        r = self.g("")
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(r.json()["device"])
        self.assertEqual(r.json()["server_address"], "http://127.0.0.1:8000")
        self.assertEqual(r["Cache-Control"], "no-store")
        self.assertEqual(r.json()["step_up"]["channels"], ["email"])
        self.assertNotEqual(r.json()["step_up"]["email_masked"], self.site.account.email)
        self.assertEqual(self.g("rotate/", step_up_code="123456").status_code, 400)  # step_up_required, as the dash
        r = self.g("disable/")
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "no_phone"))
        r = self.g("register/")
        self.assertEqual(r.status_code, 201)
        token = r.json()["token"]
        self.assertTrue(token)
        self.assertEqual(r["Cache-Control"], "no-store")
        r = self.g("register/")
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "phone_exists"))
        self.assertNotIn("token", self.g("").json())
        self.assertNotIn(token, str(list(AccountAuditEvent.objects.values_list("detail", flat=True))))
        d = self.g("disable/")
        self.assertEqual(d.status_code, 200)
        self.assertNotIn("token", d.json())
        r = self.g("rotate/", step_up_code=self.code())
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "phone_disabled"))

    def test_rotate_needs_the_step_up_code_and_returns_a_new_token_once(self):
        old = self.g("register/").json()["token"]
        r = self.g("rotate/", step_up_code="000000")
        self.assertEqual(r.json()["error"]["code"], "step_up_required")
        code = self.code()
        r = self.g("rotate/", step_up_code=code)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertNotEqual(r.json()["token"], old)
        self.assertEqual(self.g("rotate/", step_up_code=code).json()["error"]["code"], "step_up_required")  # used up

    def test_step_up_only_for_the_rotate_purpose_and_known_channels(self):
        for fields in ({"channel": "email", "purpose": "email_change"}, {"channel": "email", "purpose": ""}):
            self.assertEqual(self.g("step-up/", **fields).status_code, 400)
        r = self.g("step-up/", channel="mobile", purpose="sms_line_rotate")
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (400, "step_up_channel_unavailable"))
        self.assertEqual(self.g("step-up/", channel="email", purpose="sms_line_rotate").json(), {"sent": True})

    def test_the_site_write_bucket_limits_register(self):
        from apps.members.api_owner_gateway import dash
        with mock.patch.object(dash, "WRITE_LIMIT", 2):
            self.g("register/")
            self.g("disable/")
            r = self.g("disable/")
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (429, "rate_limited"))

    def test_two_sites_never_share_a_phone(self):
        ben_site, ben_token = self.ben()
        self.g("register/")
        r = self.g("", token=ben_token, host="ben-store.negosyotest.com")
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(r.json()["device"])  # Ben's own store has no phone: Ana's is never shown to him
        self.assertEqual(SmsDevice.objects.filter(site=self.site).count(), 1)
