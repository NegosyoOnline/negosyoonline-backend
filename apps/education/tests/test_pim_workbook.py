"""manage.py pim_load_workbook: the Product Information workbook load (dry run, apply, idempotence,
rejections, reverse, samples) and what members and the owner editor then read."""
import json
import shutil
import tempfile
from io import StringIO
from pathlib import Path

from django.core.management import call_command
from django.core.management.base import CommandError

from apps.catalog.models import Catalog, CatalogProduct
from apps.catalog.tests.base import make_product
from apps.education import models as m
from apps.education import pim_workbook
from apps.education.tests.test_owner_pim import OwnerPimCase
from apps.education.tests.test_pic import CAT, PicBase
from apps.operators.models import OperatorAuditEntry

DATA = Path(__file__).resolve().parents[1] / "data" / "pim_workbook_2026-12-06.json"
SEED = Path(__file__).resolve().parents[2] / "catalog" / "seed" / "sante_catalog_2026-11.json"


def document(**tabs):
    """A workbook document; each tab is a list of rows (the sheet row numbers follow from 4)."""
    return {"format": pim_workbook.FORMAT,
            "tabs": {tab: [{"_row": n, **row} for n, row in enumerate(rows, start=4)] for tab, rows in tabs.items()}}


def small(**extra):
    tabs = {
        "Products": [{"Product name": "Alpha Drink", "Category": "drinks", "Tagline": "A tagline",
                      "Short description": "Short text.", "About this product": "One.\n\nTwo.",
                      "Dietary labels": "Vegan, Gluten-free", "Serving size": "1 sachet (5 g)", "Servings per pack": 10,
                      "Recommended use": "Mix it.", "Precautions": "Careful.\nVery careful.",
                      "Keywords": "alpha, drink"}],
        "Variants": [{"SKU": "T-1", "Catalog name": "Alpha Drink 10", "Product": "Alpha Drink",
                      "Variant label": "10 sachets", "Packaging": "Box", "Sachets": 10, "Servings": 10}],
        "Highlights": [{"Product": "Alpha Drink", "Highlight text": "Light", "Icon": "info"}],
        "Nutrition": [{"Product": "Alpha Drink", "Nutrient": "Energy", "Amount": 2.5, "Unit": "kcal"},
                      {"Product": "Alpha Drink", "Nutrient": "Fat", "Amount": 0, "Unit": "g", "% Daily Value": 0}],
        "Ingredients": [{"Ingredient name": "Barley grass", "Role": "Base", "Details": "Para one.\n\nPara two."}],
        "Product Ingredients": [{"Product": "Alpha Drink", "Ingredient name": "Barley grass", "Order": 1}],
        "FAQs": [{"Product": "Alpha Drink", "Question": "Why?", "Answer": "Because.", "FAQ group": "Usage"}],
        "Distributor Talk": [
            {"Product": "Alpha Drink", "Type": "Talking point", "Talking point OR customer question": "Say this."},
            {"Product": "Alpha Drink", "Type": "Customer question", "Talking point OR customer question": "Is it?",
             "Approved response (questions only)": "Yes."}],
        "Claims Guide": [{"Product": "Alpha Drink", "Type": "Recommended", "Claim text": "Supports routine."},
                         {"Product": "Alpha Drink", "Type": "Avoid", "Claim text": "Cures things."}],
        "Health Topics": [{"Topic name": "Gut Health", "Icon": "gut", "Short description": "Gut."}],
        "Product Topics": [{"Product": "Alpha Drink", "Topic name": "Gut Health", "Relevance summary": "Relevant.",
                            "Key nutrients (name: note)": "Fiber: helps\nWater", "What research says": "Small study.",
                            "Research proves THIS product's benefit?": "No", "Claims to avoid": "Treats gut disease.",
                            "Featured": "Yes"}],
        "Research": [{"Title": "A study", "Year": 2020, "Study type": "meta_analysis", "Scope": "general",
                      "Linked products": "Alpha Drink", "Linked topics": "Gut Health"}],
        "Certifications": [{"Certificate name": "FDA reg", "Issued (YYYY-MM-DD)": "2024-05-10",
                            "Expires (YYYY-MM-DD)": "2029-05-10", "Scope": "product",
                            "Linked products": "Alpha Drink"}],
        "Marketing Resources": [{"Title": "Alpha caption", "Type": "Caption", "Caption / copy text": "Hi",
                                 "Visible to members too?": "No", "Linked products": "Alpha Drink"}],
    }
    tabs.update(extra)
    return document(**tabs)


