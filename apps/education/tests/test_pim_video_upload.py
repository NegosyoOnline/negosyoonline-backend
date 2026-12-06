"""A video file uploaded in the dashboard Media library (task z8uq9mqbqk): the owner route
/v1/sites/{site_id}/pim/media/video/upload/ and media/{id}/video/status/, over the fake Stream."""
import io
from unittest import mock

from django.db import IntegrityError
from django.test import override_settings

from apps.education import models as m
from apps.education import staff_validate as v
from apps.education.tests import test_owner_pim as owner
from apps.education.tests import test_staff_pim as staff
from apps.training import stream
from apps.training.tests.stream_fake import KEYS, FakeBunny, set_library

LIBRARY = 111


class UuidBunny(FakeBunny):
    """The fake with real-shaped (UUID) guids, as Bunny's are: a stored link must parse."""

    def create_video(self, library, title):
        self._guard("create", library)
        self.counter += 1
        guid = f"{library.id:08x}-0000-4000-8000-{self.counter:012x}"
        self.videos[(library.id, guid)] = {"status": stream.CREATED, "storage": 0, "bytes": b""}
        return guid


class UploadBase(owner.OwnerPimCase):
    def setUp(self):
        super().setUp()
        set_library(self.site, LIBRARY, "ANA")
        self.fake = UuidBunny()
        self.fake.__enter__()
        self.addCleanup(self.fake.__exit__, None, None, None)

    def start(self, body=None, **kw):
        return self.api("post", "media/video/upload/", body if body is not None else {"name": "Intro", "size": 5000}, **kw)

    def status(self, pk, **kw):
        return self.api("get", f"media/{pk}/video/status/", **kw)

    def videos(self):
        return list(m.PicMedia.objects.filter(kind=m.PicMedia.VIDEO))


class StartTests(UploadBase):
    def test_owner_upload_creates_the_row_in_its_own_library_and_signs_the_upload(self):
        res = self.start({"name": "Intro", "size": 5000, "alt": "Intro clip"})
        body = self.ok(res, 201)
        self.assertEqual(res["Cache-Control"], "no-store")
        row = m.PicMedia.objects.get(pk=body["media"]["id"])
        guid = body["upload"]["video_id"]
        self.assertEqual((row.kind, row.name, row.alt, row.restricted), ("video", "Intro", "Intro clip", False))
        self.assertEqual(row.url, f"https://iframe.mediadelivery.net/embed/{LIBRARY}/{guid}")
        self.assertEqual(v.bunny_video_url(row.url, "url"), row.url)  # the storefront reads it unchanged
        self.assertTrue(row.key.startswith("video/"))
        self.assertIsNone(row.created_by_id)
        self.assertIsNone(row.size)
        self.assertEqual(body["media"], {"id": row.pk, "key": row.key, "name": "Intro", "alt": "Intro clip",
                                         "kind": "video", "size": None, "url": row.url, "restricted": False})
        self.assertEqual((body["upload"]["library_id"], set(body["upload"])),
                         (LIBRARY, {"endpoint", "library_id", "video_id", "signature", "expires"}))
        self.assertNotIn(KEYS["ANA"], res.content.decode())
        self.assertIn((LIBRARY, guid), self.fake.videos)
        # one audit row, with ids only: no name, no content
        (event,) = self.events()
        self.assertEqual(event.event, "pic.media-video")
        self.assertEqual(event.detail, {"site_id": self.site_id, "kind": "media", "row_id": row.pk, "status": None})
        # and it is in the Media library list as a video
        listed = self.ok(self.api("get", "media/?kind=video"))["rows"]
        self.assertEqual([r["id"] for r in listed], [row.pk])

    def test_a_site_that_is_not_the_catalog_owner_gets_404_and_nothing_is_created(self):
        set_library(self.ben_site(), 222, "BEN")
        self.error(self.start(client=self.ben, site_id=self.ben_site_id), 404, "not_found")
        self.assertEqual(self.fake.calls, [])
        self.assertEqual((self.videos(), self.events()), ([], []))

    def ben_site(self):
        from apps.sites.models import Site
        return Site.objects.get(public_id=self.ben_site_id)

    def test_no_library_row_is_not_available_yet(self):
        from apps.training.models import StreamLibrary
        StreamLibrary.objects.all().delete()
        res = self.start()
        self.error(res, 503, "video_not_available")
        self.assertEqual(res.json()["error"]["message"], "Video uploads are not available yet.")
        self.assertEqual((self.videos(), self.events(), self.fake.calls), ([], [], []))

    def test_a_library_whose_key_variable_is_missing_is_not_available_yet(self):
        set_library(self.site, LIBRARY, "NOPE")
        self.error(self.start(), 503, "video_not_available")
        self.assertEqual((self.videos(), self.fake.calls), ([], []))

    def test_the_media_video_bunny_switch_is_not_read(self):
        with override_settings(MEDIA_VIDEO_BUNNY_ENABLED=False):
            self.ok(self.start(), 201)

    def test_too_large_and_bad_sizes_are_refused_before_anything_is_created(self):
        with override_settings(MEDIA_VIDEO_MAX_BYTES=1000):
            res = self.start({"name": "Big", "size": 1001})
            self.error(res, 400, "video_too_large")
            self.assertEqual(res.json()["error"]["field"], "size")
            self.assertEqual(res.json()["error"]["message"], "This video is too large to upload.")
            self.ok(self.start({"name": "Edge", "size": 1000}), 201)
        for size in (0, -5, "5000", None, True, 1.5):
            with self.subTest(size=size):
                self.error(self.start({"name": "X", "size": size}), 400, "invalid_request")
        self.error(self.start({"size": 5}), 400, "invalid_request")  # name required
        self.error(self.start({"name": "X", "size": 5, "url": "https://x.example"}), 400, "invalid_request")
        self.assertEqual(len(self.videos()), 1)
        self.assertEqual(len(self.fake.videos), 1)

    def test_a_bunny_failure_leaves_no_row_and_no_audit(self):
        self.fake.fail = {"create"}
        self.error(self.start(), 502, "video_failed")
        self.assertEqual((self.videos(), self.events()), ([], []))

    def test_a_row_failure_after_the_create_deletes_the_bunny_video(self):
        with mock.patch("apps.education.pim_video.catalog", side_effect=IntegrityError("x")):
            self.error(self.start(), 409, "conflict")
        self.assertEqual((self.videos(), self.events()), ([], []))
        self.assertEqual(len(self.fake.deleted), 1)
        self.assertEqual(self.fake.videos, {})

    def test_an_upload_from_another_origin_is_refused(self):
        self.assertEqual(self.start(HTTP_ORIGIN="https://evil.example").status_code, 403)
        self.assertEqual(self.fake.calls, [])

    def test_get_on_the_upload_route_is_405(self):
        self.error(self.api("get", "media/video/upload/"), 405, "method_not_allowed")


