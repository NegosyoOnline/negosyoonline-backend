"""The Subscriber's product article editor: gates, validation, pictures, ordering and isolation."""
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings

from apps.accounts.tests.base import ORIGIN
from apps.catalog.tests.base import MEDIA, FakeMedia, image_file, make_product, switched_on
from apps.education.models import ProductArticle
from apps.sites.models import Site
from apps.sites.tests.api_base import SitesApiTestCase

MISSING = "part_00000000000000000000"


@switched_on
@override_settings(MEMBERS_ENABLED=True)
class ArticleOwnerCase(SitesApiTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.site_id = self.create_site()["id"]
        self.site = Site.objects.get(public_id=self.site_id)
        self.ben = self.other_client()
        self.ben_site_id = self.create_site(client=self.ben, subdomain="bens-store", display_name="Ben's")["id"]
        self.ben_site = Site.objects.get(public_id=self.ben_site_id)
        self.product = make_product()

    def url(self, tail="", site_id=None):
        return f"/v1/sites/{site_id or self.site_id}/product-articles/{tail}"

    def create(self, client=None, site_id=None, **fields):
        body = {"product_id": self.product.public_id, "title": "How to use it", **fields}
        return self.send("post", self.url(site_id=site_id), body, client=client)

    def make(self, site=None, **fields):
        values = {"title": "Fixture", "product": self.product, "site": site or self.site}
        return ProductArticle.objects.create(**{**values, **fields})

    def upload(self, article_id, tail="images/", client=None, site_id=None, file=None):
        return (client or self.client).post(
            self.url(f"{article_id}/{tail}", site_id), data={"file": file or image_file()},
            secure=True, HTTP_ORIGIN=ORIGIN,
        )


class GateTests(ArticleOwnerCase):
    def test_every_route_is_404_while_the_switch_is_off(self):
        article = self.make()
        with override_settings(MEMBERS_ENABLED=False):
            self.error(self.get(self.url()), 404, "not_found")
            self.error(self.create(), 404, "not_found")
            self.error(self.send("patch", self.url(f"{article.public_id}/"), {"title": "x"}), 404, "not_found")
            self.error(self.send("delete", self.url(f"{article.public_id}/")), 404, "not_found")
            self.error(self.upload(article.public_id), 404, "not_found")

    def test_signed_out_is_401(self):
        self.client.cookies.clear()
        self.assertEqual(self.get(self.url()).status_code, 401)
        self.assertEqual(self.create().status_code, 401)

    def test_a_site_that_is_not_santa_is_404(self):
        Site.objects.filter(pk=self.site.pk).update(template="other")
        self.error(self.get(self.url()), 404, "not_found")

    def test_answers_are_not_cached(self):
        self.assertEqual(self.get(self.url())["Cache-Control"], "no-store")


class CrudTests(ArticleOwnerCase):
    def test_create_list_update_delete(self):
        response = self.create(title="  How to use it ", summary="A short one", status="published", sort_order=2,
                               body=[{"type": "heading", "text": "Use"}, {"type": "text", "text": "Mix it."}])
        self.assertEqual(response.status_code, 201, response.content)
        article = response.json()
        self.assertEqual(article["title"], "How to use it")
        self.assertEqual(article["product"], {"id": self.product.public_id, "code": "FX-ALPHA",
                                              "name": "Fixture Alpha", "category": ""})
        self.assertEqual(set(article), {"id", "product", "title", "summary", "cover_url", "body", "status",
                                        "sort_order", "created_at", "updated_at"})
        self.assertTrue(article["id"].startswith("part_"))
        self.assertEqual(self.get(self.url()).json()["articles"][0]["id"], article["id"])
        patched = self.send("patch", self.url(f"{article['id']}/"), {"status": "draft", "title": "New"})
        self.assertEqual(patched.json()["status"], "draft")
        self.assertEqual(patched.json()["title"], "New")
        self.assertEqual(patched.json()["summary"], "A short one")  # untouched
        self.assertEqual(len(patched.json()["body"]), 2)
        self.assertEqual(self.send("delete", self.url(f"{article['id']}/")).json(), {"status": "deleted"})
        self.assertFalse(ProductArticle.objects.exists())

    def test_defaults_are_draft_and_order_one(self):
        article = self.create().json()
        self.assertEqual((article["status"], article["sort_order"], article["body"]), ("draft", 1, []))

    def test_ordering_is_sort_order_then_created(self):
        a = self.make(title="A", sort_order=2)
        b = self.make(title="B", sort_order=1)
        c = self.make(title="C", sort_order=1)
        ids = [x["id"] for x in self.get(self.url()).json()["articles"]]
        self.assertEqual(ids, [b.public_id, c.public_id, a.public_id])

    def test_bad_values_are_400(self):
        for fields in ({"title": ""}, {"title": "x" * 121}, {"summary": "x" * 201}, {"status": "live"},
                       {"sort_order": 0}, {"product_id": "prod_00000000000000000000"}, {"body": "no"}):
            with self.subTest(fields=fields):
                self.error(self.create(**fields), 400, "invalid_request")
        self.error(self.create(extra="x"), 400, "invalid_request")

    def test_a_deactivated_product_cannot_be_chosen(self):
        other = make_product(code="FX-OLD", name="Old", active=False)
        self.error(self.create(product_id=other.public_id), 400, "invalid_request")

    def test_patch_null_is_refused_not_ignored(self):
        article = self.make()
        for name in ("title", "status", "sort_order", "body", "product_id"):
            with self.subTest(name=name):
                self.error(self.send("patch", self.url(f"{article.public_id}/"), {name: None}), 400, "invalid_request")


class BodyTests(ArticleOwnerCase):
    def patch_body(self, body, article=None):
        article = article or self.make()
        return self.send("patch", self.url(f"{article.public_id}/"), {"body": body})

    def key(self, article, name="a"):
        return f"product-articles/{article.public_id.replace('_', '-')}/{name * 32}.png"

    def test_valid_blocks(self):
        article = self.make()
        body = [{"type": "heading", "text": "H"}, {"type": "text", "text": "T"},
                {"type": "image", "image_key": self.key(article), "alt": "a", "caption": "c"}]
        with override_settings(**MEDIA):
            response = self.patch_body(body, article)
        self.assertEqual(response.status_code, 200, response.content)
        image = response.json()["body"][2]
        self.assertEqual(image["image_key"], self.key(article))
        self.assertTrue(image["image_url"].startswith("https://media.example.test/product-articles/"))

    def test_invalid_blocks_are_400(self):
        article = self.make()
        other = self.make(title="Other")
        cases = [
            [{"type": "video", "text": "x"}], [{"type": "text"}], [{"type": "text", "text": ""}],
            [{"type": "heading", "text": "x" * 201}], [{"type": "text", "text": "x" * 5001}],
            [{"type": "text", "text": "x", "html": "<b>"}], ["text"], [{"text": "x"}],
            [{"type": "image", "image_key": "", "alt": ""}],
            [{"type": "image", "image_key": "catalog/products/" + "a" * 32 + ".png"}],
            [{"type": "image", "image_key": self.key(other)}],  # another article's picture
            [{"type": "image", "image_key": self.key(article), "alt": "x" * 201}],
            [{"type": "image", "image_key": self.key(article), "caption": "x" * 201}],
            [{"type": "image", "image_key": self.key(article), "text": "x"}],
            [{"type": "text", "text": "x"}] * 41,
        ]
        for body in cases:
            with self.subTest(body=str(body)[:60]):
                self.error(self.patch_body(body, article), 400, "invalid_request")

    def test_forty_blocks_are_allowed(self):
        self.assertEqual(self.patch_body([{"type": "text", "text": "x"}] * 40).status_code, 200)

    def test_text_is_kept_as_plain_text(self):
        response = self.patch_body([{"type": "text", "text": "<script>x</script>"}])
        self.assertEqual(response.json()["body"][0]["text"], "<script>x</script>")  # stored as is; clients escape

    def test_dropping_an_image_block_discards_the_stored_picture(self):
        with FakeMedia() as media:
            article = self.make()
            key = self.upload(article.public_id).json()["image_key"]
            self.patch_body([{"type": "image", "image_key": key}], article)
            with self.captureOnCommitCallbacks(execute=True):
                self.patch_body([], article)
            self.assertIn(key, media.deleted)


class PictureTests(ArticleOwnerCase):
    def test_cover_set_and_clear(self):
        article = self.make()
        with FakeMedia() as media:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.upload(article.public_id, "cover/")
            self.assertEqual(response.status_code, 200, response.content)
            key = ProductArticle.objects.get().cover_key
            self.assertTrue(key.startswith("product-articles/" + article.public_id.replace("_", "-") + "/"))
            self.assertTrue(response.json()["cover_url"].endswith(key))
            with self.captureOnCommitCallbacks(execute=True):
                cleared = self.send("delete", self.url(f"{article.public_id}/cover/"))
            self.assertIsNone(cleared.json()["cover_url"])
            self.assertEqual(media.deleted, [key])

    def test_replacing_the_cover_discards_the_old_one(self):
        article = self.make()
        with FakeMedia() as media:
            with self.captureOnCommitCallbacks(execute=True):
                self.upload(article.public_id, "cover/")
                first = ProductArticle.objects.get().cover_key
                self.upload(article.public_id, "cover/")
            self.assertIn(first, media.deleted)

    def test_body_image_upload_returns_key_and_url(self):
        article = self.make()
        with FakeMedia():
            response = self.upload(article.public_id)
        self.assertEqual(response.status_code, 201, response.content)
        data = response.json()
        self.assertEqual(set(data), {"image_key", "image_url"})
        self.assertTrue(data["image_key"].startswith("product-articles/"))

    def test_type_and_size_rules(self):
        article = self.make()
        for tail in ("cover/", "images/"):
            with FakeMedia() as media, self.subTest(tail=tail):
                text = SimpleUploadedFile("x.txt", b"hello", content_type="text/plain")
                self.error(self.upload(article.public_id, tail, file=text), 400, "invalid_request")
                big = SimpleUploadedFile("big.png", image_file().read() + b"0" * (2 * 1024 * 1024), content_type="image/png")
                self.error(self.upload(article.public_id, tail, file=big), 400, "invalid_request")
                self.assertEqual(media.files, {})
        with FakeMedia():
            empty = SimpleUploadedFile("e.png", b"", content_type="image/png")
            self.error(self.upload(article.public_id, "images/", file=empty), 400, "invalid_request")

    def test_store_not_configured_is_503(self):
        article = self.make()
        with override_settings(PUBLIC_BLOB_READ_WRITE_TOKEN="", PUBLIC_MEDIA_BASE_URL=""):
            self.error(self.upload(article.public_id), 503, "image_store_not_configured")

    def test_delete_discards_cover_and_body_pictures(self):
        with FakeMedia() as media:
            article = self.make()
            self.upload(article.public_id, "cover/")
            key = self.upload(article.public_id).json()["image_key"]
            self.send("patch", self.url(f"{article.public_id}/"), {"body": [{"type": "image", "image_key": key}]})
            cover = ProductArticle.objects.get().cover_key
            with self.captureOnCommitCallbacks(execute=True):
                self.send("delete", self.url(f"{article.public_id}/"))
            self.assertEqual(set(media.deleted), {cover, key})


class IsolationTests(ArticleOwnerCase):
    def test_another_sites_articles_are_never_seen_or_changed(self):
        mine, theirs = self.make(), self.make(site=self.ben_site, title="Ben's")
        listing = self.get(self.url()).json()["articles"]
        self.assertEqual([a["id"] for a in listing], [mine.public_id])
        self.assertNotIn(b"Ben's", self.get(self.url()).content)
        # my site, their article id
        for method, tail, body in (("patch", f"{theirs.public_id}/", {"title": "x"}),
                                   ("delete", f"{theirs.public_id}/", None),
                                   ("delete", f"{theirs.public_id}/cover/", None)):
            with self.subTest(method=method, tail=tail):
                self.error(self.send(method, self.url(tail), body), 404, "not_found")
        for tail in ("cover/", "images/"):
            with FakeMedia():
                self.error(self.upload(theirs.public_id, tail), 404, "not_found")
        # their site id with my session
        self.error(self.get(self.url(site_id=self.ben_site_id)), 404, "not_found")
        self.error(self.create(site_id=self.ben_site_id), 404, "not_found")
        self.error(self.send("patch", self.url(f"{theirs.public_id}/", self.ben_site_id), {"title": "x"}), 404, "not_found")
        theirs.refresh_from_db()
        self.assertEqual(theirs.title, "Ben's")
        self.assertEqual(ProductArticle.objects.count(), 2)

    def test_missing_id_is_404(self):
        self.error(self.send("patch", self.url(f"{MISSING}/"), {"title": "x"}), 404, "not_found")
