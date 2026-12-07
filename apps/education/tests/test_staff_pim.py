"""The HQ staff API of the Product Information editor under /staff/v1/pim/ (PIC BE-2)."""
import json
import shutil
import tempfile
from pathlib import Path
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings

from apps.catalog.models import Catalog
from apps.catalog.tests.base import MEDIA, make_product
from apps.common import private_files
from apps.education import editorial, pic, restricted
from apps.education import models as m
from apps.education.tests.test_pic import PicBase
from apps.members.tests.base import NOT_SIGNED_IN
from apps.operators.tests.base import EMAIL, HQ
from apps.operators.tests.test_staff_routes import STAFF, StaffTestCase, on_staff

BASE = "/staff/v1/pim/"
PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
GLOBAL = "https://partner.mysante.com/?country=PH"


def local_private_store(case, directory):
    """Use a local folder as the private store for one test (no DEBUG switch: the staff cookies
    are named by it)."""
    store = private_files.LocalStore(directory)
    for name, value in (("store", lambda: store), ("available", lambda: True)):
        patcher = mock.patch.object(private_files, name, value)
        patcher.start()
        case.addCleanup(patcher.stop)


@on_staff
@override_settings(**MEDIA)
class PimBase(StaffTestCase):
    def setUp(self):
        super().setUp()
        self.identity = self.enrolled()
        self.user = self.identity.user
        self.catalog = Catalog.objects.get_or_create(template_key="sante")[0]
        self.staff_sign_in()

    def api(self, method, path, data=None, origin=STAFF, **extra):
        headers = {"secure": True, "HTTP_HOST": HQ, **extra}
        if origin:
            headers["HTTP_ORIGIN"] = origin
        body = "" if data is None else json.dumps(data)
        return self.client.generic(method, BASE + path, body, content_type="application/json", **headers)

    def get(self, path, **kw):
        return self.api("GET", path, **kw)

    def ok(self, response, status=200):
        self.assertEqual(response.status_code, status, response.content)
        return response.json()

    def refused(self, response, status, code, field=None):
        self.assertEqual(response.status_code, status, response.content)
        error = response.json()["error"]
        self.assertEqual(error["code"], code)
        if field:
            self.assertEqual(error["field"], field)
        return error

    # builders
    def category(self, slug="barley", **kw):
        return self.ok(self.api("POST", "categories/", {"code": slug, "slug": slug, "name": "Barley", **kw}), 201)

    def family(self, category, slug="stevia", **kw):
        return self.ok(self.api("POST", "families/", {"category": category["id"], "slug": slug,
                                                       "name": "Barley Stevia", **kw}), 201)

    def variant(self, family, sku="B-200", slug="canister", **kw):
        make_product(code=sku, name=f"Product {sku}")
        return self.ok(self.api("POST", "variants/", {"family": family["id"], "slug": slug, "sku": sku, **kw}), 201)

    def move(self, kind, row, status):
        return self.ok(self.api("POST", f"{kind}/{row['id']}/status/", {"status": status}))

    def publish(self, kind, row):
        for status in ("pending_review", "approved", "published"):
            row = self.move(kind, row, status)
        return row

    def tree(self, published=False):
        cat = self.category()
        fam = self.family(cat, tagline="Family tag")
        var = self.variant(fam, packaging="200 g")
        if published:
            self.publish("categories", cat)
            self.publish("families", fam)
            self.publish("variants", var)
        return cat, fam, var


class PermissionTests(PimBase):
    def test_me_and_listing_work_for_staff(self):
        me = self.ok(self.get("me/"))
        self.assertEqual((me["name"], me["is_staff"]), (self.user.username, True))
        self.assertEqual(self.ok(self.get("categories/")), {"rows": [], "next": None})

    def test_no_session_is_401_and_a_member_token_is_refused(self):
        self.client.cookies.clear()
        for headers in ({}, {"HTTP_AUTHORIZATION": "Bearer member-token-0123456789abcdef"}):
            response = self.api("GET", "categories/", **headers)
            self.refused(response, 401, "unauthenticated")
        response = self.api("POST", "categories/", {"token": "member-token", "host": "x"})
        self.refused(response, 401, "unauthenticated")
        self.assertFalse(m.ProductCategory.objects.exists())

    def test_another_origin_is_refused_like_the_other_staff_routes(self):
        self.refused(self.get("categories/", origin="https://evil.example"), 403, "origin_not_allowed")
        self.refused(self.get("categories/", origin=None), 403, "origin_not_allowed")

    def test_a_user_who_is_not_staff_gets_403_and_changes_nothing(self):
        # The handler itself: a non-staff or inactive user is 403 on every route and nothing is written.
        from django.contrib.auth import get_user_model
        from django.test import RequestFactory

        from apps.education import staff_pim
        member = get_user_model().objects.create_user("plain", "p@example.test", "pw", is_staff=False)
        gone = get_user_model().objects.create_user("gone", "g@example.test", "pw", is_staff=True, is_active=False)
        factory = RequestFactory()
        for user in (member, gone):
            for request, rest in ((factory.get("/x"), "categories/"), (factory.get("/x"), "me/"),
                                  (factory.get("/x"), "media/"), (factory.post("/x", "{}", "application/json"), "categories/"),
                                  (factory.post("/x", "{}", "application/json"), "bulk-assign/")):
                with self.subTest(user=user.username, path=rest):
                    response = staff_pim.handle(request, user, rest)
                    self.assertEqual((response.status_code, json.loads(response.content)["error"]["code"]), (403, "forbidden"))
        self.assertFalse(m.ProductCategory.objects.exists())

    def test_a_session_whose_user_lost_staff_is_refused_at_the_gate(self):
        self.user.is_staff = False
        self.user.save(update_fields=["is_staff"])
        self.assertIn(self.api("GET", "categories/").status_code, (401, 403))
        self.assertFalse(m.ProductCategory.objects.exists())

    def test_preflight_allows_patch(self):
        response = self.call("OPTIONS", BASE + "variants/1/", "PATCH")
        self.assertEqual(response.status_code, 204)
        self.assertIn("PATCH", response["Access-Control-Allow-Methods"])

    def test_unknown_paths_and_methods(self):
        self.refused(self.get("nothing/"), 404, "not_found")
        self.refused(self.get("categories/999/"), 404, "not_found")
        self.refused(self.api("DELETE", "categories/1/"), 405, "method_not_allowed")
        self.refused(self.api("PATCH", "categories/"), 405, "method_not_allowed")
        self.refused(self.get("categories/1/status/"), 405, "method_not_allowed")
        self.refused(self.get("categories/1/bogus/"), 404, "not_found")


