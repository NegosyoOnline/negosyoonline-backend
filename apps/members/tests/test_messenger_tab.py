"""The Messenger tab of every store's Inbox (ClickUp z8uq9myugw): the INQUIRY_MESSENGER_TAB_ENABLED switch, on the
dash owner routes and the Santé Dashboard owner routes. Every address here is made up."""
from unittest import mock
from urllib.parse import parse_qs, urlparse

from django.conf import settings
from django.core.cache import cache
from django.db import DatabaseError, connection
from django.test import override_settings
from django.utils import timezone

from apps.accounts import reviewer
from apps.accounts.models import Account
from apps.accounts.tests.test_reviewer_signin import ReviewerCase, stamp
from apps.inquiries import api_owner, messenger
from apps.inquiries.models import InquiryConnection, InquiryConversation, InquiryMessage
from apps.inquiries.switch import messenger_tab_open
from apps.inquiries.tests.base import KEY, make_stored
from apps.inquiries.tests.test_messenger import PAGE_A, FakeMeta, MessengerTestCase, messenger_on, switched_on
from apps.members.tests.base import NOT_FOUND
from apps.members.tests.test_owner_inbox import BEN_HOST, OwnerInboxCase
from apps.sites import templates
from apps.sites.models import Site

OLD_REFUSAL = {"error": {"code": "invalid_channel", "message": "Channel must be sms, nosms or email.",
                         "fields": {"channel": ["Channel must be sms, nosms or email."]}}}
CHANNELS_KEYS = {"webchat_enabled", "email_enabled", "paused_until", "chat_limit_reached", "webchat_available",
                 "contact_inbox_available", "sms_available", "sms_enabled"}
CHANNELS = (None, "", "sms", "nosms", "email", "messenger")
DASH = "https://dash.example.test"
CONNECT_PREFIX = DASH + "/inbox/settings/?site="
CONFIGURED = {"DASHBOARD_URL": DASH, "META_MESSENGER_APP_ID": "123", "META_MESSENGER_APP_SECRET": "test-app-secret"}
TAB_KEYS = CHANNELS_KEYS | {"messenger_available", "messenger_connection"}
MESSENGER, SMS, EMAIL = InquiryConversation.MESSENGER, InquiryConversation.SMS, InquiryConversation.EMAIL
TAB_ON = override_settings(INQUIRY_MESSENGER_TAB_ENABLED=True)
TAB_OFF = override_settings(INQUIRY_MESSENGER_TAB_ENABLED=False)
CLOSED_STATES = (
    {"INQUIRY_MESSENGER_TAB_ENABLED": False},
    {"INQUIRY_MESSENGER_TAB_ENABLED": True, "INQUIRY_MESSENGER_ENABLED": False},
)


def conversation(site, provider, tail):
    ref = InquiryConversation.REF_PREFIX[provider] + tail * 24
    now = timezone.now()
    row = InquiryConversation.objects.create(
        site=site, provider=provider, external_id=ref, stores_history=True, display_name="Sample",
        status="open", unread=True, last_message_at=now, last_inbound_at=now,
    )
    InquiryMessage.objects.create(site=site, conversation=row, direction="in", sender_kind="customer",
                                  body="Hello", created_at=now)
    return ref


class SwitchTests(OwnerInboxCase):
    def test_off_by_default(self):
        self.assertIs(settings.INQUIRY_MESSENGER_TAB_ENABLED, False)
        self.assertFalse(messenger_tab_open())

    def test_open_only_with_the_tab_messenger_and_inquiries_all_on(self):
        for tab in (True, False):
            for messenger in (True, False):
                for inquiries in (True, False):
                    with self.subTest(tab=tab, messenger=messenger, inquiries=inquiries), override_settings(
                            INQUIRY_MESSENGER_TAB_ENABLED=tab, INQUIRY_MESSENGER_ENABLED=messenger,
                            INQUIRIES_ENABLED=inquiries):
                        self.assertIs(messenger_tab_open(), tab and messenger and inquiries)

    @TAB_ON
    def test_the_reviewer_switch_and_expiry_play_no_part(self):
        for changes in ({"META_REVIEWER_SIGNIN_ENABLED": False}, {"META_REVIEWER_SIGNIN_ENABLED": True},
                        {"META_REVIEWER_EXPIRES_AT": stamp(seconds=-1)}):
            with self.subTest(changes=changes), override_settings(**changes):
                self.assertTrue(messenger_tab_open())


