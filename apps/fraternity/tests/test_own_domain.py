"""A fraternity on its own domain, connected the way an operator does it (`manage.py
site_custom_domain`), asked through the real storefront address. Every refusal is checked next to
an answer that works, so that a 404 cannot pass just because nothing works."""
from io import StringIO

from django.core.management import call_command
from django.test import override_settings

from apps.billing.tests.base import make_subscription
from apps.members import services, sessions
from apps.sites.models import SiteCustomHost
from apps.storefront.tests.base import SECRET

from .base import HOST, NOT_FOUND, PASSWORD, FraternityTestCase

DOMAIN = "broadswordclan.test"
STORE_DOMAIN = "anas-shop.test"
STORE_HOST = "anas-store.negosyotest.com"  # the platform address of make_subscription()'s store


class OwnDomainTests(FraternityTestCase):
    def connect(self, subdomain, host, *flags):
        call_command(
            "site_custom_domain", f"--site-subdomain={subdomain}", f"--host={host}", *flags, stdout=StringIO())

    def member(self):
        return self.give_password(self.person(email="member@example.test"))

    def sign_in(self, host):
        return self.post("signin/", host=host, email="member@example.test", password=PASSWORD)

    def store_call(self, path, host, **body):
        """A call to the normal (Santé) store's side of the storefront surface."""
        headers = {"HTTP_AUTHORIZATION": f"Bearer {SECRET}", "HTTP_X_REAL_IP": "198.51.100.200"}
        if body:
            return self.client.post(
                f"/storefront/v1/{path}", {"host": host, **body},
                content_type="application/json", secure=True, **headers)
        return self.client.get(f"/storefront/v1/{path}", {"host": host}, secure=True, **headers)

    def assert_fraternity_opens(self, host, token):
        response = self.post("site/", host=host)
        self.assertEqual(response.status_code, 200, (host, response.content))
        self.assertEqual(response.json()["display_name"], "Broadsword Clan", host)
        response = self.post("me/", host=host, token=token)
        self.assertEqual(response.status_code, 200, (host, response.content))

    def assert_fraternity_closed(self, host, token):
        for path, response in (
            ("site/", self.post("site/", host=host)),
            ("signin/", self.sign_in(host)),
            ("me/", self.post("me/", host=host, token=token)),
        ):
            self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND), (host, path))

    def test_the_command_connects_a_domain_that_serves_the_fraternity(self):
        profile = self.member()
        token = self.token(profile)
        self.assert_fraternity_closed(DOMAIN, token)

        self.connect("broadsword", DOMAIN)  # the dry run is the default and connects nothing
        self.assert_fraternity_closed(DOMAIN, token)

        self.connect("broadsword", DOMAIN, "--apply")
        self.assert_fraternity_opens(DOMAIN, token)
        response = self.sign_in(DOMAIN)
        self.assertEqual(response.status_code, 200, response.content)
        response = self.post("me/", host=DOMAIN, token=response.json()["token"])
        self.assertEqual(response.json()["me"]["id"], profile.public_id)

        rival = self.person(self.other_site)  # the domain is this fraternity's alone
        self.assert_error(self.post("me/", host=DOMAIN, token=self.token(rival)), 401, "signed_out")

    def test_the_platform_address_still_works(self):
        token = self.token(self.member())
        self.connect("broadsword", DOMAIN, "--apply")
        self.assert_fraternity_opens(HOST, token)
        response = self.sign_in(HOST)
        self.assertEqual(response.status_code, 200, response.content)

    def test_www_of_the_domain_is_not_found(self):
        token = self.token(self.member())
        self.connect("broadsword", DOMAIN, "--apply")
        self.assert_fraternity_opens(DOMAIN, token)
        self.assert_fraternity_closed(f"www.{DOMAIN}", token)

    def test_a_retired_domain_is_not_found_and_the_platform_address_stays(self):
        token = self.token(self.member())
        self.connect("broadsword", DOMAIN, "--apply")
        self.assert_fraternity_opens(DOMAIN, token)

        self.connect("broadsword", DOMAIN, "--retire", "--apply")
        self.assertEqual(SiteCustomHost.objects.get(host=DOMAIN).state, SiteCustomHost.State.RETIRED)
        self.assert_fraternity_closed(DOMAIN, token)
        self.assert_fraternity_opens(HOST, token)

    def test_with_the_portal_switched_off_both_addresses_are_not_found(self):
        token = self.token(self.member())
        self.connect("broadsword", DOMAIN, "--apply")
        for host in (DOMAIN, HOST):
            self.assert_fraternity_opens(host, token)
        with override_settings(FRATERNITY_ENABLED=False):
            for host in (DOMAIN, HOST):
                self.assert_fraternity_closed(host, token)

    def test_a_stores_own_domain_never_opens_the_fraternity_api(self):
        store = make_subscription().site
        self.connect("anas-store", STORE_DOMAIN, "--apply")
        buyer = services.create_member(
            store, full_name="Sample Buyer", email="buyer@example.test", mobile="09179999999")
        store_token = sessions.create_session(store, buyer)[1]
        # The domain is connected and is a working store.
        response = self.store_call("site/", STORE_DOMAIN)
        self.assertEqual((response.status_code, response.json()["id"]), (200, store.public_id))
        self.assertEqual(self.store_call("member/me/", STORE_DOMAIN, token=store_token).status_code, 200)

        for token in (store_token, self.token(self.member())):
            self.assert_fraternity_closed(STORE_DOMAIN, token)

    def test_a_fraternitys_own_domain_never_opens_the_store_api(self):
        make_subscription()  # a store that does answer on its own platform address
        self.assertEqual(self.store_call("site/", STORE_HOST).status_code, 200)

        token = self.token(self.member())
        self.connect("broadsword", DOMAIN, "--apply")
        self.assert_fraternity_opens(DOMAIN, token)
        for path, body in (
            ("site/", {}),
            ("member/me/", {"token": token}),
            ("member/signin/request/", {"contact": "member@example.test", "binding": "b" * 32}),
        ):
            response = self.store_call(path, DOMAIN, **body)
            self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND), path)
