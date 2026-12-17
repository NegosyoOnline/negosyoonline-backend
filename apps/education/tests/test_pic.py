"""The Product Information Center: snapshots, resolver, order link, member API, samples."""
from io import StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from apps.catalog.models import Catalog
from apps.catalog.tests.base import MEDIA, make_product, switched_on
from apps.common.errors import ApiError
from apps.education import editorial, order_link, pic
from apps.education import models as m
from apps.education.models import ProductArticle
from apps.members.models import DISTRIBUTOR_TYPE
from apps.members.tests.base import NOT_FOUND, NOT_SIGNED_IN, MembersTestCase

CAT = "pic/catalog/"
OVERRIDE_HIDDEN = "hidden"


@switched_on
@override_settings(**MEDIA)
class PicBase(MembersTestCase):
    def setUp(self):
        super().setUp()
        users = get_user_model().objects
        self.staff = users.create_user("hq-editor", "e@example.test", "pw", is_staff=True)
        self.catalog = Catalog.objects.get_or_create(template_key="sante")[0]
        self.token = self.sign_in()

    # builders: rows are made as drafts, then taken through the real review steps
    def go(self, row):
        return editorial.publish_now(row, self.staff)

    def category(self, slug="santebarley", **kw):
        return self.go(m.ProductCategory.objects.create(
            catalog=self.catalog, code=kw.pop("code", slug), slug=slug, name=kw.pop("name", "Santé Barley"),
            icon="leaf", **kw))

    def family(self, category, slug="barley", **kw):
        kw.setdefault("name", "Barley Stevia")
        row = m.ProductFamily.objects.create(catalog=self.catalog, category=category, slug=slug, **kw)
        return self.go(row)

    def variant(self, family, code="B-200", slug="canister", name="Santé Barley Canister", **kw):
        product = make_product(code=code, name=name)
        product.image_key = f"products/{code}.png"
        product.save()
        row = m.ProductVariant.objects.create(catalog=self.catalog, family=family, product=product, slug=slug, **kw)
        return self.go(row)

    def detail(self, slug="canister", token=None):
        return self.post(f"pic/products/{slug}/", token=token or self.token)

    def make_distributor(self):
        m_ = self.member
        m_.membership_type = DISTRIBUTOR_TYPE
        m_.save(update_fields=["membership_type"])


class WorkflowTests(PicBase):
    def test_review_before_publish_and_audit_fields(self):
        cat = m.ProductCategory.objects.create(catalog=self.catalog, code="b", slug="b", name="B")
        with self.assertRaises(ApiError):
            editorial.publish(cat, self.staff)  # not reviewed
        editorial.submit(cat, self.staff)
        with self.assertRaises(ApiError):
            editorial.publish(cat, self.staff)  # pending, not approved
        editorial.approve(cat, self.staff)
        row = editorial.publish(cat, self.staff)
        self.assertEqual((row.status, row.reviewed_by, row.published_by), ("published", self.staff, self.staff))
        self.assertIsNotNone(row.reviewed_at)
        self.assertIsNotNone(row.published_at)
        self.assertEqual(row.published_data["slug"], "b")

    def test_only_staff(self):
        cat = m.ProductCategory.objects.create(catalog=self.catalog, code="b", slug="b", name="B")
        plain = get_user_model().objects.create_user("plain", "p@example.test", "pw")
        for call in (editorial.submit, editorial.approve, editorial.publish, editorial.archive):
            with self.assertRaises(ApiError) as caught:
                call(cat, plain)
            self.assertEqual(caught.exception.status, 403)

    def test_no_html(self):
        cat = m.ProductCategory.objects.create(catalog=self.catalog, code="b", slug="b", name="B",
                                               description="<script>alert(1)</script>")
        with self.assertRaises(ApiError) as caught:
            editorial.publish_now(cat, self.staff)
        self.assertEqual(caught.exception.status, 400)

    def test_editing_a_published_row_keeps_the_live_version_and_archive_removes_it(self):
        cat = self.category()
        fam = self.family(cat, short_description="Live text")
        self.variant(fam)
        fam.short_description = "Draft text"
        fam.save()
        editorial.mark_edited(fam, self.staff)
        fam.refresh_from_db()
        self.assertEqual(fam.status, "draft")
        self.assertEqual(self.detail().json()["short_description"], "Live text")
        editorial.archive(fam, self.staff)
        self.assertEqual(self.detail().status_code, 404)