class LoadBase(PicBase):
    def setUp(self):
        super().setUp()
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory, True)
        make_product(code="T-1", name="Alpha Drink 10")
        for order, code in enumerate(("barley", "drinks"), start=1):
            self.go(m.ProductCategory.objects.create(catalog=self.catalog, code=code, slug=code, name=code.title(),
                                                     order=order))

    def write(self, doc, name="wb.json"):
        path = self.directory / name
        path.write_text(json.dumps(doc), encoding="utf-8")
        return str(path)

    def command(self, doc, *flags, expect_error=None):
        out = StringIO()
        if expect_error:
            with self.assertRaises(CommandError) as raised:
                call_command("pim_load_workbook", self.write(doc), *flags, stdout=out)
            self.assertIn(expect_error, str(raised.exception))
        else:
            call_command("pim_load_workbook", self.write(doc), *flags, stdout=out)
        return out.getvalue()

    def apply(self, doc, name="manifest.json", *flags):
        return self.command(doc, "--apply", "--manifest", str(self.directory / name), *flags)

    def counts(self):
        return {model.__name__: model.objects.count() for model in (
            m.ProductFamily, m.ProductVariant, m.Ingredient, m.HealthTopic, m.ResearchPublication, m.ProductTopic,
            m.ProductResearchLink, m.ProductFaq, m.DistributorItem, m.MarketingResource, m.Certification)}


class DryRunAndApplyTests(LoadBase):
    def test_dry_run_writes_nothing_and_reports_counts(self):
        before = self.counts()
        out = self.command(small())
        self.assertIn("DRY RUN", out)
        self.assertIn("rejected rows: 0", out)
        self.assertRegex(out, r"families\s+1\s+0\s+0")
        self.assertEqual(self.counts(), before)
        self.assertFalse(list(self.directory.glob("manifest*")))
        self.assertEqual(OperatorAuditEntry.objects.filter(action="pim_workbook_loaded").count(), 0)

    def test_apply_creates_published_rows_with_no_staff_columns(self):
        out = self.apply(small())
        self.assertIn("APPLIED", out)
        for model in (m.ProductFamily, m.ProductVariant, m.Ingredient, m.HealthTopic, m.ResearchPublication,
                      m.ProductTopic, m.ProductResearchLink, m.ProductFaq, m.DistributorItem, m.MarketingResource,
                      m.Certification):
            row = model.objects.get()
            self.assertEqual(row.status, "published", model)
            self.assertIsNotNone(row.reviewed_at, model)
            self.assertIsNotNone(row.published_at, model)
            self.assertIsNotNone(row.published_data, model)
            self.assertEqual((row.created_by, row.updated_by, row.reviewed_by, row.published_by), (None,) * 4)
        family = m.ProductFamily.objects.get()
        self.assertEqual(family.content["about"]["blocks"],
                         [{"type": "p", "text": "One."}, {"type": "p", "text": "Two."}])
        self.assertEqual(family.content["dietary"], ["Vegan", "Gluten-free"])
        self.assertEqual(family.content["nutrition"]["servings"], "10")
        self.assertEqual([r["amount"] for r in family.content["nutrition"]["rows"]], ["2.5", "0"])
        self.assertEqual(family.content["usage"]["precautions"], ["Careful.", "Very careful."])
        self.assertEqual(family.keywords, ["alpha", "drink"])
        self.assertEqual([link.ingredient.name for link in family.ingredient_links.all()], ["Barley grass"])
        self.assertEqual(m.ProductVariant.objects.get().slug, "alpha-drink-10")
        self.assertEqual(m.ProductVariant.objects.get().sachets, 10)
        self.assertEqual(m.DistributorItem.objects.get().data, {"recommended": ["Supports routine."],
                                                                "avoid": ["Cures things."]})
        topic_link = m.ProductTopic.objects.get()
        self.assertEqual(topic_link.nutrients, [{"name": "Fiber", "note": "helps"}, {"name": "Water"}])
        self.assertEqual(list(topic_link.publications.values_list("title", flat=True)), ["A study"])
        audit = OperatorAuditEntry.objects.get(action="pim_workbook_loaded")
        self.assertEqual(audit.detail["counts"]["families"]["created"], 1)
        manifest = json.loads((self.directory / "manifest.json").read_text())
        self.assertEqual(len(manifest["created"]), sum(self.counts().values()) + 2)  # + the two missing categories

    def test_second_run_is_unchanged_and_writes_nothing(self):
        self.apply(small())
        stamps = {r.pk: r.updated_at for r in m.ProductFamily.objects.all()}
        out = self.apply(small(), "manifest2.json")
        self.assertRegex(out, r"families\s+0\s+0\s+1\s+0\s+0")
        self.assertIn("Nothing to write", out)
        self.assertFalse((self.directory / "manifest2.json").exists())
        self.assertEqual({r.pk: r.updated_at for r in m.ProductFamily.objects.all()}, stamps)
        self.assertEqual(OperatorAuditEntry.objects.filter(action="pim_workbook_loaded").count(), 1)

    def test_member_reads_the_loaded_content(self):
        self.apply(small())
        body = self.detail("alpha-drink-10").json()
        self.assertEqual(body["short_description"], "Short text.")
        self.assertEqual(body["highlights"], ["Light"])
        self.assertEqual(self.post(CAT, token=self.token).json()["total"], 1)

    def test_missing_catalog_is_refused(self):
        Catalog.objects.filter(template_key="sante").update(template_key="gone")
        self.command(small(), expect_error="Santé catalog does not exist")


