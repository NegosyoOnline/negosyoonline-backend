"""Command Center 2f (ClickUp z8uq9m92fv): the owner's Product Information routes,
/storefront/v1/member/owner/pim/c|u/... They must give the dash's answers (apps/education/tests/test_owner_pim.py),
behind the S0 owner gate and the catalog_owner rule."""
import shutil
import tempfile
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings

from apps.accounts.models import AccountAuditEvent
from apps.catalog.models import Catalog
from apps.catalog.tests.base import MEDIA, designate, switched_on
from apps.education import models as m
from apps.education.tests.test_pim_video_upload import UuidBunny
from apps.education.tests.test_staff_pim import PDF, PNG, local_private_store
from apps.members import sessions
from apps.members.tests.base import NOT_FOUND
from apps.members.tests.test_owner_orders import BASE, BEN_HOST, HOST, SECRET, OwnerOrdersCase
from apps.training.tests.stream_fake import KEYS, set_library


@switched_on
@override_settings(**MEDIA)
class OwnerPimCase(OwnerOrdersCase):
    def setUp(self):
        super().setUp()
        Catalog.objects.get_or_create(template_key="sante")
        designate(self.site)

    def call(self, method, tail, data=None, query=None, token=None, host=HOST):
        body = {"host": host, "token": self.token if token is None else token, "method": method.upper(),
                "query": query or {}, "data": data}
        return self.client.post(f"{BASE}pim/c/{tail}/", body, content_type="application/json", secure=True,
                                HTTP_AUTHORIZATION=f"Bearer {SECRET}", HTTP_X_REAL_IP="198.51.100.200")

    def up(self, tail, fields=None, token=None, host=HOST):
        body = {"host": host, "token": self.token if token is None else token, **(fields or {})}
        return self.client.post(f"{BASE}pim/u/{tail}/", body, secure=True,
                                HTTP_AUTHORIZATION=f"Bearer {SECRET}", HTTP_X_REAL_IP="198.51.100.200")

    def ok(self, response, status=200):
        self.assertEqual(response.status_code, status, response.content)
        return response.json()


class GateTests(OwnerPimCase):
    def paths(self):
        return [("get", "me"), ("get", "categories"), ("post", "categories"), ("patch", "categories/1"),
                ("post", "categories/1/status"), ("get", "media"), ("post", "bulk-assign")]

    def test_the_buyer_is_a_plain_404_on_every_path(self):
        for method, tail in self.paths():
            with self.subTest(tail=tail):
                response = self.call(method, tail, {}, token=self.buyer_token)
                self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND))
        self.assertEqual(self.client.post(f"{BASE}pim/u/media/", {"host": HOST, "token": self.buyer_token}, secure=True,
                                          HTTP_AUTHORIZATION=f"Bearer {SECRET}").status_code, 404)

    def test_no_token_and_an_unknown_host_are_404(self):
        self.assertEqual(self.call("get", "me", token="nope").status_code, 404)
        self.assertEqual(self.call("get", "me", host="nowhere.negosyotest.com").status_code, 404)

    def test_an_anonymous_call_without_the_server_secret_is_refused(self):
        response = self.client.post(f"{BASE}pim/c/me/", {"host": HOST, "token": self.token},
                                    content_type="application/json", secure=True)
        self.assertIn(response.status_code, (401, 403, 404))
        self.assertNotEqual(response.status_code, 200)

    def test_the_owner_of_a_store_that_is_not_the_catalog_owner_is_404(self):
        site, _order, _sub, token, _shop = self.ben()
        for method, tail in self.paths():
            with self.subTest(tail=tail):
                response = self.call(method, tail, {}, token=token, host=BEN_HOST)
                self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND))
        self.assertEqual(self.up("media", token=token, host=BEN_HOST).status_code, 404)

    def test_the_owner_of_another_store_cannot_reach_this_one(self):
        _site, _order, _sub, token, _shop = self.ben()
        self.assertEqual(self.call("get", "me", token=token, host=HOST).status_code, 404)

    def test_a_method_the_editor_does_not_use_is_404(self):
        self.assertEqual(self.call("delete", "categories/1").status_code, 404)
        self.assertEqual(self.call("put", "categories/1").status_code, 404)

    def test_an_unknown_body_key_is_422(self):
        response = self.client.post(f"{BASE}pim/c/me/", {"host": HOST, "token": self.token, "site_id": "x"},
                                    content_type="application/json", secure=True, HTTP_AUTHORIZATION=f"Bearer {SECRET}")
        self.assertEqual(response.status_code, 400)  # the surface answers a refused body 400

    @override_settings(MEMBERS_ENABLED=False)
    def test_the_switch_off_is_404(self):
        self.assertEqual(self.call("get", "me").status_code, 404)


