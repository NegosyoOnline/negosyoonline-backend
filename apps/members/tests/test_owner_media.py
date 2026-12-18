"""Command Center 2c (ClickUp z8uq9m92fv): the store owner's Media Library routes of the Santé Dashboard,
/storefront/v1/member/owner/media/... They must give the dash's answers (apps/media_library/api_owner.py), behind the
S0 owner gate, for the store's own assets only. Every name is made up."""
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings

from apps.media_library.models import MediaAsset
from apps.media_library.tests.base import (
    MISSING_ASSET, RW_SETTINGS, FakeStore, make_asset, png_file,
)
from apps.members.tests.base import NOT_FOUND
from apps.members.tests.test_owner_orders import BASE, HOST, SECRET, OwnerOrdersCase

NEW = {"title": "Barley promo", "asset_type": "image", "category": "promo", "crop_ratio": "1:1"}


class OwnerMediaCase(OwnerOrdersCase):
    def setUp(self):
        super().setUp()
        self.fake = FakeStore().__enter__()
        self.addCleanup(self.fake.__exit__, None, None, None)

    def upload(self, tail, token=None, host=HOST, file=None, **form):
        body = {"host": host, "token": self.token if token is None else token, "file": file or png_file(), **form}
        return self.client.post(BASE + tail, body, secure=True, HTTP_AUTHORIZATION=f"Bearer {SECRET}",
                                HTTP_X_REAL_IP="198.51.100.200")


class GateTests(OwnerMediaCase):
    def routes(self):
        a = make_asset(self.site, "Gate asset").public_id
        return [
            ("media/", {}), ("media/add/", NEW), ("media/reorder/", {"ids": [a]}),
            (f"media/{a}/update/", {"title": "x"}), (f"media/{a}/delete/", {}),
            (f"media/{a}/publish/", {}), (f"media/{a}/unpublish/", {}),
            (f"media/{a}/image/clear/", {}), (f"media/{a}/video/token/", {}),
            (f"media/{a}/image/token/", {"content_type": "image/png"}),
            (f"media/{a}/image/attach/", {"url": "https://x.test/y.png"}),
            (f"media/{a}/video/attach/", {"url": "https://x.test/y.mp4"}),
        ]

    def test_every_route_is_404_for_everyone_but_the_linked_owner(self):
        ben_site, _order, _sub, ben_token, _shop = self.ben()
        routes = self.routes()
        for label, kw in {"signed out": {"token": ""}, "garbage": {"token": "nope"},
                          "non-owner member": {"token": self.buyer_token}, "another site's owner": {"token": ben_token},
                          "unknown host": {"host": "nowhere.negosyotest.com"}}.items():
            for tail, fields in routes:
                with self.subTest(case=label, route=tail):
                    r = self.o(tail, **kw, **fields)
                    self.assertEqual((r.status_code, r.json()), (404, NOT_FOUND))
            with self.subTest(case=label, route="image"):
                a = MediaAsset.objects.get(title="Gate asset").public_id
                r = self.upload(f"media/{a}/image/", **{"token": kw.get("token", self.token), **({"host": kw["host"]} if "host" in kw else {})}, kind="file")
                self.assertEqual((r.status_code, r.json()), (404, NOT_FOUND))
        self.assertEqual(MediaAsset.objects.filter(site=self.site).count(), 1)  # nothing was added, changed or deleted
        self.assertEqual(self.fake.files, {})

    @override_settings(MEMBERS_ENABLED=False)
    def test_closed_while_members_are_off(self):
        self.assertEqual(self.o("media/").status_code, 404)

    def test_a_foreign_asset_is_404_for_the_owner(self):
        ben_site, *_ = self.ben()
        theirs = make_asset(ben_site, "Theirs").public_id
        for tail, fields in [(f"media/{theirs}/update/", {"title": "x"}), (f"media/{theirs}/delete/", {}),
                             (f"media/{theirs}/publish/", {}), (f"media/{MISSING_ASSET}/unpublish/", {})]:
            self.assertEqual(self.o(tail, **fields).status_code, 404, tail)
        self.assertTrue(MediaAsset.objects.filter(public_id=theirs).exists())

    def test_unknown_keys_and_shared_are_refused(self):
        self.assertEqual(self.o("media/add/", **NEW, shared=True).status_code, 400)
        a = make_asset(self.site, "Mine").public_id
        self.assertEqual(self.o(f"media/{a}/update/", shared=True).status_code, 400)


