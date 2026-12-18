"""An image (an image asset's file, a video's poster) goes browser to store with a backend-signed
client token, then is attached. The HEAD of the stored object is mocked; no test reaches the network."""
from unittest import mock

from apps.media_library.models import MediaAsset
from apps.media_library.tests.base import MB, make_asset
from apps.media_library.tests.test_video_upload import HEAD, VideoTestCase, decode


class ImageDirectCase(VideoTestCase):
    def token(self, asset=None, kind="file", content_type="image/png"):
        asset = asset or self.image
        return self.send("post", self.url(f"{asset.public_id}/image/token/"),
                         {"kind": kind, "content_type": content_type})

    def attach(self, url, kind="file", ctype="image/png", size=5 * MB, asset=None, **extra):
        asset = asset or self.image
        with mock.patch(HEAD, return_value=(ctype, size)) as head:
            response = self.send("post", self.url(f"{asset.public_id}/image/attach/"),
                                 {"kind": kind, "url": url, **extra})
        return response, head

    def img_url(self, name="abc.png", asset=None, site_id=None):
        return self.blob_url(asset or self.image, name, site_id)


class ImageTokenTests(ImageDirectCase):
    def test_token_is_limited_to_the_type_ten_mb_and_the_asset_prefix(self):
        for ctype, ext in (("image/jpeg", ".jpg"), ("image/png", ".png"), ("image/webp", ".webp")):
            response = self.token(content_type=ctype)
            self.assertEqual(response.status_code, 200, response.content)
            body = response.json()
            claims = decode(body["client_token"])[3]
            self.assertEqual(claims["allowedContentTypes"], [ctype])
            self.assertEqual(claims["maximumSizeInBytes"], 10 * MB)
            self.assertTrue(claims["pathname"].startswith(self.prefix(self.image)))
            self.assertTrue(claims["pathname"].endswith(ext))
            self.assertEqual((body["max_bytes"], body["content_type"]), (10 * MB, ctype))
            self.assertEqual(body["headers"]["x-content-type"], ctype)

    def test_other_types_and_kinds_are_refused(self):
        for ctype in ("video/mp4", "image/gif", "image/svg+xml", "text/html", ""):
            self.assertEqual(self.token(content_type=ctype).status_code, 400, ctype)
        self.assertEqual(self.token(kind="thumb").status_code, 400)

    def test_poster_on_an_image_and_file_on_a_video_are_refused(self):
        self.assertEqual(self.token(self.image, kind="poster").status_code, 400)
        self.assertEqual(self.token(self.video, kind="file").status_code, 400)
        self.assertEqual(self.token(self.video, kind="poster").status_code, 200)

    def test_another_site_is_404_and_signed_out_is_401(self):
        bens = make_asset(self.ben_site, "Bens")
        self.assertEqual(self.token(bens).status_code, 404)
        self.client.cookies.clear()
        self.assertEqual(self.token().status_code, 401)


class ImageAttachTests(ImageDirectCase):
    def test_a_good_image_is_recorded_with_size_and_the_old_one_is_deleted(self):
        old = self.image.file_key
        with self.captureOnCommitCallbacks(execute=True):
            response, head = self.attach(self.img_url(), size=9 * MB, width=800, height=600)
        self.assertEqual(response.status_code, 200, response.content)
        row = MediaAsset.objects.get(pk=self.image.pk)
        self.assertEqual((row.file_key, row.file_size, row.width, row.height),
                         (f"{self.prefix(self.image)}abc.png", 9 * MB, 800, 600))
        head.assert_called_once()
        self.assertIn(old, self.store.deleted)

    def test_a_poster_goes_on_the_video(self):
        old = self.video.poster_key
        with self.captureOnCommitCallbacks(execute=True):
            response, _ = self.attach(self.img_url("p.webp", self.video), kind="poster", ctype="image/webp",
                                      asset=self.video)
        self.assertEqual(response.status_code, 200, response.content)
        row = MediaAsset.objects.get(pk=self.video.pk)
        self.assertEqual(row.poster_key, f"{self.prefix(self.video)}p.webp")
        self.assertEqual(row.file_key, "")
        self.assertIn(old, self.store.deleted)

    def test_wrong_prefix_is_refused_without_a_head(self):
        other = make_asset(self.site, "Other")
        bens = make_asset(self.ben_site, "Bens")
        for url in (self.img_url(asset=other), self.img_url(asset=bens, site_id=self.ben_site_id),
                    self.img_url(name="abc.mp4"), self.img_url(name="abc.gif"), self.img_url() + "?x=1",
                    f"{self.prefix(self.image)}abc.png", "https://evil.example/x.png", ""):
            response, head = self.attach(url)
            self.assertEqual(response.status_code, 400, url)
            head.assert_not_called()

    def test_wrong_type_and_oversize_are_refused_and_the_object_removed(self):
        for ctype, size in (("video/mp4", MB), ("image/gif", MB), ("image/jpeg", MB),  # type not matching .png
                            ("image/png", 10 * MB + 1), ("image/png", 0)):
            before = len(self.store.deleted)
            response, _ = self.attach(self.img_url(), ctype=ctype, size=size)
            self.assertEqual(response.status_code, 400, (ctype, size))
            self.assertIn("url", response.json()["error"]["fields"])
            self.assertEqual(self.store.deleted[before:], [f"{self.prefix(self.image)}abc.png"])
        self.assertEqual(self.attach(self.img_url(), size=10 * MB)[0].status_code, 200)

    def test_bad_dimensions_are_refused(self):
        for extra in ({"width": -1}, {"height": 20001}):
            response, head = self.attach(self.img_url(), **extra)
            self.assertEqual(response.status_code, 400)
            head.assert_not_called()

    def test_poster_on_an_image_and_file_on_a_video_are_refused(self):
        self.assertEqual(self.attach(self.img_url(), kind="poster")[0].status_code, 400)
        self.assertEqual(self.attach(self.img_url(asset=self.video), asset=self.video)[0].status_code, 400)

    def test_missing_object_is_502(self):
        from apps.media_library import store
        with mock.patch(HEAD, side_effect=store.StoreError("gone")):
            response = self.send("post", self.url(f"{self.image.public_id}/image/attach/"),
                                 {"kind": "file", "url": self.img_url()})
        self.error(response, 502, "image_not_confirmed")

    def test_another_site_is_404_and_signed_out_is_401(self):
        bens = make_asset(self.ben_site, "Bens")
        response, _ = self.attach(self.img_url(asset=bens, site_id=self.ben_site_id), asset=bens)
        self.assertEqual(response.status_code, 404)
        self.client.cookies.clear()
        self.assertEqual(self.attach(self.img_url())[0].status_code, 401)

    def test_the_multipart_route_still_works(self):
        self.assertEqual(self.upload(f"{self.image.public_id}/image/").status_code, 200)
