"""Command Center step 2d (ClickUp z8uq9m92fv): the store owner's Store Settings routes,
/storefront/v1/member/owner/settings/... They must give the dash's answers and errors (Settings > Business and
Settings > Payments), behind the S0 owner gate, for the owner's own store only. Every name and number is made up."""
import json

from cryptography.fernet import Fernet
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings

from apps.accounts.models import AccountAuditEvent
from apps.accounts.tests.base import ORIGIN
from apps.members import sessions
from apps.members.tests.base import NOT_FOUND
from apps.members.tests.test_owner_link import link
from apps.members.tests.test_owner_routes import new_member
from apps.payments import fake_xendit
from apps.payments.models import SitePaymentAccount, SiteXenditCredential
from apps.payments.tests.base import BANK, EWALLET, JPEG, PNG
from apps.pack.tests.owner_base import OwnerTestCase
from apps.sites.models import SiteBusinessProfile
from apps.storefront.tests.base import SECRET

HOST = "anas-store.negosyotest.com"
BASE = "/storefront/v1/member/owner/settings/"
KEY, TOKEN = "xnd_development_secretkeyvalue1", "whsec-token-value-1"
FERNET = Fernet.generate_key().decode()

TAILS = {
    "site/": {}, "site/update/": {"display_name": "Ana's Wellness"},
    "business-profile/": {}, "business-profile/update/": {"business_name": "Ana Trading"},
    "business-profile/seal/": {}, "business-profile/seal/remove/": {},
    "payment-methods/": {}, "payment-methods/update/": {"direct_enabled": False},
    "payment-methods/accounts/pay_00000000000000000000/remove/": {},
    "payment-methods/xendit/save/": {"api_key": KEY, "webhook_token": TOKEN},
    "payment-methods/xendit/remove/": {},
}
MULTIPART = {"business-profile/seal/upload/", "payment-methods/accounts/add/",
             "payment-methods/accounts/pay_00000000000000000000/update/"}


@override_settings(BILLING_ENABLED=True, MEMBERS_ENABLED=True, STOREFRONT_ENABLED=True, STOREFRONT_SERVER_SECRET=SECRET,
                   XENDIT_ENABLED=True, XENDIT_FAKE=True, DEBUG=True, PAYMENT_CREDENTIALS_KEY=FERNET)
class OwnerSettingsCase(OwnerTestCase):
    def setUp(self):
        super().setUp()
        fake_xendit.reset()
        self.owner = new_member(self.site, name="Olive Owner", email="olive@buyer.test")
        self.buyer = new_member(self.site, name="Bea Buyer", email="bea@buyer.test")
        link(self.site, self.owner)
        self.token = sessions.create_session(self.site, self.owner)[1]
        self.buyer_token = sessions.create_session(self.site, self.buyer)[1]

    def o(self, tail, token=None, host=HOST, **fields):
        body = {"host": host, "token": self.token if token is None else token, **fields}
        return self.client.post(BASE + tail, body, content_type="application/json", secure=True,
                                HTTP_AUTHORIZATION=f"Bearer {SECRET}", HTTP_X_REAL_IP="198.51.100.200")

    def m(self, tail, token=None, host=HOST, files=None, **fields):
        """The multipart form the proxy sends: host, token and the dash's own fields, then the file."""
        body = {"host": host, "token": self.token if token is None else token, **fields, **(files or {})}
        return self.client.post(BASE + tail, body, secure=True, HTTP_AUTHORIZATION=f"Bearer {SECRET}",
                                HTTP_X_REAL_IP="198.51.100.200")

    def ben(self):
        ben_client, site, _order, _sub = self.other_site()
        owner = new_member(site, name="Ben Owner", email="benowner@buyer.test")
        link(site, owner)
        return site, sessions.create_session(site, owner)[1]


