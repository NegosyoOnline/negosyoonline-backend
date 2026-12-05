"""The member's product education reads: published only, own site only, ordered."""
from django.test import override_settings

from apps.catalog.tests.base import MEDIA, make_product
from apps.education.models import ProductArticle
from apps.members.tests.base import NOT_FOUND, NOT_SIGNED_IN, OTHER_HOST, MembersTestCase

MISSING = "part_00000000000000000000"


class MemberArticleTests(MembersTestCase):
    def setUp(self):
        super().setUp()
        self.product = make_product(code="FX-B", name="Barley One")

    def make(self, site=None, **fields):
        values = {"title": "Fixture", "product": self.product, "site": site or self.site, "status": "published"}
        return ProductArticle.objects.create(**{**values, **fields})

    def test_list_is_published_own_site_ordered(self):
        late = self.make(title="Late", sort_order=2)
        first = self.make(title="First", sort_order=1, summary="S")
        self.make(title="Draft", status="draft")
        self.make(site=self.other_site, title="Theirs")
        response = self.post("product-articles/", token=self.sign_in())
        self.assertEqual(response.status_code, 200, response.content)
        rows = response.json()["articles"]
        self.assertEqual([r["id"] for r in rows], [first.public_id, late.public_id])
        self.assertEqual(set(rows[0]), {"id", "title", "summary", "cover_url", "product"})
        self.assertEqual(rows[0]["product"], {"name": "Barley One", "category": ""})
        self.assertNotIn(b"Draft", response.content)
        self.assertNotIn(b"Theirs", response.content)

    def test_empty_list(self):
        self.assertEqual(self.post("product-articles/", token=self.sign_in()).json(), {"articles": []})

    @override_settings(**MEDIA)
    def test_detail_has_blocks_with_image_urls(self):
        key = "product-articles/x/" + "a" * 32 + ".png"
        article = self.make(cover_key=key, body=[
            {"type": "heading", "text": "H"}, {"type": "text", "text": "T"},
            {"type": "image", "image_key": key, "alt": "A", "caption": "C"}])
        response = self.post(f"product-articles/{article.public_id}/", token=self.sign_in())
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertTrue(data["cover_url"].startswith("https://media.example.test/"))
        self.assertEqual(data["body"][0]["text"], "H")
        self.assertEqual(data["body"][2]["alt"], "A")
        self.assertTrue(data["body"][2]["image_url"].startswith("https://media.example.test/"))
        self.assertNotIn("image_key", data["body"][2])
        self.assertIn("updated_at", data)

    def test_draft_other_site_and_missing_are_404(self):
        draft = self.make(status="draft")
        theirs = self.make(site=self.other_site)
        token = self.sign_in()
        for article_id in (draft.public_id, theirs.public_id, MISSING):
            with self.subTest(article_id=article_id):
                response = self.post(f"product-articles/{article_id}/", token=token)
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response.json(), NOT_FOUND)

    def test_a_session_of_another_host_does_not_read_this_site(self):
        self.make()
        token = self.sign_in()
        self.assertEqual(self.post("product-articles/", host=OTHER_HOST, token=token).status_code, 401)

    def test_gates(self):
        self.make()
        for path in ("product-articles/", f"product-articles/{MISSING}/"):
            with self.subTest(path=path):
                response = self.post(path, token="nope")
                self.assertEqual(response.status_code, 401)
                self.assertEqual(response.json(), NOT_SIGNED_IN)
                self.assertEqual(self.post(path, token="x", secret=None).status_code, 401)
                self.assertEqual(self.post(path, token="x", host="unknown.example.test").status_code, 404)
        token = self.sign_in()
        with override_settings(MEMBERS_ENABLED=False):
            self.assertEqual(self.post("product-articles/", token=token).status_code, 404)