class RejectionTests(LoadBase):
    def test_bad_row_is_rejected_with_reason_and_blocks_dependants(self):
        doc = small()
        doc["tabs"]["Products"][0]["Tagline"] = "x" * 201
        out = self.command(doc)
        self.assertIn("Products row 4: tagline: Use at most 200 characters.", out)
        self.assertIn("Variants row 4: Product: Depends on Products row 4, which was rejected.", out)
        self.assertIn("Highlights row 4: Depends on Products row 4, which was rejected.", out)
        self.assertIn("Research row 4: Linked products: Depends on Products row 4, which was rejected.", out)
        self.assertIn("FAQs row 4: Product: Depends on Products row 4, which was rejected.", out)
        self.assertRegex(out, r"families\s+0\s+0\s+0\s+0\s+\d+")

    def test_apply_refuses_while_rows_are_rejected_unless_allowed(self):
        doc = small()
        doc["tabs"]["Products"][0]["Tagline"] = "x" * 201
        before = self.counts()
        self.command(doc, "--apply", "--manifest", str(self.directory / "m.json"), expect_error="Nothing was written")
        self.assertEqual(self.counts(), before)
        out = self.apply(doc, "m2.json", "--allow-rejected")
        self.assertIn("APPLIED", out)
        self.assertEqual(m.Ingredient.objects.count(), 1)  # the accepted rows loaded
        self.assertEqual(m.ProductFamily.objects.count(), 0)

    def test_a_refused_section_row_blocks_its_siblings_and_not_the_family(self):
        doc = small()
        doc["tabs"]["Nutrition"][1]["Unit"] = "<b>g</b>"
        out = self.apply(doc, "m.json", "--allow-rejected")
        self.assertIn("Nutrition row 5: ", out)
        self.assertIn("Nutrition row 4: Blocked by Nutrition row 5", out)
        family = m.ProductFamily.objects.get()
        self.assertNotIn("rows", family.content["nutrition"])  # never half a table
        self.assertEqual(family.content["nutrition"]["serving_size"], "1 sachet (5 g)")

    def test_unknown_category_sku_and_media_are_refused_not_guessed(self):
        doc = small()
        doc["tabs"]["Products"][0]["Category"] = "nope"
        doc["tabs"]["Variants"][0]["SKU"] = "NOPE"
        doc["tabs"]["Ingredients"][0]["Image (file name)"] = "x.jpg"
        out = self.command(doc)
        self.assertIn("The category 'nope' does not exist", out)
        self.assertIn("Ingredients row 4: Image (file name): media files are not loaded", out)
        self.assertIn("Product Ingredients row 4: Ingredient name: Depends on Ingredients row 4", out)

    def test_variant_name_mismatch_is_refused(self):
        doc = small()
        doc["tabs"]["Variants"][0]["Catalog name"] = "Something else"
        out = self.command(doc)
        self.assertIn("Variants row 4: Catalog name: The workbook says 'Something else'", out)


