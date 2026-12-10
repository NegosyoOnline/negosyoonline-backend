"""The unread count (the Inbox bubble, `unread_total`) counts only OPEN conversations: the list opens on Open, and
closing never clears the unread flag, so a closed unread one must not raise the bubble."""
from unittest import mock

from apps.inquiries.models import InquiryConversation
from apps.inquiries.tests.base import WC_REF, make_stored
from apps.inquiries.tests.test_stored import StoredOwnerTestCase


class UnreadOpenOnlyTests(StoredOwnerTestCase):
    def count(self):
        return self.get(self.base + "unread/").json()["count"]

    def total(self):
        return self.get(self.base + "conversations/").json()["unread_total"]

    def test_a_closed_unread_conversation_is_not_counted(self):
        self.assertEqual((self.count(), self.total()), (1, 1))
        self.send("post", self.base + f"conversations/{WC_REF}/close/")
        self.conv.refresh_from_db()
        self.assertTrue(self.conv.unread)  # closing does not clear unread
        self.assertEqual((self.count(), self.total()), (0, 0))

    def test_reopening_counts_it_again(self):
        self.send("post", self.base + f"conversations/{WC_REF}/close/")
        self.send("post", self.base + f"conversations/{WC_REF}/reopen/")
        self.assertEqual((self.count(), self.total()), (1, 1))

    def test_bulk_close_drops_the_count(self):
        other = make_stored(self.site, ref="wc_" + "7" * 24, unread=True)
        self.assertEqual(self.count(), 2)
        self.send("post", self.base + "bulk-close/", {"refs": [WC_REF, other.external_id]})
        self.assertEqual(self.count(), 0)

    @mock.patch("apps.inquiries.switch.sms_ready", new=lambda: True)
    def test_closed_unread_is_not_counted_per_channel(self):
        sms = make_stored(self.site, ref="sm_" + "5" * 24, unread=True, status=InquiryConversation.CLOSED)
        InquiryConversation.objects.filter(pk=sms.pk).update(provider=InquiryConversation.SMS)
        self.assertEqual(self.get(self.base + "unread/?channel=sms").json(), {"count": 0})
        InquiryConversation.objects.filter(pk=sms.pk).update(status=InquiryConversation.OPEN)
        self.assertEqual(self.get(self.base + "unread/?channel=sms").json(), {"count": 1})