class ListTests(OwnerMediaCase):
    def test_the_list_has_the_dash_shape_and_only_this_stores_assets(self):
        ben_site, *_ = self.ben()
        make_asset(ben_site, "Theirs")
        make_asset(self.site, "Mine")
        make_asset(self.site, "Draft", published_at=None, active=False)
        r = self.o("media/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r["Cache-Control"], "no-store")
        self.assertEqual(sorted(a["title"] for a in r.json()["assets"]), ["Draft", "Mine"])
        dash = self.dash_get("media/")
        self.assertEqual(dash.status_code, 200)
        self.assertEqual(r.json()["assets"], dash.json()["assets"])  # drift: the same rows, key for key

    def test_no_private_url_or_credential_in_the_answer(self):
        make_asset(self.site, "Mine")
        text = self.o("media/").content.decode()
        for needle in ("blob_rw", "client_token", "secret"):
            self.assertNotIn(needle, text)


class WriteTests(OwnerMediaCase):
    def test_create_edit_publish_reorder_delete(self):
        r = self.o("media/add/", **NEW)
        self.assertEqual(r.status_code, 201, r.content)
        a = r.json()
        self.assertEqual((a["title"], a["published"]), ("Barley promo", False))
        self.assertEqual(self.o(f"media/{a['id']}/update/", title="Barley").json()["title"], "Barley")
        second = self.o("media/add/", **{**NEW, "title": "Second"}).json()
        r = self.o("media/reorder/", ids=[second["id"], a["id"]])
        self.assertEqual([x["title"] for x in r.json()["assets"]], ["Second", "Barley"])
        self.assertEqual(self.o(f"media/{a['id']}/publish/").status_code, 400)  # no file yet, as the dash
        r = self.o(f"media/{a['id']}/delete/")
        self.assertEqual((r.status_code, r.json()), (200, {"status": "deleted"}))
        self.assertFalse(MediaAsset.objects.filter(public_id=a["id"]).exists())

    def test_a_bad_value_is_the_dash_400_with_fields(self):
        r = self.o("media/add/", **{**NEW, "crop_ratio": "7:3"})
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (400, "invalid_request"))
        self.assertIn("crop_ratio", r.json()["error"]["fields"])

    def test_the_same_create_gives_the_same_shape_as_the_dash(self):
        mine = self.o("media/add/", **NEW).json()
        theirs = self.dash_post("media/", NEW)
        self.assertEqual(theirs.status_code, 201)
        self.assertEqual(set(mine), set(theirs.json()))


class FileTests(OwnerMediaCase):
    def test_an_image_goes_up_as_multipart_and_publishes(self):
        a = self.o("media/add/", **NEW).json()["id"]
        r = self.upload(f"media/{a}/image/", kind="file")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(r.json()["file_url"])
        self.assertEqual(len(self.fake.files), 1)
        self.assertEqual(self.o(f"media/{a}/publish/").json()["published"], True)

    def test_a_wrong_file_is_refused_like_the_dash(self):
        a = self.o("media/add/", **NEW).json()["id"]
        r = self.upload(f"media/{a}/image/", file=SimpleUploadedFile("x.png", b"not a picture"), kind="file")
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (400, "invalid_request"))
        self.assertIn("file", r.json()["error"]["fields"])
        self.assertEqual(self.fake.files, {})

    def test_thumbnail_can_be_cleared(self):
        a = self.o("media/add/", **NEW).json()["id"]
        self.assertEqual(self.upload(f"media/{a}/image/", kind="thumb").status_code, 200)
        self.assertEqual(self.o(f"media/{a}/image/clear/").status_code, 200)

    @override_settings(**RW_SETTINGS)
    def test_the_video_token_is_the_dash_one(self):
        v = self.o("media/add/", **{**NEW, "title": "Clip", "asset_type": "video"}).json()["id"]
        r = self.o(f"media/{v}/video/token/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r["Cache-Control"], "no-store")
        self.assertEqual(r.json()["method"], "PUT")
        self.assertTrue(r.json()["upload_url"].startswith("https://"))

    @override_settings(**RW_SETTINGS)
    def test_attach_refuses_a_url_of_another_asset_and_both_or_neither_keys(self):
        v = self.o("media/add/", **{**NEW, "title": "Clip", "asset_type": "video"}).json()["id"]
        self.assertEqual(self.o(f"media/{v}/video/attach/", url="https://evil.test/a.mp4").status_code, 400)
        self.assertEqual(self.o(f"media/{v}/video/attach/").status_code, 400)
        self.assertEqual(self.o(f"media/{v}/video/attach/", url="https://evil.test/a.mp4", video_id="abcdefgh12").status_code, 400)


class DirectImageTests(OwnerMediaCase):
    @override_settings(**RW_SETTINGS)
    def test_image_token_and_attach_through_the_owner_route(self):
        from unittest import mock

        from apps.media_library.tests.base import HEAD, rw_blob_url

        a = self.o("media/add/", **NEW).json()["id"]
        r = self.o(f"media/{a}/image/token/", kind="file", content_type="image/png")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual((r.json()["max_bytes"], r.json()["content_type"]), (10 * 1024 * 1024, "image/png"))
        self.assertEqual(self.o(f"media/{a}/image/token/", content_type="video/mp4").status_code, 400)
        self.assertEqual(self.o(f"media/{a}/image/token/").status_code, 400)
        self.assertEqual(self.o(f"media/{a}/image/token/", kind="poster", content_type="image/png").status_code, 400)
        url = rw_blob_url(self.site.public_id, a, "abc.png")
        with mock.patch(HEAD, return_value=("image/png", 6 * 1024 * 1024)):
            r = self.o(f"media/{a}/image/attach/", kind="file", url=url, width=10, height=20)
        self.assertEqual(r.status_code, 200, r.content)
        row = MediaAsset.objects.get(public_id=a)
        self.assertEqual((row.file_size, row.width, row.height), (6 * 1024 * 1024, 10, 20))
        ben_site, *_ = self.ben()
        theirs = make_asset(ben_site, "Theirs").public_id
        self.assertEqual(self.o(f"media/{theirs}/image/token/", content_type="image/png").status_code, 404)
        self.assertEqual(self.o(f"media/{theirs}/image/attach/", url=url).status_code, 404)