class CrudTests(PimBase):
    def test_create_read_list_filter_search_and_cursor(self):
        cat = self.category()
        fam = self.family(cat, tagline="T")
        other = self.family(self.category("drinks", name="Drinks"), slug="tea", name="Green Tea")
        self.assertEqual((fam["status"], fam["created_by"], fam["live"]), ("draft", self.user.username, False))
        self.assertEqual(fam["category"], {"id": cat["id"], "label": "Barley"})
        got = self.ok(self.get(f"families/{fam['id']}/"))
        self.assertEqual((got["slug"], got["tagline"], got["content"], got["ingredients"]), ("stevia", "T", {}, []))
        rows = self.ok(self.get("families/"))["rows"]
        self.assertEqual({r["slug"] for r in rows}, {"stevia", "tea"})
        self.assertNotIn("content", rows[0])  # lists stay light
        self.assertEqual([r["slug"] for r in self.ok(self.get(f"families/?category={cat['id']}"))["rows"]], ["stevia"])
        self.assertEqual([r["slug"] for r in self.ok(self.get("families/?q=green"))["rows"]], ["tea"])
        self.assertEqual(self.ok(self.get("families/?status=published"))["rows"], [])
        self.refused(self.get("families/?status=zzz"), 400, "invalid_request", "status")
        self.refused(self.get("families/?cursor=x"), 400, "invalid_cursor")
        self.assertEqual(other["category"]["label"], "Drinks")

    def test_pagination_returns_next(self):
        cat = self.category()
        for i in range(52):
            m.ProductFamily.objects.create(catalog=self.catalog, category_id=cat["id"], slug=f"f{i}", name=f"F{i}")
        first = self.ok(self.get("families/"))
        self.assertEqual((len(first["rows"]), first["next"]), (50, "50"))
        second = self.ok(self.get("families/?cursor=50"))
        self.assertEqual((len(second["rows"]), second["next"]), (2, None))

    def test_patch_saves_partially_and_duplicate_slug_is_409(self):
        cat = self.category()
        fam = self.family(cat)
        self.family(cat, slug="second", name="Second")
        got = self.ok(self.api("PATCH", f"families/{fam['id']}/", {"tagline": "New"}))
        self.assertEqual((got["tagline"], got["name"]), ("New", "Barley Stevia"))
        self.refused(self.api("PATCH", f"families/{fam['id']}/", {"slug": "second"}), 409, "slug_taken", "slug")
        self.refused(self.api("POST", "families/", {"category": cat["id"], "slug": "second", "name": "X"}), 409,
                     "slug_taken")

    def test_required_and_unknown_fields(self):
        cat = self.category()
        self.refused(self.api("POST", "families/", {"category": cat["id"], "slug": "x"}), 400, "invalid_request", "name")
        self.refused(self.api("POST", "families/", {"slug": "x", "name": "X"}), 400, "invalid_request", "category")
        self.refused(self.api("POST", "families/", {"category": 9999, "slug": "x", "name": "X"}), 400,
                     "invalid_request", "category")
        self.refused(self.api("POST", "families/", {"category": cat["id"], "slug": "x", "name": "X", "nope": 1}),
                     400, "invalid_request", "nope")
        self.assertFalse(m.ProductFamily.objects.exists())

    def test_every_kind_can_be_created_and_read(self):
        cat = self.category()
        fam = self.family(cat)
        ing = self.ok(self.api("POST", "ingredients/", {"slug": "barley", "name": "Barley",
                                                         "detail_blocks": [{"type": "p", "text": "Grass"}]}), 201)
        top = self.ok(self.api("POST", "topics/", {"slug": "gut", "name": "Gut", "icon": "gut"}), 201)
        top2 = self.ok(self.api("POST", "topics/", {"slug": "heart", "name": "Heart", "icon": "heart",
                                                     "related_topics": [top["id"]]}), 201)
        self.assertEqual(top2["related_topics"], [{"id": top["id"], "label": "Gut"}])
        pub = self.ok(self.api("POST", "research/", {
            "title": "A study", "year": 2020, "doi": "10.1000/abc", "pubmed_id": "123", "url": "https://x.example/p",
            "scope": "ingredient", "topics": [top["id"]], "ingredients": [ing["id"]]}), 201)
        self.assertEqual(pub["topics"], [{"id": top["id"], "label": "Gut"}])
        link = self.ok(self.api("POST", "product-topics/", {
            "family_id": fam["id"], "topic": top["id"], "relevance": "S", "nutrients": [{"name": "Fibre", "note": "n"}],
            "research_says": [{"text": "Says", "scope": "ingredient"}], "evidence_types": ["narrative_review"],
            "limitations": "Small", "establishes_product_benefit": False, "practical": [{"type": "p", "text": "Use"}],
            "approved_responses": [{"question": "Q", "response": "A"}], "claims_to_avoid": [{"text": "cure"}],
            "precautions": [{"text": "p1"}], "featured": True, "sort_order": 3,
            "ingredient_ids": [ing["id"]], "reference_ids": [pub["id"]]}), 201)
        self.assertEqual(link["reference_ids"], [{"id": pub["id"], "label": "A study"}])
        self.assertEqual(link["ingredient_ids"], [{"id": ing["id"], "label": "Barley"}])
        self.assertEqual((link["label"], link["relevance"], link["sort_order"], link["family_id"]),
                         ("Barley Stevia / Gut", "S", 3, fam["id"]))
        self.assertEqual((link["evidence_types"], link["limitations"], link["establishes_product_benefit"]),
                         (["narrative_review"], "Small", False))
        self.assertEqual((link["approved_responses"], link["claims_to_avoid"], link["precautions"]),
                         ([{"question": "Q", "response": "A"}], [{"text": "cure"}], [{"text": "p1"}]))
        row = m.ProductTopic.objects.get()
        self.assertEqual((row.summary, row.order, row.talking_guide, row.claims_to_avoid, row.precautions),
                         ("S", 3, [{"q": "Q", "a": "A"}], ["cure"], ["p1"]))
        self.assertEqual(row.evidence, {"types": ["narrative_review"], "limitations": "Small", "establishes_product_benefit": False})
        self.assertEqual(list(row.publications.all()), [m.ResearchPublication.objects.get()])
        patched = self.ok(self.api("PATCH", f"product-topics/{link['id']}/", {"limitations": "Smaller"}))
        self.assertEqual((patched["evidence_types"], patched["limitations"]), (["narrative_review"], "Smaller"))
        self.refused(self.api("POST", "product-topics/", {"family_id": fam["id"], "topic": top["id"]}), 409, "duplicate")
        self.refused(self.api("POST", "product-topics/", {"variant_id": 1, "topic": top["id"]}), 400, "family_only")
        self.refused(self.api("PATCH", f"product-topics/{link['id']}/", {"topic": top2["id"]}), 409, "field_locked")
        rlink = self.ok(self.api("POST", "product-research/", {
            "family_id": fam["id"], "research": pub["id"], "interpretation": [{"type": "p", "text": "Means"}],
            "evidence_scope": "ingredient", "limitations": "Ingredient only", "featured": True, "sort_order": 2}), 201)
        self.assertEqual((rlink["status"], rlink["research"], rlink["evidence_scope"], rlink["sort_order"]),
                         ("draft", {"id": pub["id"], "label": "A study"}, "ingredient", 2))
        self.refused(self.api("POST", "product-research/", {"family_id": fam["id"], "research": pub["id"]}), 409, "duplicate")
        self.refused(self.api("POST", "product-research/", {"variant_id": 1, "research": pub["id"]}), 400, "family_only")
        self.refused(self.api("POST", "product-research/", {"family_id": fam["id"], "research": pub["id"],
                                                             "evidence_scope": "x"}), 400, "invalid_request", "evidence_scope")
        self.assertEqual(len(self.ok(self.get(f"product-research/?family={fam['id']}&research={pub['id']}"))["rows"]), 1)
        self.assertEqual(len(self.ok(self.get(f"product-topics/?topic={top['id']}&status=draft"))["rows"]), 1)
        faq = self.ok(self.api("POST", "faqs/", {"family": fam["id"], "question": "Why?",
                                                  "answer_blocks": [{"type": "list", "items": ["a"]}]}), 201)
        qa = self.ok(self.api("POST", "distributor-items/", {"family": fam["id"], "kind": "qa", "data": {
            "question": "Q", "response": "R", "internal_notes": "n"}}), 201)
        self.assertEqual(qa["data"]["internal_notes"], "n")
        res = self.ok(self.api("POST", "marketing-resources/", {"title": "Sheet", "families": [fam["id"]],
                                                                 "member_visible": True, "file_key": "files/a.pdf"}), 201)
        cert = self.ok(self.api("POST", "certifications/", {
            "name": "GMP", "families": [fam["id"]], "issued": "2024-01-01", "expires": "2026-01-01",
            "verify_url": "https://verify.example/x", "scope": "facility"}), 201)
        self.assertEqual((faq["family"]["id"], res["families"][0]["id"], cert["issued"]), (fam["id"], fam["id"], "2024-01-01"))
        family = self.ok(self.api("PATCH", f"families/{fam['id']}/", {"ingredients": [ing["id"]]}))
        self.assertEqual(family["ingredients"][0]["label"], "Barley")
        self.assertNotIn("publications", family)  # inline research_links are gone: product-research/ only
        self.refused(self.api("PATCH", f"families/{fam['id']}/", {"publications": [pub["id"]]}), 400, "invalid_request",
                     "publications")
        self.refused(self.api("PATCH", f"distributor-items/{qa['id']}/", {"kind": "guide"}), 409, "field_locked")
        self.refused(self.api("PATCH", f"categories/{cat['id']}/", {"code": "other"}), 409, "field_locked")
        self.refused(self.api("POST", "certifications/", {"name": "x", "issued": "2024-05-01", "expires": "2024-01-01"}),
                     400, "invalid_request", "expires")
        self.assertEqual(self.ok(self.get(f"faqs/?family={fam['id']}"))["rows"][0]["question"], "Why?")
        self.assertEqual(len(self.ok(self.get(f"marketing-resources/?family={fam['id']}"))["rows"]), 1)


class WorkflowTests(PimBase):
    def test_review_before_publish_with_audit(self):
        cat = self.category()
        self.refused(self.api("POST", f"categories/{cat['id']}/status/", {"status": "published"}), 409, "invalid_transition")
        self.refused(self.api("POST", f"categories/{cat['id']}/status/", {"status": "approved"}), 409, "invalid_transition")
        self.refused(self.api("POST", f"categories/{cat['id']}/status/", {"status": "bogus"}), 400, "invalid_request", "status")
        pending = self.move("categories", cat, "pending_review")
        self.assertEqual(pending["status"], "pending_review")
        self.refused(self.api("POST", f"categories/{cat['id']}/status/", {"status": "published"}), 409, "invalid_transition")
        approved = self.move("categories", cat, "approved")
        self.assertEqual((approved["reviewed_by"], bool(approved["reviewed_at"])), (self.user.username, True))
        published = self.move("categories", cat, "published")
        self.assertEqual((published["status"], published["published_by"], published["live"]),
                         ("published", self.user.username, True))
        row = m.ProductCategory.objects.get()
        self.assertEqual(row.published_data["slug"], "barley")

    def test_editing_a_published_row_goes_to_draft_and_the_live_version_stays(self):
        cat = self.publish("categories", self.category())
        got = self.ok(self.api("PATCH", f"categories/{cat['id']}/", {"name": "Barley Plus"}))
        self.assertEqual((got["status"], got["live"], got["name"]), ("draft", True, "Barley Plus"))
        row = m.ProductCategory.objects.get()
        self.assertEqual(row.published_data["name"], "Barley")
        self.refused(self.api("POST", f"categories/{cat['id']}/status/", {"status": "published"}), 409, "invalid_transition")
        self.publish("categories", got)
        self.assertEqual(m.ProductCategory.objects.get().published_data["name"], "Barley Plus")

    def test_no_change_patch_keeps_the_review(self):
        cat = self.category()
        approved = self.move("categories", self.move("categories", cat, "pending_review"), "approved")
        got = self.ok(self.api("PATCH", f"categories/{cat['id']}/", {"name": approved["name"]}))
        self.assertEqual(got["status"], "approved")

    def test_back_to_draft_archive_and_restore(self):
        cat = self.category()
        self.move("categories", cat, "pending_review")
        self.assertEqual(self.move("categories", cat, "draft")["status"], "draft")
        self.refused(self.api("POST", f"categories/{cat['id']}/status/", {"status": "draft"}), 409, "invalid_transition")
        published = self.publish("categories", cat)
        self.refused(self.api("POST", f"categories/{cat['id']}/status/", {"status": "draft"}), 409, "invalid_transition")
        archived = self.move("categories", published, "archived")
        self.assertEqual((archived["status"], archived["live"]), ("archived", False))
        self.assertIsNone(m.ProductCategory.objects.get().published_data)
        self.refused(self.api("PATCH", f"categories/{cat['id']}/", {"name": "x"}), 409, "invalid_transition")
        self.refused(self.api("POST", f"categories/{cat['id']}/status/", {"status": "archived"}), 409, "invalid_transition")
        self.assertEqual(self.move("categories", cat, "draft")["status"], "draft")

    def test_a_family_cannot_publish_before_its_category(self):
        cat = self.category()
        fam = self.family(cat)
        for status in ("pending_review", "approved"):
            self.move("families", fam, status)
        self.refused(self.api("POST", f"families/{fam['id']}/status/", {"status": "published"}), 400, "invalid_request")


