"""Messenger settings in the store's own dashboard (ClickUp z8uq9n1e5e, MESSENGER-SETTINGS-PLAN): the owner member
connects a Facebook Page without a NegosyoOnline sign-in. Fake Meta only; every address here is made up."""
import logging
import threading
import time
from unittest import mock
from urllib.parse import parse_qs, urlparse

from django.core import signing
from django.core.cache import cache
from django.test import Client, override_settings
from django.utils import timezone

from apps.accounts.models import Account, AccountAuditEvent
from apps.inquiries import api_messenger, messenger, messenger_inbox, messenger_store
from apps.inquiries.models import InquiryConnection
from apps.inquiries.tests.test_messenger import PAGE_A, PAGE_TOKEN, USER_TOKEN
from apps.members import sessions
from apps.members.models import MemberSession
from apps.members.tests.base import NOT_FOUND
from apps.members.tests.test_owner_inbox import BEN_HOST, HOST, OwnerInboxCase
from apps.members.tests.test_owner_link import link
from apps.sites.models import Site, SiteCustomHost
from apps.storefront.tests.base import SECRET

M = "inquiries/messenger/"
CALLBACK = "/v1/inquiries/messenger/callback/"
INBOX = "/dashboard/partnership/store-inbox/"
STORE_URL = f"https://{HOST}{INBOX}"
FIVE = ("start/", "connection/", "pages/", "connect/", "disconnect/")
ROUTES = FIVE + ("finish/",)
COMMENT_PERMISSIONS = list(messenger.COMMENT_PERMISSIONS)


def fragment(location):
    return {k: v[0] for k, v in parse_qs(urlparse(location).fragment).items()}


def fields_for(route):
    return {"finish/": {"ticket": "t" * 43}, "connect/": {"page_id": PAGE_A}}.get(route, {})


@override_settings(INQUIRY_MESSENGER_TAB_ENABLED=True, DASHBOARD_URL="https://dash.example.test")
class StoreConnectCase(OwnerInboxCase):
    def setUp(self):
        super().setUp()
        self.meta.permissions += COMMENT_PERMISSIONS  # the comments switch is on in the parent case
        self.ben_site, self.ben_token = self.ben()
        self.listed(self.site, self.ben_site)

    def listed(self, *sites):
        setting = override_settings(INQUIRY_MESSENGER_STORE_CONNECT_SITES=tuple(s.public_id for s in sites))
        setting.enable()
        self.addCleanup(setting.disable)

    def m(self, route, token=None, host=HOST, **fields):
        return self.o(M + route, token=token, host=host, **fields)

    def start(self, **kw):
        response = self.m("start/", **kw)
        self.assertEqual(response.status_code, 200, response.content)
        return parse_qs(urlparse(response.json()["url"]).query)["state"][0]

    def callback(self, state, client=None, agent="", **params):
        """Facebook sending the browser back: no NegosyoOnline cookie unless `client` is given."""
        params = {"code": "AUTHCODE", **params}
        return (client or Client()).get(CALLBACK, {"state": state, **params}, secure=True,
                                        HTTP_USER_AGENT=agent)

    def ticket(self, **kw):
        response = self.callback(self.start(**kw))
        self.assertEqual(response.status_code, 302, response.content)
        return fragment(response["Location"])["messenger_ticket"]

    def finish(self, ticket, **kw):
        return self.m("finish/", ticket=ticket, **kw)

    def assert_code(self, response, status, code):
        self.assertEqual(response.status_code, status, response.content)
        self.assertEqual(response.json()["error"]["code"], code)

    def nothing_picked(self, site=None, token=None, host=HOST):
        self.assertIsNone(cache.get(messenger_inbox.pick_key(site or self.site, (site or self.site).account)))
        self.assert_code(self.m("pages/", token=token, host=host), 409, "pick_expired")