class VisibilityTests(PicBase):
    def test_unpublished_never_appears(self):
        cat = self.category()
        fam = self.family(cat)
        draft_product = make_product(code="D-1", name="Draft Product")
        m.ProductVariant.objects.create(catalog=self.catalog, family=fam, product=draft_product, slug="draft")
        self.variant(fam)
        self.assertEqual([p["slug"] for p in self.post(CAT, token=self.token).json()["products"]], ["canister"])
        self.assertEqual(self.detail("draft").status_code, 404)
        self.assertEqual(self.detail("draft").json(), NOT_FOUND)

    def test_variant_of_unpublished_family_or_category_is_hidden(self):
        cat = m.ProductCategory.objects.create(catalog=self.catalog, code="b", slug="b", name="B")
        fam = m.ProductFamily.objects.create(catalog=self.catalog, category=cat, slug="f", name="F")
        product = make_product()
        variant = m.ProductVariant.objects.create(catalog=self.catalog, family=fam, product=product, slug="v")
        with self.assertRaises(ApiError):
            editorial.publish_now(variant, self.staff)  # the family is not published
        self.assertEqual(self.post(CAT, token=self.token).json()["total"], 0)

    def test_gates(self):
        self.assertEqual(self.post(CAT, token="nope").json(), NOT_SIGNED_IN)
        self.assertEqual(self.post(CAT, token=self.token, host="unknown.example.test").status_code, 404)
        self.assertEqual(self.post(CAT, token="x", secret=None).status_code, 401)

    def test_catalog_isolation(self):
        other = Catalog.objects.create(template_key="other")
        cat = m.ProductCategory.objects.create(catalog=other, code="x", slug="x", name="X")
        editorial.publish_now(cat, self.staff)
        fam = editorial.publish_now(m.ProductFamily.objects.create(catalog=other, category=cat, slug="f", name="F"), self.staff)
        product = make_product(code="O-1", name="Other", key="other")
        editorial.publish_now(m.ProductVariant.objects.create(catalog=other, family=fam, product=product, slug="o"), self.staff)
        body = self.post(CAT, token=self.token).json()
        self.assertEqual(body["total"], 0)
        self.assertEqual(self.detail("o").status_code, 404)

    def test_master_content_has_no_site_column(self):
        # Content belongs to the Catalog, so every Santé site reads the same published rows.
        for model in (m.ProductCategory, m.ProductFamily, m.ProductVariant, m.Ingredient, m.HealthTopic,
                      m.ResearchPublication, m.MarketingResource, m.Certification):
            self.assertFalse(any(f.name == "site" for f in model._meta.get_fields()), model)

    def test_store_articles_are_this_sites_published_rows(self):
        var = self.variant(self.family(self.category()))
        mine = ProductArticle.objects.create(site=self.site, product=var.product, title="Mine", status="published")
        ProductArticle.objects.create(site=self.site, product=var.product, title="Draft", status="draft")
        ProductArticle.objects.create(site=self.other_site, product=var.product, title="Theirs", status="published")
        rows = self.detail().json()["store_articles"]
        self.assertEqual([r["id"] for r in rows], [mine.public_id])


class ResolverTests(PicBase):
    def test_inherit_override_hidden(self):
        family = {"tagline": "T", "short_description": "S", "content": {"highlights": ["a"], "usage": {"x": 1}}}
        variant = {"overrides": {"set": {"highlights": ["b"]}, "hidden": ["usage"]}}
        self.assertEqual(pic.resolve(family, variant, "tagline"), ("T", "family"))
        self.assertEqual(pic.resolve(family, variant, "highlights"), (["b"], "variant"))
        self.assertEqual(pic.resolve(family, variant, "usage"), (None, "hidden"))
        self.assertEqual(pic.resolve(family, {}, "usage"), ({"x": 1}, "family"))
        self.assertEqual(pic.resolve(family, {}, "about"), (None, "family"))  # unset is not hidden

    def test_in_api(self):
        steps = {"steps": [{"title": "Mix", "text": "Mix it"}], "recommended": "r", "storage": "", "precautions": []}
        fam = self.family(self.category(), tagline="Family tag",
                          content={"highlights": ["f1", "f2"], "usage": steps})
        self.variant(fam, slug="canister", overrides={"set": {"highlights": ["v1"], "tagline": "Own tag"}})
        self.variant(fam, code="B-30", slug="box", name="Box", overrides={"hidden": ["usage"]})
        a, b = self.detail("canister").json(), self.detail("box").json()
        self.assertEqual((a["highlights"], a["tagline"]), (["v1"], "Own tag"))
        self.assertEqual(a["usage"]["steps"][0], {"n": 1, "title": "Mix", "text": "Mix it", "image": None})
        self.assertEqual((b["highlights"], b["tagline"]), (["f1", "f2"], "Family tag"))
        self.assertIsNone(b["usage"])


class OptionalSectionTests(PicBase):
    def test_sparse_product_has_null_sections(self):
        self.variant(self.family(self.category()))
        body = self.detail().json()
        for key in ("about", "health", "ingredients", "usage", "quality", "research", "distributor"):
            self.assertIsNone(body[key], key)
        for key in ("highlights", "faqs", "downloads"):
            self.assertEqual(body[key], [], key)
        self.assertEqual([f["label"] for f in body["quick_facts"]], ["Category"])
        self.assertNotIn("breadcrumbs", body)
        self.assertEqual(body["gallery"][0]["url"], "https://media.example.test/products/B-200.png")
        for forbidden in ("price", "stock", "cart", "srp"):
            self.assertNotIn(forbidden, str({k: v for k, v in body.items() if k != "order"}).lower().replace("store_articles", ""))

    def test_full_sections(self):
        cat = self.category()
        ing = self.go(m.Ingredient.objects.create(catalog=self.catalog, slug="bg", name="Barley grass", short="s"))
        fam = self.family(cat, content={
            "about": {"blocks": [{"type": "p", "text": "About"}]}, "highlights": list("abcdefg"),
            "quick_facts": [{"label": "Form", "value": "Powder"}, {"label": "Empty", "value": ""}],
            "nutrition": {"serving_size": "5g", "servings": "40", "rows": [{"label": "Energy", "amount": "20", "unit": "kcal", "dv": ""}]},
            "usage": {"steps": [], "recommended": "Daily", "storage": "", "precautions": []},
            "quality": {"blocks": [{"type": "p", "text": "Q"}]}})
        m.FamilyIngredient.objects.create(family=fam, ingredient=ing)
        self.go(fam)
        self.variant(fam)
        faq = m.ProductFaq.objects.create(family=fam, question="Q?", answer_blocks=[{"type": "p", "text": "A"}])
        self.go(faq)
        cert = m.Certification.objects.create(catalog=self.catalog, name="Cert", scope="facility")
        cert.families.add(fam)
        self.go(cert)
        body = self.detail().json()
        self.assertEqual(len(body["highlights"]), 5)
        self.assertEqual([f["label"] for f in body["quick_facts"]], ["Category", "Form"])
        self.assertEqual(body["ingredients"]["cards"][0]["name"], "Barley grass")
        self.assertEqual(body["ingredients"]["nutrition"]["servings"], "40")
        self.assertEqual(body["usage"]["recommended"], "Daily")
        self.assertEqual(body["quality"]["certifications"][0]["scope"], "facility")
        self.assertEqual(body["faqs"], [{"q": "Q?", "a_blocks": [{"type": "p", "text": "A"}], "category": None}])