class GateTests(OwnerSettingsCase):
    def cases(self):
        ben_site, ben_token = self.ben()
        return {"signed out": {"token": ""}, "garbage token": {"token": "nope"},
                "non-owner member": {"token": self.buyer_token}, "another site's owner": {"token": ben_token},
                "unknown host": {"host": "nowhere.negosyotest.com"}}

    def test_every_route_is_404_for_everyone_but_the_linked_owner(self):
        for label, kw in self.cases().items():
            for tail, fields in TAILS.items():
                with self.subTest(case=label, route=tail):
                    r = self.o(tail, **kw, **fields)
                    self.assertEqual((r.status_code, r.json()), (404, NOT_FOUND))
            for tail in MULTIPART:
                with self.subTest(case=label, route=tail):
                    r = self.m(tail, **kw, **BANK)
                    self.assertEqual((r.status_code, r.json()), (404, NOT_FOUND))
        link(self.site, None)
        for tail, fields in TAILS.items():
            self.assertEqual(self.o(tail, **fields).status_code, 404, tail)
        self.assertFalse(SitePaymentAccount.objects.filter(site=self.site).exists())
        self.assertFalse(AccountAuditEvent.objects.filter(event="site_updated").exists())

    def test_the_credential_is_required(self):
        r = self.client.post(BASE + "site/", {"host": HOST, "token": self.token}, content_type="application/json", secure=True)
        self.assertEqual(r.status_code, 401)  # the surface's own credential check, before any owner route

    def test_a_site_id_from_the_browser_is_refused(self):
        r = self.o("site/", site_id=self.site_id)
        self.assertEqual(r.status_code, 400)  # an unknown key is refused like every owner route

    def test_every_answer_is_not_cached(self):
        self.assertEqual(self.o("site/")["Cache-Control"], "no-store")
        self.assertEqual(self.o("payment-methods/")["Cache-Control"], "no-store")


class BusinessTests(OwnerSettingsCase):
    def test_the_reads_are_the_dash_reads(self):
        site = self.o("site/")
        self.assertEqual(site.status_code, 200)
        self.assertEqual(site.json(), self.get(f"/v1/sites/{self.site_id}/").json())
        profile = self.o("business-profile/")
        self.assertEqual(profile.json(), self.get(f"/v1/sites/{self.site_id}/business-profile/").json())
        self.assertEqual(sorted(profile.json()), sorted(self.get(f"/v1/sites/{self.site_id}/business-profile/").json()))

    def test_the_writes_give_the_dash_answers_and_errors(self):
        r = self.o("site/update/", display_name="Ana's Wellness", contact_email="ana@store.test")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["display_name"], "Ana's Wellness")
        self.assertEqual(r.json(), self.get(f"/v1/sites/{self.site_id}/").json())
        bad = self.o("site/update/", contact_email="not-an-email")
        dash = self.patch(f"/v1/sites/{self.site_id}/", {"contact_email": "not-an-email"})
        self.assertEqual((bad.status_code, bad.json()), (dash.status_code, dash.json()))
        p = self.o("business-profile/update/", business_name="Ana Trading", shipping_estimates_confirmed=True)
        self.assertEqual(p.status_code, 200, p.content)
        self.assertEqual(p.json()["business_name"], "Ana Trading")
        self.assertTrue(p.json()["shipping_estimates_confirmed"])
        bad = self.o("business-profile/update/", tin="x" * 400)
        dash = self.patch(f"/v1/sites/{self.site_id}/business-profile/", {"tin": "x" * 400})
        self.assertEqual((bad.status_code, bad.json()), (dash.status_code, dash.json()))
        self.assertTrue(AccountAuditEvent.objects.filter(event="site_updated").exists())
        self.assertTrue(AccountAuditEvent.objects.filter(event="business_profile_updated").exists())

    def test_a_key_the_dash_does_not_know_is_refused(self):
        self.assertEqual(self.o("site/update/", accent_color="#ff0000").status_code, 400)
        self.assertEqual(self.o("business-profile/update/", seal_key="x").status_code, 400)

    def test_writes_only_touch_the_owners_own_site(self):
        ben_site, _ = self.ben()
        before = SiteBusinessProfile.objects.get(site=ben_site).business_name
        self.o("business-profile/update/", business_name="Mine only")
        self.assertEqual(SiteBusinessProfile.objects.get(site=ben_site).business_name, before)

    def test_the_badge_upload_read_and_remove(self):
        self.assertEqual(self.o("business-profile/seal/").status_code, 404)
        up = self.m("business-profile/seal/upload/", files={"seal": SimpleUploadedFile("seal.png", PNG, content_type="image/png")})
        self.assertEqual(up.status_code, 200, up.content)
        self.assertTrue(up.json()["has_seal"])
        img = self.o("business-profile/seal/")
        self.assertEqual((img.status_code, img["Content-Type"], img["X-Content-Type-Options"]), (200, "image/png", "nosniff"))
        self.assertEqual(img.content, PNG)
        self.assertEqual(self.get(f"/v1/sites/{self.site_id}/business-profile/seal/").content, PNG)
        gone = self.o("business-profile/seal/remove/")
        self.assertFalse(gone.json()["has_seal"])
        self.assertEqual(self.o("business-profile/seal/").status_code, 404)

    def test_the_badge_errors_are_the_dash_errors(self):
        none = self.m("business-profile/seal/upload/")
        dash = self.form_dash("business-profile/seal/", {})
        self.assertEqual((none.status_code, none.json()), (dash.status_code, dash.json()))
        wrong = self.m("business-profile/seal/upload/", files={"seal": SimpleUploadedFile("a.txt", b"hello", content_type="text/plain")})
        self.assertEqual(wrong.status_code, 400)
        self.assertEqual(wrong.json()["error"]["fields"]["seal"], ["Upload a JPEG, PNG or WebP image."])

    def form_dash(self, tail, data):
        return self.client.post(f"/v1/sites/{self.site_id}/{tail}", data=data, secure=True, HTTP_ORIGIN=ORIGIN)