class PreviewTests(PimBase):
    def test_preview_shows_the_draft_and_publishes_nothing(self):
        cat, fam, var = self.tree()
        self.ok(self.api("PATCH", f"families/{fam['id']}/", {"content": {
            "highlights": [{"text": "A", "icon": "leaf"}, {"text": "Off", "enabled": False}],
            "quick_facts": [{"label": "Servings", "value": "30"}, {"label": "Off", "value": "x", "enabled": False}],
            "usage": {"steps": [{"title": "Mix", "text": "Mix it"}, {"title": "Skip", "enabled": False}]}}}))
        got = self.ok(self.get(f"variants/{var['id']}/preview/"))
        self.assertEqual((got["slug"], got["name"], got["tagline"]), ("canister", "Product B-200", "Family tag"))
        self.assertEqual(got["highlights"], ["A"])
        self.assertEqual([f["label"] for f in got["quick_facts"]][-1], "Servings")
        self.assertEqual([s["title"] for s in got["usage"]["steps"]], ["Mix"])
        self.assertEqual(got["order"], {"url": "https://partner.mysante.com/p/storefront-b-200?country=PH&cart=premium", "enabled": True,
                                        "note": "Orders are processed through the official Santé website.",
                                        "ref_applied": False})
        self.assertEqual(got["distributor"], None)  # nothing to show tiles for yet
        self.assertEqual(got["category"], {"slug": "barley", "name": "Barley"})
        for model in (m.ProductCategory, m.ProductFamily, m.ProductVariant):
            row = model.objects.get()
            self.assertEqual((row.status, row.published_at, row.published_data), ("draft", None, None))

    def test_preview_of_a_published_row_uses_the_edit_and_leaves_the_live_snapshot(self):
        cat, fam, var = self.tree(published=True)
        live = m.ProductFamily.objects.get().published_data
        self.ok(self.api("PATCH", f"families/{fam['id']}/", {"tagline": "Draft tag"}))
        self.assertEqual(self.ok(self.get(f"variants/{var['id']}/preview/"))["tagline"], "Draft tag")
        self.assertEqual(m.ProductFamily.objects.get().published_data, live)
        self.assertEqual(live["tagline"], "Family tag")

    def test_preview_includes_draft_children_and_distributor_tiles(self):
        cat, fam, var = self.tree()
        ing = self.ok(self.api("POST", "ingredients/", {"slug": "b", "name": "Barley", "short": "Grass"}), 201)
        self.ok(self.api("PATCH", f"families/{fam['id']}/", {"ingredients": [ing["id"]]}))
        self.ok(self.api("POST", "faqs/", {"family": fam["id"], "question": "Why?", "answer_blocks": []}), 201)
        self.ok(self.api("POST", "distributor-items/", {"family": fam["id"], "kind": "qa", "data": {"question": "Q"}}), 201)
        got = self.ok(self.get(f"variants/{var['id']}/preview/"))
        self.assertEqual([c["name"] for c in got["ingredients"]["cards"]], ["Barley"])
        self.assertEqual(got["faqs"][0]["q"], "Why?")
        self.assertEqual(got["distributor"], {"tiles": ["qa"]})
        self.assertIs(got["preview"], True)
        self.assertEqual(m.Ingredient.objects.get().published_at, None)

    def test_preview_of_an_archived_family_is_refused(self):
        cat, fam, var = self.tree()
        self.move("families", fam, "archived")
        self.refused(self.get(f"variants/{var['id']}/preview/"), 409, "preview_unavailable")


class UnpublishedChangesTests(PimBase):
    def test_flag_follows_the_draft_against_the_live_snapshot(self):
        cat = self.category()
        self.assertTrue(cat["has_unpublished_changes"])  # never published
        cat = self.publish("categories", cat)
        self.assertFalse(cat["has_unpublished_changes"])
        self.assertFalse(self.ok(self.get(f"categories/{cat['id']}/"))["has_unpublished_changes"])
        edited = self.ok(self.api("PATCH", f"categories/{cat['id']}/", {"name": "Barley Plus"}))
        self.assertEqual((edited["status"], edited["has_unpublished_changes"]), ("draft", True))
        self.assertTrue(self.ok(self.get("categories/"))["rows"][0]["has_unpublished_changes"])
        back = self.ok(self.api("PATCH", f"categories/{cat['id']}/", {"name": "Barley"}))
        self.assertEqual((back["status"], back["has_unpublished_changes"]), ("draft", False))  # same as live again
        approved = self.move("categories", self.move("categories", back, "pending_review"), "approved")
        self.assertFalse(approved["has_unpublished_changes"])
        self.assertTrue(self.move("categories", approved, "archived")["has_unpublished_changes"])

    def test_every_editorial_kind_carries_the_flag(self):
        cat, fam, var = self.tree(published=True)
        self.assertFalse(self.ok(self.get(f"variants/{var['id']}/"))["has_unpublished_changes"])
        self.ok(self.api("PATCH", f"families/{fam['id']}/", {"tagline": "New"}))
        self.assertTrue(self.ok(self.get(f"families/{fam['id']}/"))["has_unpublished_changes"])
        self.assertFalse(self.ok(self.get(f"variants/{var['id']}/"))["has_unpublished_changes"])
        self.assertTrue(self.ok(self.api("POST", "faqs/", {"family_id": fam["id"], "question": "Q"}), 201)["has_unpublished_changes"])


class InheritanceTests(PimBase):
    def test_overrides_use_the_wire_format_and_map_to_the_internal_one(self):
        cat, fam, var = self.tree()
        self.ok(self.api("PATCH", f"families/{fam['id']}/", {"content": {
            "highlights": [{"text": "Fam"}], "usage": {"recommended": "Daily"}}}))
        first = self.ok(self.get(f"variants/{var['id']}/"))
        self.assertEqual(first["overrides"], {})
        self.assertEqual(first["fields"]["highlights"], {"value": [{"text": "Fam"}], "source": "family"})
        self.assertEqual(first["fields"]["about"], {"value": None, "source": "family"})  # unset, not hidden
        got = self.ok(self.api("PATCH", f"variants/{var['id']}/", {"overrides": {
            "highlights": [{"text": "Own"}], "usage": {"$hidden": True}, "tagline": "Own tag"}}))
        self.assertEqual(got["overrides"], {"highlights": [{"text": "Own"}], "usage": {"$hidden": True}, "tagline": "Own tag"})
        self.assertEqual(got["fields"]["highlights"], {"value": [{"text": "Own"}], "source": "variant"})
        self.assertEqual(got["fields"]["usage"], {"value": None, "source": "hidden"})
        self.assertEqual(got["fields"]["tagline"]["source"], "variant")
        self.assertEqual(got["inherited"]["highlights"], [{"text": "Fam"}])
        self.assertEqual(got["inherited"]["usage"], {"recommended": "Daily"})
        self.assertEqual(m.ProductVariant.objects.get().overrides, {
            "set": {"highlights": [{"text": "Own"}], "tagline": "Own tag"}, "hidden": ["usage"]})
        preview = self.ok(self.get(f"variants/{var['id']}/preview/"))
        self.assertEqual((preview["highlights"], preview["usage"], preview["tagline"]), (["Own"], None, "Own tag"))

    def test_reset_and_hidden_versus_unset(self):
        cat, fam, var = self.tree()
        self.ok(self.api("PATCH", f"variants/{var['id']}/", {"overrides": {"tagline": "Own", "faqs": {"$hidden": True}}}))
        got = self.ok(self.api("PATCH", f"variants/{var['id']}/", {"overrides": {"tagline": None}}))
        self.assertEqual(got["overrides"], {"faqs": {"$hidden": True}})
        self.assertEqual(got["fields"]["tagline"]["source"], "family")
        got = self.ok(self.api("PATCH", f"variants/{var['id']}/", {"overrides": {"faqs": None}}))
        self.assertEqual((got["overrides"], m.ProductVariant.objects.get().overrides), ({}, {"set": {}, "hidden": []}))
        # hiding replaces a value, setting a value un-hides
        self.ok(self.api("PATCH", f"variants/{var['id']}/", {"overrides": {"tagline": "x"}}))
        got = self.ok(self.api("PATCH", f"variants/{var['id']}/", {"overrides": {"tagline": {"$hidden": True}}}))
        self.assertEqual(got["overrides"], {"tagline": {"$hidden": True}})
        got = self.ok(self.api("PATCH", f"variants/{var['id']}/", {"overrides": {"tagline": "y"}}))
        self.assertEqual(got["overrides"], {"tagline": "y"})

    def test_bad_overrides_are_refused(self):
        cat, fam, var = self.tree()
        path = f"variants/{var['id']}/"
        self.refused(self.api("PATCH", path, {"overrides": {"price": 1}}), 400, "invalid_request", "overrides.price")
        self.refused(self.api("PATCH", path, {"overrides": {"faqs": ["x"]}}), 400, "invalid_request", "overrides.faqs")
        self.refused(self.api("PATCH", path, {"overrides": {"tagline": {"$hidden": False}}}), 400, "invalid_request")
        self.refused(self.api("PATCH", path, {"overrides": {"tagline": "<b>x</b>"}}), 400, "invalid_request", "overrides.tagline")
        self.refused(self.api("PATCH", path, {"overrides": []}), 400, "invalid_request", "overrides")
        self.assertEqual(m.ProductVariant.objects.get().overrides, {})

    def test_family_is_locked_after_create(self):
        cat, fam, var = self.tree()
        other = self.family(cat, slug="other", name="Other")
        self.refused(self.api("PATCH", f"variants/{var['id']}/", {"family": other["id"]}), 409, "family_locked")
        got = self.ok(self.api("PATCH", f"variants/{var['id']}/", {"family": fam["id"], "packaging": "box"}))
        self.assertEqual(got["packaging"], "box")
        self.assertEqual(m.ProductVariant.objects.get().family_id, fam["id"])
        self.refused(self.api("PATCH", f"variants/{var['id']}/", {"sku": "OTHER"}), 409, "sku_locked")


