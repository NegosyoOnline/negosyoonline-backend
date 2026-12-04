"""PIC BE-3: the spec fields the HQ editor could not hold (spec 12.1, 14.1, 19-24) on /staff/v1/pim/."""
from io import StringIO

from django.core.management import call_command
from django.test import override_settings

from apps.catalog.tests.base import MEDIA, make_product, switched_on
from apps.education import models as m
from apps.education import staff_validate
from apps.education.tests.test_pic import PicBase
from apps.education.tests.test_staff_pim import PimBase
from apps.members.tests.base import MembersTestCase


BUNNY = "https://iframe.mediadelivery.net/embed/000000/00000000-0000-0000-0000-000000000000"  # clearly fake sample


class FamilyContentTests(PimBase):
    def setUp(self):
        super().setUp()
        m.PicMedia.objects.create(catalog=self.catalog, key="video/abc", name="Sample video (development sample)",
                                  kind="video", url=BUNNY)

    SECTIONS = {
        "benefits": [{"title": "Daily support", "text": "Plain text.", "icon": "leaf", "enabled": True}],
        "videos": [{"key": "video/abc", "title": "Intro", "description": "d", "poster_key": "img/p.png",
                    "transcript": "words", "enabled": True}],
        "featured_video": "video/abc",
        "primary_image": "products/b-200.png",
        "seo": {"title": "Barley | Santé", "description": "About barley."},
        "talking_points": [{"text": "Say this", "enabled": True}],
        "customer_questions": [{"question": "Every day?", "response": "Follow the label.", "enabled": True}],
        "usage": {"steps": [{"title": "Mix", "text": "t", "image_key": "img/s.png", "video_key": "video/abc"}]},
    }

    def test_every_new_section_is_written_and_read_back(self):
        _, fam, _ = self.tree()
        got = self.ok(self.api("PATCH", f"families/{fam['id']}/", {"content": self.SECTIONS}))
        for key, value in self.SECTIONS.items():
            self.assertEqual(got["content"][key], value, key)

    def test_validation_html_unknown_keys_links_and_limits(self):
        _, fam, _ = self.tree()
        url = f"families/{fam['id']}/"
        bad = [
            ({"benefits": [{"title": "<b>x</b>"}]}, "content.benefits[0].title"),
            ({"benefits": [{"title": ""}]}, "content.benefits[0].title"),
            ({"benefits": [{"title": "x", "icon": "nope"}]}, "content.benefits[0].icon"),
            ({"videos": [{"key": "https://x.example/v.mp4"}]}, "content.videos[0].key"),
            ({"videos": [{"key": "video/a", "extra": 1}]}, "content.videos[0].extra"),
            ({"featured_video": "https://x.example/v"}, "content.featured_video"),
            ({"primary_image": "../etc"}, "content.primary_image"),
            ({"seo": {"title": "x" * 71}}, "content.seo.title"),
            ({"seo": {"description": "<script>"}}, "content.seo.description"),
            ({"talking_points": [{"text": ""}]}, "content.talking_points[0].text"),
            ({"customer_questions": [{"question": ""}]}, "content.customer_questions[0].question"),
            ({"usage": {"steps": [{"video_key": "https://x.example/v"}]}}, "content.usage.steps[0].video_key"),
        ]
        for content, field in bad:
            with self.subTest(field=field):
                self.refused(self.api("PATCH", url, {"content": content}), 400, "invalid_request", field)

    def test_a_variant_overrides_resets_and_hides_the_new_sections_like_the_old_ones(self):
        _, fam, var = self.tree()
        self.ok(self.api("PATCH", f"families/{fam['id']}/", {"content": self.SECTIONS}))
        got = self.ok(self.api("PATCH", f"variants/{var['id']}/", {"overrides": {
            "benefits": [{"title": "Own"}], "seo": {"title": "Own SEO"}, "videos": {"$hidden": True}}}))
        self.assertEqual(got["fields"]["benefits"], {"value": [{"title": "Own"}], "source": "variant"})
        self.assertEqual(got["fields"]["seo"]["source"], "variant")
        self.assertEqual(got["fields"]["videos"], {"value": None, "source": "hidden"})
        self.assertEqual(got["fields"]["primary_image"], {"value": "products/b-200.png", "source": "family"})
        self.assertEqual(got["inherited"]["benefits"], self.SECTIONS["benefits"])
        got = self.ok(self.api("PATCH", f"variants/{var['id']}/", {"overrides": {"benefits": None}}))
        self.assertEqual(got["fields"]["benefits"]["source"], "family")
        self.refused(self.api("PATCH", f"variants/{var['id']}/", {"overrides": {"seo": {"title": "x" * 99}}}),
                     400, "invalid_request", "overrides.seo.title")

    def test_preview_resolves_primary_image_videos_benefits_seo_and_distributor_education(self):
        _, fam, var = self.tree()
        self.ok(self.api("POST", "media/", {"kind": "image", "key": "products/second.png", "name": "Second"}), 201)
        self.ok(self.api("POST", "media/", {"kind": "image", "key": "products/b-200.png", "name": "Pri"}), 201)
        video = self.ok(self.api("POST", "media/", {"kind": "video", "url": BUNNY,
                                                     "name": "Intro film"}), 201)
        content = {**self.SECTIONS, "videos": [{"key": video["key"], "title": "Intro", "description": "d"}],
                   "featured_video": video["key"],
                   "usage": {"steps": [{"title": "Mix", "video_key": video["key"]}, {"title": "No video"}]}}
        self.ok(self.api("PATCH", f"families/{fam['id']}/", {"content": content}))
        self.ok(self.api("PATCH", f"variants/{var['id']}/", {
            "sachets": 10, "servings": 10,
            "overrides": {"gallery": [{"key": "products/second.png", "kind": "primary"},
                                      {"key": video["key"], "kind": "video"}]}}))
        got = self.ok(self.get(f"variants/{var['id']}/preview/"))
        self.assertEqual([(g["kind"], g["key"]) for g in got["gallery"]],
                         [("primary", "products/b-200.png"), ("photo", "products/second.png"), ("video", video["key"])])
        self.assertEqual(got["gallery"][2]["url"], BUNNY)
        self.assertEqual(got["benefits"], [{"title": "Daily support", "text": "Plain text.", "icon": "leaf"}])
        self.assertEqual([(v["title"], v["url"], v["featured"]) for v in got["videos"]],
                         [("Intro", BUNNY, True)])
        self.assertEqual(got["seo"], {"title": "Barley | Santé", "description": "About barley."})
        self.assertEqual((got["sachets"], got["servings"]), (10, 10))
        self.assertEqual(got["usage"]["steps"][0]["video"]["url"], BUNNY)
        self.assertNotIn("video", got["usage"]["steps"][1])
        self.assertEqual(got["distributor_education"], {
            "talking_points": ["Say this"], "customer_questions": [{"question": "Every day?",
                                                                    "response": "Follow the label."}]})

    def test_seo_falls_back_and_unset_sections_are_empty(self):
        _, _, var = self.tree()
        got = self.ok(self.get(f"variants/{var['id']}/preview/"))
        self.assertEqual(got["seo"], {"title": "Product B-200", "description": ""})
        self.assertEqual((got["benefits"], got["videos"], got["sachets"], got["distributor_education"]),
                         ([], [], None, None))