class FeaturedVideoTests(PicBase):
    URL = "https://iframe.mediadelivery.net/embed/000000/00000000-0000-0000-0000-00000000000"

    def setUp(self):
        super().setUp()
        for key in ("video/a", "video/b", "video/c"):
            m.PicMedia.objects.create(catalog=self.catalog, key=key, name=key.upper(), kind="video",
                                      url=f"{self.URL}{key[-1]}")

    def videos(self, content, overrides=None, case="x"):
        self.n = getattr(self, "n", 0) + 1
        fam = self.family(self.category(slug=f"cat{self.n}", code=f"C{self.n}"), slug=f"fam{self.n}", content=content)
        self.variant(fam, code=f"V{self.n}", slug=f"var{self.n}", overrides=overrides or {})
        return [(v["title"], v["url"], v["featured"]) for v in self.detail(f"var{self.n}").json()["videos"]]

    def test_featured_only_shows_on_its_own(self):
        self.assertEqual(self.videos({"featured_video": "video/a"}), [("VIDEO/A", f"{self.URL}a", True)])

    def test_featured_also_listed_appears_once_first_with_its_text(self):
        got = self.videos({"featured_video": "video/b", "videos": [
            {"key": "video/a", "title": "One"}, {"key": "video/b", "title": "Two"}, {"key": "video/c", "title": "Three"}]})
        self.assertEqual(got, [("Two", f"{self.URL}b", True), ("One", f"{self.URL}a", False),
                               ("Three", f"{self.URL}c", False)])

    def test_featured_leads_other_videos_in_order(self):
        got = self.videos({"featured_video": "video/c", "videos": [{"key": "video/a"}, {"key": "video/b"}]})
        self.assertEqual([(t, f) for t, _, f in got], [("VIDEO/C", True), ("VIDEO/A", False), ("VIDEO/B", False)])

    def test_variant_override_beats_family(self):
        got = self.videos({"featured_video": "video/a", "videos": [{"key": "video/b"}]},
                          {"set": {"featured_video": "video/c"}})
        self.assertEqual([(t, f) for t, _, f in got], [("VIDEO/C", True), ("VIDEO/B", False)])

    def test_variant_hidden_featured_video_drops_it(self):
        got = self.videos({"featured_video": "video/a", "videos": [{"key": "video/b"}]}, {"hidden": ["featured_video"]})
        self.assertEqual([(t, f) for t, _, f in got], [("VIDEO/B", False)])

    def test_invalid_featured_key_is_ignored(self):
        for bad in ("video/gone", "https://x.example/v", 5):
            got = self.videos({"featured_video": bad, "videos": [{"key": "video/b"}]})
            self.assertEqual([(t, f) for t, _, f in got], [("VIDEO/B", False)], bad)

    def test_no_featured_leaves_output_unchanged(self):
        got = self.videos({"videos": [{"key": "video/b"}, {"key": "video/a"}]})
        self.assertEqual([(t, f) for t, _, f in got], [("VIDEO/B", False), ("VIDEO/A", False)])
        self.assertEqual(self.videos({}, case="none"), [])


class TopicResearchTests(PicBase):
    def setUp(self):
        super().setUp()
        self.fam = self.family(self.category())
        self.variant(self.fam)
        self.topic = self.go(m.HealthTopic.objects.create(catalog=self.catalog, slug="gut", name="Gut", icon="gut",
                                                          intro="General intro", general_precautions=["See a doctor"],
                                                          short_description="short"))
        self.other_topic = self.go(m.HealthTopic.objects.create(catalog=self.catalog, slug="heart", name="Heart"))
        self.pub = m.ResearchPublication.objects.create(catalog=self.catalog, title="Study A", year=2022,
                                                       study_type="rct", scope="ingredient", doi="10.1/x")
        self.pub.topics.add(self.topic)
        self.go(self.pub)
        self.link = m.ProductTopic.objects.create(
            family=self.fam, topic=self.topic, summary="For this product",
            talking_guide=[{"q": "q", "a": "a"}], claims_to_avoid=["no cure"], precautions=["p"])
        self.link.publications.add(self.pub)
        self.go(self.link)
        self.go(m.ProductResearchLink.objects.create(family=self.fam, publication=self.pub, interpretation=[{"type": "p", "text": "Reading"}], evidence_scope="ingredient", limitations="Small"))

    def test_detail_lists_only_published_product_topic_links(self):
        m.ProductTopic.objects.create(family=self.fam, topic=self.other_topic, summary="draft link")  # not published
        topics = self.detail().json()["health"]["topics"]
        self.assertEqual([t["slug"] for t in topics], ["gut"])
        self.assertTrue(topics[0]["reviewed"])
        self.assertEqual(topics[0]["summary"], "For this product")

    def test_topic_in_product_context(self):
        body = self.post("pic/products/canister/topics/gut/", token=self.token).json()
        self.assertEqual(body["topic"], {"slug": "gut", "name": "Gut", "icon": "gut"})
        self.assertEqual(body["product"], {"slug": "canister", "name": "Santé Barley Canister",
                                           "category": {"slug": "santebarley", "name": "Santé Barley"}})
        self.assertNotIn("breadcrumbs", body)
        self.assertEqual(body["intro"], "General intro")
        self.assertEqual(body["precautions"], ["See a doctor", "p"])
        self.assertIsNone(body["talking_guide"])
        self.assertIsNone(body["claims_to_avoid"])
        self.assertEqual(body["references"][0]["title"], "Study A")
        self.assertEqual(body["references"][0]["links"]["doi"], "https://doi.org/10.1/x")
        self.assertEqual(self.post("pic/products/canister/topics/heart/", token=self.token).status_code, 404)

    def test_topic_gives_distributors_the_talking_guide(self):
        self.make_distributor()
        body = self.post("pic/products/canister/topics/gut/", token=self.token).json()
        self.assertEqual(body["talking_guide"], [{"q": "q", "a": "a"}])
        self.assertIsNone(body["claims_to_avoid"])  # the editor guide is never sent to the storefront

    def test_research_endpoint_and_filters(self):
        other = m.ResearchPublication.objects.create(catalog=self.catalog, title="Study B", year=2020, study_type="animal", scope="general")
        self.go(other)
        self.go(m.ProductResearchLink.objects.create(family=self.fam, publication=other, order=2))
        unpublished = m.ResearchPublication.objects.create(catalog=self.catalog, title="Hidden draft")
        m.ProductResearchLink.objects.create(family=self.fam, publication=unpublished, order=3)
        body = self.post("pic/products/canister/research/", token=self.token).json()
        self.assertEqual([p["title"] for p in body["publications"]], ["Study A", "Study B"])
        self.assertEqual(body["total"], 2)
        self.assertEqual(body["publications"][0]["product_relevance"], {
            "interpretation": [{"type": "p", "text": "Reading"}], "evidence_scope": "ingredient", "limitations": "Small"})
        self.assertEqual(body["publications"][1]["product_relevance"],
                         {"interpretation": [], "evidence_scope": "general", "limitations": ""})
        self.assertEqual(body["product"], {"slug": "canister", "name": "Santé Barley Canister"})
        self.assertEqual(body["filters"]["years"], [2022, 2020])
        self.assertEqual([t["slug"] for t in body["filters"]["topics"]], ["gut"])
        for filt, expected in (({"topic": "gut"}, ["Study A"]), ({"year": 2020}, ["Study B"]),
                               ({"study_type": "rct"}, ["Study A"]), ({"scope": "general"}, ["Study B"])):
            titles = [p["title"] for p in self.post("pic/products/canister/research/", token=self.token, **filt).json()["publications"]]
            self.assertEqual(titles, expected, filt)
        self.assertEqual(self.detail().json()["research"]["count"], 2)


