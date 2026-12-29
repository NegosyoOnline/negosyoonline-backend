"""The Messenger broadcast through the Santé Dashboard (ClickUp z8uq9n1e3m), /storefront/v1/member/owner/
inquiries/messenger/broadcasts/... It gives the dash's answers, behind the owner gate, as the site's Account.
The service's own rules are tested in apps/inquiries/tests/test_broadcast.py."""
from datetime import timedelta
from unittest import mock

from django.test import override_settings
from django.utils import timezone

from apps.accounts.models import AccountAuditEvent
from apps.inquiries import broadcast, limiter
from apps.inquiries.models import InquiryBroadcast, InquiryConversation
from apps.members import owner_link
from apps.members.tests.base import NOT_FOUND
from apps.members.tests.test_owner_inbox import BEN_HOST, OwnerInboxCase

BASE = "inquiries/messenger/broadcasts/"


def open_person(site, row, n):
    at = timezone.now() - timedelta(hours=1)
    return InquiryConversation.objects.create(
        site=site, connection=row, provider=InquiryConversation.MESSENGER, psid=f"psid-{n}",
        page_id=row.external_page_id, external_id=f"fm_{n:024d}", stores_history=True, display_name=f"Person {n}",
        last_inbound_at=at, last_message_at=at,
    )


@override_settings(INQUIRY_MESSENGER_BROADCAST_ENABLED=True)
class OwnerBroadcastCase(OwnerInboxCase):
    def setUp(self):
        super().setUp()
        for target in (
            mock.patch.object(limiter, "acquire_bulk", lambda pk: True),
            mock.patch("apps.inquiries.tasks.broadcast_drain.delay"),
        ):
            target.start()
            self.addCleanup(target.stop)
        self.row = self.ready()
        self.person = open_person(self.site, self.row, 1)

    def body(self, listed, **extra):
        return {"list_id": listed["list_id"], "request_id": "key-00000001", "text": "Hello", "all_except": [], **extra}

    def listed(self, **kw):
        response = self.o(BASE + "audience/", **kw)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def test_ac2_the_owner_lists_confirms_watches_and_the_channels_say_it_is_there(self):
        self.assertIs(self.o("inquiries/channels/").json()["messenger_broadcast_available"], True)
        listed = self.listed()
        self.assertEqual(listed["count"], 1)
        response = self.o(BASE, **self.body(listed))
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(self.o(BASE, **self.body(listed)).status_code, 200)  # the same key again
        broadcast_id = response.json()["id"]
        row = InquiryBroadcast.objects.get()
        self.assertEqual(row.created_by, self.site.account)
        broadcast.drain(row.pk)
        for tail in ("latest/", broadcast_id + "/"):
            data = self.o(BASE + tail)
            self.assertEqual(data.status_code, 200, data.content)
            self.assertIn('"sent": 1', data.content.decode())
        self.assertEqual(self.o(BASE + broadcast_id + "/stop/").status_code, 409)
        detail = AccountAuditEvent.objects.get(event="messenger_broadcast_confirmed").detail
        self.assertEqual(detail["via"], owner_link.AUDIT_LABEL)

    def test_ac4_stop(self):
        broadcast_id = self.o(BASE, **self.body(self.listed())).json()["id"]
        response = self.o(BASE + broadcast_id + "/stop/")
        self.assertEqual((response.status_code, response.json()["state"], response.json()["not_sent"]),
                         (200, "stopped", 1))

    def test_a_missing_field_is_400(self):
        response = self.o(BASE, list_id="x")
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (400, "invalid_request"))

    def routes(self, broadcast_id="ibc_" + "a" * 20):
        return (
            (BASE + "audience/", {}), (BASE, {"list_id": "a", "request_id": "key-00000002", "text": "x", "all_except": []}),
            (BASE + "latest/", {}), (BASE + broadcast_id + "/", {}), (BASE + broadcast_id + "/stop/", {}),
        )

    def test_ac9_only_the_owner_of_this_store(self):
        broadcast_id = self.o(BASE, **self.body(self.listed())).json()["id"]
        ben_site, ben_token = self.ben()
        ben = {"token": ben_token, "host": BEN_HOST}
        for tail, fields in self.routes(broadcast_id):
            for who in ({"token": self.buyer_token}, {"token": ""}, {"token": ben_token}, {"host": BEN_HOST}):
                response = self.o(tail, **who, **fields)
                self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND), (tail, who))
        # Ben, in Ben's own store, sees nothing of mine
        self.ready(site=ben_site, page="222000222")
        self.assertEqual(self.listed(**ben)["count"], 0)
        self.assertIsNone(self.o(BASE + "latest/", **ben).json()["broadcast"])
        self.assertEqual(self.o(BASE + broadcast_id + "/", **ben).status_code, 404)
        self.assertEqual(self.o(BASE + broadcast_id + "/stop/", **ben).status_code, 404)
        self.assertEqual(InquiryBroadcast.objects.get().state, "waiting")

    def test_ac9_billing_only_is_403(self):
        with mock.patch("apps.members.api_owner_orders.billing.position", return_value=mock.Mock(billing_only=True)):
            for tail, fields in self.routes():
                response = self.o(tail, **fields)
                self.assertEqual((response.status_code, response.json()["error"]["code"]), (403, "billing_only"), tail)

    def test_ac11_switch_off_is_404_and_adds_no_key(self):
        on = self.o("inquiries/channels/").json()
        on.pop("messenger_broadcast_available")
        with override_settings(INQUIRY_MESSENGER_BROADCAST_ENABLED=False):
            self.assertEqual(self.o("inquiries/channels/").json(), on)
            for tail, fields in self.routes():
                response = self.o(tail, **fields)
                self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND), tail)
