"""PIC-PRODUCT-CONTENT (z8uq9mwhme): the 2026-12-20 workbook and the partner content set.

The data files are scanned for copy that may never be loaded, every product must carry a Claims Guide Disclaimer
row, and the committed workbook is loaded over the 2026-12-06 one to show that it updates existing rows
idempotently and that removed links and topics take effect on load."""
import json
from pathlib import Path

from django.test import SimpleTestCase

from apps.catalog.models import CatalogProduct
from apps.education import models as m
from apps.education import pim_workbook
from apps.education.tests.test_pim_workbook import SEED, LoadBase

DATA = Path(__file__).resolve().parents[1] / "data"
OLD = DATA / "pim_workbook_2026-12-06.json"
NEW = DATA / "pim_workbook_2026-12-20.json"
PARTNER_FILES = (DATA / "pic_partner_content_2026-12-20.json", DATA / "pic_partner_brands_2026-12-16.json")

# Copy that may not be on a product page (Coach Ed, 2026-12-20: no Santé shop marketing, no skin-lightening,
# immune-boost, weight-loss, anti-ageing or sexual-function claims).
BANNED = ("glass skin", "heart health", "vitality", "whiten", "lightening", "anti-ageing", "boosts immun",
          "immune-boost", "weight loss", "slimming", "burns fat", "erectile", "sexual")
# Markers of unfinished draft values that must never be loaded, blank or as a placeholder.
DRAFT_MARKERS = ("needs sant", "[pack]", "[ref]", "[sant", "tbd", "placeholder")
SUPPLEMENT_DISCLAIMER = (
    "This is a food supplement and is not intended to diagnose, treat, cure, or prevent any disease. "
    "No approved therapeutic claims. Consult your physician before use if you are pregnant, nursing, or taking medication.")
OWN_DISCLAIMER = {
    "Natureal Toothpaste": ("Use as directed. Do not swallow. Discontinue if irritation develops. "
                            "Ask a dentist about cavity prevention if you use fluoride-free toothpaste."),
    "Moments Sanitary Napkin": "For external, single use. Change regularly. If irritation persists, stop using the product and seek advice.",
    "Moments Anion Night Pads": "For external, single use. Change regularly. If irritation persists, stop using the product and seek advice.",
}
# Pack-directions disclaimer the barley pages already carried on 2026-12-06 (they stay as they are).
BARLEY = ("Santé Barley Powder", "Santé Barley Canister", "Santé Barley Capsules", "Santé Barley Max NZ")


def workbook():
    return json.loads(NEW.read_text(encoding="utf-8"))


def strings(value, path=()):
    """Every string of a JSON document with its path."""
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from strings(item, path + (key,))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from strings(item, path + (index,))


def scanned(document):
    """The strings the banned-copy check reads. Out of scope, on purpose:

    * "Avoid" rows of the Claims Guide and the "Claims to avoid" column of Product Topics. They list what a
      distributor must NOT say, so they name the banned phrases by design.
    * the topic names ("Topic name" of Health Topics and Product Topics, "Linked topics" of Research). "Heart Health" is the name of an existing Health Topic of
      the barley pages (the 2026-12-06 workbook); the copy rule is about product text, and no product gets a new
      topic of that name.
    """
    tabs = document.get("tabs")
    if tabs is None:  # the partner files: everything is read
        yield from strings(document)
        return
    for tab, rows in tabs.items():
        for number, row in enumerate(rows):
            if tab == "Claims Guide" and str(row.get("Type", "")).lower() == "avoid":
                continue
            for column, value in row.items():
                if (tab, column) in (("Product Topics", "Claims to avoid"), ("Product Topics", "Topic name"),
                                     ("Health Topics", "Topic name"), ("Research", "Linked topics")):
                    continue
                yield (tab, number, column), value