class TabCase(OwnerInboxCase):
    def setUp(self):
        super().setUp()
        self.ben_site, self.ben_token = self.ben()
        self.fm = conversation(self.site, MESSENGER, "a")
        self.sms = conversation(self.site, SMS, "b")
        self.em = conversation(self.site, EMAIL, "c")
        self.ben_fm = conversation(self.ben_site, MESSENGER, "d")

    def ask(self, way, tail, **params):
        """One inbox read, through the dash owner API ("dash") or the Santé Dashboard's ("member")."""
        if way == "member":
            return self.o(f"inquiries/{tail}", **params)
        query = "&".join(f"{k}={v}" for k, v in params.items())
        return self.dash_get(f"inquiries/{tail}" + (f"?{query}" if query else ""))

    def unread(self, way, channel):
        return self.ask(way, "unread/", **({} if channel is None else {"channel": channel}))

    def refs(self, response):
        self.assertEqual(response.status_code, 200, response.content)
        return sorted(item["ref"] for item in response.json()["items"])


class OffTests(TabCase):
    def test_no_new_key_and_messenger_is_still_refused(self):
        for state in CLOSED_STATES:
            for way in ("dash", "member"):
                with self.subTest(way=way, state=state), override_settings(**state):
                    with override_settings(**CONFIGURED):  # nothing about a connection either
                        self.assertEqual(set(self.ask(way, "channels/").json()), CHANNELS_KEYS)
                    for tail in ("conversations/", "unread/"):
                        response = self.ask(way, tail, channel="messenger")
                        self.assertEqual((response.status_code, response.json()), (422, OLD_REFUSAL), tail)
                    for channel in CHANNELS[:-1]:
                        self.assertEqual(set(self.unread(way, channel).json()), {"count"}, channel)
                    self.assertNotIn("messenger_available", self.ask(way, "conversations/").json())

    def test_switching_the_tab_on_adds_only_the_tab_keys(self):
        def answers():
            seen = {}
            for way in ("dash", "member"):
                seen[way, "channels"] = self.ask(way, "channels/").json()
                for channel in CHANNELS[:-1]:
                    params = {} if channel is None else {"channel": channel}
                    seen[way, "unread", channel] = self.unread(way, channel).json()
                    seen[way, "list", channel] = self.ask(way, "conversations/", **params).json()
                seen[way, "thread"] = self.ask(way, f"conversations/{self.em}/").json()
            return seen

        with override_settings(**CONFIGURED):
            off = answers()
            with TAB_ON:
                on = answers()
        for key, value in on.items():
            added = value.pop("messenger_available", None)
            self.assertIs(added, True if key[1] in ("channels", "unread") else None, key)
            if key[1] == "channels":
                self.assertEqual(value.pop("messenger_connection"), "unset")
                self.assertEqual(value.pop("messenger_connect_url"), CONNECT_PREFIX + self.site.public_id)
        self.assertEqual(on, off)