class ValidationTests(PimBase):
    def test_no_html_anywhere(self):
        cat = self.category()
        self.refused(self.api("POST", "categories/", {"code": "x", "slug": "x", "name": "<script>alert(1)</script>"}),
                     400, "invalid_request", "name")
        fam = self.family(cat)
        for body in ({"tagline": "Hi <b>there</b>"}, {"keywords": ["<i>x</i>"]},
                     {"content": {"about": {"blocks": [{"type": "p", "text": "<p>x</p>"}]}}},
                     {"content": {"highlights": [{"text": "<img src=x>"}]}}):
            self.refused(self.api("PATCH", f"families/{fam['id']}/", body), 400, "invalid_request")
        self.assertEqual(m.ProductFamily.objects.get().tagline, "")
        self.ok(self.api("PATCH", f"families/{fam['id']}/", {"tagline": "5 < 6 and 7 > 3"}))

    def test_blocks_icons_and_content_keys(self):
        cat = self.category()
        fam = self.family(cat)
        path = f"families/{fam['id']}/"
        self.refused(self.api("PATCH", path, {"content": {"about": {"blocks": [{"type": "html", "text": "x"}]}}}),
                     400, "invalid_request")
        self.refused(self.api("PATCH", path, {"content": {"about": {"blocks": "text"}}}), 400, "invalid_request")
        self.refused(self.api("PATCH", path, {"content": {"quick_facts": [{"label": "A", "value": "B", "icon": "rocket"}]}}),
                     400, "invalid_request", "content.quick_facts[0].icon")
        self.refused(self.api("PATCH", path, {"content": {"price": 1}}), 400, "invalid_request", "content.price")
        self.refused(self.api("PATCH", path, {"content": {"highlights": [{"text": "x", "bogus": 1}]}}), 400, "invalid_request")
        self.refused(self.api("POST", "categories/", {"code": "y", "slug": "y", "name": "Y", "icon": "rocket"}),
                     400, "invalid_request", "icon")
        self.ok(self.api("PATCH", path, {"content": {"about": {"blocks": [{"type": "list", "items": ["a"]}]},
                                                      "quick_facts": [{"label": "A", "value": "B", "icon": "leaf"}]}}))
        # a content PATCH merges sections; null removes one
        got = self.ok(self.api("PATCH", path, {"content": {"dietary": ["Vegan"], "about": None}}))
        self.assertEqual(sorted(got["content"]), ["dietary", "quick_facts"])

    def test_media_is_a_key_never_a_link(self):
        for key in ("https://evil.example/x.png", "//evil.example/x.png", "../secret", "/abs/key.png", "a b.png"):
            with self.subTest(key):
                self.refused(self.api("POST", "categories/", {"code": "x", "slug": "x", "name": "X", "banner_key": key}),
                             400, "invalid_request", "banner_key")
        ok = self.ok(self.api("POST", "categories/", {"code": "x", "slug": "x", "name": "X",
                                                       "banner_key": "catalog/banners/barley.webp"}), 201)
        self.assertEqual(ok["banner_key"], "catalog/banners/barley.webp")

    def test_order_url_goes_through_the_official_link_rules(self):
        cat, fam, var = self.tree()
        path = f"variants/{var['id']}/"
        for url in ("https://example.com/x", "http://partner.mysante.com/p/x", "https://partner.mysante.com/?ref=abc",
                    "https://partner.mysante.com/?cart=1", "https://partner.mysante.com:8443/", "javascript:alert(1)",
                    "https://user@partner.mysante.com/"):
            with self.subTest(url):
                self.refused(self.api("PATCH", path, {"order_url": url}), 400, "invalid_request", "order_url")
        ref_msg = "Leave out ref=. Each member's own referral code is added automatically."
        for url in ("https://partner.mysante.com/?ref=abc", "https://partner.mysante.com/?REF=", "https://partner.mysante.com/?country=PH&ref"):
            error = self.refused(self.api("PATCH", path, {"order_url": url}), 400, "invalid_request", "order_url")
            self.assertEqual((error["message"], error["fields"]), (ref_msg, {"order_url": [ref_msg]}), url)
        error = self.refused(self.api("PATCH", path, {"order_url": "https://partner.mysante.com/?cart=1"}), 400, "invalid_request", "order_url")
        self.assertNotIn("ref=", error["message"])
        good = "https://partner.mysante.com/p/storefront-b-200?country=PH"
        self.assertEqual(self.ok(self.api("PATCH", path, {"order_url": good}))["order_url"], good)
        self.assertEqual(self.ok(self.api("PATCH", path, {"order_url": ""}))["order_url"], "")

    def test_study_types_are_a_fixed_token_set(self):
        for token in m.PIC_STUDY_TYPES:
            self.ok(self.api("POST", "research/", {"title": token, "study_type": token}), 201)
        self.refused(self.api("POST", "research/", {"title": "T", "study_type": "randomized_trial"}), 400,
                     "invalid_request", "study_type")
        self.ok(self.api("POST", "research/", {"title": "Blank", "study_type": ""}), 201)
        cat, fam, _ = self.tree()
        topic = self.ok(self.api("POST", "topics/", {"slug": "t", "name": "T"}), 201)
        body = {"family_id": fam["id"], "topic": topic["id"]}
        self.refused(self.api("POST", "product-topics/", {**body, "evidence_types": ["randomized_trial"]}), 400,
                     "invalid_request", "evidence_types[0]")
        self.refused(self.api("POST", "product-topics/", {**body, "evidence_types": "animal"}), 400, "invalid_request",
                     "evidence_types")
        got = self.ok(self.api("POST", "product-topics/", {**body, "evidence_types": ["animal", "meta_analysis"]}), 201)
        self.assertEqual(got["evidence_types"], ["animal", "meta_analysis"])

    def test_external_links_are_http_or_https(self):
        for url in ("javascript:alert(1)", "ftp://x.example/a", "https://", "notaurl"):
            with self.subTest(url):
                self.refused(self.api("POST", "research/", {"title": "T", "url": url}), 400, "invalid_request", "url")
        self.refused(self.api("POST", "research/", {"title": "T", "doi": "https://doi.org/10.1/x"}), 400,
                     "invalid_request", "doi")
        self.refused(self.api("POST", "research/", {"title": "T", "scope": "everything"}), 400, "invalid_request", "scope")

    def test_sku_must_be_an_unlinked_catalog_product(self):
        cat = self.category()
        fam = self.family(cat)
        self.refused(self.api("POST", "variants/", {"family": fam["id"], "slug": "a", "sku": "NOPE"}), 400,
                     "invalid_request", "sku")
        self.variant(fam, sku="B-1", slug="one")
        self.refused(self.api("POST", "variants/", {"family": fam["id"], "slug": "two", "sku": "b-1"}), 409, "sku_taken")
        make_product(code="B-2", name="Two")
        self.refused(self.api("POST", "variants/", {"family": fam["id"], "slug": "one", "sku": "B-2"}), 409, "slug_taken")

    def test_a_failed_save_changes_nothing(self):
        cat, fam, var = self.tree()
        self.refused(self.api("PATCH", f"families/{fam['id']}/", {"tagline": "Changed", "keywords": "nope"}), 400,
                     "invalid_request")
        self.assertEqual(m.ProductFamily.objects.get().tagline, "Family tag")