class DistributorTests(PicBase):
    def setUp(self):
        super().setUp()
        self.fam = self.family(self.category())
        self.variant(self.fam)
        self.go(m.DistributorItem.objects.create(family=self.fam, kind="qa", data={
            "question": "Q?", "response": "R", "explanation": "E", "topic": "t", "source": "s", "internal_notes": "SECRET"}))
        self.go(m.DistributorItem.objects.create(family=self.fam, kind="guide", data={"title": "Intro", "blocks": []}))
        self.go(m.DistributorItem.objects.create(family=self.fam, kind="claims", data={"approved": ["a"], "avoid": ["x"]}))
        res = m.MarketingResource.objects.create(catalog=self.catalog, title="Sheet", file_key="files/a.pdf", size_bytes=10, member_visible=True)
        res.families.add(self.fam)
        self.go(res)

    def test_member_gets_403_on_every_module_and_no_tiles(self):
        self.assertIsNone(self.detail().json()["distributor"])
        for module in pic.MODULES:
            response = self.post(f"pic/products/canister/distributor/{module}/", token=self.token)
            self.assertEqual(response.status_code, 403, module)

    def test_unknown_product_is_404_before_403(self):
        for module in ("qa", "research"):
            self.assertEqual(self.post(f"pic/products/missing/distributor/{module}/", token=self.token).status_code, 404)
        self.make_distributor()
        self.assertEqual(self.post("pic/products/missing/distributor/qa/", token=self.token).status_code, 404)

    def test_distributor_modules(self):
        self.make_distributor()
        self.assertEqual(self.detail().json()["distributor"], {"tiles": ["qa", "guide", "marketing", "claims"]})
        qa = self.post("pic/products/canister/distributor/qa/", token=self.token)
        self.assertEqual(qa.json()["items"][0]["response"], "R")
        self.assertNotIn("SECRET", qa.content.decode())
        self.assertEqual(self.post("pic/products/canister/distributor/guide/", token=self.token).json()["sections"][0]["title"], "Intro")
        self.assertEqual(self.post("pic/products/canister/distributor/claims/", token=self.token).json()["avoid"], ["x"])
        marketing = self.post("pic/products/canister/distributor/marketing/", token=self.token).json()["items"][0]
        self.assertEqual(marketing["download_url"], "https://media.example.test/files/a.pdf")
        self.assertEqual(self.post("pic/products/canister/distributor/nope/", token=self.token).status_code, 404)
        want = {"slug": "canister", "name": "Santé Barley Canister"}
        for module in pic.MODULES:
            self.assertEqual(self.post(f"pic/products/canister/distributor/{module}/", token=self.token).json()["product"], want, module)

    def test_downloads_are_member_visible_resources_only(self):
        hidden = m.MarketingResource.objects.create(catalog=self.catalog, title="Dist only", file_key="files/b.pdf", member_visible=False)
        hidden.families.add(self.fam)
        self.go(hidden)
        self.assertEqual([d["title"] for d in self.detail().json()["downloads"]], ["Sheet"])


GLOBAL = "https://partner.mysante.com/?country=PH"
ENABLED_NOTE = "Orders are processed through the official Santé website."
DISABLED_NOTE = "Ordering link coming soon. Orders are processed through the official Santé website."