@TAB_ON
class OnTests(TabCase):
    def test_channels_offers_the_tab_to_every_store(self):
        for response in (self.ask("dash", "channels/"), self.ask("member", "channels/"),
                         self.o("inquiries/channels/", token=self.ben_token, host=BEN_HOST)):
            self.assertEqual(response.status_code, 200, response.content)
            self.assertIs(response.json()["messenger_available"], True)

    def test_the_messenger_list_and_count(self):
        for way in ("dash", "member"):
            with self.subTest(way=way):
                listed = self.ask(way, "conversations/", channel="messenger")
                self.assertEqual(self.refs(listed), [self.fm])
                self.assertEqual(listed.json()["unread_total"], 1)
                self.assertEqual(self.unread(way, "messenger").json(), {"count": 1, "messenger_available": True})
        ben = self.o("inquiries/conversations/", token=self.ben_token, host=BEN_HOST, channel="messenger")
        self.assertEqual(self.refs(ben), [self.ben_fm])

    def test_every_unread_answer_carries_the_key_and_sms_and_email_leave_messenger_out(self):
        # the seeded chat, Messenger, text and email conversations
        expected = {None: 4, "": 4, "sms": 1, "email": 1, "nosms": 3, "messenger": 1}
        for way in ("dash", "member"):
            for channel, count in expected.items():
                with self.subTest(way=way, channel=channel):
                    self.assertEqual(self.unread(way, channel).json(), {"count": count, "messenger_available": True})
            self.assertEqual(self.refs(self.ask(way, "conversations/", channel="sms")), [self.sms])
            self.assertEqual(self.refs(self.ask(way, "conversations/", channel="email")), [self.em])

    def test_a_count_of_zero_carries_the_key(self):
        InquiryConversation.objects.filter(site=self.site).update(unread=False)
        for way in ("dash", "member"):
            for channel in CHANNELS:
                with self.subTest(way=way, channel=channel):
                    self.assertEqual(self.unread(way, channel).json(), {"count": 0, "messenger_available": True})
        with mock.patch("apps.inquiries.api_owner.stored_tables_exist", return_value=False):
            self.assertEqual(self.unread("member", None).json(), {"count": 0, "messenger_available": True})

    def test_an_unknown_channel_is_the_same_refusal(self):
        for way in ("dash", "member"):
            response = self.ask(way, "conversations/", channel="bogus")
            self.assertEqual((response.status_code, response.json()), (422, OLD_REFUSAL))

    def test_another_stores_conversation_is_404(self):
        before = InquiryConversation.objects.values("status", "unread").get(external_id=self.ben_fm)
        reply = {"text": "Hello", "idempotency_key": "tab-isolation-0001"}
        base = f"inquiries/conversations/{self.ben_fm}/"
        for label, response in (
            ("dash open", self.dash_get(base)),
            ("dash reply", self.dash_post(base + "reply/", reply)),
            ("dash close", self.dash_post(base + "close/")),
            ("dash read", self.dash_post(base + "read/")),
            ("member open", self.o(base)),
            ("member reply", self.o(base + "reply/", **reply)),
            ("member close", self.o(base + "close/")),
            ("member read", self.o(base + "read/")),
        ):
            self.assertEqual(response.status_code, 404, label)
        self.assertEqual(InquiryConversation.objects.values("status", "unread").get(external_id=self.ben_fm), before)
        self.assertEqual(InquiryMessage.objects.filter(conversation__external_id=self.ben_fm).count(), 1)


class NotTheOwnerTests(TabCase):
    def test_a_member_who_is_not_the_owner_gets_the_same_404_on_and_off(self):
        def answers():
            return [
                (r.status_code, r.content) for token in ("", self.buyer_token, self.ben_token)
                for tail, fields in (("inquiries/channels/", {}), ("inquiries/unread/", {}),
                                     ("inquiries/unread/", {"channel": "messenger"}),
                                     ("inquiries/conversations/", {"channel": "messenger"}))
                for r in [self.o(tail, token=token, **fields)]
            ]

        off = answers()
        with TAB_ON:
            on = answers()
        self.assertEqual({status for status, _ in off}, {404})
        self.assertEqual(on, off)