class VariantAndListTests(PimBase):
    def test_sachets_servings_and_category_name(self):
        cat, fam, var = self.tree()
        got = self.ok(self.api("PATCH", f"variants/{var['id']}/", {"sachets": 30, "servings": 30}))
        self.assertEqual((got["sachets"], got["servings"], got["category_name"]), (30, 30, "Barley"))
        self.assertEqual(got["category"], {"id": cat["id"], "label": "Barley"})
        row = self.ok(self.get("variants/"))["rows"][0]
        self.assertEqual((row["category_name"], row["sachets"]), ("Barley", 30))
        self.assertIsNone(self.ok(self.api("PATCH", f"variants/{var['id']}/", {"sachets": None}))["sachets"])
        self.refused(self.api("PATCH", f"variants/{var['id']}/", {"servings": -1}), 400, "invalid_request", "servings")
        self.assertEqual(m.ProductVariant.objects.get().sachets, None)

    def test_family_and_variant_counts_in_lists_and_reads(self):
        cat, fam, var = self.tree()
        self.family(cat, slug="empty", name="Empty")
        self.variant(fam, sku="B-30", slug="box")
        rows = {r["label"]: r for r in self.ok(self.get("families/"))["rows"]}
        self.assertEqual((rows["Barley Stevia"]["variant_count"], rows["Empty"]["variant_count"]), (2, 0))
        self.assertEqual(self.ok(self.get(f"families/{fam['id']}/"))["variant_count"], 2)
        self.assertEqual(self.ok(self.get("categories/"))["rows"][0]["family_count"], 2)
        self.assertEqual(self.ok(self.get(f"categories/{cat['id']}/"))["family_count"], 2)

    def test_family_filter_by_ingredient(self):
        cat, fam, _ = self.tree()
        other = self.family(cat, slug="other", name="Other")
        ing = self.ok(self.api("POST", "ingredients/", {"slug": "bg", "name": "Barley grass"}), 201)
        self.ok(self.api("PATCH", f"families/{fam['id']}/", {"ingredients": [ing["id"]]}))
        rows = self.ok(self.get(f"families/?ingredient={ing['id']}"))["rows"]
        self.assertEqual([r["id"] for r in rows], [fam["id"]])
        self.assertNotIn(other["id"], [r["id"] for r in rows])

    def test_family_links_resources_and_certifications_and_reads_faqs_and_distributor_items(self):
        _, fam, _ = self.tree(published=True)
        res = self.publish("marketing-resources", self.ok(self.api("POST", "marketing-resources/", {
            "title": "Sheet", "member_visible": True}), 201))
        cert = self.ok(self.api("POST", "certifications/", {"name": "GMP", "scope": "company"}), 201)
        self.ok(self.api("POST", "faqs/", {"family": fam["id"], "question": "Why?"}), 201)
        self.ok(self.api("POST", "distributor-items/", {"family": fam["id"], "kind": "qa", "data": {"question": "Q"}}), 201)
        got = self.ok(self.api("PATCH", f"families/{fam['id']}/", {"resources": [res["id"]],
                                                                  "certifications": [cert["id"]]}))
        self.assertEqual([r["label"] for r in got["resources"]], ["Sheet"])
        self.assertEqual([r["label"] for r in got["certifications"]], ["GMP"])
        self.assertEqual([r["label"] for r in got["faqs"]], ["Why?"])
        self.assertEqual(len(got["distributor_items"]), 1)
        self.assertEqual(got["status"], "draft")
        # the linked resource goes back to review (the link is kept on it), the live snapshot stays
        resource = m.MarketingResource.objects.get()
        self.assertEqual(resource.status, "draft")
        self.assertIsNotNone(resource.published_data)
        self.assertEqual(self.ok(self.get(f"certifications/{cert['id']}/"))["families"][0]["id"], fam["id"])
        got = self.ok(self.api("PATCH", f"families/{fam['id']}/", {"resources": []}))
        self.assertEqual(got["resources"], [])
        self.assertEqual(m.MarketingResource.objects.get().families.count(), 0)
        self.refused(self.api("PATCH", f"families/{fam['id']}/", {"resources": [999999]}), 400, "invalid_request",
                     "resources")

    def test_library_filters_on_other_kinds(self):
        _, fam, _ = self.tree()
        self.ok(self.api("POST", "faqs/", {"family": fam["id"], "question": "A?", "category": "Usage"}), 201)
        self.ok(self.api("POST", "faqs/", {"family": fam["id"], "question": "B?", "category": "General"}), 201)
        self.assertEqual([r["label"] for r in self.ok(self.get("faqs/?category=Usage"))["rows"]], ["A?"])
        self.ok(self.api("POST", "distributor-items/", {"family": fam["id"], "kind": "qa"}), 201)
        self.ok(self.api("POST", "distributor-items/", {"family": fam["id"], "kind": "guide"}), 201)
        self.assertEqual(len(self.ok(self.get("distributor-items/?kind=guide"))["rows"]), 1)
        self.refused(self.get("distributor-items/?kind=bogus"), 400, "invalid_request", "kind")
        self.ok(self.api("POST", "marketing-resources/", {"title": "R1", "type": "pdf"}), 201)
        self.ok(self.api("POST", "marketing-resources/", {"title": "R2", "type": "video"}), 201)
        self.assertEqual([r["label"] for r in self.ok(self.get("marketing-resources/?type=pdf"))["rows"]], ["R1"])
        self.ok(self.api("POST", "certifications/", {"name": "C1", "scope": "company"}), 201)
        self.ok(self.api("POST", "certifications/", {"name": "C2"}), 201)
        self.assertEqual([r["label"] for r in self.ok(self.get("certifications/?scope=company"))["rows"]], ["C1"])
        self.refused(self.api("POST", "certifications/", {"name": "C3", "scope": "world"}), 400, "invalid_request",
                     "scope")