class HappyPathTests(StoreConnectCase):
    def test_the_owner_connects_and_disconnects_without_a_negosyoonline_sign_in(self):
        start = self.m("start/")
        url = urlparse(start.json()["url"])
        self.assertEqual((url.scheme, url.netloc), ("https", "www.facebook.com"))
        query = parse_qs(url.query)
        self.assertEqual(query["redirect_uri"], [f"https://testserver{CALLBACK}"])

        back = self.callback(query["state"][0])
        location = urlparse(back["Location"])
        self.assertEqual((back.status_code, f"{location.scheme}://{location.netloc}{location.path}"), (302, STORE_URL))
        self.assertEqual(location.query, "")
        self.assertEqual(list(fragment(back["Location"])), ["messenger_ticket"])
        self.assertEqual(back["Cache-Control"], "no-store")
        ticket = fragment(back["Location"])["messenger_ticket"]
        self.assertGreaterEqual(len(ticket), 43)

        done = self.finish(ticket)
        self.assertEqual((done.status_code, done.json()), (200, {"items": [{"id": PAGE_A, "name": "Ana Store Page"}]}))
        self.assertEqual(done["Cache-Control"], "no-store")
        self.assertEqual(self.m("pages/").json(), done.json())
        self.assertIs(self.m("connection/").json()["pick_pending"], True)

        connected = self.m("connect/", page_id=PAGE_A)
        self.assertEqual(connected.status_code, 200, connected.content)
        self.assertEqual((connected.json()["status"], connected.json()["page_name"], connected.json()["pick_pending"]),
                         ("active", "Ana Store Page", False))
        self.assertEqual(InquiryConnection.objects.get().site, self.site)
        self.assertEqual(self.m("connection/").json()["status"], "active")

        gone = self.m("disconnect/")
        self.assertEqual((gone.status_code, gone.content), (204, b""))
        self.assertEqual(self.m("connection/").json()["status"], "unset")
        for response in (start, done, connected):
            self.assertNotIn(PAGE_TOKEN.encode(), response.content)
            self.assertNotIn(USER_TOKEN.encode(), response.content)

    def test_the_page_tokens_stay_encrypted_in_the_cache(self):
        with mock.patch.object(cache, "set", wraps=cache.set) as kept:
            self.assertEqual(self.finish(self.ticket()).status_code, 200)
        self.assertNotIn(PAGE_TOKEN, repr(kept.call_args_list))
        self.assertNotIn(USER_TOKEN, repr(kept.call_args_list))

    def test_the_return_goes_to_the_stored_host_never_the_requests(self):
        SiteCustomHost.objects.create(site=self.site, host="www.anas-made-up.com", state=SiteCustomHost.State.ACTIVE)
        state = self.start()  # asked on the subdomain, not the stored custom host
        back = self.callback(state, host="evil.example.com", return_to="https://evil.example.com/")
        self.assertTrue(back["Location"].startswith(f"https://www.anas-made-up.com{INBOX}#messenger_ticket="),
                        back["Location"])

    def test_the_comment_permissions_are_asked_for_while_comments_are_on(self):
        def scope():
            url = self.m("start/").json()["url"]
            return set(parse_qs(urlparse(url).query)["scope"][0].split(","))

        self.assertLessEqual(set(COMMENT_PERMISSIONS), scope())
        with override_settings(INQUIRY_COMMENTS_ENABLED=False):
            self.assertFalse(set(COMMENT_PERMISSIONS) & scope())

    def test_reconnecting_keeps_comments_on(self):
        self.assertEqual(self.finish(self.ticket()).status_code, 200)
        connected = self.m("connect/", page_id=PAGE_A)
        self.assertIs(connected.json()["comments_ready"], True)
        fields = [form.get("subscribed_fields", "") for method, path, _, form, _ in self.meta.calls
                  if method == "POST" and path.endswith("/subscribed_apps")]
        self.assertIn("feed", fields[-1].split(","))


