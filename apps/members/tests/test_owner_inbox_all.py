"""`channel=all` of the owner's combined Inbox (ClickUp z8uq9n1kju): SMS, email and Messenger of this store in one
list, only the channels open now, on the Santé Dashboard owner routes alone. Every address here is made up."""
from datetime import timedelta

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.accounts.tests.test_reviewer_signin import ReviewerCase
from apps.inquiries.models import InquiryConversation, InquiryMessage
from apps.inquiries.stored import LIST_LIMIT
from apps.inquiries.tests.base import make_stored
from apps.members.models import Member
from apps.members.tests.base import NOT_FOUND
from apps.members.tests.test_messenger_tab import OLD_REFUSAL, conversation
from apps.members.tests.test_owner_inbox import BEN_HOST, OwnerInboxCase
from apps.inquiries.tests.test_sms_inbox import make_member

MESSENGER, SMS, EMAIL = InquiryConversation.MESSENGER, InquiryConversation.SMS, InquiryConversation.EMAIL
ALL_OPEN = override_settings(INQUIRY_MESSENGER_TAB_ENABLED=True, EMAIL_MARKETING_ENABLED=True)
# Each way one channel closes, with the channel it closes.
CLOSINGS = (
    (SMS, {"INQUIRY_SMS_ENABLED": False}),
    (SMS, {"SMS_GATEWAY_ENABLED": False}),
    (EMAIL, {"EMAIL_MARKETING_ENABLED": False}),
    (MESSENGER, {"INQUIRY_MESSENGER_TAB_ENABLED": False}),
    (MESSENGER, {"INQUIRY_MESSENGER_ENABLED": False}),
)


@ALL_OPEN
class AllChannelsCase(OwnerInboxCase):
    def setUp(self):
        super().setUp()
        InquiryConversation.objects.filter(pk=self.conv.pk).delete()
        now = timezone.now()
        self.refs = {}
        for minutes, (provider, tail) in enumerate(((SMS, "a"), (EMAIL, "b"), (MESSENGER, "c"))):
            self.refs[provider] = conversation(self.site, provider, tail)
            InquiryConversation.objects.filter(external_id=self.refs[provider]).update(
                last_message_at=now - timedelta(minutes=3 - minutes))
        self.webchat = make_stored(self.site).external_id  # the newest, and never in "all"

    def listed(self, channel="all", **fields):
        response = self.o("inquiries/conversations/", channel=channel, **fields)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def listed_refs(self, **fields):
        return [item["ref"] for item in self.listed(**fields)["items"]]

    def count(self, channel="all"):
        response = self.o("inquiries/unread/", channel=channel)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["count"]