class HealthTopicTests(PimBase):
    def test_nutritional_concepts_references_and_order(self):
        pub = self.ok(self.api("POST", "research/", {"title": "Study"}), 201)
        topic = self.ok(self.api("POST", "topics/", {
            "slug": "gut", "name": "Gut", "order": 3,
            "nutritional_concepts": [{"name": "Fiber", "note": "Plain."}], "reference_ids": [pub["id"]]}), 201)
        self.assertEqual(topic["nutritional_concepts"], [{"name": "Fiber", "note": "Plain."}])
        self.assertEqual([r["label"] for r in topic["reference_ids"]], ["Study"])
        self.assertEqual(topic["order"], 3)
        self.assertEqual([t["label"] for t in self.ok(self.get(f"research/{pub['id']}/"))["topics"]], ["Gut"])
        self.refused(self.api("PATCH", f"topics/{topic['id']}/", {"nutritional_concepts": [{"name": ""}]}),
                     400, "invalid_request", "nutritional_concepts[0].name")
        self.refused(self.api("PATCH", f"topics/{topic['id']}/", {"nutritional_concepts": [{"name": "<i>x</i>"}]}),
                     400, "invalid_request", "nutritional_concepts[0].name")

    def test_a_reference_link_sends_a_published_study_back_to_review(self):
        pub = self.publish("research", self.ok(self.api("POST", "research/", {"title": "Study"}), 201))
        topic = self.ok(self.api("POST", "topics/", {"slug": "gut", "name": "Gut"}), 201)
        self.ok(self.api("PATCH", f"topics/{topic['id']}/", {"reference_ids": [pub["id"]]}))
        self.assertEqual(m.ResearchPublication.objects.get().status, "draft")

    def test_the_member_topic_page_carries_the_concepts(self):
        cat, fam, var = self.tree(published=True)
        topic = self.ok(self.api("POST", "topics/", {"slug": "gut", "name": "Gut",
                                                      "nutritional_concepts": [{"name": "Fiber", "note": "n"}]}), 201)
        link = self.ok(self.api("POST", "product-topics/", {"family_id": fam["id"], "topic": topic["id"],
                                                            "ingredient_ids": [], "reference_ids": []}), 201)
        self.publish("topics", topic)
        self.publish("product-topics", link)
        snapshot = m.HealthTopic.objects.get().published_data
        self.assertEqual(snapshot["nutritional_concepts"], [{"name": "Fiber", "note": "n"}])

    def test_product_topic_holds_ingredients_nutrients_and_references(self):
        _, fam, _ = self.tree()
        ing = self.ok(self.api("POST", "ingredients/", {"slug": "bg", "name": "Barley grass"}), 201)
        pub = self.ok(self.api("POST", "research/", {"title": "Study"}), 201)
        topic = self.ok(self.api("POST", "topics/", {"slug": "gut", "name": "Gut"}), 201)
        link = self.ok(self.api("POST", "product-topics/", {
            "family_id": fam["id"], "topic": topic["id"], "ingredient_ids": [ing["id"]],
            "reference_ids": [pub["id"]], "nutrients": [{"name": "Fiber", "note": "n"}]}), 201)
        self.assertEqual(([i["label"] for i in link["ingredient_ids"]], [r["label"] for r in link["reference_ids"]],
                          link["nutrients"]), (["Barley grass"], ["Study"], [{"name": "Fiber", "note": "n"}]))


