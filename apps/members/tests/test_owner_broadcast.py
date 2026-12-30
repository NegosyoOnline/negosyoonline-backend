"""The Messenger broadcast through the Santé Dashboard (ClickUp z8uq9n1e3m), /storefront/v1/member/owner/
inquiries/messenger/broadcasts/... It gives the dash's answers, behind the owner gate, as the site's Account.
The service's own rules are tested in apps/inquiries/tests/test_broadcast.py."""
import json
import re
from datetime import timedelta
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.utils import timezone

from apps.accounts.models import AccountAuditEvent
from apps.inquiries import broadcast, limiter
from apps.inquiries.models import InquiryBroadcast, InquiryConversation
from apps.inquiries.tests.test_broadcast import METHODS, UNLISTED, broadcast_counts, broadcast_paths
from apps.members import owner_link
from apps.members.tests.base import NOT_FOUND
from apps.members.tests.test_owner_inbox import BASE as MEMBER_BASE, BEN_HOST, HOST, OwnerInboxCase
from apps.storefront.tests.base import SECRET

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


@override_settings(INQUIRY_MESSENGER_BROADCAST_ENABLED=True)
class LimitSitesOwnerBroadcastTests(OwnerInboxCase):
    """INQUIRY_MESSENGER_LIMIT_SITES (z8uq9n25hg): every store dashboard broadcast route, from the URL table."""

    body, listed = OwnerBroadcastCase.body, OwnerBroadcastCase.listed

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
        done = InquiryBroadcast.objects.get(public_id=self.o(BASE, **self.body(self.listed())).json()["id"])
        broadcast.drain(done.pk)
        response = self.o(BASE + "scheduled/add/", request_id="sch-00000001", text="Later",
                          scheduled_at=(timezone.now() + timedelta(minutes=20)).isoformat())
        self.assertEqual(response.status_code, 201, response.content)
        self.scheduled_id = response.json()["id"]
        self.lists = self.listed()
        self.active_id = self.o(BASE, **self.body(self.lists, request_id="key-00000002")).json()["id"]

    def fields_for(self, url):
        """Exactly what this route's schema takes, so the answer comes from the gate and not from the schema."""
        when = (timezone.now() + timedelta(minutes=30)).isoformat()
        send = {"list_id": self.lists["list_id"], "request_id": "key-00000009", "text": "x"}
        later = {"request_id": "sch-00000009", "text": "x", "scheduled_at": when}
        tail = url.split("messenger/broadcasts/")[1]
        fields = {
            "": {**send, "all_except": []}, "picture/": {**send, "all_except": "[]"}, "scheduled/add/": later,
            "scheduled/add-picture/": later, f"scheduled/{self.scheduled_id}/picture/": {"text": "changed"},
            f"scheduled/{self.scheduled_id}/update/": {"text": "changed"},
        }.get(tail, {})
        return {"host": HOST, "token": self.token, **fields}

    def requests(self):
        paths = broadcast_paths(MEMBER_BASE)
        self.assertGreaterEqual(len(paths), 13, paths)
        for path in paths:
            ident = self.scheduled_id if "/scheduled/<" in path else self.active_id
            url = re.sub(r"<(?:\w+:)?broadcast_id>", ident, path)
            self.assertNotIn("<", url)
            for method in METHODS:
                yield method, url

    def answer(self, method, url):
        extra = {"secure": True, "HTTP_AUTHORIZATION": f"Bearer {SECRET}", "HTTP_X_REAL_IP": "198.51.100.200"}
        if url.endswith("picture/"):  # multipart, as the route reads it
            if method == "post":
                extra["data"] = {**self.fields_for(url),
                                 "image": SimpleUploadedFile("a.png", b"png", content_type="image/png")}
        elif method != "get":
            extra.update(data=json.dumps(self.fields_for(url)), content_type="application/json")
        response = getattr(self.client, method)(url, **extra)
        return response.status_code, response.content

    def test_every_route_answers_as_off_and_nothing_is_written_or_sent(self):
        requests = list(self.requests())
        with override_settings(INQUIRY_MESSENGER_BROADCAST_ENABLED=False):
            off = [self.answer(*request) for request in requests]
        self.assertEqual({status for status, _ in off} - {404, 405}, set())  # every body reached the gate
        before = broadcast_counts()
        with override_settings(INQUIRY_MESSENGER_LIMIT_SITES=UNLISTED):
            for request, expected in zip(requests, off):
                with self.subTest(method=request[0], url=request[1]):
                    self.assertEqual(self.answer(*request), expected)
        self.assertEqual(broadcast_counts(), before)

    def test_a_listed_store_answers_as_today(self):
        with override_settings(INQUIRY_MESSENGER_LIMIT_SITES=(self.site_id,)):
            for tail in ("latest/", "list/", "scheduled/", self.active_id + "/", self.active_id + "/stop/"):
                self.assertEqual(self.o(BASE + tail).status_code, 200, tail)

    def test_an_unlisted_billing_only_store_answers_404_as_off(self):
        with mock.patch("apps.sites.api.billing.position", return_value=mock.Mock(billing_only=True)):
            with override_settings(INQUIRY_MESSENGER_LIMIT_SITES=UNLISTED):
                self.assertEqual(self.o(BASE + "latest/").status_code, 404)
            with override_settings(INQUIRY_MESSENGER_LIMIT_SITES=(self.site_id,)):
                self.assertEqual(self.o(BASE + "latest/").status_code, 403)

    def test_another_stores_owner_answers_as_today_when_this_store_is_listed(self):
        ben_site, ben_token = self.ben()
        for who in ({"token": ben_token}, {"host": BEN_HOST}, {"token": ""}):
            with override_settings(INQUIRY_MESSENGER_LIMIT_SITES=(self.site_id,)):
                self.assertEqual(self.o(BASE + "latest/", **who).status_code, 404)
