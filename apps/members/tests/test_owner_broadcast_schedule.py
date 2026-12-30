"""The scheduled Messenger broadcast through the Santé Dashboard (ClickUp z8uq9n1h19), /storefront/v1/member/owner/
inquiries/messenger/broadcasts/scheduled/... The service's rules are tested in
apps/inquiries/tests/test_broadcast_schedule.py."""
from datetime import timedelta
from unittest import mock

from django.utils import timezone

from apps.accounts.models import AccountAuditEvent
from apps.inquiries.models import InquiryBroadcast
from apps.members import owner_link
from apps.members.tests.test_owner_broadcast import BASE, OwnerBroadcastCase
from apps.members.tests.test_owner_inbox import BEN_HOST

SCHEDULED = BASE + "scheduled/"


class OwnerScheduleTests(OwnerBroadcastCase):
    def add(self, **extra):
        at = (timezone.now() + timedelta(days=1)).isoformat()
        return self.o(SCHEDULED + "add/", **{"request_id": "sch-00000001", "scheduled_at": at, "text": "Hello", **extra})

    def routes(self, broadcast_id="ibc_" + "a" * 20):
        return (
            (SCHEDULED, {}), (SCHEDULED + "add/", {"request_id": "sch-00000002", "scheduled_at": "x", "text": "x"}),
            (SCHEDULED + broadcast_id + "/update/", {"text": "x"}), (SCHEDULED + broadcast_id + "/cancel/", {}),
        )

    def test_the_owner_schedules_lists_edits_and_cancels_by_the_real_urls(self):
        response = self.add()
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(self.add().status_code, 200)
        broadcast_id = response.json()["id"]
        listed = self.o(SCHEDULED)
        self.assertEqual(listed.status_code, 200, listed.content)
        self.assertEqual([item["id"] for item in listed.json()["items"]], [broadcast_id])
        self.assertEqual(self.o(SCHEDULED, limit=1, cursor="x").json()["error"]["code"], "invalid_cursor")
        edited = self.o(SCHEDULED + broadcast_id + "/update/", text="Changed")
        self.assertEqual((edited.status_code, edited.json()["text"]), (200, "Changed"))
        cancelled = self.o(SCHEDULED + broadcast_id + "/cancel/")
        self.assertEqual((cancelled.status_code, cancelled.json()["state"]), (200, "cancelled"))
        detail = AccountAuditEvent.objects.get(event="messenger_broadcast_scheduled").detail
        self.assertEqual(detail["via"], owner_link.AUDIT_LABEL)

    def test_a_missing_field_is_400(self):
        response = self.o(SCHEDULED + "add/", request_id="sch-00000001")
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (400, "invalid_request"))

    def test_only_the_owner_of_this_store_and_another_store_is_404(self):
        broadcast_id = self.add().json()["id"]
        ben_site, ben_token = self.ben()
        ben = {"token": ben_token, "host": BEN_HOST}
        for tail, fields in self.routes(broadcast_id):
            for who in ({"token": self.buyer_token}, {"token": ""}, {"token": ben_token}, {"host": BEN_HOST}):
                response = self.o(tail, **{**fields, **who})
                self.assertEqual(response.status_code, 404, (tail, who))
        self.assertEqual(self.o(SCHEDULED, **ben).json()["items"], [])
        self.assertEqual(self.o(SCHEDULED + broadcast_id + "/update/", text="x", **ben).status_code, 404)
        self.assertEqual(self.o(SCHEDULED + broadcast_id + "/cancel/", **ben).status_code, 404)
        self.assertEqual(InquiryBroadcast.objects.get().state, "scheduled")

    def test_billing_only_is_403(self):
        with mock.patch("apps.members.api_owner_orders.billing.position", return_value=mock.Mock(billing_only=True)):
            for tail, fields in self.routes():
                response = self.o(tail, **fields)
                self.assertEqual((response.status_code, response.json()["error"]["code"]), (403, "billing_only"), tail)