class ReverseAndSampleTests(LoadBase):
    def test_reverse_restores_updated_rows_and_deletes_created_ones(self):
        category = m.ProductCategory.objects.get(code="drinks")
        old = self.go(m.ProductFamily.objects.create(catalog=self.catalog, category=category, slug="alpha-drink",
                                                     name="Alpha Drink", tagline="Old tagline", order=7))
        published_before = old.published_data
        self.apply(small(), "m.json")
        old.refresh_from_db()
        self.assertEqual(old.tagline, "A tagline")
        self.assertEqual(old.order, 1)
        self.assertEqual(m.ProductFamily.objects.count(), 1)  # matched by name, not duplicated
        self.assertGreater(m.Ingredient.objects.count() + m.ProductFaq.objects.count(), 0)
        out = StringIO()
        call_command("pim_load_workbook", "--reverse", str(self.directory / "m.json"), stdout=out)
        self.assertIn("Reversed", out.getvalue())
        old.refresh_from_db()
        self.assertEqual((old.tagline, old.order, old.status), ("Old tagline", 7, "published"))
        self.assertEqual(old.published_data, published_before)
        self.assertEqual(old.content, {})
        self.assertFalse(old.ingredient_links.exists())
        after = self.counts()
        self.assertEqual({k: v for k, v in after.items() if v}, {"ProductFamily": 1})
        self.assertEqual(OperatorAuditEntry.objects.filter(action="pim_workbook_reversed").count(), 1)

    def test_leftover_children_of_a_family_are_archived_and_restored_by_reverse(self):
        self.apply(small(), "m1.json")
        family = m.ProductFamily.objects.get()
        stale = self.go(m.ProductFaq.objects.create(family=family, question="Old question?", order=9))
        sample = m.ProductFaq.objects.create(family=family, question="Sample?", is_sample=True)
        out = self.apply(small(), "m2.json")
        self.assertRegex(out, r"faqs\s+0\s+0\s+1\s+1")
        stale.refresh_from_db()
        sample.refresh_from_db()
        self.assertEqual((stale.status, sample.status), ("archived", "draft"))
        call_command("pim_load_workbook", "--reverse", str(self.directory / "m2.json"), stdout=StringIO())
        stale.refresh_from_db()
        self.assertEqual(stale.status, "published")
        self.assertIsNotNone(stale.published_data)

    def test_sample_rows_are_never_touched_or_reused(self):
        sample = m.Ingredient.objects.create(catalog=self.catalog, slug="sample-barley", name="Barley grass",
                                             short="sample text", is_sample=True)
        out = self.apply(small())
        sample.refresh_from_db()
        self.assertEqual((sample.short, sample.status, sample.is_sample), ("sample text", "draft", True))
        self.assertEqual(m.Ingredient.objects.filter(is_sample=False).count(), 1)
        self.assertIn(f"has the same name as sample row id {sample.pk}", out)

    def test_a_sample_variant_on_the_same_sku_is_refused(self):
        category = m.ProductCategory.objects.get(code="drinks")
        family = m.ProductFamily.objects.create(catalog=self.catalog, category=category, slug="s", name="S",
                                                is_sample=True)
        m.ProductVariant.objects.create(catalog=self.catalog, family=family, slug="s",
                                        product=CatalogProduct.objects.get(code="T-1"), is_sample=True)
        out = self.command(small())
        self.assertIn("Variants row 4: SKU: The shop product already has a sample variant", out)


class OwnerEditorTests(OwnerPimCase):
    def test_owner_editor_shows_the_loaded_content(self):
        make_product(code="T-1", name="Alpha Drink 10")
        category = self.ok(self.api("POST", "categories/", {"code": "drinks", "slug": "drinks", "name": "Drinks"}), 201)
        self.publish("categories", category)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "wb.json"
            path.write_text(json.dumps(small()), encoding="utf-8")
            call_command("pim_load_workbook", str(path), "--apply", "--manifest", str(Path(directory) / "m.json"),
                         stdout=StringIO())
        rows = self.ok(self.api("GET", "families/"))["rows"]
        self.assertEqual([r["label"] for r in rows], ["Alpha Drink"])
        self.assertEqual((rows[0]["status"], rows[0]["live"], rows[0]["created_by"]), ("published", True, None))
        one = self.ok(self.api("GET", f"families/{rows[0]['id']}/"))
        self.assertEqual(one["content"]["highlights"][0]["text"], "Light")
        variants = self.ok(self.api("GET", "variants/"))["rows"]
        self.assertEqual([r["label"] for r in variants], ["Alpha Drink 10 (10 sachets)"])
        self.assertEqual(self.ok(self.api("GET", "faqs/"))["rows"][0]["label"], "Why?")
        editor_edit = self.ok(self.api("PATCH", f"families/{rows[0]['id']}/", {"tagline": "Edited"}))
        self.assertEqual(editor_edit["status"], "draft")  # the editor keeps working on loaded rows


class CommittedWorkbookTests(LoadBase):
    def test_committed_workbook_loads_clean_against_the_seeded_catalog(self):
        """The reviewed JSON, against a catalog of the 18 seed SKUs and the four categories."""
        for product in json.loads(SEED.read_text())["products"]:
            if not m.ProductVariant.objects.filter(product__code=product["code"]).exists():
                CatalogProduct.objects.get_or_create(catalog=self.catalog, code=product["code"],
                                                     defaults={"name": product["name"], "srp_centavos": 100,
                                                               "earnings_rate": "0.3500"})
        for order, code in enumerate(("essentials", "beauty"), start=3):
            self.go(m.ProductCategory.objects.create(catalog=self.catalog, code=code, slug=code, name=code.title(),
                                                     order=order))
        document_ = json.loads(DATA.read_text(encoding="utf-8"))
        self.assertEqual(len(document_["tabs"]["Products"]), 15)
        load = pim_workbook.run(document_, apply=True)
        self.assertEqual(load.rejected, {}, load.report(dry_run=False))
        self.assertEqual(load.counts["families"]["created"], 15)
        self.assertEqual(load.counts["variants"]["created"], 18)
        again = pim_workbook.run(document_, apply=True)
        self.assertEqual(sum(c["created"] + c["updated"] for c in again.counts.values()), 0)