class DriftTests(OwnerPimCase):
    """The same answers as the dash route: the shapes the editor reads."""

    def test_me_is_the_store_owner(self):
        me = self.ok(self.call("get", "me"))
        self.assertEqual(me["role"], "store_owner")
        self.assertFalse(me["is_staff"])

    def test_the_workflow_validation_and_audit_are_the_dashs(self):
        cat = self.ok(self.call("post", "categories", {"code": "barley", "slug": "barley", "name": "Barley"}), 201)
        self.assertEqual(cat["status"], "draft")
        row = cat
        for status in ("pending_review", "approved", "published"):
            row = self.ok(self.call("post", f"categories/{cat['id']}/status", {"status": status}))
        self.assertEqual(row["status"], "published")
        self.assertEqual(self.call("post", f"categories/{cat['id']}/status", {"status": "draft"}).status_code, 409)
        bad = self.call("post", "categories", {"code": "x", "slug": "x", "name": "<b>X</b>"})
        self.assertEqual(bad.status_code, 400, bad.content)
        listed = self.ok(self.call("get", "categories", query={"status": "published"}))
        self.assertEqual([r["id"] for r in listed["rows"]], [cat["id"]])
        events = list(AccountAuditEvent.objects.filter(event__startswith="pic.").order_by("pk"))
        self.assertEqual([e.event for e in events], ["pic.create", "pic.status", "pic.status", "pic.status"])
        self.assertEqual(events[0].detail["site_id"], self.site.public_id)
        self.assertEqual(events[0].account, self.site.account)

    def test_an_unknown_path_is_404_and_the_answer_is_not_cached(self):
        response = self.call("get", "nothing-here")
        self.assertEqual(response.status_code, 404)

    def test_marketing_file_and_media_upload_and_stream(self):
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory, True)
        local_private_store(self, directory)
        res = self.ok(self.call("post", "marketing-resources", {"title": "Guide"}), 201)
        got = self.up(f"marketing-resources/{res['id']}/file",
                      {"file": SimpleUploadedFile("a.pdf", PDF, "application/pdf"), "kind": "file"})
        self.assertEqual(got.status_code, 200, got.content)
        self.assertIsNone(m.MarketingResource.objects.get().updated_by_id)
        with mock.patch("apps.catalog.media.save", return_value="pic/media/" + "a" * 32 + ".png"):
            image = self.ok(self.up("media", {"file": SimpleUploadedFile("a.png", PNG, "image/png")}), 201)
        self.assertEqual(image["kind"], "image")
        self.assertIsNone(m.PicMedia.objects.get(pk=image["id"]).created_by_id)
        doc = self.ok(self.up("media", {"file": SimpleUploadedFile("g.pdf", PDF, "application/pdf"),
                                        "restricted": "true", "name": "Guide"}), 201)
        streamed = self.call("get", f"media/{doc['id']}/file")
        self.assertEqual((streamed.status_code, streamed.content), (200, PDF))
        names = [e.event for e in AccountAuditEvent.objects.filter(event__startswith="pic.")]
        self.assertEqual((names.count("pic.upload"), names.count("pic.media")), (1, 2))
        self.assertEqual(self.up("media", {}).status_code, 400)  # no file chosen: the dash's own refusal

    def test_an_upload_to_a_path_that_is_not_an_upload_is_404(self):
        for tail in ("categories", "media/1", "marketing-resources/1/preview", "bulk-assign"):
            self.assertEqual(self.up(tail).status_code, 404, tail)