@TAB_ON
@override_settings(**CONFIGURED)
class ConnectionTests(TabCase):
    def connect_row(self, site, status, page="1000000000001"):
        InquiryConnection.objects.filter(site=site).delete()
        if status is not None:
            InquiryConnection.objects.create(site=site, provider=MESSENGER, status=status, external_page_id=page,
                                             label="Secret Page Name", token_encrypted="secret-token")

    def both(self):
        for way in ("dash", "member"):
            response = self.ask(way, "channels/")
            self.assertEqual(response.status_code, 200, response.content)
            yield way, response

    def test_each_state_and_the_exact_keys(self):
        for stored, state in ((None, "unset"), ("unset", "unset"), ("active", "active"), ("invalid", "invalid")):
            self.connect_row(self.site, stored)
            for way, response in self.both():
                with self.subTest(way=way, stored=stored):
                    data = response.json()
                    linked = state != "active"
                    self.assertEqual(set(data), TAB_KEYS | ({"messenger_connect_url"} if linked else set()))
                    self.assertEqual(data["messenger_connection"], state)
                    self.assertEqual(data.get("messenger_connect_url"), CONNECT_PREFIX + self.site.public_id if linked else None)
                    for secret in (b"secret-token", b"Secret Page Name", b"1000000000001"):
                        self.assertNotIn(secret, response.content)

    def test_it_is_the_dash_connection_routes_state(self):
        for stored in (None, "active", "invalid"):
            self.connect_row(self.site, stored)
            route = self.dash_get("inquiries/messenger/connection/").json()
            self.assertEqual(self.ask("member", "channels/").json()["messenger_connection"], route["status"])

    def test_another_stores_connection_is_never_read(self):
        self.connect_row(self.ben_site, "active", page="1000000000002")
        for way, response in self.both():
            self.assertEqual(response.json()["messenger_connection"], "unset", way)
        ben = self.o("inquiries/channels/", token=self.ben_token, host=BEN_HOST).json()
        self.assertEqual(ben["messenger_connection"], "active")
        self.assertNotIn("messenger_connect_url", ben)

    def test_no_address_without_a_dashboard_origin_or_a_configured_meta_app(self):
        for changes in ({"DASHBOARD_URL": ""}, {"DASHBOARD_URL": None}, {"META_MESSENGER_APP_ID": ""},
                        {"META_MESSENGER_APP_SECRET": ""}):
            with override_settings(**changes):
                for way, response in self.both():
                    with self.subTest(way=way, changes=changes):
                        self.assertEqual(set(response.json()), TAB_KEYS)

    def test_the_address_follows_the_setting(self):
        with override_settings(DASHBOARD_URL="https://dash-two.example.test/"):
            self.assertEqual(self.ask("member", "channels/").json()["messenger_connect_url"],
                             f"https://dash-two.example.test/inbox/settings/?site={self.site.public_id}")

    def test_a_closed_store_account_is_offered_no_address(self):
        # the owner's member session outlives the closed Account, which can no longer sign in to connect
        Account.objects.filter(pk=self.site.account_id).update(closed_at=timezone.now())
        data = self.ask("member", "channels/").json()
        self.assertEqual((set(data), data["messenger_connection"]), (TAB_KEYS, "unset"))

    def test_the_permission_is_the_accounts_own_site(self):
        self.assertTrue(api_owner._may_connect(self.site, self.site.account))
        self.assertFalse(api_owner._may_connect(self.site, self.ben_site.account))
        self.assertFalse(api_owner._may_connect(self.ben_site, self.site.account))

    def test_a_member_who_is_not_the_owner_learns_nothing(self):
        for token in ("", self.buyer_token, self.ben_token):
            response = self.o("inquiries/channels/", token=token)
            self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND))

    def test_a_failed_read_leaves_both_keys_out(self):
        for name in ("connection_of", "status_of"):
            with mock.patch(f"apps.inquiries.messenger_inbox.{name}", side_effect=DatabaseError("secret detail")), \
                    self.assertLogs("apps.inquiries.api_owner", "WARNING") as logs:
                for way, response in self.both():
                    self.assertEqual(set(response.json()), CHANNELS_KEYS | {"messenger_available"}, way)
            self.assertNotIn("secret detail", "".join(logs.output))

    def test_a_query_that_really_fails_is_rolled_back_to_its_savepoint(self):
        def broken(execute, sql, params, many, context):
            if 'FROM "inquiries_inquiryconnection"' in sql:
                sql = sql.replace('"inquiries_inquiryconnection"', '"no_such_table"')
            return execute(sql, params, many, context)

        for way in ("dash", "member"):
            with self.subTest(way=way), connection.execute_wrapper(broken), \
                    mock.patch.object(connection, "savepoint_rollback", wraps=connection.savepoint_rollback) as back, \
                    self.assertLogs("apps.inquiries.api_owner", "WARNING") as logs:
                response = self.ask(way, "channels/")
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(set(response.json()), CHANNELS_KEYS | {"messenger_available"})
                self.assertIn("OperationalError" if connection.vendor == "sqlite" else "ProgrammingError",
                              "".join(logs.output))
                back.assert_called_once()
                self.assertEqual(InquiryConversation.objects.filter(site=self.site).count(), 4)  # still usable