class IngredientOrderTests(PimBase):
    def test_display_order_on_ingredients_and_lists_sort_by_it(self):
        a = self.ok(self.api("POST", "ingredients/", {"slug": "a", "name": "Apple", "order": 2}), 201)
        z = self.ok(self.api("POST", "ingredients/", {"slug": "z", "name": "Zinc", "order": 1}), 201)
        self.assertEqual((a["order"], z["order"]), (2, 1))
        self.assertEqual([r["label"] for r in self.ok(self.get("ingredients/"))["rows"]], ["Zinc", "Apple"])
        self.refused(self.api("PATCH", f"ingredients/{a['id']}/", {"order": 0}), 400, "invalid_request", "order")
        self.assertEqual(m.Ingredient.objects.get(pk=a["id"]).order, 2)


class ResearchTests(PimBase):
    BODY = {"title": "Barley and gut", "authors": "A, B", "journal": "J", "doi": "10.1000/xyz123",
            "pubmed_id": "12345678", "url": "https://example.test/paper", "study_type": "narrative_review",
            "scope": "ingredient", "subject": "Barley grass", "population": "40 adults, 18-65",
            "formulation_studied": "Barley grass powder, 3 g/day", "published_on": "2021-03-15", "order": 4}

    def test_every_research_field_is_written_and_read(self):
        got = self.ok(self.api("POST", "research/", self.BODY), 201)
        for key, value in self.BODY.items():
            self.assertEqual(got[key], value, key)
        self.assertEqual(got["year"], 2021)  # follows the full date
        self.assertEqual(got["doi_url"], "https://doi.org/10.1000/xyz123")
        self.assertEqual(got["pubmed_url"], "https://pubmed.ncbi.nlm.nih.gov/12345678/")
        self.assertEqual(got["reviewer"], None)
        self.assertEqual(got["last_reviewed"], None)

    def test_year_follows_and_must_match_the_date(self):
        got = self.ok(self.api("POST", "research/", {"title": "T", "year": 2019}), 201)
        self.assertEqual((got["year"], got["published_on"]), (2019, None))
        got = self.ok(self.api("PATCH", f"research/{got['id']}/", {"published_on": "2022-01-02"}))
        self.assertEqual(got["year"], 2022)
        self.refused(self.api("PATCH", f"research/{got['id']}/", {"year": 2020}), 400, "invalid_request", "year")
        got = self.ok(self.api("PATCH", f"research/{got['id']}/", {"published_on": None}))
        self.assertEqual((got["year"], got["published_on"]), (2022, None))  # the year is kept
        self.refused(self.api("PATCH", f"research/{got['id']}/", {"published_on": "2022/01/02"}), 400,
                     "invalid_request", "published_on")

    def test_links_are_validated_as_before_and_no_html(self):
        for body, field in (({"doi": "https://doi.org/10.1000/x"}, "doi"), ({"pubmed_id": "PMC1"}, "pubmed_id"),
                            ({"url": "javascript:alert(1)"}, "url"), ({"population": "<b>x</b>"}, "population"),
                            ({"formulation_studied": "<i>x</i>"}, "formulation_studied")):
            with self.subTest(field=field):
                self.refused(self.api("POST", "research/", {"title": "T", **body}), 400, "invalid_request", field)

    def test_reviewer_last_reviewed_links_to_products_and_the_member_card(self):
        cat, fam, _ = self.tree(published=True)
        pub = self.ok(self.api("POST", "research/", self.BODY), 201)
        topic = self.ok(self.api("POST", "topics/", {"slug": "gut", "name": "Gut"}), 201)
        ing = self.ok(self.api("POST", "ingredients/", {"slug": "bg", "name": "Barley grass"}), 201)
        self.ok(self.api("PATCH", f"research/{pub['id']}/", {"topics": [topic["id"]], "ingredients": [ing["id"]]}))
        self.ok(self.api("POST", "product-research/", {"family_id": fam["id"], "research": pub["id"]}), 201)
        got = self.publish("research", pub)
        self.assertEqual((got["reviewer"], got["last_reviewed"] is not None), (self.user.username, True))
        self.assertEqual(got["last_reviewed"], got["reviewed_at"])
        self.assertEqual([f["id"] for f in self.ok(self.get(f"research/{pub['id']}/"))["families"]], [fam["id"]])
        snap = m.ResearchPublication.objects.get().published_data
        self.assertEqual((snap["published_on"], snap["population"], snap["formulation_studied"], snap["order"]),
                         ("2021-03-15", "40 adults, 18-65", "Barley grass powder, 3 g/day", 4))

    def test_library_filters(self):
        topic = self.ok(self.api("POST", "topics/", {"slug": "gut", "name": "Gut"}), 201)
        ing = self.ok(self.api("POST", "ingredients/", {"slug": "bg", "name": "Barley grass"}), 201)
        cat, fam, _ = self.tree()
        a = self.ok(self.api("POST", "research/", {**self.BODY, "title": "A", "topics": [topic["id"]],
                                                   "ingredients": [ing["id"]]}), 201)
        self.ok(self.api("POST", "research/", {"title": "B", "year": 2019, "study_type": "animal", "scope": "general"}), 201)
        self.ok(self.api("POST", "product-research/", {"family_id": fam["id"], "research": a["id"]}), 201)

        def titles(query):
            return [r["label"] for r in self.ok(self.get(f"research/?{query}"))["rows"]]

        self.assertEqual(titles(f"topic={topic['id']}"), ["A"])
        self.assertEqual(titles(f"ingredient={ing['id']}"), ["A"])
        self.assertEqual(titles("year=2019"), ["B"])
        self.assertEqual(titles("study_type=animal"), ["B"])
        self.assertEqual(titles("scope=ingredient"), ["A"])
        self.assertEqual(titles(f"family={fam['id']}"), ["A"])
        self.assertEqual(titles("study_type=animal&year=2021"), [])
        self.assertEqual(titles("q=12345678"), ["A"])  # PubMed id is searchable
        self.refused(self.get("research/?study_type=bogus"), 400, "invalid_request", "study_type")
        self.refused(self.get("research/?year=abc"), 400, "invalid_request", "year")

    def test_display_order_sorts_the_list(self):
        self.ok(self.api("POST", "research/", {"title": "Late", "order": 2, "year": 2024}), 201)
        self.ok(self.api("POST", "research/", {"title": "Early", "order": 1, "year": 2001}), 201)
        self.ok(self.api("POST", "research/", {"title": "Early newer", "order": 1, "year": 2010}), 201)
        self.assertEqual([r["label"] for r in self.ok(self.get("research/"))["rows"]],
                         ["Early newer", "Early", "Late"])