class AdvantagesTests(PimBase):
    def test_validation(self):
        cat = self.category()
        fam = self.family(cat)
        path = f"families/{fam['id']}/"
        bad = lambda rows_: self.refused(self.api("PATCH", path, {"content": {"advantages": rows_}}), 400, "invalid_request")
        bad([{"text": ""}])
        bad([{"text": "x" * 301}])
        bad([{"text": "x", "bogus": 1}])
        bad([{"text": "x"}] * 13)
        self.ok(self.api("PATCH", path, {"content": {"advantages": [{"text": "x" * 300}] + [{"text": "y"}] * 11}}))
        got = self.ok(self.api("PATCH", path, {"content": {"advantages": [
            {"text": "One", "enabled": True}, {"text": "Hidden", "enabled": False}]}}))
        self.assertEqual(got["content"]["advantages"], [{"text": "One", "enabled": True}, {"text": "Hidden", "enabled": False}])
        self.assertEqual(m.ProductFamily.objects.get().content["advantages"][1], {"text": "Hidden", "enabled": False})

    def test_detail_family_variant_hidden_and_empty(self):
        cat, fam, var = self.tree()
        url = f"variants/{var['id']}/preview/"
        self.assertEqual(self.ok(self.get(url))["advantages"], [])
        self.ok(self.api("PATCH", f"families/{fam['id']}/", {"content": {"advantages": [
            {"text": "A"}, {"text": "Off", "enabled": False}, {"text": "B", "enabled": True}]}}))
        self.assertEqual(self.ok(self.get(url))["advantages"], ["A", "B"])
        self.ok(self.api("PATCH", f"variants/{var['id']}/", {"overrides": {"advantages": [{"text": "Own"}]}}))
        self.assertEqual(self.ok(self.get(url))["advantages"], ["Own"])
        self.ok(self.api("PATCH", f"variants/{var['id']}/", {"overrides": {"advantages": {"$hidden": True}}}))
        self.assertEqual(self.ok(self.get(url))["advantages"], [])

    def test_nutrition_facts_image_family_variant_hidden_and_empty(self):
        cat, fam, var = self.tree()
        path, url = f"families/{fam['id']}/", f"variants/{var['id']}/preview/"
        self.assertIsNone(self.ok(self.get(url))["nutrition_facts_image"])
        for bad in ("https://x.example/a.png", "../etc", 5):
            self.refused(self.api("PATCH", path, {"content": {"nutrition_facts_image": bad}}), 400, "invalid_request")
        self.ok(self.api("PATCH", path, {"content": {"nutrition_facts_image": "products/facts.png"}}))
        got = self.ok(self.get(url))["nutrition_facts_image"]
        self.assertTrue(got["url"].endswith("products/facts.png"))
        self.assertIn("alt", got)
        self.ok(self.api("PATCH", f"variants/{var['id']}/", {"overrides": {"nutrition_facts_image": "products/own.png"}}))
        self.assertTrue(self.ok(self.get(url))["nutrition_facts_image"]["url"].endswith("products/own.png"))
        self.ok(self.api("PATCH", f"variants/{var['id']}/", {"overrides": {"nutrition_facts_image": {"$hidden": True}}}))
        self.assertIsNone(self.ok(self.get(url))["nutrition_facts_image"])
        self.ok(self.api("PATCH", f"variants/{var['id']}/", {"overrides": {"nutrition_facts_image": None}}))
        self.assertTrue(self.ok(self.get(url))["nutrition_facts_image"]["url"].endswith("products/facts.png"))


class VariantToolsTests(PimBase):
    def test_new_variant_from_family(self):
        cat = self.category()
        fam = self.family(cat)
        make_product(code="B-30", name="Box")
        got = self.ok(self.api("POST", f"families/{fam['id']}/new-variant/", {
            "name": "Box of 30", "slug": "box-30", "variant_label": "Box", "packaging": "30 sachets", "sku": "B-30"}), 201)
        self.assertEqual((got["family"]["id"], got["sku"], got["status"], got["product"]["name"]),
                         (fam["id"], "B-30", "draft", "Box"))
        self.refused(self.api("POST", f"families/{fam['id']}/new-variant/", {"slug": "x", "sku": "B-30"}), 409, "sku_taken")
        self.refused(self.api("POST", f"variants/{got['id']}/new-variant/", {}), 405, "method_not_allowed")

    def test_duplicate_variant_copies_overrides_not_the_order_link(self):
        cat, fam, var = self.tree()
        good = "https://partner.mysante.com/p/storefront-b-200?country=PH"
        self.ok(self.api("PATCH", f"variants/{var['id']}/", {
            "order_url": good, "featured": True, "is_new": True,
            "overrides": {"tagline": "Own", "usage": {"$hidden": True}}}))
        other = self.family(cat, slug="other", name="Other")
        make_product(code="B-201", name="Copy")
        copy = self.ok(self.api("POST", f"variants/{var['id']}/duplicate/", {"slug": "copy", "sku": "B-201"}), 201)
        self.assertEqual((copy["family"]["id"], copy["packaging"], copy["order_url"], copy["featured"], copy["is_new"],
                          copy["status"]), (fam["id"], "200 g", "", False, False, "draft"))
        self.assertEqual(copy["overrides"], {"tagline": "Own", "usage": {"$hidden": True}})
        make_product(code="B-202", name="Moved")
        moved = self.ok(self.api("POST", f"variants/{var['id']}/duplicate/", {
            "slug": "moved", "sku": "B-202", "family": other["id"], "packaging": "150 g"}), 201)
        self.assertEqual((moved["family"]["id"], moved["packaging"]), (other["id"], "150 g"))
        make_product(code="B-203", name="Third")
        self.refused(self.api("POST", f"variants/{var['id']}/duplicate/", {"slug": "copy", "sku": "B-203"}), 409, "slug_taken")
        self.refused(self.api("POST", f"variants/{var['id']}/duplicate/", {"slug": "z", "sku": "B-X", "price": 1}), 400,
                     "invalid_request", "price")

    def test_variant_list_filters_by_family_and_category(self):
        cat, fam, var = self.tree()
        other = self.family(self.category("drinks", name="Drinks"), slug="tea", name="Tea")
        self.variant(other, sku="T-1", slug="tea-1")
        self.assertEqual([r["slug"] for r in self.ok(self.get(f"variants/?family={fam['id']}"))["rows"]], ["canister"])
        self.assertEqual([r["slug"] for r in self.ok(self.get(f"variants/?category={other['category']['id']}"))["rows"]],
                         ["tea-1"])
        self.assertEqual(len(self.ok(self.get("variants/?q=T-1"))["rows"]), 1)
        self.assertEqual(self.ok(self.get("variants/"))["rows"][0]["sku"], "B-200")