class MixedListTests(AllChannelsCase):
    def test_the_three_channels_newest_first_and_never_website_chat(self):
        expected = [self.refs[MESSENGER], self.refs[EMAIL], self.refs[SMS]]
        data = self.listed()
        self.assertEqual([i["ref"] for i in data["items"]], expected)
        self.assertEqual([i["channel"] for i in data["items"]], [MESSENGER, EMAIL, SMS])
        self.assertEqual((data["unread_total"], self.count()), (3, 3))
        self.assertIsNone(data["stored_next_cursor"])
        self.assertEqual(self.listed_refs(q="Hello"), expected)
        self.assertEqual(self.listed_refs(q="Cebu"), [])  # the website chat's words

    def test_a_closed_channel_is_gone_from_the_list_the_search_and_both_counts(self):
        for closed, changes in CLOSINGS:
            with self.subTest(changes=changes), override_settings(**changes):
                expected = [self.refs[p] for p in (MESSENGER, EMAIL, SMS) if p != closed]
                data = self.listed()
                self.assertEqual([i["ref"] for i in data["items"]], expected)
                self.assertEqual(self.listed_refs(q="Hello"), expected)
                self.assertEqual((data["unread_total"], self.listed(q="Hello")["unread_total"], self.count()), (2, 2, 2))

    def test_no_open_channel_is_an_empty_list_and_zero(self):
        with override_settings(INQUIRY_SMS_ENABLED=False, EMAIL_MARKETING_ENABLED=False,
                               INQUIRY_MESSENGER_TAB_ENABLED=False):
            data = self.listed()
            self.assertEqual((data["items"], data["unread_total"], data["stored_next_cursor"]), ([], 0, None))
            self.assertEqual(self.listed_refs(q="Hello"), [])
            self.assertEqual(self.count(), 0)

    def test_the_count_is_the_open_unread_rows_of_the_list(self):
        for provider, tail in ((SMS, "d"), (EMAIL, "e"), (MESSENGER, "f")):
            done = conversation(self.site, provider, tail)
            InquiryConversation.objects.filter(external_id=done).update(status="closed")
        read = conversation(self.site, SMS, "9")
        InquiryConversation.objects.filter(external_id=read).update(unread=False)
        for changes in ({}, {"EMAIL_MARKETING_ENABLED": False}, {"INQUIRY_MESSENGER_TAB_ENABLED": False}):
            with self.subTest(changes=changes), override_settings(**changes):
                rows = len(self.listed_refs(unread="1", status="open"))
                self.assertEqual((self.listed()["unread_total"], self.count()), (rows, rows))
                self.assertEqual(rows, 3 - len(changes))


class PagingTests(AllChannelsCase):
    def test_every_row_exactly_once_over_equal_and_missing_times(self):
        at = timezone.now() - timedelta(hours=1)
        expected = set(self.refs.values())
        providers = (SMS, EMAIL, MESSENGER)
        for n in range(LIST_LIMIT * 2 + 5):
            provider = providers[n % 3]
            ref = InquiryConversation.REF_PREFIX[provider] + f"{n:024x}"
            InquiryConversation.objects.create(
                site=self.site, provider=provider, external_id=ref, stores_history=True, display_name="Same time",
                status="open", unread=True, last_message_at=None if n == 0 else at,
            )
            expected.add(ref)
        seen, cursor, pages = [], None, 0
        while True:
            data = self.listed(**({"stored_cursor": cursor} if cursor else {}))
            seen += [item["ref"] for item in data["items"]]
            pages += 1
            cursor = data["stored_next_cursor"]
            if not cursor:
                break
            self.assertLess(pages, 10)
        self.assertEqual(pages, 3)
        self.assertEqual(len(seen), len(set(seen)))
        self.assertEqual(set(seen), expected)
        self.assertEqual(seen[-1], InquiryConversation.REF_PREFIX[SMS] + "0" * 24)  # no time sorts last


class AllIsolationTests(AllChannelsCase):
    def test_no_distributors_and_no_other_stores_conversation(self):
        distributor = make_member(self.site, mobile="+639170000999", name="Dina Dist")
        Member.objects.filter(pk=distributor.pk).update(membership_type="distributor")
        theirs = [conversation(self.site, provider, tail) for provider, tail in ((SMS, "1"), (EMAIL, "2"), (MESSENGER, "3"))]
        InquiryConversation.objects.filter(external_id__in=theirs).update(member=distributor)
        ben_site, ben_token = self.ben()
        ben = [conversation(ben_site, provider, tail) for provider, tail in ((SMS, "4"), (EMAIL, "5"), (MESSENGER, "6"))]
        mine = [self.refs[p] for p in (MESSENGER, EMAIL, SMS)]
        self.assertEqual(self.listed_refs(), mine)
        self.assertEqual(self.listed_refs(q="Hello"), mine)
        self.assertEqual((self.listed()["unread_total"], self.count()), (3, 3))
        other = self.o("inquiries/conversations/", host=BEN_HOST, token=ben_token, channel="all").json()
        self.assertEqual(sorted(i["ref"] for i in other["items"]), sorted(ben))

    def test_anyone_but_the_owner_gets_404(self):
        _site, ben_token = self.ben()
        for label, kwargs in (("signed out", {"token": ""}), ("member", {"token": self.buyer_token}),
                              ("another owner", {"token": ben_token})):
            for tail in ("inquiries/conversations/", "inquiries/unread/"):
                with self.subTest(case=label, route=tail):
                    response = self.o(tail, channel="all", **kwargs)
                    self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND))