class OrderLinkTests(PicBase):
    def order(self, url=""):
        self.variant(self.family(self.category()), order_url=url)
        return self.detail().json()["order"]

    def test_no_own_url_builds_the_link_from_the_sku(self):
        self.assertEqual(self.order(""), {"url": "https://partner.mysante.com/p/storefront-b-200?country=PH&cart=premium",
                                          "enabled": True, "note": ENABLED_NOTE, "ref_applied": False})

    def test_no_sku_falls_back_to_the_global_link(self):
        for sku in ("", None, "  "):
            self.assertEqual(order_link.order_out("", "MjE5Njc0", sku),
                             {"url": "https://partner.mysante.com/?ref=MjE5Njc0&country=PH", "enabled": True,
                              "note": ENABLED_NOTE, "ref_applied": True}, repr(sku))

    def test_sku_links_for_a_member_with_a_ref_code(self):
        expected = {
            "SPHV01023": "https://partner.mysante.com/p/storefront-sphv01023?ref=MjE5Njc0&country=PH&cart=premium",
            "SPHV04001": "https://partner.mysante.com/p/storefront-sphv04001?ref=MjE5Njc0&country=PH&cart=premium",
            "SPHN01001": "https://partner.mysante.com/p/storefront-sphn01001?ref=MjE5Njc0&country=PH&cart=premium"}
        for n, (sku, url) in enumerate(expected.items()):
            self.variant(self.family(self.category()) if n == 0 else m.ProductFamily.objects.get(slug="barley"),
                         code=sku, slug=f"v{n}", order_url="")
            with mock.patch.object(pic, "member_ref_code", return_value="MjE5Njc0"):
                self.assertEqual(self.detail(slug=f"v{n}").json()["order"]["url"], url)

    def test_sku_links_for_a_member_with_no_ref_code(self):
        expected = {
            "SPHV01023": "https://partner.mysante.com/p/storefront-sphv01023?country=PH&cart=premium",
            "SPHV04001": "https://partner.mysante.com/p/storefront-sphv04001?country=PH&cart=premium",
            "SPHN01001": "https://partner.mysante.com/p/storefront-sphn01001?country=PH&cart=premium"}
        for n, (sku, url) in enumerate(expected.items()):
            self.variant(self.family(self.category()) if n == 0 else m.ProductFamily.objects.get(slug="barley"),
                         code=sku, slug=f"v{n}", order_url="")
            out = self.detail(slug=f"v{n}").json()["order"]
            self.assertEqual((out["url"], out["ref_applied"]), (url, False))

    def test_saved_url_is_an_override_and_gets_ref_and_cart(self):
        self.variant(self.family(self.category()), code="SPHV01023",
                     order_url="https://partner.mysante.com/p/storefront-custom?country=PH")
        with mock.patch.object(pic, "member_ref_code", return_value="MjE5Njc0"):
            out = self.detail().json()["order"]
        self.assertEqual(out["url"], "https://partner.mysante.com/p/storefront-custom?ref=MjE5Njc0&country=PH&cart=premium")
        # a saved URL that already says cart=premium is not duplicated
        self.assertEqual(order_link.order_out("https://partner.mysante.com/p/x?cart=premium&country=PH", "ab")["url"],
                         "https://partner.mysante.com/p/x?ref=ab&country=PH&cart=premium")

    def test_variant_storefront_url(self):
        url = order_link.storefront_url("SPHN01005")
        self.assertEqual(url, "https://partner.mysante.com/p/storefront-sphn01005?country=PH")
        self.assertEqual(self.order(url), {"url": url + "&cart=premium", "enabled": True, "note": ENABLED_NOTE,
                                           "ref_applied": False})

    def test_invalid_variant_url_falls_back_to_the_sku_link(self):
        self.assertEqual(self.order("https://partner.mysante.com/p/storefront-x?ref=MjE5Njc0&country=PH")["url"],
                         "https://partner.mysante.com/p/storefront-b-200?country=PH&cart=premium")
        self.assertEqual(order_link.order_out("https://partner.mysante.com/p/storefront-x?ref=1")["url"], GLOBAL)

    def test_cart_premium_allowed_other_cart_values_refused(self):
        self.assertTrue(order_link.is_valid_order_url("https://partner.mysante.com/p/x?country=PH&cart=premium"))
        for value in ("basic", "Premium", "", "premium2", "premium&cart=basic"):
            url = f"https://partner.mysante.com/p/x?country=PH&cart={value}"
            self.assertFalse(order_link.is_valid_order_url(url), url)
        self.assertFalse(order_link.is_valid_order_url("https://partner.mysante.com/p/x?cart=premium&cart=basic"))
        self.assertFalse(order_link.is_valid_order_url("https://partner.mysante.com/p/x?cart"))
        self.assertTrue(order_link.has_ref_param("https://partner.mysante.com/p/x?ref=1&cart=premium"))
        self.assertFalse(order_link.is_valid_order_url("https://partner.mysante.com/p/x?ref=1&cart=premium"))

    def test_validation(self):
        good = ["https://partner.mysante.com/", "https://partner.mysante.com/p/storefront-sphv01023?country=PH",
                "https://partner.mysante.com/p/storefront-sphv01023?country=PH&cart=premium",
                "https://PARTNER.mysante.com/?country=PH"]
        for url in good:
            self.assertTrue(order_link.is_valid_order_url(url), url)
        bad = ["http://partner.mysante.com/", "https://evil.example.test/", "https://user:pw@partner.mysante.com/",
               "https://partner.mysante.com:8443/", "https://partner.mysante.com.evil.test/", "javascript:alert(1)",
               "//partner.mysante.com/", "", None, "https://partner.mysante.com/?ref=1", "https://partner.mysante.com/?country=PH&cart=basic",
               "https://partner.mysante.com/?REF=1", "https://mysante.com/", "https://x.partner.mysante.com/"]
        for url in bad:
            self.assertFalse(order_link.is_valid_order_url(url), url)
            self.assertEqual(order_link.order_out(url)["url"], GLOBAL, url)

    def test_with_no_valid_global_the_button_is_disabled(self):
        with mock.patch.object(order_link, "ORDER_URL_GLOBAL", ""):
            self.assertEqual(order_link.order_out("https://evil.example.test/"),
                             {"url": None, "enabled": False, "note": DISABLED_NOTE, "ref_applied": False})
        with mock.patch.object(order_link, "ORDER_URL_ALLOWED_HOSTS", frozenset()):
            self.assertFalse(self.order("https://partner.mysante.com/")["enabled"])


    # per-member referral (PIC BE-4, ruling SANTE-REF-PER-MEMBER)
    STORE = "https://partner.mysante.com/p/storefront-sphv01023"

    def test_code_adds_ref_before_country_url_encoded(self):
        self.assertEqual(order_link.order_out(self.STORE + "?country=PH", "MjE5Njc0"),
                         {"url": self.STORE + "?ref=MjE5Njc0&country=PH&cart=premium", "enabled": True, "note": ENABLED_NOTE,
                          "ref_applied": True})
        self.assertEqual(order_link.order_out(self.STORE, "a_b=-9")["url"], self.STORE + "?ref=a_b%3D-9&country=PH&cart=premium")

    def test_base_params_kept_and_own_country_replaced_not_duplicated(self):
        out = order_link.order_out(self.STORE + "?country=US&x=1&COUNTRY=SG&y=a%20b", "abc")
        self.assertEqual(out["url"], self.STORE + "?x=1&y=a%20b&ref=abc&country=PH&cart=premium")
        self.assertEqual(out["url"].lower().count("country="), 1)

    def test_no_code_or_bad_code_means_no_ref(self):
        for bad in ("", None, "a" * 65, "ab cd", "ab&cart=premium", "ab%41", "é", "a/b", 12345, "ref=1\n"):
            out = order_link.order_out(self.STORE, bad)
            self.assertEqual(out["url"], self.STORE + "?country=PH&cart=premium", repr(bad))
            self.assertFalse(out["ref_applied"], repr(bad))
        self.assertTrue(order_link.order_out(self.STORE, "a" * 64)["ref_applied"])

    def test_sample_order_urls_carry_no_ref(self):
        url = order_link.storefront_url("SPHV01023")
        self.assertEqual(url, "https://partner.mysante.com/p/storefront-sphv01023?country=PH")
        self.assertFalse(order_link.has_ref_param(url))
        self.assertTrue(order_link.is_valid_order_url(url))

    def test_member_ref_code_reads_defensively(self):
        class Plain:
            pass
        has = Plain()
        has.sante_ref_code = "MjE5Njc0"
        none = Plain()
        none.sante_ref_code = None
        self.assertEqual(order_link.member_ref_code(has), "MjE5Njc0")
        self.assertEqual(order_link.member_ref_code(none), "")
        self.assertEqual(order_link.member_ref_code(Plain()), "")
        self.assertEqual(order_link.member_ref_code(self.member), "")  # field not built yet

    def test_staff_validation_still_refuses_ref_and_other_carts(self):
        for url in (self.STORE + "?ref=MjE5Njc0&country=PH", self.STORE + "?country=PH&cart=basic"):
            self.assertFalse(order_link.is_valid_order_url(url), url)

    def test_two_members_get_different_urls_no_shared_cache(self):
        self.variant(self.family(self.category()), order_url=self.STORE + "?country=PH")
        other = self.new_member(email="ben2@buyer.test", mobile="09179876543", name="Ben Cruz")
        other_token = self.sign_in(email="ben2@buyer.test")
        codes = {self.member.pk: "MjE5Njc0", other.pk: "QUJDRA=="}
        with mock.patch.object(pic, "member_ref_code", side_effect=lambda mem: codes.get(mem.pk, "")):
            first = self.detail()
            second = self.detail(token=other_token)
            again = self.detail()
        self.assertEqual(first.json()["order"]["url"], self.STORE + "?ref=MjE5Njc0&country=PH&cart=premium")
        self.assertEqual(second.json()["order"]["url"], self.STORE + "?ref=QUJDRA%3D%3D&country=PH&cart=premium")
        self.assertEqual(again.json()["order"], first.json()["order"])
        self.assertTrue(first.json()["order"]["ref_applied"] and second.json()["order"]["ref_applied"])
        for response in (first, second):
            self.assertEqual(response["Cache-Control"], "no-store")
        # a member with no code gets none, even right after others were served
        codes.clear()
        with mock.patch.object(pic, "member_ref_code", side_effect=lambda mem: codes.get(mem.pk, "")):
            plain = self.detail().json()["order"]
        self.assertEqual((plain["url"], plain["ref_applied"]), (self.STORE + "?country=PH&cart=premium", False))
        # the stored snapshot (shared) never carries a member's code
        self.assertNotIn("MjE5Njc0", str(m.ProductVariant.objects.get(slug="canister").published_data))