class ReviewerOwnerSessionTests(ReviewerCase):
    """The reviewer's owner session keeps its default-deny lists and Messenger-only narrowing, tab on or off."""

    def setUp(self):
        super().setUp()
        self.fm = conversation(self.site, MESSENGER, "a")
        self.em = conversation(self.site, EMAIL, "c")
        self.wc = make_stored(self.site).external_id
        self.client = self.signed_in_client()
        self.base = f"/v1/sites/{self.site.public_id}/inquiries/"

    def inbox(self, tail):
        return self.get(self.base + tail)

    def test_the_narrowing_and_the_deny_lists_are_the_same_on_and_off(self):
        for tab in (True, False):
            with self.subTest(tab=tab), override_settings(INQUIRY_MESSENGER_TAB_ENABLED=tab):
                for query in ("", "?channel=", "?channel=nosms"):
                    listed = self.inbox("conversations/" + query).json()
                    self.assertEqual([i["ref"] for i in listed["items"]], [self.fm], query)
                    self.assertEqual(listed["unread_total"], 1, query)
                    self.assertEqual(self.inbox("unread/" + query).json()["count"], 1, query)
                for channel in ("sms", "email"):
                    self.assertEqual(self.inbox(f"conversations/?channel={channel}").status_code, 403)
                    self.assertEqual(self.inbox(f"unread/?channel={channel}").status_code, 403)
                for tail in (f"conversations/{self.em}/", f"conversations/{self.wc}/", "sms/status/", "email/status/"):
                    self.assertEqual(self.inbox(tail).status_code, 403, tail)
                self.assertEqual(self.post(self.base + "bulk-close/", {"refs": [self.fm]}, client=self.client)
                                 .status_code, 403)
                self.assertEqual(self.inbox(f"conversations/{self.fm}/").status_code, 200)

    def test_the_allow_lists_are_exactly_these(self):
        inbox = "v1/sites/<site_id>/inquiries/"
        for tab in (True, False):
            with override_settings(INQUIRY_MESSENGER_TAB_ENABLED=tab):
                self.assertEqual(set(reviewer.ALLOWED_WRITES), {
                    ("POST", inbox + "messenger/connect/"), ("DELETE", inbox + "messenger/connection/"),
                    ("POST", inbox + "conversations/<ref>/reply/"), ("POST", inbox + "conversations/<ref>/read/"),
                    ("POST", inbox + "conversations/<ref>/close/"), ("POST", inbox + "conversations/<ref>/reopen/"),
                    ("POST", "v1/auth/logout/"),
                })
                self.assertEqual(set(reviewer.ALLOWED_READS), {
                    ("GET", "v1/me/"), ("GET", "v1/sites/"), ("GET", "v1/account/setup/"), ("GET", inbox + "channels/"),
                    ("GET", inbox + "messenger/start/"), ("GET", "v1/inquiries/messenger/callback/"),
                    ("GET", inbox + "messenger/pages/"), ("GET", inbox + "messenger/connection/"),
                    ("GET", inbox + "conversations/"), ("GET", inbox + "unread/"),
                    ("GET", inbox + "conversations/<ref>/"),
                })

    @override_settings(DASHBOARD_URL=DASH, INQUIRIES_CREDENTIALS_KEY=KEY)
    def test_the_reviewer_still_connects_a_page(self):
        base = self.base + "messenger/"
        for tab, suffix in ((True, f"&site={self.site.public_id}"), (False, "")):
            with self.subTest(tab=tab), override_settings(INQUIRY_MESSENGER_TAB_ENABLED=tab), \
                    mock.patch.object(messenger, "_transport", FakeMeta()):
                state = parse_qs(urlparse(self.get(base + "start/", self.client)["Location"]).query)["state"][0]
                back = self.get(f"/v1/inquiries/messenger/callback/?code=c&state={state}", self.client)
                self.assertEqual(back["Location"], f"{DASH}/settings/inbox/?messenger=pick{suffix}")
                connected = self.send("post", base + "connect/", {"page_id": PAGE_A}, client=self.client)
                self.assertEqual(connected.status_code, 200, connected.content)

    def test_messenger_by_name_and_the_key_follow_the_tab(self):
        with TAB_ON:
            listed = self.inbox("conversations/?channel=messenger").json()
            self.assertEqual([i["ref"] for i in listed["items"]], [self.fm])
            self.assertEqual(self.inbox("unread/?channel=messenger").json(),
                             {"count": 1, "messenger_available": True})
            channels = self.inbox("channels/").json()
            self.assertEqual(set(channels), CHANNELS_KEYS | {"messenger_available"})  # no state, no address
        with TAB_OFF:
            for tail in ("conversations/?channel=messenger", "unread/?channel=messenger"):
                response = self.inbox(tail)
                self.assertEqual((response.status_code, response.json()), (422, OLD_REFUSAL))
            self.assertEqual(self.inbox("unread/").json(), {"count": 1})
            self.assertNotIn("messenger_available", self.inbox("channels/").json())