class BillingOnlyTests(OwnerSettingsCase):
    def test_a_site_limited_to_billing_answers_403_like_the_dash(self):
        from unittest import mock
        from apps.billing import services as billing
        position = mock.Mock(billing_only=True)
        with mock.patch.object(billing, "position", return_value=position):
            for tail, fields in TAILS.items():
                with self.subTest(route=tail):
                    r = self.o(tail, **fields)
                    self.assertEqual((r.status_code, r.json()["error"]["code"]), (403, "billing_only"))


class PaymentsTests(OwnerSettingsCase):
    def test_the_read_is_the_dash_read(self):
        r = self.o("payment-methods/")
        self.assertEqual(r.status_code, 200)
        dash = self.get(f"/v1/sites/{self.site_id}/payment-methods/").json()
        body = r.json()
        self.assertEqual(sorted(body), sorted(dash))
        self.assertEqual(body["accounts"], dash["accounts"])
        self.assertEqual(body["enabled"], dash["enabled"])

    @override_settings(PAYMENT_METHODS_ENABLED=False)
    def test_every_payments_route_is_404_while_the_switch_is_off(self):
        for tail in ("payment-methods/", "payment-methods/update/", "payment-methods/xendit/remove/"):
            self.assertEqual(self.o(tail).status_code, 404, tail)
        self.assertEqual(self.m("payment-methods/accounts/add/", **BANK).status_code, 404)

    def test_add_change_and_remove_an_account_with_a_qr(self):
        r = self.m("payment-methods/accounts/add/", **BANK, files={"qr": SimpleUploadedFile("qr.png", PNG, content_type="image/png")})
        self.assertEqual(r.status_code, 201, r.content)
        row = r.json()
        self.assertTrue(row["has_qr"])
        self.assertEqual(SitePaymentAccount.objects.get().site_id, self.site.pk)
        listed = self.o("payment-methods/").json()["accounts"]
        self.assertEqual([a["id"] for a in listed], [row["id"]])
        changed = self.m(f"payment-methods/accounts/{row['id']}/update/", **{**BANK, "account_name": "Ana Reyes"})
        self.assertEqual((changed.status_code, changed.json()["account_name"]), (200, "Ana Reyes"))
        self.assertTrue(changed.json()["has_qr"])  # no new file keeps the QR, as the dash
        gone = self.o(f"payment-methods/accounts/{row['id']}/remove/")
        self.assertEqual((gone.status_code, gone.json()), (200, {"removed": True}))
        self.assertEqual(self.o("payment-methods/").json()["accounts"], [])

    def test_the_account_errors_are_the_dash_errors(self):
        bad = self.m("payment-methods/accounts/add/", kind="bank", account_type="", provider_name="", account_name="x", account_number="abc")
        dash = self.client.post(f"/v1/sites/{self.site_id}/payment-methods/accounts/", data={"kind": "bank", "account_type": "", "provider_name": "", "account_name": "x", "account_number": "abc"},
                                secure=True, HTTP_ORIGIN=ORIGIN)
        self.assertEqual((bad.status_code, bad.json()), (dash.status_code, dash.json()))
        wrong = self.m("payment-methods/accounts/add/", **EWALLET, files={"qr": SimpleUploadedFile("a.txt", b"hello", content_type="text/plain")})
        self.assertEqual(wrong.status_code, 400)
        self.assertIn("qr", wrong.json()["error"]["fields"])
        self.assertFalse(SitePaymentAccount.objects.filter(site=self.site).exists())

    def test_another_stores_account_cannot_be_changed_or_removed(self):
        ben_site, _ = self.ben()
        theirs = SitePaymentAccount.objects.create(site=ben_site, **BANK)
        self.assertEqual(self.m(f"payment-methods/accounts/{theirs.public_id}/update/", **BANK).status_code, 404)
        self.assertEqual(self.o(f"payment-methods/accounts/{theirs.public_id}/remove/").status_code, 404)
        theirs.refresh_from_db()
        self.assertIsNone(theirs.removed_at)

    def test_switching_a_method_on_and_off(self):
        self.m("payment-methods/accounts/add/", **BANK)
        off = self.o("payment-methods/update/", direct_enabled=False)
        self.assertEqual((off.status_code, off.json()["enabled"]["direct"]), (200, False))
        on = self.o("payment-methods/update/", direct_enabled=True)
        self.assertTrue(on.json()["enabled"]["direct"])
        bad = self.o("payment-methods/update/", direct_enabled="yes")
        self.assertEqual(bad.status_code, 400)

    def test_the_xendit_key_is_write_only(self):
        saved = self.o("payment-methods/xendit/save/", api_key=KEY, webhook_token=TOKEN)
        self.assertEqual(saved.status_code, 200, saved.content)
        text = saved.content.decode()
        self.assertNotIn(KEY, text)
        self.assertNotIn(TOKEN, text)
        self.assertTrue(saved.json()["xendit"]["configured"])
        self.assertNotIn(KEY, self.o("payment-methods/").content.decode())
        self.assertTrue(SiteXenditCredential.objects.filter(site=self.site).exists())
        bad = self.o("payment-methods/xendit/save/", api_key="nope", webhook_token=TOKEN)
        dash = self.send("put", f"/v1/sites/{self.site_id}/payment-methods/xendit/", {"api_key": "nope", "webhook_token": TOKEN})
        self.assertEqual((bad.status_code, bad.json()), (dash.status_code, dash.json()))
        removed = self.o("payment-methods/xendit/remove/")
        self.assertEqual(removed.status_code, 200)
        self.assertIn("awaiting_xendit_orders", removed.json())
        self.assertFalse(removed.json()["xendit"]["configured"])

    @override_settings(XENDIT_ENABLED=False)
    def test_xendit_routes_are_404_when_not_offered(self):
        self.assertEqual(self.o("payment-methods/xendit/save/", api_key=KEY, webhook_token=TOKEN).status_code, 404)
        self.assertEqual(self.o("payment-methods/xendit/remove/").status_code, 404)