class BulkAssignTests(PimBase):
    def setUp(self):
        super().setUp()
        self.cat = self.category()
        self.a, self.b = self.family(self.cat, slug="a", name="A"), self.family(self.cat, slug="b", name="B")

    def bulk(self, field, values, ids=None, add=True):
        return self.api("POST", "bulk-assign/", {"target": "families", "ids": ids or [self.a["id"], self.b["id"]],
                                                  "field": field, "values": values, "add": add})

    def test_topic_and_research_links_are_created_as_drafts_and_removed(self):
        topic = self.ok(self.api("POST", "topics/", {"slug": "gut", "name": "Gut"}), 201)
        pub = self.ok(self.api("POST", "research/", {"title": "P"}), 201)
        got = self.ok(self.bulk("topic_ids", [topic["id"]]))
        self.assertEqual(got, {"changed": 2, "skipped": []})
        self.assertEqual(set(m.ProductTopic.objects.values_list("status", "created_by__username")),
                         {("draft", self.user.username)})
        again = self.ok(self.bulk("topic_ids", [topic["id"]]))
        self.assertEqual((again["changed"], [s["reason"] for s in again["skipped"]]), (0, ["no_change", "no_change"]))
        self.ok(self.bulk("research_ids", [pub["id"]], ids=[self.a["id"]]))
        self.assertEqual(m.ProductResearchLink.objects.get().status, "draft")
        # an unpublished link is deleted, a published one is archived
        link = m.ProductTopic.objects.get(family_id=self.a["id"])
        self.publish("categories", self.cat)
        self.publish("families", self.a)
        self.publish("topics", topic)
        self.publish("product-topics", {"id": link.pk})
        got = self.ok(self.bulk("topic_ids", [topic["id"]], add=False))
        self.assertEqual(got["changed"], 2)
        self.assertEqual(list(m.ProductTopic.objects.values_list("family_id", "status")), [(self.a["id"], "archived")])
        self.assertIsNone(m.ProductTopic.objects.get().published_data)
        self.ok(self.bulk("topic_ids", [topic["id"]], ids=[self.a["id"]]))  # adding restores an archived link to draft
        self.assertEqual(m.ProductTopic.objects.get().status, "draft")

    def test_ingredients_send_the_family_back_to_draft(self):
        i1 = self.ok(self.api("POST", "ingredients/", {"slug": "i1", "name": "I1"}), 201)
        i2 = self.ok(self.api("POST", "ingredients/", {"slug": "i2", "name": "I2"}), 201)
        self.ok(self.api("PATCH", f"families/{self.a['id']}/", {"ingredients": [i2["id"]]}))
        self.publish("categories", self.cat)
        self.publish("families", self.a)
        self.assertEqual(self.ok(self.bulk("ingredient_ids", [i1["id"], i2["id"]]))["changed"], 2)
        got = self.ok(self.get(f"families/{self.a['id']}/"))
        self.assertEqual(([i["label"] for i in got["ingredients"]], got["status"]), (["I2", "I1"], "draft"))
        self.assertEqual(self.ok(self.bulk("ingredient_ids", [i2["id"]], add=False))["changed"], 2)
        self.assertEqual([i["label"] for i in self.ok(self.get(f"families/{self.b['id']}/"))["ingredients"]], ["I1"])

    def test_resources_and_certifications_link_families(self):
        r1 = self.ok(self.api("POST", "marketing-resources/", {"title": "R1"}), 201)
        c1 = self.ok(self.api("POST", "certifications/", {"name": "GMP"}), 201)
        self.ok(self.bulk("resource_ids", [r1["id"]]))
        self.ok(self.bulk("certification_ids", [c1["id"]], ids=[self.a["id"]]))
        self.assertEqual(m.MarketingResource.objects.get().families.count(), 2)
        self.assertEqual(m.Certification.objects.get().families.count(), 1)
        self.ok(self.bulk("resource_ids", [r1["id"]], add=False, ids=[self.b["id"]]))
        self.assertEqual([f.slug for f in m.MarketingResource.objects.get().families.all()], ["a"])

    def test_faqs_are_copied_into_the_families(self):
        faq = self.ok(self.api("POST", "faqs/", {"family_id": self.a["id"], "question": "Why?",
                                                  "answer_blocks": [{"type": "p", "text": "Because"}]}), 201)
        got = self.ok(self.bulk("faq_ids", [faq["id"]]))
        self.assertEqual((got["changed"], got["skipped"]), (1, [{"id": self.a["id"], "reason": "no_change"}]))
        self.assertEqual(m.ProductFaq.objects.filter(family_id=self.b["id"]).get().answer_blocks,
                         [{"type": "p", "text": "Because"}])
        self.assertEqual(self.ok(self.bulk("faq_ids", [faq["id"]], add=False))["changed"], 2)
        self.assertFalse(m.ProductFaq.objects.exists())

    def test_refusals_and_archived_families_are_skipped(self):
        i1 = self.ok(self.api("POST", "ingredients/", {"slug": "i1", "name": "I1"}), 201)
        base = {"target": "families", "ids": [self.a["id"]], "field": "ingredient_ids", "values": [i1["id"]], "add": True}
        self.refused(self.api("POST", "bulk-assign/", {**base, "target": "variants"}), 400, "invalid_request", "target")
        self.refused(self.api("POST", "bulk-assign/", {**base, "field": "name"}), 400, "invalid_request", "field")
        self.refused(self.api("POST", "bulk-assign/", {**base, "add": "yes"}), 400, "invalid_request", "add")
        self.refused(self.api("POST", "bulk-assign/", {**base, "ids": []}), 400, "invalid_request")
        self.refused(self.api("POST", "bulk-assign/", {**base, "ids": [9999]}), 400, "invalid_request", "ids")
        self.refused(self.api("POST", "bulk-assign/", {**base, "values": [9999]}), 400, "invalid_request", "values")
        self.move("families", self.a, "archived")
        got = self.ok(self.api("POST", "bulk-assign/", base))
        self.assertEqual(got, {"changed": 0, "skipped": [{"id": self.a["id"], "reason": "family_archived"}]})


class MediaLibraryTests(PimBase):
    def upload(self, content=PNG, filename="p.png", ctype="image/png", **fields):
        return self.client.post(f"{BASE}media/", {"file": SimpleUploadedFile(filename, content, ctype), **fields},
                                secure=True, HTTP_HOST=HQ, HTTP_ORIGIN=STAFF)

    def test_upload_public_image_names_and_patch(self):
        with mock.patch("apps.catalog.media.save", return_value="pic/media/" + "a" * 32 + ".png") as save:
            got = self.ok(self.upload(filename="a.png", alt="A pack"), 201)
        self.assertEqual(save.call_args.args[1], "image/png")
        self.assertEqual(got, {"id": got["id"], "key": "pic/media/" + "a" * 32 + ".png", "name": "a.png", "alt": "A pack",
                               "kind": "image", "size": len(PNG), "restricted": False,
                               "url": "https://media.example.test/pic/media/" + "a" * 32 + ".png"})
        patched = self.ok(self.api("PATCH", f"media/{got['id']}/", {"name": "Pack shot", "alt": "The canister"}))
        self.assertEqual((patched["name"], patched["alt"], patched["key"]), ("Pack shot", "The canister", got["key"]))
        self.refused(self.api("PATCH", f"media/{got['id']}/", {"size": 1, "kind": "video", "url": "x", "zzz": 1}), 400,
                     "invalid_request", "zzz")
        self.refused(self.api("PATCH", f"media/{got['id']}/", {"alt": "<b>x</b>"}), 400, "invalid_request", "alt")
        self.assertEqual(self.ok(self.get(f"media/{got['id']}/"))["name"], "Pack shot")

    def test_the_restricted_field_arrives_as_the_text_true_or_false(self):
        with mock.patch("apps.catalog.media.save", return_value="pic/media/" + "b" * 32 + ".png") as save:
            got = self.ok(self.upload(restricted="false"), 201)
        self.assertEqual((got["restricted"], save.call_count), (False, 1))
        self.assertTrue(got["url"].endswith(".png"))

    def test_upload_is_checked_and_needs_a_store(self):
        self.refused(self.upload(b"plain text", "a.png", "image/png"), 400, "invalid_request", "file")
        self.refused(self.upload(PNG, "a.png", "text/plain"), 400, "invalid_request", "file")
        self.refused(self.upload(PNG), 503, "file_store_unavailable")  # the test settings have no public store
        self.assertFalse(m.PicMedia.objects.exists())
        self.refused(self.client.post(f"{BASE}media/", {}, secure=True, HTTP_HOST=HQ, HTTP_ORIGIN=STAFF), 400,
                     "invalid_request", "file")

    def test_restricted_upload_goes_to_the_private_store_and_has_no_url(self):
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory, True)
        local_private_store(self, directory)
        got = self.ok(self.upload(PDF, "g.pdf", "application/pdf", restricted="true", name="Guide"), 201)
        row = m.PicMedia.objects.get()
        self.assertEqual((got["restricted"], got["url"], got["kind"]), (True, None, "document"))
        self.assertEqual(got["key"], row.key)  # staff read the key: HQ maps media/{id}/file/ by it
        self.assertTrue(restricted.is_private(row.key))
        self.assertEqual(private_files.read(row.key), PDF)
        self.assertIsNone(self.ok(self.get("media/"))["rows"][0]["url"])
        streamed = self.get(f"media/{got['id']}/file/")
        self.assertEqual((streamed.status_code, streamed.content, streamed["Content-Type"]), (200, PDF, "application/pdf"))
        self.assertIn("no-store", streamed["Cache-Control"])
        # a private key can never be used as an image or resource key
        self.refused(self.api("POST", "categories/", {"code": "x", "slug": "x", "name": "X", "banner_key": row.key}),
                     400, "invalid_request", "banner_key")
        with mock.patch.object(private_files, "available", lambda: False):
            self.refused(self.upload(PDF, "g.pdf", "application/pdf", restricted="true"), 503, "file_store_unavailable")

    def test_a_public_row_streams_for_staff_too_and_non_staff_get_403(self):
        from django.contrib.auth import get_user_model
        from django.test import RequestFactory

        from apps.education import staff_pim
        row = self.ok(self.api("POST", "media/", {"kind": "image", "key": "products/b-200.png", "name": "Canister"}), 201)
        self.assertEqual(row["url"], "https://media.example.test/products/b-200.png")
        with mock.patch("apps.catalog.media._read_public", return_value=(PNG, "image/png")) as read:
            got = self.get(f"media/{row['id']}/file/")
        read.assert_called_once_with("products/b-200.png")
        self.assertEqual((got.status_code, got.content, got["Content-Type"]), (200, PNG, "image/png"))
        self.assertIn("inline", got["Content-Disposition"])
        with mock.patch("apps.catalog.media._read_public", side_effect=OSError):
            self.refused(self.get(f"media/{row['id']}/file/"), 503, "file_unavailable")
        video = self.ok(self.api("POST", "media/", {"kind": "video", "url": "https://iframe.mediadelivery.net/embed/000000/00000000-0000-0000-0000-000000000000", "name": "V"}), 201)
        self.refused(self.get(f"media/{video['id']}/file/"), 404, "not_found")
        self.refused(self.get("media/999/file/"), 404, "not_found")
        self.refused(self.api("POST", f"media/{row['id']}/file/"), 404, "not_found")
        plain = get_user_model().objects.create_user("plain", "p@example.test", "pw", is_staff=False)
        response = staff_pim.handle(RequestFactory().get("/x"), plain, f"media/{row['id']}/file/")
        self.assertEqual(response.status_code, 403)
        self.client.cookies.clear()
        self.refused(self.get(f"media/{row['id']}/file/"), 401, "unauthenticated")

    def test_register_a_key_and_a_video_link(self):
        got = self.ok(self.api("POST", "media/", {"kind": "image", "key": "products/b-200.png", "name": "Canister"}), 201)
        self.assertEqual((got["url"], got["kind"], got["size"]), ("https://media.example.test/products/b-200.png", "image", None))
        self.refused(self.api("POST", "media/", {"kind": "image", "key": "products/b-200.png", "name": "Again"}), 409,
                     "duplicate", "key")
        self.refused(self.api("POST", "media/", {"kind": "image", "key": "https://evil.example/a.png", "name": "x"}), 400,
                     "invalid_request", "key")
        video = self.ok(self.api("POST", "media/", {"kind": "video", "url": "https://iframe.mediadelivery.net/embed/000000/00000000-0000-0000-0000-000000000000", "name": "Intro",
                                                     "alt": "How to mix"}), 201)
        self.assertEqual((video["kind"], video["url"], video["size"], video["alt"]),
                         ("video", "https://iframe.mediadelivery.net/embed/000000/00000000-0000-0000-0000-000000000000", None, "How to mix"))
        self.refused(self.api("POST", "media/", {"kind": "video", "url": "javascript:alert(1)", "name": "x"}), 400,
                     "invalid_request", "url")
        self.refused(self.api("POST", "media/", {"kind": "movie", "name": "x"}), 400, "invalid_request", "kind")
        self.refused(self.api("POST", "media/", {"kind": "video", "url": "https://x.example/v", "name": ""}), 400,
                     "invalid_request", "name")

    def test_list_filters(self):
        self.api("POST", "media/", {"kind": "image", "key": "products/b-200.png", "name": "Canister", "alt": "pack"})
        self.api("POST", "media/", {"kind": "video", "url": "https://iframe.mediadelivery.net/embed/000000/00000000-0000-0000-0000-000000000000", "name": "Intro"})
        self.assertEqual(len(self.ok(self.get("media/"))["rows"]), 2)
        self.assertEqual([r["name"] for r in self.ok(self.get("media/?kind=video"))["rows"]], ["Intro"])
        self.assertEqual([r["name"] for r in self.ok(self.get("media/?q=pack"))["rows"]], ["Canister"])
        self.refused(self.get("media/?kind=x"), 400, "invalid_request", "kind")
        self.refused(self.get("media/999/"), 404, "not_found")
        self.assertEqual(self.ok(self.get("media/"))["next"], None)

    def test_member_images_use_the_media_row_alt(self):
        cat, fam, var = self.tree(published=True)
        product = m.ProductVariant.objects.get().product
        product.image_key = "products/b-200.png"
        product.save()
        self.api("POST", "media/", {"kind": "image", "key": "products/b-200.png", "name": "Pack", "alt": "The Barley canister"})
        self.publish("variants", self.ok(self.api("PATCH", f"variants/{var['id']}/", {"packaging": "x"})))
        got = self.ok(self.get(f"variants/{var['id']}/preview/"))
        self.assertEqual(got["gallery"][0]["alt"], "The Barley canister")
        media_id = m.PicMedia.objects.get(key="products/b-200.png").pk
        # the staff preview names each image's media row and key; the member API does not
        self.assertEqual((got["gallery"][0]["id"], got["gallery"][0]["key"]), (media_id, "products/b-200.png"))
        self.assertEqual(got["gallery"][0]["url"], "https://media.example.test/products/b-200.png")
        self.assertNotIn("id", pic.image("products/b-200.png"))
        self.assertNotIn("key", pic.image("products/b-200.png"))

    def test_preview_images_carry_id_and_key_everywhere(self):
        cat, fam, var = self.tree(published=True)
        self.ok(self.api("PATCH", f"categories/{cat['id']}/", {"banner_key": "b/banner.png"}))
        ing = self.ok(self.api("POST", "ingredients/", {"slug": "b", "name": "Barley", "image_key": "i/b.png"}), 201)
        self.ok(self.api("PATCH", f"families/{fam['id']}/", {"ingredients": [ing["id"]], "content": {
            "about": {"blocks": [{"type": "p", "text": "x"}], "image_key": "a/about.png"},
            "usage": {"steps": [{"title": "Mix", "text": "t", "image_key": "u/step.png"}]}}}))
        self.ok(self.api("POST", "certifications/", {"name": "GMP", "families": [fam["id"]], "logo_key": "c/logo.png"}), 201)
        for key in ("a/about.png", "u/step.png", "i/b.png", "c/logo.png"):
            self.ok(self.api("POST", "media/", {"kind": "image", "key": key, "name": key}), 201)
        got = self.ok(self.get(f"variants/{var['id']}/preview/"))
        ids = dict(m.PicMedia.objects.values_list("key", "pk"))
        for image, key in ((got["about"]["image"], "a/about.png"), (got["usage"]["steps"][0]["image"], "u/step.png"),
                           (got["ingredients"]["cards"][0]["image"], "i/b.png"),
                           (got["quality"]["certifications"][0]["logo"], "c/logo.png")):
            self.assertEqual((image["key"], image["id"]), (key, ids[key]))