class ConnectHereTests(StoreConnectCase):
    def channels(self, way="member"):
        response = self.o("inquiries/channels/") if way == "member" else self.dash_get("inquiries/channels/")
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def test_a_listed_store_is_told_to_connect_here_on_its_own_dashboard_only(self):
        member = self.channels()
        self.assertIs(member["messenger_connect_here"], True)
        self.assertNotIn("messenger_connect_url", member)
        dash = self.channels("dash")
        self.assertNotIn("messenger_connect_here", dash)
        self.assertEqual(dash["messenger_connect_url"],
                         f"https://dash.example.test/inbox/settings/?site={self.site.public_id}")

    def test_it_needs_no_dashboard_address(self):
        with override_settings(DASHBOARD_URL=""):
            self.assertIs(self.channels()["messenger_connect_here"], True)

    def test_an_unlisted_store_keeps_the_dashboard_link(self):
        self.listed(self.ben_site)
        member = self.channels()
        self.assertNotIn("messenger_connect_here", member)
        self.assertIn("messenger_connect_url", member)

    def test_the_list_is_empty_by_default(self):
        from django.conf import settings

        self.listed()
        self.assertEqual(settings.INQUIRY_MESSENGER_STORE_CONNECT_SITES, ())
        self.assertNotIn("messenger_connect_here", self.channels())
        self.assertEqual(self.m("start/").status_code, 404)

    def test_no_usable_stored_host_keeps_the_dashboard_link(self):
        with mock.patch("apps.sites.custom_hosts.public_host", return_value=""):
            member = self.channels()
        self.assertNotIn("messenger_connect_here", member)
        self.assertIn("messenger_connect_url", member)

    def test_no_mark_once_the_page_is_connected(self):
        self.connect_row()
        member = self.channels()
        self.assertNotIn("messenger_connect_here", member)
        self.assertNotIn("messenger_connect_url", member)


class GateTests(StoreConnectCase):
    def assert_all(self, status, code=None, routes=ROUTES, **kw):
        for route in routes:
            with self.subTest(route=route, **kw):
                response = self.m(route, **kw, **fields_for(route))
                self.assertEqual(response.status_code, status, response.content)
                if code:
                    self.assertEqual(response.json()["error"]["code"], code)

    def test_only_the_owner_member_of_this_store(self):
        distributor = self.distributor_conversation().member
        distributor_token = sessions.create_session(self.site, distributor)[1]
        for token in ("", "nonsense", self.buyer_token, self.ben_token, distributor_token):
            self.assert_all(404, token=token)
        self.assert_all(404, host="nobody.negosyotest.com")
        self.assertEqual(self.meta.calls, [])

    def test_a_refusal_is_the_plain_404_of_a_missing_route(self):
        for route in ROUTES:
            response = self.m(route, token=self.buyer_token, **fields_for(route))
            self.assertEqual(response.json(), NOT_FOUND, route)

    def test_the_server_credential_is_needed(self):
        for route in ROUTES:
            response = self.client.post(
                "/storefront/v1/member/owner/" + M + route, {"host": HOST, "token": self.token},
                content_type="application/json", secure=True, HTTP_AUTHORIZATION=f"Bearer wrong-{SECRET}")
            self.assertEqual(response.status_code, 401, route)

    def test_an_unlisted_store_has_no_route(self):
        self.listed(self.ben_site)
        self.assert_all(404)

    def test_messenger_off_or_not_configured(self):
        for changes in ({"INQUIRY_MESSENGER_ENABLED": False}, {"META_MESSENGER_APP_ID": ""},
                        {"META_MESSENGER_APP_SECRET": ""}):
            with override_settings(**changes):
                self.assert_all(404)

    def test_billing_only_is_refused_as_the_other_owner_routes_are(self):
        # the owner member session is found by the host, so only the billing position is replaced
        with mock.patch("apps.billing.services.position", return_value=mock.Mock(billing_only=True)):
            self.assert_all(403, "billing_only")
        self.assertEqual(self.meta.calls, [])

    def test_a_closed_account_cannot_connect(self):
        Account.objects.filter(pk=self.site.account_id).update(closed_at=timezone.now())
        self.assert_all(404, routes=("start/", "finish/", "connect/", "pages/", "connection/", "disconnect/"))

    def test_an_unknown_body_key_is_refused(self):
        self.assert_code(self.m("start/", return_to="https://evil.example.com/"), 400, "invalid_request")
        self.assertEqual(self.meta.calls, [])

    def test_409_and_503_on_the_member_routes_only(self):
        # 410 and 502 stay on the dash; the member routes answer 409 and 503
        base = f"/v1/sites/{self.site.public_id}/inquiries/messenger/"
        self.assert_code(self.get(base + "pages/"), 410, "pick_expired")
        self.assert_code(self.m("pages/"), 409, "pick_expired")
        self.assert_code(self.m("connect/", page_id=PAGE_A), 409, "pick_expired")
        self.assertEqual(self.finish(self.ticket()).status_code, 200)
        self.meta.subscribe_error = (500, {"error": {"code": 1}})
        self.assert_code(self.m("connect/", page_id=PAGE_A), 503, "provider_down")
        self.assert_code(self.send("post", base + "connect/", {"page_id": PAGE_A}), 502, "provider_down")

    def test_a_missing_field_is_400_for_the_owner(self):
        self.assert_code(self.m("finish/"), 400, "invalid_request")
        self.assert_code(self.m("connect/"), 400, "invalid_request")


