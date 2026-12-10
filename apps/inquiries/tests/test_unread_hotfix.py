"""INBOX-BUBBLE-HOTFIX: the unread bubble counts only Open conversations (the owner list opens on
Open); a closed unread conversation is not counted, and counts again once reopened."""
from django.test import override_settings

from apps.inbox.tests.base import inbox_on
from apps.inquiries import stored
from apps.inquiries.models import InquiryConversation
from apps.inquiries.tests.test_stored import StoredOwnerTestCase
from apps.notifications.tests.base import gateway_on

SMS_REF = "sm_" + "1" * 24


@inbox_on
@gateway_on
@override_settings(INQUIRY_SMS_ENABLED=True)
class UnreadOpenOnlyTests(StoredOwnerTestCase):
    def setUp(self):
        super().setUp()
        # the base store's one unread conversation becomes a text conversation
        InquiryConversation.objects.filter(pk=self.conv.pk).update(
            provider=InquiryConversation.SMS, external_id=SMS_REF)
        self.path = self.base + f"conversations/{SMS_REF}/"

    def bubble(self):
        return self.get(self.base + "unread/?channel=sms").json()["count"]

    def list_total(self):
        return self.get(self.base + "conversations/?channel=sms").json()["unread_total"]

    def test_an_unread_open_sms_conversation_is_counted(self):
        self.assertEqual(stored.unread_count(self.site, channel="sms"), 1)
        self.assertEqual(self.bubble(), 1)
        self.assertEqual(self.list_total(), 1)

    def test_an_unread_closed_sms_conversation_is_not_counted(self):
        InquiryConversation.objects.filter(pk=self.conv.pk).update(status=InquiryConversation.CLOSED)
        self.assertEqual(stored.unread_count(self.site, channel="sms"), 0)
        self.assertEqual(stored.unread_count(self.site), 0)
        self.assertEqual(self.bubble(), 0)
        self.assertEqual(self.list_total(), 0)

    def test_closing_through_the_route_drops_the_bubble_and_reopening_restores_it(self):
        self.assertEqual(self.send("post", self.path + "close/").json()["status"], "closed")
        self.assertEqual((self.bubble(), self.list_total()), (0, 0))
        self.assertEqual(self.send("post", self.path + "reopen/").json()["status"], "open")
        self.assertEqual((self.bubble(), self.list_total()), (1, 1))
        self.assertEqual(stored.unread_count(self.site, channel="sms"), 1)