@override_settings(**CONFIGURED, INQUIRIES_CREDENTIALS_KEY=KEY)
@switched_on
@messenger_on
class TwoStoreAccountTests(MessengerTestCase):
    """An account with two stores: the address and the Facebook return name the one being connected."""

    def setUp(self):
        super().setUp()
        self.newer = Site.objects.create(account=self.site.account, template=templates.SANTE, display_name="Second")
        self.newer_base = f"/v1/sites/{self.newer.public_id}/inquiries/"

    def returned(self, **extra):
        start = self.get(self.newer_base + "messenger/start/")
        state = parse_qs(urlparse(start["Location"]).query)["state"][0]
        return self.client.get("/v1/inquiries/messenger/callback/", {"state": state, "code": "AUTHCODE", **extra},
                               secure=True)["Location"]

    @TAB_ON
    def test_the_address_and_every_return_name_the_newer_store(self):
        self.assertRegex(self.newer.public_id, r"^site_[0-9a-z]{20}$")  # the only form the dash reads
        url = self.get(self.newer_base + "channels/").json()["messenger_connect_url"]
        self.assertEqual(url, f"{DASH}/inbox/settings/?site={self.newer.public_id}")
        named = f"&site={self.newer.public_id}"
        done = f"{DASH}/settings/inbox/?messenger="
        # the request's own `site` is never used
        self.assertEqual(self.returned(site=self.site.public_id), f"{done}pick{named}")
        self.assertEqual(self.returned(error="access_denied"), f"{done}error&code=cancelled{named}")
        self.meta.permissions = []
        self.assertEqual(self.returned(), f"{done}error&code=permission_missing{named}")

    @TAB_OFF
    def test_off_the_returns_are_as_before(self):
        done = f"{DASH}/settings/inbox/?messenger="
        self.assertEqual(self.returned(), f"{done}pick")
        self.assertEqual(self.returned(error="access_denied"), f"{done}error&code=cancelled")

    @TAB_ON
    def test_an_unverified_state_keeps_the_old_return(self):
        response = self.client.get("/v1/inquiries/messenger/callback/",
                                   {"state": "garbage", "code": "c", "site": self.newer.public_id}, secure=True)
        self.assertEqual(response["Location"], f"{DASH}/settings/inbox/?messenger=error&code=state_invalid")