class AttackTests(StoreConnectCase):
    def test_a_victim_who_follows_the_attackers_link_gives_the_attacker_nothing(self):
        # Ben (the attacker) starts and sends Ana his Facebook link; Ana authorises her Pages
        state = self.start(token=self.ben_token, host=BEN_HOST)
        back = self.callback(state)  # in Ana's browser
        self.assertTrue(back["Location"].startswith(f"https://{BEN_HOST}{INBOX}#messenger_ticket="))
        # Ben has his session but not the ticket, which only Ana's browser holds
        self.nothing_picked(self.ben_site, token=self.ben_token, host=BEN_HOST)
        self.assert_code(self.finish("guess" * 9, token=self.ben_token, host=BEN_HOST), 409, "ticket_expired")
        self.assert_code(self.m("connect/", token=self.ben_token, host=BEN_HOST, page_id=PAGE_A), 409, "pick_expired")
        # and Ana, on Ben's store, is not its owner
        ticket = fragment(back["Location"])["messenger_ticket"]
        self.assertEqual(self.finish(ticket, host=BEN_HOST).status_code, 404)
        self.assertFalse(InquiryConnection.objects.exists())

    def test_a_victim_cannot_be_made_to_finish_the_attackers_connect(self):
        ticket = self.ticket(token=self.ben_token, host=BEN_HOST)  # Ben's own Facebook login
        self.assert_code(self.finish(ticket), 409, "ticket_expired")  # Ana's browser, Ana's session
        self.nothing_picked()
        self.assertFalse(InquiryConnection.objects.exists())