class ReviewedRowsTests(PimBase):
    def test_every_row_carries_reviewer_and_last_reviewed(self):
        cat, fam, _ = self.tree()
        self.publish("categories", cat)
        row = self.publish("families", self.ok(self.get(f"families/{fam['id']}/")))
        listed = self.ok(self.get("families/"))["rows"][0]
        self.assertEqual((listed["reviewer"], listed["last_reviewed"]), (self.user.username, row["reviewed_at"]))


class MemberAdditiveTests(PimBase):
    def test_the_member_card_has_the_full_date_and_the_old_keys_stay(self):
        from apps.education import pic
        cat, fam, _ = self.tree(published=True)
        pub = self.ok(self.api("POST", "research/", {"title": "S", "published_on": "2020-05-06", "doi": "10.1000/a"}), 201)
        self.publish("research", pub)
        card = pic.card_out(m.ResearchPublication.objects.get())
        self.assertEqual((card["year"], card["published_on"]), (2020, "2020-05-06"))
        for key in ("id", "title", "year", "authors", "journal", "study_type", "scope", "subject", "topics",
                    "summary", "findings", "limitations", "links", "product_relevance"):
            self.assertIn(key, card)

    def test_a_snapshot_published_before_the_new_columns_still_reads(self):
        from apps.education import pic
        self.publish("research", self.ok(self.api("POST", "research/", {"title": "S"}), 201))
        row = m.ResearchPublication.objects.get()
        row.published_data.pop("published_on")
        self.assertIsNone(pic.card_out(row)["published_on"])