class StatusTests(UploadBase):
    def uploaded(self):
        return self.ok(self.start(), 201)

    def test_processing_then_ready_records_the_size(self):
        body = self.uploaded()
        pk, guid = body["media"]["id"], body["upload"]["video_id"]
        got = self.ok(self.status(pk))
        self.assertEqual((got["status"], got["media"]["id"], got["media"]["size"]), ("processing", pk, None))
        self.fake.upload_bytes(stream.Library(LIBRARY, "h", KEYS["ANA"]), guid, io.BytesIO(b"x" * 10), 10)
        got = self.ok(self.status(pk))
        self.assertEqual(got["status"], "ready")
        self.assertEqual(got["media"]["size"], 10)  # the fake reports the bytes it holds
        self.assertEqual(m.PicMedia.objects.get(pk=pk).size, 10)
        self.assertEqual(len(self.events()), 1)  # a status read is not audited

    def test_failed(self):
        body = self.uploaded()
        self.fake.videos[(LIBRARY, body["upload"]["video_id"])]["status_override"] = stream.ERROR
        self.assertEqual(self.ok(self.status(body["media"]["id"]))["status"], "failed")

    def test_another_library_a_non_video_or_an_unknown_row_is_404(self):
        elsewhere = self.ok(self.api("post", "media/", {
            "kind": "video", "name": "Other",
            "url": "https://iframe.mediadelivery.net/embed/999/aaaaaaaa-0000-4000-8000-000000000002"}), 201)
        image = m.PicMedia.objects.create(catalog=self.catalog_row(), key="pic/x.png", name="I", kind="image")
        calls = len(self.fake.calls)
        for pk in (elsewhere["id"], image.pk, 999999):
            with self.subTest(pk=pk):
                self.error(self.status(pk), 404, "not_found")
        self.assertEqual(self.fake.calls[calls:], [])  # Bunny is never asked about them

    def catalog_row(self):
        from apps.education.staff_kinds import catalog
        return catalog()

    def test_a_bunny_failure_is_502(self):
        body = self.uploaded()
        self.fake.fail = {"check"}
        self.error(self.status(body["media"]["id"]), 502, "video_failed")

    def test_no_library_is_not_available_and_a_non_owner_is_404(self):
        body = self.uploaded()
        from apps.training.models import StreamLibrary
        StreamLibrary.objects.all().delete()
        self.error(self.status(body["media"]["id"]), 503, "video_not_available")
        self.error(self.status(body["media"]["id"], client=self.ben, site_id=self.ben_site_id), 404, "not_found")

    def test_post_is_405(self):
        body = self.uploaded()
        self.error(self.api("post", f"media/{body['media']['id']}/video/status/", {}), 405, "method_not_allowed")


class StaffRouteTests(staff.PimBase):
    def test_hq_staff_get_a_clear_403_and_no_stream_call(self):
        with mock.patch.object(stream, "create_video") as create, mock.patch.object(stream, "get_video") as get:
            up = self.api("POST", "media/video/upload/", {"name": "Intro", "size": 5000})
            self.refused(up, 403, "upload_not_offered")
            self.assertIn("Paste a link", up.json()["error"]["message"])
            self.refused(self.get("media/1/video/status/"), 403, "upload_not_offered")
        create.assert_not_called()
        get.assert_not_called()
        self.assertFalse(m.PicMedia.objects.exists())

    def test_hq_still_pastes_a_link(self):
        row = self.ok(self.api("POST", "media/", {
            "kind": "video", "name": "Pasted",
            "url": "https://iframe.mediadelivery.net/embed/5/aaaaaaaa-0000-4000-8000-000000000001"}), 201)
        self.assertEqual(row["kind"], "video")