# -- INQUIRY_MESSENGER_LIMIT_SITES (z8uq9n25hg) ---------------------------------------------------

UNLISTED = override_settings(INQUIRY_MESSENGER_LIMIT_SITES=("site_" + "z" * 20,))
WRONG_ID = override_settings(INQUIRY_MESSENGER_LIMIT_SITES=("not-a-site-id",))


@override_settings(DASHBOARD_URL=DASH, META_MESSENGER_APP_ID="123", META_MESSENGER_APP_SECRET="test-app-secret",
                   INQUIRY_MESSENGER_BROADCAST_ENABLED=True)
class LimitSitesTabTests(OwnerInboxCase):
    def setUp(self):
        super().setUp()
        self.fm = conversation(self.site, MESSENGER, "a")

    def answers(self):
        """(status, body) of every channels, unread and list answer, on both owner surfaces."""
        out = {}
        for tail in ("channels/", "unread/"):
            out["dash " + tail] = self.dash_get("inquiries/" + tail)
            out["store " + tail] = self.o("inquiries/" + tail)
        for channel in ("messenger", "nosms", "sms", "email", ""):
            out["dash unread " + channel] = self.dash_get(f"inquiries/unread/?channel={channel}")
            out["dash list " + channel] = self.dash_get(f"inquiries/conversations/?channel={channel}")
        for channel in ("messenger", "all", "nosms", ""):
            out["store unread " + channel] = self.o("inquiries/unread/", channel=channel)
            out["store list " + channel] = self.o("inquiries/conversations/", channel=channel)
        return {name: (r.status_code, r.json()) for name, r in out.items()}

    def test_an_unlisted_store_and_a_wrong_id_answer_as_with_the_switches_off(self):
        with TAB_OFF, override_settings(INQUIRY_MESSENGER_BROADCAST_ENABLED=False):
            off = self.answers()
        for name, limit in (("unlisted", UNLISTED), ("wrong id", WRONG_ID)):
            with self.subTest(name), TAB_ON, limit:
                got = self.answers()
                self.assertEqual(got, off)
                self.assertNotIn("messenger_available", got["store unread "][1])
                self.assertNotIn("messenger_broadcast_available", got["store channels/"][1])
                self.assertEqual(got["dash list messenger"], (422, OLD_REFUSAL))
                self.assertEqual(got["store list all"][1]["items"], [
                    i for i in got["store list "][1]["items"] if i["channel"] == SMS])

    @TAB_ON
    def test_a_listed_store_answers_as_with_an_empty_list(self):
        today = self.answers()
        self.assertIs(today["store channels/"][1]["messenger_broadcast_available"], True)
        self.assertIn(self.fm, [i["ref"] for i in today["store list all"][1]["items"]])
        with override_settings(INQUIRY_MESSENGER_LIMIT_SITES=(self.site_id,)):
            self.assertEqual(self.answers(), today)


class LimitSitesReviewerTests(ReviewerCase):
    @TAB_ON
    def test_a_listed_reviewer_store_is_unchanged(self):
        ref = conversation(self.site, MESSENGER, "a")
        client = self.signed_in_client()
        base = f"/v1/sites/{self.site.public_id}/inquiries/"

        def answers():
            return [(r.status_code, r.json()) for r in (
                self.get(base + tail, client) for tail in (
                    "channels/", "unread/", "unread/?channel=messenger", "conversations/",
                    "conversations/?channel=nosms", f"conversations/{ref}/"))]

        today = answers()
        with override_settings(INQUIRY_MESSENGER_LIMIT_SITES=(self.site.public_id,)):
            self.assertEqual(answers(), today)


