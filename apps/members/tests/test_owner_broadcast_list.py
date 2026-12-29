"""The list of Messenger broadcasts through the Santé Dashboard (ClickUp z8uq9n1kju), /storefront/v1/member/owner/
inquiries/messenger/broadcasts/list/. The list's own rules are tested in
apps/inquiries/tests/test_broadcast_list.py."""
from unittest import mock

from django.test import override_settings

from apps.inquiries import api_owner as inbox
from apps.members.tests.base import NOT_FOUND
from apps.members.tests.test_owner_broadcast import BASE, OwnerBroadcastCase
from apps.members.tests.test_owner_inbox import BEN_HOST

LIST = BASE + "list/"


class OwnerBroadcastListTests(OwnerBroadcastCase):
    def make(self, key="key-00000001"):
        response = self.o(BASE, **self.body(self.listed(), request_id=key))
        self.assertEqual(response.status_code, 201, response.content)
        broadcast_id = response.json()["id"]
        self.assertEqual(self.o(BASE + broadcast_id + "/stop/").status_code, 200)
        return broadcast_id

    def test_the_owner_lists_and_pages_by_the_real_url(self):
        first, second = self.make(), self.make("key-00000002")
        response = self.o(LIST, limit=1)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response["Cache-Control"], "no-store")
        data = response.json()
        self.assertEqual(set(data), {"items", "next_cursor", "active", "messenger_image_available"})
        self.assertEqual([item["id"] for item in data["items"]], [second])
        rest = self.o(LIST, limit=1, cursor=data["next_cursor"]).json()
        self.assertEqual(([item["id"] for item in rest["items"]], rest["next_cursor"]), ([first], None))
        self.assertEqual(self.o(LIST, cursor="x").json()["error"]["code"], "invalid_cursor")
        self.assertEqual(self.o(LIST).json(), self.dash_get("inquiries/messenger/broadcasts/").json())

    def test_only_the_owner_of_this_store(self):
        self.make()
        ben_site, ben_token = self.ben()
        for who in ({"token": self.buyer_token}, {"token": ""}, {"token": ben_token}, {"host": BEN_HOST}):
            response = self.o(LIST, **who)
            self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND), who)
        self.ready(site=ben_site, page="222000222")
        self.assertEqual(self.o(LIST, token=ben_token, host=BEN_HOST).json()["items"], [])

    def test_billing_only_switch_off_and_read_limit(self):
        with mock.patch("apps.members.api_owner_orders.billing.position", return_value=mock.Mock(billing_only=True)):
            response = self.o(LIST)
            self.assertEqual((response.status_code, response.json()["error"]["code"]), (403, "billing_only"))
        with override_settings(INQUIRY_MESSENGER_BROADCAST_ENABLED=False):
            response = self.o(LIST)
            self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND))
        with mock.patch.object(inbox, "READ_LIMIT", 1):
            self.assertEqual(self.o(LIST).status_code, 200)
            self.assertEqual(self.o(LIST).status_code, 429)