class BannedCopyTests(SimpleTestCase):
    def documents(self):
        yield NEW.name, workbook()
        for path in PARTNER_FILES:
            yield path.name, json.loads(path.read_text(encoding="utf-8"))

    def test_no_banned_copy_in_the_workbook_or_the_partner_files(self):
        found = []
        for name, document in self.documents():
            for path, text in scanned(document):
                low = str(text).lower()
                found += [f"{name} {path}: '{phrase}'" for phrase in BANNED if phrase in low]
        self.assertEqual(found, [])

    def test_the_scan_does_read_the_text_and_skips_only_the_avoid_lists(self):
        """Guards the scoping: a banned phrase is caught in normal copy and ignored in the avoid lists."""
        doc = {"tabs": {"Products": [{"_row": 4, "About this product": "A glass skin glow."}],
                        "Claims Guide": [{"_row": 4, "Type": "Avoid", "Claim text": "Treats erectile dysfunction."},
                                         {"_row": 5, "Type": "Recommended", "Claim text": "Supports vitality."}],
                        "Product Topics": [{"_row": 4, "Topic name": "Heart Health", "Claims to avoid": "weight loss",
                                            "Relevance summary": "boosts immunity"}]}}
        texts = [text for _, text in scanned(doc)]
        self.assertIn("A glass skin glow.", texts)
        self.assertIn("Supports vitality.", texts)
        self.assertIn("boosts immunity", texts)
        self.assertNotIn("Treats erectile dysfunction.", texts)
        self.assertNotIn("weight loss", texts)
        self.assertNotIn("Heart Health", texts)

    def test_no_unfinished_draft_value_is_loaded(self):
        found = []
        for name, document in self.documents():
            for path, text in strings(document):
                low = text.lower()
                found += [f"{name} {path}: '{marker}'" for marker in DRAFT_MARKERS if marker in low]
        self.assertEqual(found, [])

    def test_no_blank_text_cell_is_loaded(self):
        blanks = [(tab, row["_row"], column) for tab, rows in workbook()["tabs"].items() for row in rows
                  for column, value in row.items() if isinstance(value, str) and not value.strip()]
        self.assertEqual(blanks, [])


class DisclaimerTests(SimpleTestCase):
    def test_every_santé_product_has_a_claims_guide_disclaimer_row(self):
        document = workbook()["tabs"]
        names = [row["Product name"] for row in document["Products"]]
        self.assertEqual(len(names), 15)
        disclaimers = {}
        for row in document["Claims Guide"]:
            if row["Type"] == "Disclaimer":
                disclaimers.setdefault(row["Product"], []).append(row["Claim text"])
        self.assertEqual(sorted(set(names) - set(disclaimers)), [])
        for name in names:
            self.assertEqual(len(disclaimers[name]), 1, name)
            if name in OWN_DISCLAIMER:
                self.assertEqual(disclaimers[name], [OWN_DISCLAIMER[name]], name)
            elif name not in BARLEY:
                self.assertEqual(disclaimers[name], [SUPPLEMENT_DISCLAIMER], name)

    def test_every_partner_product_has_the_disclaimer_in_the_partner_content_set(self):
        content = json.loads(PARTNER_FILES[0].read_text(encoding="utf-8"))
        brands = json.loads(PARTNER_FILES[1].read_text(encoding="utf-8"))
        self.assertEqual(content["disclaimer"], SUPPLEMENT_DISCLAIMER)
        self.assertEqual(sorted(f["slug"] for f in content["families"]), sorted(f["slug"] for f in brands["families"]))
        for family in content["families"]:
            self.assertEqual(len(family["faqs"]), 2, family["slug"])
            if family["slug"] != "nutri-del-instant-cereal":
                self.assertNotIn("disclaimer", family)
        nutri = next(f for f in content["families"] if f["slug"] == "nutri-del-instant-cereal")
        self.assertIn("breast milk", nutri["precautions"][0])
        # an infant cereal is not a food supplement: its own wording
        self.assertEqual(nutri["disclaimer"], "This is a food product and is not intended to diagnose, treat, cure, "
                                              "or prevent any disease. No approved therapeutic claims.")