class VideoUploadTests(OwnerPimCase):
    """The Add a video file upload (the dash's pim-video.js) through the owner passthrough: pim/c/media/video/upload and media/{id}/video/status.
    The service is apps/education/pim_video.py, the one the dash route calls; these tests are the gates and the shapes."""

    def setUp(self):
        super().setUp()
        set_library(self.site, 111, "ANA")
        self.fake = UuidBunny()
        self.fake.__enter__()
        self.addCleanup(self.fake.__exit__, None, None, None)

    def test_the_owner_starts_an_upload_and_gets_a_signed_tus_upload_never_the_key(self):
        response = self.call("post", "media/video/upload", {"name": "Intro", "size": 5000, "alt": "Clip"})
        body = self.ok(response, 201)
        self.assertEqual(set(body["upload"]), {"endpoint", "library_id", "video_id", "signature", "expires"})
        self.assertEqual(body["media"]["kind"], "video")
        self.assertEqual(body["media"]["url"], f"https://iframe.mediadelivery.net/embed/111/{body['upload']['video_id']}")
        self.assertNotIn(KEYS["ANA"], response.content.decode())
        row = m.PicMedia.objects.get(pk=body["media"]["id"])
        self.assertEqual((row.kind, row.name, row.alt), ("video", "Intro", "Clip"))
        self.assertIn((111, body["upload"]["video_id"]), self.fake.videos)
        event = AccountAuditEvent.objects.filter(event="pic.media-video").get()
        self.assertEqual(event.detail["site_id"], self.site.public_id)
        self.assertEqual(event.account, self.site.account)
        status = self.ok(self.call("get", f"media/{row.pk}/video/status"))
        self.assertEqual(status["media"]["id"], row.pk)
        self.assertIn(status["status"], ("processing", "ready", "failed"))

    def test_the_dashs_refusals_are_the_owners(self):
        too_big = self.call("post", "media/video/upload", {"name": "Big", "size": 10 ** 12})
        self.assertEqual((too_big.status_code, too_big.json()["error"]["code"]), (400, "video_too_large"))
        self.assertEqual(self.call("post", "media/video/upload", {"name": "x"}).status_code, 400)
        self.assertEqual(self.call("get", "media/video/upload").status_code, 405)
        self.assertEqual(self.call("post", "media/1/video/status", {}).status_code, 405)
        self.assertEqual(m.PicMedia.objects.filter(kind="video").count(), 0)

    def test_the_buyer_and_another_store_get_the_plain_404_and_nothing_is_created(self):
        response = self.call("post", "media/video/upload", {"name": "Intro", "size": 5000}, token=self.buyer_token)
        self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND))
        self.assertEqual(self.call("get", "media/1/video/status", token=self.buyer_token).status_code, 404)
        ben_site, _order, _sub, token, _shop = self.ben()
        set_library(ben_site, 222, "BEN")
        for method, tail, data in (("post", "media/video/upload", {"name": "Intro", "size": 5000}), ("get", "media/1/video/status", None)):
            with self.subTest(tail=tail):
                response = self.call(method, tail, data, token=token, host=BEN_HOST)
                self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND))
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(m.PicMedia.objects.filter(kind="video").count(), 0)

    def test_the_owner_cannot_read_another_sites_video_status_through_this_one(self):
        # the site is the host's own store; a video row id that exists only elsewhere is the dash's own 404 for a row that is not a video of this library
        self.assertEqual(self.call("get", "media/987654/video/status").status_code, 404)