class OtherWordsTests(AllChannelsCase):
    def test_the_dash_routes_refuse_all_in_todays_words(self):
        for tail in ("conversations/", "unread/"):
            with self.subTest(tail=tail):
                response = self.dash_get(f"inquiries/{tail}?channel=all")
                self.assertEqual((response.status_code, response.json()), (422, OLD_REFUSAL))

    def test_the_owners_refusal_of_an_unknown_word_is_unchanged(self):
        for channel in ("x", "All", "ALL", "webchat"):
            for tail in ("inquiries/conversations/", "inquiries/unread/"):
                response = self.o(tail, channel=channel)
                self.assertEqual((response.status_code, response.json()), (422, OLD_REFUSAL), channel)

    def test_the_other_words_and_no_channel_answer_as_before(self):
        sms, email, fm, chat = self.refs[SMS], self.refs[EMAIL], self.refs[MESSENGER], self.webchat
        for channel, expected in (("sms", [sms]), ("nosms", [chat, fm, email]), ("email", [email]),
                                  ("messenger", [fm]), ("", [chat, fm, email, sms])):
            for changes in ({}, {"EMAIL_MARKETING_ENABLED": False}):  # stored emails stay under the old words
                with self.subTest(channel=channel, changes=changes), override_settings(**changes):
                    data = self.listed(channel=channel)
                    self.assertEqual([i["ref"] for i in data["items"]], expected)
                    self.assertEqual((data["unread_total"], self.count(channel)), (len(expected), len(expected)))


class QueryTests(AllChannelsCase):
    def test_all_costs_the_same_queries_as_no_channel(self):
        InquiryConversation.objects.filter(external_id=self.webchat).delete()
        self.listed(channel=None)  # warms the remembered table checks
        with CaptureQueriesContext(connection) as plain:
            without = self.listed(channel=None)
        with CaptureQueriesContext(connection) as filtered:
            with_all = self.listed()
        self.assertEqual(with_all["items"], without["items"])
        self.assertEqual(len(filtered), len(plain), [q["sql"] for q in filtered.captured_queries])


@override_settings(INQUIRY_MESSENGER_TAB_ENABLED=True, EMAIL_MARKETING_ENABLED=True)
class ReviewerAllTests(ReviewerCase):
    def test_a_reviewers_session_gains_nothing_from_all(self):
        self.client = self.signed_in_client()
        for tail in ("conversations/", "unread/"):
            response = self.get(f"/v1/sites/{self.site.public_id}/inquiries/{tail}?channel=all")
            self.assertEqual((response.status_code, response.json()), (422, OLD_REFUSAL), tail)


class LimitSitesAllTests(AllChannelsCase):
    """INQUIRY_MESSENGER_LIMIT_SITES (z8uq9n25hg): `all` of a store that is not listed."""

    def test_all_has_no_messenger_and_the_count_follows(self):
        self.assertEqual(self.count(), 3)
        with override_settings(INQUIRY_MESSENGER_LIMIT_SITES=("site_" + "z" * 20,)):
            listed = self.listed()
            self.assertEqual([i["ref"] for i in listed["items"]], [self.refs[EMAIL], self.refs[SMS]])
            self.assertEqual((listed["unread_total"], self.count()), (2, 2))
        with override_settings(INQUIRY_MESSENGER_LIMIT_SITES=(self.site_id,)):
            self.assertEqual((len(self.listed_refs()), self.count()), (3, 3))