class LoadOverTheOldWorkbookTests(LoadBase):
    """The committed 2026-12-20 file on top of the committed 2026-12-06 load, as staging will run it."""

    def setUp(self):
        super().setUp()
        for product in json.loads(SEED.read_text())["products"]:
            if not m.ProductVariant.objects.filter(product__code=product["code"]).exists():
                CatalogProduct.objects.get_or_create(catalog=self.catalog, code=product["code"],
                                                     defaults={"name": product["name"], "srp_centavos": 100,
                                                               "earnings_rate": "0.3500"})
        for order, code in enumerate(("essentials", "beauty"), start=3):
            self.go(m.ProductCategory.objects.create(catalog=self.catalog, code=code, slug=code, name=code.title(),
                                                     order=order))
        self.old = json.loads(OLD.read_text(encoding="utf-8"))
        self.new = workbook()

    def changed(self, load):
        return sum(c["created"] + c["updated"] + c["archived"] for c in load.counts.values())

    def live_links(self, family_name):
        return sorted(m.ProductResearchLink.objects.filter(
            family__name=family_name, status="published").values_list("publication__title", flat=True))

    def test_updates_existing_rows_and_a_second_run_changes_nothing(self):
        first = pim_workbook.run(self.old, apply=True)
        self.assertEqual(first.rejected, {})
        ids = set(m.ProductFamily.objects.values_list("pk", flat=True))
        load = pim_workbook.run(self.new, apply=True)
        self.assertEqual(load.rejected, {}, load.report(dry_run=False))
        self.assertEqual(load.counts["families"]["created"], 0)
        self.assertEqual(m.ProductFamily.objects.count(), 15)  # the same pages, updated in place
        self.assertGreater(load.counts["families"]["updated"], 0)
        self.assertGreater(load.counts["faqs"]["created"], 0)
        again = pim_workbook.run(self.new, apply=True)
        self.assertEqual(self.changed(again), 0, again.report(dry_run=False))
        self.assertEqual(ids, set(m.ProductFamily.objects.values_list("pk", flat=True)))

    def test_dry_run_is_the_default_and_writes_nothing(self):
        pim_workbook.run(self.old, apply=True)
        before = {r.pk: r.updated_at for r in m.ProductFamily.objects.all()}
        load = pim_workbook.run(self.new, apply=False)
        self.assertGreater(self.changed(load), 0)
        self.assertEqual({r.pk: r.updated_at for r in m.ProductFamily.objects.all()}, before)
        self.assertEqual(m.ProductFaq.objects.filter(question="Is this gluten-free?").count(), 0)

    def test_removed_links_and_topics_take_effect_on_load(self):
        pim_workbook.run(self.old, apply=True)
        self.assertIn("Efficacy of Tongkat Ali (Eurycoma longifolia) on erectile function improvement",
                      self.live_links("Boost Coffee"))
        self.assertEqual(len(self.live_links("Fit N' Trim")), 3)
        self.assertTrue(m.ProductTopic.objects.filter(family__name="Fit N' Trim", topic__name="Weight Management",
                                                      status="published").exists())
        load = pim_workbook.run(self.new, apply=True)
        self.assertEqual(load.counts["product-research"]["archived"], 3)
        self.assertEqual(load.counts["product-topics"]["archived"], 1)
        self.assertEqual(self.live_links("Boost Coffee"), ["Scientific Opinion on the safety of caffeine"])
        self.assertEqual(self.live_links("Fit N' Trim"), ["Scientific Opinion on the safety of caffeine"])
        topics = list(m.ProductTopic.objects.filter(family__name="Fit N' Trim", status="published")
                      .values_list("topic__name", flat=True))
        self.assertEqual(topics, ["Caffeine"])
        archived = m.ProductTopic.objects.get(family__name="Fit N' Trim", topic__name="Weight Management")
        self.assertEqual(archived.status, "archived")  # content kept, off the member API
        self.assertFalse(m.ProductFaq.objects.filter(family__name="Fit N' Trim", question__icontains="weight",
                                                     status="published").exists())

    def test_member_pages_carry_no_weight_or_erectile_association_after_the_load(self):
        pim_workbook.run(self.old, apply=True)
        pim_workbook.run(self.new, apply=True)
        for slug, banned in (("fit-n-trim", ("weight", "carnitine")), ("boost-coffee", ("erectile", "sexual"))):
            page = json.dumps(self.detail(slug).json()).lower()
            for phrase in banned:
                # "L-carnitine" stays as an ingredient name on Fit N' Trim; only the research and topic go
                if phrase == "carnitine":
                    continue
                self.assertNotIn(phrase, page, f"{slug}: {phrase}")
        fit = json.dumps(self.detail("fit-n-trim").json()).lower()
        self.assertNotIn("weight management", fit)
        self.assertNotIn("immun", fit)  # no immune wording on a product that had none

    def test_new_pages_carry_the_fixed_disclaimer_and_no_unconfirmed_value(self):
        """The fixed storefront disclaimer is loaded; a value Santé has not confirmed (the Capsules storage line)
        stays empty, not blank."""
        pim_workbook.run(self.old, apply=True)
        pim_workbook.run(self.new, apply=True)
        item = m.DistributorItem.objects.get(family__name="Daily-C", kind="claims")
        self.assertEqual(item.data["disclaimers"], [SUPPLEMENT_DISCLAIMER])
        capsules = m.ProductFamily.objects.get(name="Santé Barley Capsules")
        self.assertNotIn("storage", capsules.content.get("usage", {}))  # the box line is not confirmed: left empty
        daily = m.ProductFamily.objects.get(name="Daily-C")
        self.assertEqual(daily.content["nutrition"]["serving_size"], "1 capsule")
        self.assertEqual([r["label"] for r in daily.content["nutrition"]["rows"]], ["Vitamin C (as sodium ascorbate)"])