SANTE_SHOP_TAILS = {
    "sante/": {}, "sante/update/": {"sponsor_id": "ANA-1"},
    "shop/": {}, "shop/update/": {"free_shipping_minimum_centavos": 250000},
}


@override_settings(SANTE_SETTINGS_ENABLED=True, SHOP_ENABLED=True)
class SanteAndShopTests(OwnerSettingsCase):
    """The Santé Username row and the Shop settings card of the dash's Business page."""

    def test_nobody_but_the_linked_owner_gets_in(self):
        for label, kw in GateTests.cases(self).items():
            for tail, fields in SANTE_SHOP_TAILS.items():
                with self.subTest(case=label, route=tail):
                    r = self.o(tail, **kw, **fields)
                    self.assertEqual((r.status_code, r.json()), (404, NOT_FOUND))

    def test_the_reads_are_the_dash_reads(self):
        sante = self.o("sante/")
        self.assertEqual((sante.status_code, sante["Cache-Control"]), (200, "no-store"))
        self.assertEqual(sante.json(), self.get(f"/v1/sites/{self.site_id}/sante/settings/").json())
        shop = self.o("shop/")
        self.assertEqual((shop.status_code, shop.json()), (200, {"free_shipping_minimum_centavos": 150000}))
        self.assertEqual(shop.json(), self.get(f"/v1/sites/{self.site_id}/shop-settings/").json())

    def test_a_sponsor_id_save_gives_the_dash_answer_error_and_audit(self):
        r = self.o("sante/update/", sponsor_id="  ANA-1 ")
        self.assertEqual((r.status_code, r.json()["sponsor_id"], r.json()["registration_ready"]), (200, "ANA-1", True))
        self.assertEqual(r.json(), self.get(f"/v1/sites/{self.site_id}/sante/settings/").json())
        bad = self.o("sante/update/", sponsor_id="not valid!")
        dash = self.patch(f"/v1/sites/{self.site_id}/sante/settings/", {"sponsor_id": "not valid!"})
        self.assertEqual((bad.status_code, bad.json()), (dash.status_code, dash.json()))
        self.assertEqual(self.o("sante/update/", sponsor_id="").json()["sponsor_id"], "")
        self.assertTrue(AccountAuditEvent.objects.filter(event="sante_settings_updated").exists())
        self.assertEqual(self.o("sante/update/", catalog_owner=True).status_code, 400)

    def test_a_shop_minimum_save_gives_the_dash_answer_error_and_audit(self):
        r = self.o("shop/update/", free_shipping_minimum_centavos=250000)
        self.assertEqual((r.status_code, r.json()), (200, {"free_shipping_minimum_centavos": 250000}))
        self.assertEqual(self.o("shop/").json(), {"free_shipping_minimum_centavos": 250000})
        self.assertTrue(AccountAuditEvent.objects.filter(event="shop_free_shipping_minimum_set").exists())
        for value in (-1, 100_000_001):
            bad = self.o("shop/update/", free_shipping_minimum_centavos=value)
            dash = self.patch(f"/v1/sites/{self.site_id}/shop-settings/", {"free_shipping_minimum_centavos": value})
            self.assertEqual((bad.status_code, bad.json()), (dash.status_code, dash.json()), value)
        missing = self.o("shop/update/")
        self.assertEqual((missing.status_code, missing.json()["error"]["code"]), (400, "invalid_request"))
        self.assertEqual(self.o("shop/update/", site_id=self.site_id, free_shipping_minimum_centavos=1).status_code, 400)

    def test_only_the_owners_own_store_changes(self):
        from apps.sante.models import SanteSiteSettings
        from apps.shop.models import ShopSettings
        ben_site, _ = self.ben()
        self.o("sante/update/", sponsor_id="MINE-1")
        self.o("shop/update/", free_shipping_minimum_centavos=5)
        self.assertFalse(SanteSiteSettings.objects.filter(site=ben_site).exists())
        self.assertFalse(ShopSettings.objects.filter(site=ben_site).exists())

    def test_a_site_that_is_not_a_sante_site_is_404(self):
        from apps.sites.models import Site
        Site.objects.filter(pk=self.site.pk).update(template="other")
        for tail, fields in SANTE_SHOP_TAILS.items():
            with self.subTest(route=tail):
                self.assertEqual(self.o(tail, **fields).status_code, 404)

    def test_each_route_is_404_while_its_switch_is_off(self):
        with override_settings(SANTE_SETTINGS_ENABLED=False):
            for tail in ("sante/", "sante/update/"):
                self.assertEqual(self.o(tail, **SANTE_SHOP_TAILS[tail]).status_code, 404, tail)
            self.assertEqual(self.o("shop/").status_code, 200)
        with override_settings(SHOP_ENABLED=False):
            for tail in ("shop/", "shop/update/"):
                self.assertEqual(self.o(tail, **SANTE_SHOP_TAILS[tail]).status_code, 404, tail)
            self.assertEqual(self.o("sante/").status_code, 200)

    def test_a_site_limited_to_billing_answers_403(self):
        from unittest import mock
        from apps.billing import services as billing
        with mock.patch.object(billing, "position", return_value=mock.Mock(billing_only=True)):
            for tail, fields in SANTE_SHOP_TAILS.items():
                with self.subTest(route=tail):
                    r = self.o(tail, **fields)
                    self.assertEqual((r.status_code, r.json()["error"]["code"]), (403, "billing_only"))
