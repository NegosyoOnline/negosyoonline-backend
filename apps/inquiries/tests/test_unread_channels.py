"""The per-channel unread counts the Inbox needs: sms, email and the total (no channel = every channel),
on the dash route and on the Santé Dashboard's owner proxy."""
from unittest import mock

from apps.inquiries.models import InquiryConversation
from apps.inquiries.tests.base import make_stored
from apps.inquiries.tests.test_stored import StoredOwnerTestCase
from apps.members.tests.test_owner_inbox import OwnerInboxCase


def add(site, provider, n, **kw):
    ref = {"sms": "sm_", "email": "em_"}[provider] + str(n) * 24
    row = make_stored(site, ref=ref, **kw)
    InquiryConversation.objects.filter(pk=row.pk).update(provider=provider)
    return row


@mock.patch("apps.inquiries.switch.sms_ready", new=lambda: True)
class DashChannelCounts(StoredOwnerTestCase):
    def count(self, channel=None):
        url = self.base + "unread/" + (f"?channel={channel}" if channel is not None else "")
        return self.get(url).json()["count"]

    def test_email_sms_and_the_total(self):
        add(self.site, "sms", 1)
        add(self.site, "sms", 2)
        add(self.site, "email", 3)
        add(self.site, "email", 4, unread=False)
        add(self.site, "email", 5, status=InquiryConversation.CLOSED)
        # the webchat row from setUp is unread too
        self.assertEqual((self.count("sms"), self.count("email"), self.count("nosms")), (2, 1, 2))
        self.assertEqual(self.count(), 4)
        self.assertEqual(self.count(""), 4)

    def test_email_does_not_cross_sites(self):
        add(self.ben_site, "email", 6)
        self.assertEqual(self.count("email"), 0)

    def test_unread_total_follows_email(self):
        add(self.site, "email", 3)
        body = self.get(self.base + "conversations/?channel=email").json()
        self.assertEqual(body["unread_total"], 1)

    def test_a_bad_channel_is_still_refused(self):
        self.assertEqual(self.get(self.base + "unread/?channel=Email").status_code, 422)


@mock.patch("apps.inquiries.switch.sms_ready", new=lambda: True)
class OwnerProxyChannelCounts(OwnerInboxCase):
    def test_proxy_passes_email_and_matches_the_dash(self):
        add(self.site, "sms", 1)
        add(self.site, "email", 3)
        add(self.site, "email", 5, status=InquiryConversation.CLOSED)
        for channel, want in (("email", 1), ("sms", 1), ("nosms", 2)):
            with self.subTest(channel=channel):
                mine = self.o("inquiries/unread/", channel=channel).json()
                self.assertEqual(mine, {"count": want})
                self.assertEqual(mine, self.dash_get(f"inquiries/unread/?channel={channel}").json())
        self.assertEqual(self.o("inquiries/unread/").json(), {"count": 3})