class TicketTests(StoreConnectCase):
    def test_it_works_once(self):
        ticket = self.ticket()
        self.assertEqual(self.finish(ticket).status_code, 200)
        cache.delete(messenger_inbox.pick_key(self.site, self.site.account))
        self.assert_code(self.finish(ticket), 409, "ticket_expired")
        self.nothing_picked()

    def test_one_use_even_under_a_race(self):
        ticket = self.ticket()
        key = messenger_store.ticket_key(ticket)
        held = cache.get(key)
        self.assertEqual(self.finish(ticket).status_code, 200)
        cache.delete(messenger_inbox.pick_key(self.site, self.site.account))
        with mock.patch.object(messenger_store.cache, "get", return_value=held):  # read before the winner deleted it
            self.assertIsNone(messenger_store.take_ticket(ticket))

    def test_many_threads_one_winner(self):
        ticket = self.ticket()
        gate, won = threading.Barrier(8), []

        def take():
            gate.wait()
            if messenger_store.take_ticket(ticket):
                won.append(1)

        threads = [threading.Thread(target=take) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(won, [1])

    def test_it_ends_after_ten_minutes(self):
        # the cache keeps its own clock (Redis ignores a patched time.time), so the life asked for is checked
        with mock.patch.object(messenger_store.cache, "set", wraps=messenger_store.cache.set) as kept:
            ticket = self.ticket()
        key = messenger_store.ticket_key(ticket)
        self.assertEqual([call.args[2] for call in kept.call_args_list if call.args[0] == key], [600])

    def test_a_ticket_past_its_life_is_refused(self):
        with mock.patch.object(messenger_store, "TICKET_SECONDS", 1):
            ticket = self.ticket()
        self.assertIsNotNone(cache.get(messenger_store.ticket_key(ticket)))
        time.sleep(1.1)  # a real wait: the life has to run out on the cache's own clock
        self.assert_code(self.finish(ticket), 409, "ticket_expired")
        self.nothing_picked()

    def test_another_session_of_the_same_owner_is_refused_and_the_ticket_is_spent(self):
        ticket = self.ticket()
        other = sessions.create_session(self.site, self.owner)[1]
        self.assert_code(self.finish(ticket, token=other), 409, "ticket_expired")
        self.assert_code(self.finish(ticket), 409, "ticket_expired")
        self.nothing_picked()

    def test_another_owner_after_a_relink_is_refused(self):
        ticket = self.ticket()
        link(self.site, self.buyer)
        self.assert_code(self.finish(ticket, token=self.buyer_token), 409, "ticket_expired")
        self.assertEqual(self.finish(ticket).status_code, 404)  # Olive is no longer the owner

    def test_it_is_bound_to_the_account(self):
        ticket = self.ticket()
        Site.objects.filter(pk=self.site.pk).update(account=self.ben_site.account)
        self.assert_code(self.finish(ticket), 409, "ticket_expired")

    def test_an_overlong_or_empty_ticket_is_refused(self):
        for ticket in ("", "x" * 500):
            self.assert_code(self.finish(ticket), 409, "ticket_expired")

    def test_the_store_leaving_the_list_ends_it(self):
        ticket = self.ticket()
        self.listed(self.ben_site)
        self.assertEqual(self.finish(ticket).status_code, 404)


class FinishLimitTests(StoreConnectCase):
    """`finish/` counts on its own, so a page made to repeat it cannot lock the owner out of the other three."""

    LIMIT = 20  # an hour, per account

    def use_up_finish(self):
        for _ in range(self.LIMIT):
            self.assert_code(self.finish("x"), 409, "ticket_expired")

    def test_a_used_up_finish_limit_leaves_start_connect_and_disconnect_alone(self):
        self.use_up_finish()
        self.assertEqual(self.m("start/").status_code, 200)
        self.assert_code(self.m("connect/", page_id=PAGE_A), 409, "pick_expired")
        self.assertEqual(self.m("disconnect/").status_code, 204)

    def test_the_finish_limit_is_its_own_and_holds(self):
        for _ in range(5):
            self.start()
        self.use_up_finish()
        self.assert_code(self.finish("x"), 429, "rate_limited")

    def test_a_used_up_write_limit_leaves_finish_alone(self):
        ticket = self.ticket()
        for _ in range(self.LIMIT - 1):  # the ticket's own start/ was the first
            self.start()
        self.assert_code(self.m("start/"), 429, "rate_limited")
        self.assertEqual(self.finish(ticket).status_code, 200)

    def test_the_finish_limit_is_counted_per_account(self):
        self.use_up_finish()
        other_session = sessions.create_session(self.site, self.owner)[1]
        self.assert_code(self.finish("x", token=other_session), 429, "rate_limited")
        self.assert_code(self.finish("x", token=self.ben_token, host=BEN_HOST), 409, "ticket_expired")


class CallbackTests(StoreConnectCase):
    def assert_returned_error(self, response, code, host=HOST):
        self.assertEqual(response.status_code, 302, response.content)
        self.assertEqual(response["Location"], f"https://{host}{INBOX}#messenger_error={code}")

    def assert_failed_safely(self, response):
        self.assertEqual(response.status_code, 400, response.content)
        self.assertFalse(response.has_header("Location"))
        self.assertEqual(response["Content-Type"], "text/plain; charset=utf-8")
        self.assertIn(b"store dashboard", response.content)

    def test_the_nonce_is_used_once(self):
        state = self.start()
        self.callback(state)
        calls = len(self.meta.calls)
        self.assert_returned_error(self.callback(state), "state_invalid")
        self.assertEqual(len(self.meta.calls), calls)

    def test_an_expired_state_returns_to_the_store(self):
        state = self.start()
        with mock.patch("time.time", return_value=time.time() + 601):
            self.assert_returned_error(self.callback(state), "state_invalid")
        self.assertEqual(self.meta.calls, [])

    def test_a_link_preview_crawler_uses_nothing_up(self):
        state = self.start()
        self.assert_failed_safely(self.callback(state, agent="facebookexternalhit/1.1"))
        self.assertIn("messenger_ticket", fragment(self.callback(state)["Location"]))

    def test_cancel_missing_permission_no_pages_and_a_slow_meta(self):
        self.assert_returned_error(self.callback(self.start(), error="access_denied"), "cancelled")
        self.meta.permissions = self.meta.permissions[:2]
        self.assert_returned_error(self.callback(self.start()), "permission_missing")
        self.meta.permissions = ["pages_show_list", "pages_manage_metadata", "pages_messaging",
                                 "pages_read_engagement", *COMMENT_PERMISSIONS]
        self.meta.pages = []
        self.assert_returned_error(self.callback(self.start()), "no_pages")
        state = self.start()
        with mock.patch.object(messenger, "_transport", side_effect=TimeoutError("slow")):
            self.assert_returned_error(self.callback(state), "provider_down")
        self.nothing_picked()

    def test_a_page_taken_by_another_store_is_409_at_connect(self):
        self.connect_row(site=self.ben_site)
        self.assertEqual(self.finish(self.ticket()).status_code, 200)
        self.assert_code(self.m("connect/", page_id=PAGE_A), 409, "page_taken")

    def test_ownership_lost_before_facebook_returns(self):
        state = self.start()
        link(self.site, self.buyer)
        self.assert_returned_error(self.callback(state), "state_invalid")
        self.assertEqual(self.meta.calls, [])

    def test_a_signed_out_or_expired_member_session_ends_it(self):
        state = self.start()
        MemberSession.objects.filter(member=self.owner).update(revoked_at=timezone.now(), revoke_reason="sign_out")
        self.assert_returned_error(self.callback(state), "state_invalid")
        self.assertEqual(self.meta.calls, [])

    def test_a_closed_account_ends_it(self):
        state = self.start()
        Account.objects.filter(pk=self.site.account_id).update(closed_at=timezone.now())
        self.assert_returned_error(self.callback(state), "state_invalid")
        self.assertEqual(self.meta.calls, [])

    def test_a_store_taken_off_the_list_gets_no_return(self):
        state = self.start()
        self.listed(self.ben_site)
        self.assert_failed_safely(self.callback(state))
        self.assertEqual(self.meta.calls, [])

    def test_an_unusable_stored_host_fails_safely(self):
        state = self.start()
        for host in ("", "evil.example.com/path", "anas-store.negosyotest.com:8000", "user@evil.example.com",
                     "ben-store.negosyotest.com", "not-a-store.example.com", "localhost"):
            with self.subTest(host=host), mock.patch("apps.sites.custom_hosts.public_host", return_value=host):
                self.assert_failed_safely(self.callback(state))
        self.assertEqual(self.meta.calls, [])

    def test_start_is_409_without_a_usable_stored_host(self):
        with mock.patch("apps.sites.custom_hosts.public_host", return_value=""):
            self.assert_code(self.m("start/"), 409, "store_address_unavailable")

    def test_a_signed_in_browser_changes_nothing_for_a_store_state(self):
        back = self.callback(self.start(), client=self.client)
        self.assertTrue(back["Location"].startswith(STORE_URL + "#messenger_ticket="))
        self.assertIsNone(cache.get(messenger_inbox.pick_key(self.site, self.site.account)))


class StateSeparationTests(StoreConnectCase):
    """A store state and a dashboard state can never be used as each other."""

    def dash_state(self):
        start = self.get(f"/v1/sites/{self.site.public_id}/inquiries/messenger/start/")
        return parse_qs(urlparse(start["Location"]).query)["state"][0]

    def test_the_dashboard_state_still_needs_its_signed_in_browser(self):
        response = self.callback(self.dash_state())
        self.assertEqual(response["Location"],
                         "https://dash.example.test/settings/inbox/?messenger=error&code=state_invalid")
        self.assertEqual(self.meta.calls, [])

    def test_a_dashboard_state_still_works_for_a_listed_store(self):
        response = self.callback(self.dash_state(), client=self.client)
        self.assertEqual(response["Location"], "https://dash.example.test/settings/inbox/?messenger=pick"
                                               f"&site={self.site.public_id}")

    def test_neither_verifies_as_the_other(self):
        store, dash = self.start(), self.dash_state()
        with self.assertRaises(signing.BadSignature):
            signing.loads(store, salt=api_messenger.STATE_SALT)
        with self.assertRaises(signing.BadSignature):
            signing.loads(dash, salt=messenger_store.STATE_SALT)

    def test_a_store_mark_signed_the_dashboard_way_is_still_a_dashboard_state(self):
        data = signing.loads(self.start(), salt=messenger_store.STATE_SALT)
        forged = signing.dumps(data, salt=api_messenger.STATE_SALT)
        response = self.callback(forged)
        self.assertTrue(response["Location"].startswith("https://dash.example.test/"))
        self.assertEqual(self.meta.calls, [])

    def test_a_store_salted_state_without_the_mark_is_refused(self):
        data = signing.loads(self.start(), salt=messenger_store.STATE_SALT)
        del data["d"]
        response = self.callback(signing.dumps(data, salt=messenger_store.STATE_SALT))
        self.assertTrue(response["Location"].startswith("https://dash.example.test/"))
        self.assertEqual(self.meta.calls, [])

    def test_neither_nonce_opens_the_other_flow(self):
        dash_nonce = signing.loads(self.dash_state(), salt=api_messenger.STATE_SALT)["n"]
        data = signing.loads(self.start(), salt=messenger_store.STATE_SALT)
        crossed = signing.dumps({**data, "n": dash_nonce}, salt=messenger_store.STATE_SALT)
        self.assertEqual(self.callback(crossed)["Location"], f"{STORE_URL}#messenger_error=state_invalid")
        self.assertEqual(self.meta.calls, [])


class QuietTests(StoreConnectCase):
    def test_no_ticket_code_state_or_token_in_a_log_line_or_an_audit_row(self):
        seen = []

        class Keep(logging.Handler):
            def emit(self, record):
                seen.append(record.getMessage())

        keep = Keep(level=logging.DEBUG)
        for name in ("", "security", "apps.inquiries.api_messenger"):
            log = logging.getLogger(name)
            level = log.level
            log.addHandler(keep)
            log.setLevel(logging.DEBUG)
            self.addCleanup(log.removeHandler, keep)
            self.addCleanup(log.setLevel, level)
        state = self.start()
        ticket = fragment(self.callback(state)["Location"])["messenger_ticket"]
        self.finish(ticket, token=self.buyer_token)
        self.finish(ticket)
        self.finish(ticket)
        self.m("connect/", page_id=PAGE_A)
        self.callback(state)
        text = " ".join(seen) + " ".join(str(e.detail) + e.event for e in AccountAuditEvent.objects.all())
        self.assertIn("Messenger callback", text)
        for secret in (ticket, state, "AUTHCODE", USER_TOKEN, PAGE_TOKEN, self.token):
            self.assertNotIn(secret, text)
