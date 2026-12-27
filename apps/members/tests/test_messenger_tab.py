"""The Messenger tab of every store's Inbox (ClickUp z8uq9myugw): the INQUIRY_MESSENGER_TAB_ENABLED switch, on the
dash owner routes and the Santé Dashboard owner routes. Every address here is made up."""
from unittest import mock

from django.conf import settings
from django.test import override_settings
from django.utils import timezone

from apps.accounts import reviewer
from apps.accounts.tests.test_reviewer_signin import ReviewerCase, stamp
from apps.inquiries.models import InquiryConversation, InquiryMessage
from apps.inquiries.switch import messenger_tab_open
from apps.inquiries.tests.base import make_stored
from apps.members.tests.test_owner_inbox import BEN_HOST, OwnerInboxCase

OLD_REFUSAL = {"error": {"code": "invalid_channel", "message": "Channel must be sms, nosms or email.",
                         "fields": {"channel": ["Channel must be sms, nosms or email."]}}}
CHANNELS_KEYS = {"webchat_enabled", "email_enabled", "paused_until", "chat_limit_reached", "webchat_available",
                 "contact_inbox_available", "sms_available", "sms_enabled"}
CHANNELS = (None, "", "sms", "nosms", "email", "messenger")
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
                    self.assertEqual(set(self.ask(way, "channels/").json()), CHANNELS_KEYS)
                    for tail in ("conversations/", "unread/"):
                        response = self.ask(way, tail, channel="messenger")
                        self.assertEqual((response.status_code, response.json()), (422, OLD_REFUSAL), tail)
                    for channel in CHANNELS[:-1]:
                        self.assertEqual(set(self.unread(way, channel).json()), {"count"}, channel)
                    self.assertNotIn("messenger_available", self.ask(way, "conversations/").json())

    def test_switching_the_tab_on_adds_only_the_one_key(self):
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

        off = answers()
        with TAB_ON:
            on = answers()
        for key, value in on.items():
            added = value.pop("messenger_available", None)
            self.assertIs(added, True if key[1] in ("channels", "unread") else None, key)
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
        lists = (reviewer.ALLOWED_READS, reviewer.ALLOWED_WRITES)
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
        self.assertEqual((reviewer.ALLOWED_READS, reviewer.ALLOWED_WRITES), lists)

    def test_messenger_by_name_and_the_key_follow_the_tab(self):
        with TAB_ON:
            listed = self.inbox("conversations/?channel=messenger").json()
            self.assertEqual([i["ref"] for i in listed["items"]], [self.fm])
            self.assertEqual(self.inbox("unread/?channel=messenger").json(),
                             {"count": 1, "messenger_available": True})
            self.assertIs(self.inbox("channels/").json()["messenger_available"], True)
        with TAB_OFF:
            for tail in ("conversations/?channel=messenger", "unread/?channel=messenger"):
                response = self.inbox(tail)
                self.assertEqual((response.status_code, response.json()), (422, OLD_REFUSAL))
            self.assertEqual(self.inbox("unread/").json(), {"count": 1})
            self.assertNotIn("messenger_available", self.inbox("channels/").json())