class CatalogEndpointTests(PicBase):
    def setUp(self):
        super().setUp()
        self.cat = self.category(name="Santé Barley", description="Plant-based")
        self.drinks = self.category(slug="drinks", code="drinks", name="Coffee & Beverages")
        self.fam = self.family(self.cat, keywords=["grass"])
        self.fam2 = self.family(self.drinks, slug="coffee", name="Coffee Family")
        self.variant(self.fam, code="A", slug="a", name="Zeta Barley", order=2, featured=True)
        self.variant(self.fam, code="B", slug="b", name="Alpha Barley", order=1, variant_label="With Stevia", packaging="200g")
        self.variant(self.fam2, code="C", slug="c", name="Mocha", order=3, is_new=True)

    def names(self, **kw):
        return [p["name"] for p in self.post(CAT, token=self.token, **kw).json()["products"]]

    def test_categories_counts_banner_sort(self):
        body = self.post(CAT, token=self.token).json()
        self.assertEqual([(c["slug"], c["count"]) for c in body["categories"]], [("all", 3), ("santebarley", 2), ("drinks", 1)])
        self.assertEqual((body["selected"], body["banner"], body["total"]), ("all", None, 3))
        self.assertEqual(self.names(), ["Alpha Barley", "Zeta Barley", "Mocha"])
        self.assertEqual(self.names(sort="name_desc"), ["Zeta Barley", "Mocha", "Alpha Barley"])
        self.assertEqual(self.names(sort="recent")[0], "Mocha")
        picked = self.post(CAT, token=self.token, category="santebarley").json()
        self.assertEqual(picked["banner"]["title"], "Santé Barley")
        self.assertEqual(picked["total"], 2)
        self.assertEqual(self.post(CAT, token=self.token, category="nope").status_code, 404)
        self.assertEqual(self.post(CAT, token=self.token, sort="bogus").status_code, 400)

    def test_card_shape_and_badges(self):
        cards = {p["slug"]: p for p in self.post(CAT, token=self.token).json()["products"]}
        self.assertEqual(set(cards["b"]), {"slug", "name", "variant_label", "packaging", "short_description", "image",
                                           "badge", "category", "is_sample", "group", "partner_brand", "info_only",
                                           "shop_url"})
        self.assertIsNone(cards["b"]["group"])
        self.assertEqual((cards["a"]["badge"], cards["c"]["badge"], cards["b"]["badge"]), ("featured", "new", None))
        self.assertEqual(cards["b"]["image"], {"url": "https://media.example.test/products/B.png", "alt": "Alpha Barley"})

    def test_search(self):
        self.assertEqual(self.names(q="200g"), ["Alpha Barley"])  # packaging
        self.assertEqual(self.names(q="coffee"), ["Mocha"])  # family name and category name
        self.assertEqual(self.names(q="grass"), ["Alpha Barley", "Zeta Barley"])  # keyword
        self.assertEqual(self.names(q="nothing-here"), [])
        ing = self.go(m.Ingredient.objects.create(catalog=self.catalog, slug="bg", name="Barley grass leaf"))
        m.FamilyIngredient.objects.create(family=self.fam2, ingredient=ing)
        self.go(self.fam2)
        self.assertEqual(self.names(q="leaf"), ["Mocha"])  # ingredient name

    def test_inactive_catalog_product_is_hidden(self):
        from apps.catalog.models import CatalogProduct
        CatalogProduct.objects.filter(code="C").update(is_active=False)
        self.assertEqual(self.post(CAT, token=self.token).json()["total"], 2)