class RestrictedUploadTests(PimBase):
    def setUp(self):
        super().setUp()
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory, True)
        local_private_store(self, self.directory)

    def upload(self, row, content=PDF, name="a.pdf", ctype="application/pdf", kind="file"):
        return self.client.post(
            f"{BASE}marketing-resources/{row['id']}/file/", {"file": SimpleUploadedFile(name, content, ctype), "kind": kind},
            secure=True, HTTP_HOST=HQ, HTTP_ORIGIN=STAFF)

    def stored(self):
        return [p for p in Path(self.directory).rglob("*") if p.is_file()]

    def test_upload_stores_a_private_file_and_never_shows_its_key(self):
        res = self.ok(self.api("POST", "marketing-resources/", {"title": "Guide"}), 201)
        got = self.ok(self.upload(res))
        self.assertEqual((got["file_restricted"], got["file_key"], got["size_bytes"], got["status"]),
                         (True, "", len(PDF), "draft"))
        row = m.MarketingResource.objects.get()
        self.assertTrue(restricted.is_private(row.file_key))
        self.assertEqual(private_files.read(row.file_key), PDF)
        self.assertNotIn(row.file_key, json.dumps(got))
        self.assertNotIn(row.file_key, self.get(f"marketing-resources/{res['id']}/").content.decode())
        self.assertNotIn(row.file_key, self.get("marketing-resources/").content.decode())
        preview = self.ok(self.upload(res, PNG, "p.png", "image/png", kind="preview"))
        self.assertEqual((preview["preview_restricted"], preview["file_restricted"]), (True, True))
        self.assertEqual(len(self.stored()), 2)

    def test_upload_is_checked_by_type_and_size(self):
        res = self.ok(self.api("POST", "marketing-resources/", {"title": "Guide"}), 201)
        self.refused(self.upload(res, b"just text", "a.pdf", "application/pdf"), 400, "invalid_request", "file")
        self.refused(self.upload(res, PDF, "a.pdf", "text/plain"), 400, "invalid_request", "file")
        self.refused(self.upload(res, PDF, kind="video"), 400, "invalid_request", "kind")
        with override_settings():
            restricted_max = restricted.MAX_BYTES
            restricted.MAX_BYTES = 10
            try:
                self.refused(self.upload(res), 400, "invalid_request", "file")
            finally:
                restricted.MAX_BYTES = restricted_max
        no_file = self.client.post(f"{BASE}marketing-resources/{res['id']}/file/", {}, secure=True, HTTP_HOST=HQ,
                                   HTTP_ORIGIN=STAFF)
        self.refused(no_file, 400, "invalid_request", "file")
        self.assertEqual(self.stored(), [])

    def test_no_store_is_503_and_a_user_without_staff_cannot_upload(self):
        res = self.ok(self.api("POST", "marketing-resources/", {"title": "Guide"}), 201)
        with mock.patch.object(private_files, "available", lambda: False):
            self.refused(self.upload(res), 503, "file_store_unavailable")
        self.user.is_staff = False
        self.user.save(update_fields=["is_staff"])
        self.refused(self.upload(res), 401, "unauthenticated")  # the gate refuses a user without staff
        self.assertEqual(self.stored(), [])

    def test_a_distributor_only_file_cannot_be_a_public_key(self):
        res = self.ok(self.api("POST", "marketing-resources/", {"title": "Guide"}), 201)
        path = f"marketing-resources/{res['id']}/"
        self.refused(self.api("PATCH", path, {"file_key": "files/a.pdf"}), 400, "restricted_file_required", "file_key")
        self.refused(self.api("PATCH", path, {"preview_key": "files/a.png"}), 400, "restricted_file_required", "preview_key")
        self.refused(self.api("PATCH", path, {"file_key": "pic/resources/" + "a" * 32 + ".pdf"}), 400,
                     "invalid_request", "file_key")
        got = self.ok(self.api("PATCH", path, {"member_visible": True, "file_key": "files/a.pdf"}))
        self.assertEqual((got["file_key"], got["file_restricted"]), ("files/a.pdf", False))
        self.refused(self.api("PATCH", path, {"member_visible": False}), 400, "restricted_file_required", "file_key")

    def test_clearing_a_restricted_file_removes_it_from_the_store(self):
        res = self.ok(self.api("POST", "marketing-resources/", {"title": "Guide"}), 201)
        self.upload(res)
        self.assertEqual(len(self.stored()), 1)
        with self.captureOnCommitCallbacks(execute=True):
            got = self.ok(self.api("PATCH", f"marketing-resources/{res['id']}/", {"file_key": ""}))
        self.assertEqual((got["file_restricted"], self.stored()), (False, []))
        with self.captureOnCommitCallbacks(execute=True):
            self.upload(res)
            self.upload(res)  # replacing removes the old file
        self.assertEqual(len(self.stored()), 1)