@switched_on
@override_settings(DEBUG=True, **MEDIA)
class SamplesPassTheStaffValidatorTests(MembersTestCase):
    def test_sample_rows_have_structured_highlights_and_pass_the_staff_checks(self):
        for code, name in (("SPHN01005", "Canister"), ("SPHN01001", "Ten"), ("SPHN01003", "Thirty"), ("SPHN03003", "C")):
            make_product(code=code, name=name)
        call_command("pic_samples", stdout=StringIO())
        family = m.ProductFamily.objects.get(slug="sante-barley-with-stevia")
        self.assertEqual(family.content["highlights"][0], {"text": "Sample highlight one", "icon": "leaf", "enabled": True})
        staff_validate.content_patch({}, family.content)  # raises 400 on any section the editor would refuse
        for variant in m.ProductVariant.objects.all():
            staff_validate.overrides_patch({}, {**variant.overrides.get("set", {}),
                                                **{k: {staff_validate.HIDDEN: True} for k in variant.overrides.get("hidden", [])}})


class MemberNewKeysTests(PicBase):
    def test_topic_page_gets_concepts_and_the_detail_page_the_new_keys_only_for_who_may_see_them(self):
        topic = self.go(m.HealthTopic.objects.create(catalog=self.catalog, slug="gut", name="Gut",
                                                     nutritional_concepts=[{"name": "Fiber", "note": "n"}]))
        fam = self.family(self.category(), content={
            "talking_points": [{"text": "Say this"}], "customer_questions": [{"question": "Q?", "response": "A"}],
            "benefits": [{"title": "B1", "text": "t"}], "seo": {"title": "SEO"}, "primary_image": "products/other.png"})
        self.variant(fam, sachets=10, servings=20)
        self.go(m.ProductTopic.objects.create(family=fam, topic=topic))
        body = self.post("pic/products/canister/topics/gut/", token=self.token).json()
        self.assertEqual(body["nutritional_concepts"], [{"name": "Fiber", "note": "n"}])
        detail = self.detail().json()
        self.assertEqual(detail["benefits"], [{"title": "B1", "text": "t", "icon": None}])
        self.assertEqual((detail["sachets"], detail["servings"], detail["seo"]["title"]), (10, 20, "SEO"))
        self.assertIsNone(detail["distributor_education"])  # a plain member never sees it
        self.assertNotIn("Say this", str(detail))
        self.make_distributor()
        self.assertEqual(self.detail().json()["distributor_education"]["talking_points"], ["Say this"])