@override_settings(**CONFIGURED, INQUIRIES_CREDENTIALS_KEY=KEY)
@switched_on
@messenger_on
class LimitSitesCallbackTests(MessengerTestCase):
    """The return from Facebook under INQUIRY_MESSENGER_LIMIT_SITES (z8uq9n25ne)."""

    def setUp(self):
        super().setUp()
        self.newer = Site.objects.create(account=self.site.account, template=templates.SANTE, display_name="Second")

    def returns(self):
        """Where Facebook's return sends the newer store: after a pick, a cancel and a missing permission."""
        def one(**extra):
            start = self.get(f"/v1/sites/{self.newer.public_id}/inquiries/messenger/start/")
            state = parse_qs(urlparse(start["Location"]).query)["state"][0]
            return self.client.get("/v1/inquiries/messenger/callback/",
                                   {"state": state, "code": "AUTHCODE", **extra}, secure=True)["Location"]

        out = [one(), one(error="access_denied")]
        granted, self.meta.permissions = self.meta.permissions, []
        out.append(one())
        self.meta.permissions = granted
        return out

    def test_an_unlisted_store_returns_as_with_the_tab_off_and_a_listed_one_with_its_site(self):
        done = f"{DASH}/settings/inbox/?messenger="
        plain = [f"{done}pick", f"{done}error&code=cancelled", f"{done}error&code=permission_missing"]
        with TAB_OFF:
            off = self.returns()
        self.assertEqual(off, plain)
        # another store of the same account is listed, this one is not
        with TAB_ON, override_settings(INQUIRY_MESSENGER_LIMIT_SITES=(self.site.public_id,)):
            self.assertEqual(self.returns(), off)
        with TAB_ON, override_settings(INQUIRY_MESSENGER_LIMIT_SITES=(self.newer.public_id,)):
            self.assertEqual(self.returns(), [f"{url}&site={self.newer.public_id}" for url in plain])


@override_settings(**CONFIGURED, INQUIRIES_CREDENTIALS_KEY=KEY, INQUIRY_MESSENGER_BROADCAST_ENABLED=True)
class UnlistedReviewerStoreTests(ReviewerCase):
    """A reviewer's session on a store that INQUIRY_MESSENGER_LIMIT_SITES leaves out (z8uq9n25ne)."""

    def test_an_unlisted_reviewer_store_answers_as_with_the_tab_off(self):
        ref = conversation(self.site, MESSENGER, "a")
        client = self.signed_in_client()
        base = f"/v1/sites/{self.site.public_id}/inquiries/"
        tails = ["channels/", f"conversations/{ref}/", "messenger/connection/"]
        tails += [f"{route}/{query}" for route in ("unread", "conversations")
                  for query in ("", "?channel=", "?channel=nosms", "?channel=messenger", "?channel=sms")]

        def answers():
            cache.clear()  # the callback below leaves a pick list behind, which connection/ would report
            out = {}
            for tail in tails:
                response = self.get(base + tail, client)
                out[tail] = (response.status_code, response.json())
            with mock.patch.object(messenger, "_transport", FakeMeta()):
                start = self.get(base + "messenger/start/", client)
                state = parse_qs(urlparse(start["Location"]).query)["state"][0]
                back = self.get(f"/v1/inquiries/messenger/callback/?code=c&state={state}", client)
            out["callback"] = (back.status_code, back["Location"])
            return out

        with TAB_OFF:
            off = answers()
        with TAB_ON, UNLISTED:
            self.assertEqual(answers(), off)
        with TAB_ON, override_settings(INQUIRY_MESSENGER_LIMIT_SITES=(self.site.public_id,)):
            listed = answers()
        # the comparison above means something: the same requests differ for a listed store
        differ = {name for name in off if listed[name] != off[name]}
        self.assertEqual(differ, {
            "channels/", "callback", "unread/", "unread/?channel=", "unread/?channel=nosms",
            "unread/?channel=messenger", "conversations/?channel=messenger"})