class QueryCountTests(PicBase):
    def count(self, slug):
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(self.detail(slug).status_code, 200)
        return len(ctx)

    def populate(self, n, fam, prefix):
        for i in range(n):
            ing = self.go(m.Ingredient.objects.create(catalog=self.catalog, slug=f"{prefix}i{i}", name=f"I{i}"))
            m.FamilyIngredient.objects.get_or_create(family=fam, ingredient=ing, defaults={"order": i})
            topic = self.go(m.HealthTopic.objects.create(catalog=self.catalog, slug=f"{prefix}t{i}", name=f"T{i}"))
            link = self.go(m.ProductTopic.objects.create(family=fam, topic=topic, summary="s"))
            pub = m.ResearchPublication.objects.create(catalog=self.catalog, title=f"P{i}")
            pub.topics.add(topic)
            self.go(pub)
            self.go(m.ProductResearchLink.objects.create(family=fam, publication=pub, order=i))
            self.go(m.ProductFaq.objects.create(family=fam, question=f"Q{i}"))
            link.publications.add(pub)
        self.go(fam)

    def test_detail_and_catalog_do_not_grow_with_rows(self):
        cat = self.category()
        small, big = self.family(cat, slug="s", name="S"), self.family(cat, slug="b", name="B")
        self.variant(small, code="S-1", slug="small", name="Small")
        for i in range(4):
            self.variant(big, code=f"B-{i}", slug=f"big{i}", name=f"Big {i}")
        self.populate(1, small, "s")
        self.populate(6, big, "b")
        self.assertEqual(self.count("small"), self.count("big0"))
        with CaptureQueriesContext(connection) as few:
            self.post(CAT, token=self.token)
        m.ProductVariant.objects.filter(slug="big3").update(published_at=None)
        with CaptureQueriesContext(connection) as fewer:
            self.post(CAT, token=self.token)
        self.assertEqual(len(few), len(fewer))
        self.assertLessEqual(len(few), 14)