class BunnyOnlyVideoTests(PimBase):
    def post_video(self, url):
        return self.api("POST", "media/", {"kind": "video", "url": url, "name": "V"})

    def test_only_the_academy_bunny_embed_link_is_accepted(self):
        for url in ("https://www.youtube.com/embed/dQw4w9WgXcQ", "https://youtu.be/dQw4w9WgXcQ",
                    "https://player.vimeo.com/video/12345", "https://vimeo.com/12345",
                    "http://iframe.mediadelivery.net/embed/000000/00000000-0000-0000-0000-000000000000",
                    "https://iframe.mediadelivery.net.evil.example/embed/000000/00000000-0000-0000-0000-000000000000",
                    "https://evil-mediadelivery.net/embed/000000/00000000-0000-0000-0000-000000000000",
                    "https://iframe.mediadelivery.net:8443/embed/000000/00000000-0000-0000-0000-000000000000",
                    "https://iframe.mediadelivery.net/embed/000000/not-a-guid!",
                    "https://iframe.mediadelivery.net/embed/abc/00000000-0000-0000-0000-000000000000",
                    "https://iframe.mediadelivery.net/other/000000/00000000-0000-0000-0000-000000000000",
                    "https://example.com/video.mp4", "javascript:alert(1)"):
            with self.subTest(url=url):
                self.refused(self.post_video(url), 400, "invalid_request", "url")
        self.refused(self.post_video(""), 400, "invalid_request", "url")
        self.assertFalse(m.PicMedia.objects.exists())

    def test_a_bunny_link_is_accepted_and_stored_in_the_academy_embed_form(self):
        row = self.ok(self.post_video(BUNNY), 201)
        self.assertEqual(row["url"], BUNNY)
        row = self.ok(self.post_video(BUNNY.replace("/embed/", "/play/")), 201)
        self.assertEqual(row["url"], BUNNY)  # a /play/ link is stored as the embed link the player uses

    def test_a_non_bunny_row_is_never_sent_to_members(self):
        _, fam, var = self.tree()
        m.PicMedia.objects.create(catalog=self.catalog, key="video/old", name="Old", kind="video",
                                  url="https://www.youtube.com/embed/dQw4w9WgXcQ")
        self.ok(self.api("PATCH", f"families/{fam['id']}/", {"content": {
            "videos": [{"key": "video/old", "title": "Old"}]}}))
        self.assertEqual(self.ok(self.get(f"variants/{var['id']}/preview/"))["videos"], [])

    def test_a_video_key_must_name_a_video_row(self):
        _, fam, var = self.tree()
        self.ok(self.api("POST", "media/", {"kind": "image", "key": "products/x.png", "name": "X"}), 201)
        for content, field in (({"videos": [{"key": "video/missing"}]}, "content.videos[0].key"),
                               ({"featured_video": "products/x.png"}, "content.featured_video"),
                               ({"usage": {"steps": [{"video_key": "video/none"}]}}, "content.usage.steps[0].video_key")):
            with self.subTest(field=field):
                self.refused(self.api("PATCH", f"families/{fam['id']}/", {"content": content}), 400,
                             "invalid_request", field)
        self.refused(self.api("PATCH", f"variants/{var['id']}/", {"overrides": {
            "videos": [{"key": "video/missing"}]}}), 400, "invalid_request", "overrides.videos[0].key")
        self.refused(self.api("PATCH", f"variants/{var['id']}/", {"overrides": {
            "gallery": [{"key": "video/missing", "kind": "video"}]}}), 400, "invalid_request",
            "overrides.gallery[0].key")