@override_settings(**MEDIA)
class GatedFileRouteTests(PicBase):
    """The member-gated route that streams a restricted file (D2)."""

    def setUp(self):
        super().setUp()
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory, True)
        local_private_store(self, self.directory)
        self.fam = self.family(self.category())
        self.variant(self.fam)

    def resource(self, *, visible=False, publish=True, key=None, title="Distributor Guide", **kw):
        key = key or private_files.save(restricted.FOLDER, PDF, "application/pdf")
        row = m.MarketingResource.objects.create(catalog=self.catalog, title=title, file_key=key, member_visible=visible, **kw)
        row.families.add(self.fam)
        if publish:
            self.go(row)
        return row

    def fetch(self, row, part="download", token=None):
        return self.post(f"pic/files/{row.pk}/{part}/", token=token or self.token)

    def test_a_distributor_gets_the_bytes(self):
        row = self.resource()
        self.make_distributor()
        response = self.fetch(row)
        self.assertEqual(response.status_code, 200)
        self.assertEqual((response.content, response["Content-Type"]), (PDF, "application/pdf"))
        self.assertIn("attachment", response["Content-Disposition"])
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")

    def test_a_member_who_is_not_a_distributor_gets_403_and_nothing(self):
        row = self.resource()
        response = self.fetch(row)
        self.assertEqual(response.status_code, 403)
        self.assertNotIn(PDF, response.content)

    def test_signed_out_and_wrong_host_and_missing_are_refused(self):
        row = self.resource()
        self.make_distributor()
        self.assertEqual(self.fetch(row, token="not-a-token").json(), NOT_SIGNED_IN)
        self.assertEqual(self.post(f"pic/files/{row.pk}/download/", token=self.token, host="bens-store.negosyotest.com")
                         .json(), NOT_SIGNED_IN)  # a token of another host is no session here
        self.assertEqual(self.fetch(m.MarketingResource(pk=99999)).status_code, 404)
        self.assertEqual(self.fetch(row, part="other").status_code, 404)

    def test_drafts_edited_rows_and_public_keys_have_no_route(self):
        draft = self.resource(publish=False, title="Draft")
        public = self.resource(key="files/public.pdf", title="Public")
        self.make_distributor()
        self.assertEqual(self.fetch(draft).status_code, 404)
        self.assertEqual(self.fetch(public).status_code, 404)
        live = self.resource(title="Live")
        self.assertEqual(self.fetch(live).status_code, 200)
        editorial.archive(live, self.staff)
        self.assertEqual(self.fetch(live).status_code, 404)

    def test_a_member_visible_file_is_open_to_every_member(self):
        row = self.resource(visible=True, title="Brochure")
        self.assertEqual(self.fetch(row).status_code, 200)
        self.assertEqual(self.fetch(row).content, PDF)

    def test_no_response_carries_a_direct_link_to_a_restricted_file(self):
        row = self.resource(thumb_key="thumbs/t.png", preview_key=private_files.save(restricted.FOLDER, PNG, "image/png"))
        visible = self.resource(visible=True, title="Brochure")
        self.make_distributor()
        key = row.file_key
        marketing = self.post("pic/products/canister/distributor/marketing/", token=self.token)
        items = {i["title"]: i for i in marketing.json()["items"]}
        self.assertEqual(items["Distributor Guide"]["download_url"], f"/member/pic/files/{row.pk}/download/")
        self.assertEqual(items["Distributor Guide"]["preview_url"], f"/member/pic/files/{row.pk}/preview/")
        self.assertEqual(items["Distributor Guide"]["thumb"], "https://media.example.test/thumbs/t.png")
        detail = self.detail()
        downloads = detail.json()["downloads"]
        self.assertEqual([d["title"] for d in downloads], ["Brochure"])
        self.assertEqual(downloads[0]["url"], f"/member/pic/files/{visible.pk}/download/")
        for response in (marketing, detail):
            body = response.content.decode()
            self.assertNotIn(key, body)
            self.assertNotIn(row.preview_key, body)
            self.assertNotIn(FOLDER_MARK, body.replace("/member/pic/files/", ""))
        self.assertEqual(self.fetch(row, "preview").content, PNG)

    def test_public_keys_keep_their_public_urls(self):
        self.resource(key="files/a.pdf", visible=True, title="Sheet")
        self.make_distributor()
        items = self.post("pic/products/canister/distributor/marketing/", token=self.token).json()["items"]
        self.assertEqual(items[0]["download_url"], "https://media.example.test/files/a.pdf")
        self.assertEqual(self.detail().json()["downloads"][0]["url"], "https://media.example.test/files/a.pdf")

    def test_an_unreadable_file_is_503(self):
        row = self.resource()
        self.make_distributor()
        private_files.delete(row.file_key)
        self.assertEqual(self.fetch(row).status_code, 503)


FOLDER_MARK = restricted.FOLDER
EMAIL_UNUSED = EMAIL
pic_unused = pic


class VariantNameTests(PimBase):
    """PRODUCT-NAME-EDITABLE: a variant PATCH may carry `name`, which is the catalog product's."""

    def name_of(self, var):
        return var["product"]["name"]

    def test_validation_and_trim(self):
        _, _, var = self.tree()
        url = f"variants/{var['id']}/"
        for bad in ("", "   ", "x" * 121, 5, None):
            with self.subTest(bad=bad):
                error = self.refused(self.api("PATCH", url, {"name": bad}), 400, "invalid_request", "name")
                self.assertEqual(error["message"], "Use 1 to 120 characters.")
        self.refused(self.api("PATCH", url, {"name": "<b>x</b>"}), 400, "invalid_request", "name")
        got = self.ok(self.api("PATCH", url, {"name": "  New Name  "}))
        self.assertEqual(self.name_of(got), "New Name")
        self.assertEqual(self.ok(self.api("PATCH", url, {"name": "x" * 120}))["product"]["name"], "x" * 120)

    def test_a_new_variant_still_has_no_name(self):
        cat = self.category()
        fam = self.family(cat)
        make_product(code="B-9", name="Product B-9")
        self.refused(self.api("POST", "variants/", {"family": fam["id"], "slug": "z", "sku": "B-9", "name": "X"}),
                     400, "invalid_request", "name")

    def test_rename_bumps_the_revision(self):
        from apps.catalog.models import CatalogProduct, CatalogProductRevision
        _, _, var = self.tree()
        product = CatalogProduct.objects.get(public_id=var["product"]["id"])
        before = product.revision
        self.ok(self.api("PATCH", f"variants/{var['id']}/", {"name": "Renamed"}))
        product.refresh_from_db()
        self.assertEqual((product.name, product.revision), ("Renamed", before + 1))
        # HQ staff has no catalog revision source: no revision row is written for it
        self.assertFalse(CatalogProductRevision.objects.filter(product=product, revision=before + 1).exists())

    def test_same_name_is_not_a_change(self):
        from apps.catalog.models import CatalogProduct
        _, _, var = self.tree(published=True)
        product = CatalogProduct.objects.get(public_id=var["product"]["id"])
        revision = product.revision
        got = self.ok(self.api("PATCH", f"variants/{var['id']}/", {"name": "Product B-200"}))
        product.refresh_from_db()
        self.assertEqual((product.revision, got["status"]), (revision, "published"))

    def test_name_only_save_keeps_a_published_variant_published(self):
        from apps.catalog.models import CatalogProduct
        _, _, var = self.tree(published=True)
        got = self.ok(self.api("PATCH", f"variants/{var['id']}/", {"name": "Fresh Name"}))
        row = m.ProductVariant.objects.get(pk=var["id"])
        self.assertEqual(row.published_data["product"]["name"], "Fresh Name")
        self.assertEqual(CatalogProduct.objects.get(public_id=var["product"]["id"]).name, "Fresh Name")
        self.assertEqual((row.status, got["status"]), ("published", "published"))
        self.assertIsNotNone(row.published_at)
        self.assertEqual(got["product"]["name"], "Fresh Name")

    def test_name_plus_another_change_still_goes_to_draft(self):
        _, _, var = self.tree(published=True)
        got = self.ok(self.api("PATCH", f"variants/{var['id']}/",
                               {"name": "Fresh Name", "overrides": {"tagline": "Own"}}))
        row = m.ProductVariant.objects.get(pk=var["id"])
        self.assertEqual((row.status, got["status"]), ("draft", "draft"))
        self.assertIsNotNone(row.published_at)  # the live page stays live
        self.assertEqual(row.published_data["product"]["name"], "Fresh Name")

    def test_list_label_and_search_show_the_new_name(self):
        _, _, var = self.tree()
        self.ok(self.api("PATCH", f"variants/{var['id']}/", {"name": "Zebra Blend"}))
        rows = self.ok(self.get("variants/?q=Zebra"))["rows"]
        self.assertEqual([r["id"] for r in rows], [var["id"]])
        self.assertIn("Zebra Blend", rows[0]["label"])

    def test_archived_variant_refuses_a_rename(self):
        _, _, var = self.tree()
        self.move("variants", var, "archived")
        self.refused(self.api("PATCH", f"variants/{var['id']}/", {"name": "Late"}), 409, "invalid_transition")


class VariantNamePicTests(PicBase):
    def test_member_pic_pages_show_the_new_name_without_republish(self):
        from apps.education import staff_pim
        from apps.education.staff_kinds import KINDS
        cat = self.category()
        fam = self.family(cat)
        row = self.variant(fam, name="Old Name")
        staff_pim._write(KINDS["variants"], str(row.pk), {"name": "New Name"}, self.staff)
        body = self.detail().json()
        self.assertEqual(body["name"], "New Name")
        self.assertNotIn("Old Name", json.dumps(body))