class SampleCommandTests(MembersTestCase):
    def test_refuses_without_debug(self):
        with override_settings(DEBUG=False), self.assertRaises(CommandError):
            call_command("pic_samples", stdout=StringIO())
        self.assertEqual(m.ProductFamily.objects.count(), 0)

    @switched_on
    @override_settings(DEBUG=True, **MEDIA)
    def test_builds_samples_in_debug(self):
        catalog = Catalog.objects.get_or_create(template_key="sante")[0]
        from apps.catalog.models import CatalogProduct
        for code, name in (("SPHN01005", "Santé Barley Canister (200g) with Stevia"), ("SPHN01001", "Santé Barley Powder (10 sachets)"),
                           ("SPHN01003", "Santé Barley Powder (30 sachets)"), ("SPHN03003", "Daily-C")):
            make_product(code=code, name=name)
        self.assertEqual(CatalogProduct.objects.filter(catalog=catalog).count(), 4)
        call_command("pic_samples", stdout=StringIO())
        call_command("pic_samples", stdout=StringIO())  # runs again without duplicates
        self.assertFalse(m.ProductFamily.objects.filter(is_sample=False).exists())
        self.assertEqual(m.ProductFamily.objects.count(), 2)
        token = MembersTestCase.sign_in(self)
        body = self.post("pic/products/sante-barley-canister/", token=token).json()
        self.assertEqual(body["name"], "Santé Barley Canister (200g) with Stevia")
        self.assertTrue(body["is_sample"])
        self.assertEqual(len(body["health"]["topics"]), 2)
        self.assertEqual(body["research"]["count"], 1)
        self.assertEqual(len(body["related"]), 2)
        self.assertEqual(body["order"], {"url": "https://partner.mysante.com/p/storefront-sphn01005?country=PH&cart=premium", "enabled": True, "note": ENABLED_NOTE, "ref_applied": False})
        sparse = self.post("pic/products/daily-c/", token=token).json()
        self.assertEqual(sparse["order"]["url"], "https://partner.mysante.com/p/storefront-sphn03003?country=PH&cart=premium")
        self.assertTrue(sparse["is_sample"])
        for key in ("about", "health", "ingredients", "usage", "research", "quality"):
            self.assertIsNone(sparse[key], key)

    @switched_on
    @override_settings(DEBUG=True, **MEDIA)
    def test_samples_carry_images_files_and_product_relevance(self):
        import shutil
        import tempfile
        from pathlib import Path
        from unittest import mock

        from apps.common import private_files
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory, True)
        for name in ("store", "available"):
            patcher = mock.patch.object(private_files, name, (lambda: private_files.LocalStore(directory)) if name == "store" else (lambda: True))
            patcher.start()
            self.addCleanup(patcher.stop)
        for code, name in (("SPHN01005", "Santé Barley Canister"), ("SPHN01001", "Santé Barley Powder (10)"),
                           ("SPHN01003", "Santé Barley Powder (30)"), ("SPHN03003", "Daily-C")):
            product = make_product(code=code, name=name)
            product.image_key, product.image_key_2 = f"products/{code}.png", f"products/{code}-2.png"
            product.save()
        call_command("pic_samples", stdout=StringIO())
        call_command("pic_samples", stdout=StringIO())
        token = MembersTestCase.sign_in(self)
        body = self.post("pic/products/sante-barley-canister/", token=token).json()
        self.assertEqual(len(body["gallery"]), 3)
        self.assertEqual(body["gallery"][0]["url"], "https://media.example.test/products/SPHN01005.png")
        self.assertEqual(body["gallery"][0]["alt"], "Santé Barley Canister (development sample)")
        self.assertTrue(all(c["image"] for c in body["ingredients"]["cards"]))
        self.assertEqual(body["research"]["publications"][0]["product_relevance"]["evidence_scope"], "ingredient")
        self.assertEqual([d["title"] for d in body["downloads"]], ["Sample product sheet"])
        self.assertTrue(body["downloads"][0]["url"].startswith("/member/pic/files/"))
        catalog = self.post("pic/catalog/", token=token, category="santebarley").json()
        self.assertTrue(catalog["banner"]["image"]["url"])
        self.assertEqual(self.post(body["downloads"][0]["url"].replace("/member/", ""), token=token).status_code, 200)
        self.assertEqual(m.PicMedia.objects.count(), 8)
        self.assertEqual(m.MarketingResource.objects.filter(file_key__startswith="pic/resources/").count(), 2)
        self.assertEqual(len(list(Path(directory).rglob("*.pdf"))), 2)  # kept on the second run


class MediaLibraryTests(PicBase):
    """The product's Media Library (z8uq9m92fv round 5): the member Media Library's shape, with the editor's caption and new flag."""
    URL = FeaturedVideoTests.URL

    def setUp(self):
        super().setUp()
        for key in ("video/a", "video/b"):
            m.PicMedia.objects.create(catalog=self.catalog, key=key, name=key.upper(), kind="video", url=f"{self.URL}{key[-1]}")

    def library(self, content, overrides=None):
        fam = self.family(self.category(slug="catml", code="CML"), slug="famml", content=content)
        self.variant(fam, code="VML", slug="varml", overrides=overrides or {})
        return self.detail("varml").json()["media_library"]

    def test_gallery_photos_and_videos_carry_caption_and_new_flag_in_the_member_media_shape(self):
        got = self.library({"videos": [{"key": "video/a", "title": "Intro", "caption": "Watch this", "new": True}, {"key": "video/b"}]},
                           {"set": {"gallery": [{"key": "products/a.png", "alt": "Front", "caption": "Front photo", "new": True},
                                                {"key": "products/b.png"}]}})
        self.assertEqual([(i["asset_type"], i["title"], i["caption"], i["is_new"]) for i in got],
                         [("image", "Front", "Front photo", True), ("image", got[1]["title"], "", False),
                          ("video", "Intro", "Watch this", True), ("video", "VIDEO/B", "", False)])
        first = got[0]
        self.assertEqual(first["file_url"], "https://media.example.test/products/a.png")
        self.assertEqual((first["category"], first["category_label"]), ("product", "Product media"))
        self.assertEqual(first["product_category"], "catml")
        self.assertEqual(got[2]["embed_url"], f"{self.URL}a")
        self.assertEqual(got[2]["file_url"], "")
        self.assertEqual(len({i["id"] for i in got}), 4)

    def test_a_video_in_the_gallery_and_the_list_appears_once_and_nothing_gives_an_empty_list(self):
        got = self.library({"videos": [{"key": "video/a"}]}, {"set": {"gallery": [{"key": "video/a", "kind": "video"}]}})
        self.assertEqual([i["asset_type"] for i in got], ["video"])
        fam = self.family(self.category(slug="catml2", code="CML2"), slug="famml2", content={})
        self.variant(fam, code="VML2", slug="varml2", overrides={"set": {"gallery": []}})
        self.assertEqual(self.detail("varml2").json()["media_library"], [])
