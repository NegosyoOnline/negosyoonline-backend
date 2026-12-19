"""PIC-INFO-ONLY (2026-12-16): variants with no catalog product, the Santé / Partner brands tabs,
the shop link, and the staff editor for them. Existing product-linked output is covered by the
older tests and must not change."""
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError

from apps.catalog.models import Catalog
from apps.catalog.tests.base import make_product
from apps.education import editorial, order_link, pic
from apps.education import models as m
from apps.education.tests.test_pic import CAT, PicBase
from apps.education.tests.test_staff_pim import PimBase

SHOP = "https://partner.mysante.com/shop/premium/product/storefront-"


class ShopUrlTests(PicBase):
    def test_builder(self):
        self.assertEqual(order_link.shop_url("SPHO06001"), SHOP + "spho06001")
        self.assertEqual(order_link.shop_url("sphb02001"), SHOP + "sphb02001")
        self.assertEqual(order_link.shop_url("SPHV15008"), SHOP + "sphv15008")  # the override value
        for empty in ("", "  ", None, 5):
            self.assertIsNone(order_link.shop_url(empty))
        self.assertNotIn("?", order_link.shop_url("SPHO06001"))


class InfoOnlyBase(PicBase):
    def setUp(self):
        super().setUp()
        self.sante = self.category("santebarley")
        self.partner = self.category("partner-beauty", name="Beauty", tab="partner")
        self.drinks = self.category("partner-drinks", name="Drinks", tab="partner")
        sfam = self.family(self.sante, slug="barley")
        self.linked = self.variant(sfam, code="B-200", slug="canister")
        pfam = self.family(self.partner, slug="gluta", name="Gluta-White 500")
        self.info = self.go(m.ProductVariant.objects.create(
            catalog=self.catalog, family=pfam, slug="gluta-white-500", sku="SPHO06001", packaging="500 mg x 30 caps",
            image_key="pic/gluta.jpg"))
        dfam = self.family(self.sante, slug="daily-c-plus", name="Daily-C Plus")
        self.plus = self.go(m.ProductVariant.objects.create(
            catalog=self.catalog, family=dfam, slug="daily-c-plus", sku="", packaging="500 mg/10 mg x 100 capsules",
            overrides={"set": {"shop_sku": "SPHV15008"}, "hidden": []}))

    def cards(self, **kw):
        return self.post(CAT, token=self.token, **kw).json()


class MemberCatalogTests(InfoOnlyBase):
    def test_default_is_the_sante_tab_and_the_response_adds_tab_and_tabs(self):
        got = self.cards()
        self.assertEqual((got["tab"], got["tabs"]), ("sante", {"sante": 2, "partner": 1}))
        self.assertEqual(sorted(p["slug"] for p in got["products"]), ["canister", "daily-c-plus"])
        self.assertEqual([c["slug"] for c in got["categories"]], ["all", "santebarley"])
        self.assertEqual(got["categories"][0]["count"], 2)
        self.assertEqual(got["selected"], "all")

    def test_partner_tab_covers_only_its_own_categories_banner_search_and_sort(self):
        got = self.cards(tab="partner")
        self.assertEqual((got["tab"], got["total"], got["tabs"]), ("partner", 1, {"sante": 2, "partner": 1}))
        self.assertEqual([c["slug"] for c in got["categories"]], ["all", "partner-beauty"])
        self.assertEqual(got["products"][0]["slug"], "gluta-white-500")
        self.assertEqual(self.cards(tab="partner", q="gluta")["total"], 1)
        self.assertEqual(self.cards(tab="partner", q="barley")["total"], 0)  # a Santé product is not searched here
        self.assertEqual(self.cards(tab="partner", q="gluta")["tabs"], {"sante": 2, "partner": 1})  # before filters
        self.assertEqual(self.cards(tab="partner", sort="name_desc")["total"], 1)
        banner = self.cards(tab="partner", category="partner-beauty")
        self.assertEqual(banner["banner"]["title"], "Beauty")
        self.assertEqual(self.post(CAT, token=self.token, tab="partner", category="santebarley").status_code, 404)

    def test_unknown_tab_is_invalid_like_an_unknown_sort(self):
        response = self.post(CAT, token=self.token, tab="bogus")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "invalid_request")
        self.assertEqual(self.cards(tab="")["tab"], "sante")

    def test_card_flags_and_shop_urls(self):
        cards = {p["slug"]: p for p in self.cards()["products"] + self.cards(tab="partner")["products"]}
        self.assertEqual((cards["canister"]["partner_brand"], cards["canister"]["info_only"],
                          cards["canister"]["shop_url"]), (False, False, SHOP + "b-200"))
        self.assertEqual((cards["gluta-white-500"]["partner_brand"], cards["gluta-white-500"]["info_only"],
                          cards["gluta-white-500"]["shop_url"]), (True, True, SHOP + "spho06001"))
        plus = cards["daily-c-plus"]  # sku blank: the shop_sku override names the page
        self.assertEqual((plus["partner_brand"], plus["info_only"], plus["shop_url"]), (False, True, SHOP + "sphv15008"))
        self.assertEqual(cards["gluta-white-500"]["image"]["url"], "https://media.example.test/pic/gluta.jpg")
        self.assertIsNone(plus["image"])
        for key in ("price", "stock", "srp_centavos"):
            self.assertNotIn(key, cards["gluta-white-500"])

    def test_no_code_no_link(self):
        self.plus.overrides = {}
        self.plus.save()
        self.go(self.plus)
        card = next(p for p in self.cards()["products"] if p["slug"] == "daily-c-plus")
        self.assertIsNone(card["shop_url"])

    def test_inactive_product_is_hidden_but_info_only_stays(self):
        self.linked.product.is_active = False
        self.linked.product.save()
        self.assertEqual([p["slug"] for p in self.cards()["products"]], ["daily-c-plus"])
        self.assertEqual(self.detail("canister").status_code, 404)
        self.assertEqual(self.detail("gluta-white-500").status_code, 200)

    def test_detail_of_an_info_only_variant(self):
        got = self.detail("gluta-white-500").json()
        self.assertEqual((got["partner_brand"], got["info_only"], got["shop_url"]), (True, True, SHOP + "spho06001"))
        self.assertEqual((got["name"], got["packaging"], got["store_articles"]), ("Gluta-White 500", "500 mg x 30 caps", []))
        self.assertEqual(got["gallery"], [{"url": "https://media.example.test/pic/gluta.jpg", "alt": "Gluta-White 500",
                                           "kind": "primary"}])
        self.assertEqual(got["related"], [])
        for key in ("price", "stock"):
            self.assertNotIn(key, got)
        linked = self.detail("canister").json()
        self.assertEqual((linked["partner_brand"], linked["info_only"], linked["shop_url"]), (False, False, SHOP + "b-200"))
        self.assertEqual(self.detail("daily-c-plus").json()["shop_url"], SHOP + "sphv15008")

    def test_related_and_group_work_with_an_info_only_member(self):
        pfam = self.info.family
        second = self.go(m.ProductVariant.objects.create(
            catalog=self.catalog, family=pfam, slug="gluta-100", sku="SPHO06002", variant_label="100", order=2))
        got = self.detail("gluta-white-500").json()
        self.assertEqual([r["slug"] for r in got["related"]], ["gluta-100"])
        group = m.ProductDisplayGroup.objects.create(
            catalog=self.catalog, category=self.partner, slug="g", title="Gluta",
            option_groups=[{"key": "p", "label": "Pack", "values": [{"key": "a", "label": "A"}, {"key": "b", "label": "B"}]}])
        for i, (v, o) in enumerate(((self.info, "a"), (second, "b")), start=1):
            m.ProductDisplayGroupItem.objects.create(group=group, variant=v, order=i, options={"p": o})
        group.default_variant = self.info
        group.save()
        self.go(group)
        card = self.cards(tab="partner")["products"][0]
        self.assertEqual((card["group"]["count"], card["info_only"], card["partner_brand"], card["shop_url"]),
                         (2, True, True, SHOP + "spho06001"))
        self.assertEqual(self.detail("gluta-100").json()["group"]["slug"], "g")


class SnapshotTests(InfoOnlyBase):
    def test_snapshot_carries_the_new_fields_and_leaves_product_variants_alone(self):
        snap = self.info.published_data
        self.assertEqual((snap["sku"], snap["image_key"]), ("SPHO06001", "pic/gluta.jpg"))
        self.assertEqual(snap["product"], {"id": None, "name": "Gluta-White 500", "short_description": "",
                                           "image_keys": ["pic/gluta.jpg"]})
        self.assertNotIn("sku", self.linked.published_data)
        self.assertEqual(self.partner.published_data["tab"], "partner")
        self.assertEqual(self.sante.published_data["tab"], "sante")

    def test_publish_check_allows_no_product(self):
        fresh = m.ProductVariant.objects.create(catalog=self.catalog, family=self.info.family, slug="x", sku="XYZ1")
        self.assertEqual(self.go(fresh).status, "published")


class InfoOnlyEditorTests(PimBase):
    def info(self, fam, **kw):
        body = {"family": fam["id"], "slug": "gluta", "sku": "spho06001", "info_only": True, **kw}
        return self.api("POST", "variants/", body)

    def setUp(self):
        super().setUp()
        self.cat = self.category()
        self.fam = self.family(self.cat)

    def test_create_edit_read_publish_and_preview(self):
        row = self.ok(self.info(self.fam, image_key="pic/gluta.jpg", packaging="30 caps"), 201)
        self.assertEqual((row["sku"], row["info_only"], row["product"], row["image_key"], row["label"]),
                         ("SPHO06001", True, None, "pic/gluta.jpg", "Barley Stevia"))
        self.assertEqual(self.ok(self.get(f"variants/{row['id']}/"))["sku"], "SPHO06001")
        row = self.ok(self.api("PATCH", f"variants/{row['id']}/", {"overrides": {"shop_sku": "sphv15008"}}))
        self.assertEqual(row["overrides"]["shop_sku"], "SPHV15008")
        self.assertEqual(row["fields"]["shop_sku"]["value"], "SPHV15008")
        row = self.ok(self.api("PATCH", f"variants/{row['id']}/", {"sku": "SPHO06009", "image_key": ""}))
        self.assertEqual((row["sku"], row["image_key"]), ("SPHO06009", ""))
        self.assertEqual(len(self.ok(self.get("variants/"))["rows"]), 1)
        preview = self.ok(self.get(f"variants/{row['id']}/preview/"))
        self.assertEqual((preview["info_only"], preview["shop_url"], preview["name"]),
                         (True, SHOP + "sphv15008", "Barley Stevia"))
        for kind, r in (("categories", self.cat), ("families", self.fam)):
            self.publish(kind, r)
        pub = self.publish("variants", row)
        self.assertEqual(pub["status"], "published")
        self.assertEqual(m.ProductVariant.objects.get(pk=row["id"]).published_data["sku"], "SPHO06009")

    def test_sku_rules(self):
        self.refused(self.info(self.fam, sku="ab"), 400, "invalid_request", "sku")
        self.refused(self.info(self.fam, sku="has space"), 400, "invalid_request", "sku")
        self.ok(self.info(self.fam), 201)
        self.refused(self.info(self.fam, slug="other"), 409, "sku_taken", "sku")
        make_product(code="SHOP-1", name="Shop one")
        self.refused(self.info(self.fam, slug="o2", sku="SHOP-1"), 400, "invalid_request", "sku")  # a catalog code
        self.refused(self.api("POST", "variants/", {"family": self.fam["id"], "slug": "o3", "sku": "NOPE1234"}),
                     400, "invalid_request", "sku")  # without info_only, an unknown SKU is still refused
        blank = self.ok(self.info(self.fam, slug="plus", sku="", overrides={"shop_sku": "SPHV15008"}), 201)
        self.assertEqual(blank["sku"], "")
        self.refused(self.info(self.fam, slug="o4", sku="ZZZ9", overrides={"shop_sku": "x"}), 400, "invalid_request")

    def test_photo_only_for_info_only_and_name_is_the_familys(self):
        linked = self.variant(self.fam)
        self.refused(self.api("PATCH", f"variants/{linked['id']}/", {"image_key": "pic/a.jpg"}), 400,
                     "invalid_request", "image_key")
        self.refused(self.info(self.fam, slug="b", sku="BBB1", image_key="https://x.test/a.jpg"), 400, "invalid_request",
                     "image_key")
        row = self.ok(self.info(self.fam, slug="c", sku="CCC1"), 201)
        self.refused(self.api("PATCH", f"variants/{row['id']}/", {"name": "New"}), 400, "invalid_request", "name")
        self.refused(self.api("PATCH", f"variants/{linked['id']}/", {"info_only": True}), 409, "field_locked")
        self.assertEqual(self.ok(self.get(f"variants/{linked['id']}/"))["info_only"], False)

    def test_duplicate_of_an_info_only_variant_is_info_only_without_the_shop_override(self):
        row = self.ok(self.info(self.fam, overrides={"shop_sku": "SPHV15008"}), 201)
        copy = self.ok(self.api("POST", f"variants/{row['id']}/duplicate/", {"slug": "copy", "sku": "COPY1"}), 201)
        self.assertEqual((copy["info_only"], copy["sku"]), (True, "COPY1"))
        self.assertNotIn("shop_sku", copy["overrides"])

    def test_category_tab(self):
        cat = self.category("partner-drinks", tab="partner")
        self.assertEqual(cat["tab"], "partner")
        self.assertEqual(self.cat["tab"], "sante")
        self.assertEqual(self.ok(self.api("PATCH", f"categories/{cat['id']}/", {"tab": "sante"}))["tab"], "sante")
        self.refused(self.api("PATCH", f"categories/{cat['id']}/", {"tab": "x"}), 400, "invalid_request", "tab")

    def test_group_members_list_and_rename_survive_an_info_only_member(self):
        row = self.ok(self.info(self.fam), 201)
        group = self.ok(self.api("POST", "groups/", {
            "category": self.cat["id"], "slug": "g", "title": "G",
            "option_groups": [{"key": "p", "label": "P", "values": [{"key": "a", "label": "A"}]}],
            "items": [{"variant_id": row["id"], "options": {"p": "a"}}]}), 201)
        self.assertEqual(group["items"][0]["sku"], "SPHO06001")
        self.assertEqual(group["items"][0]["name"], "Barley Stevia")
        self.assertEqual(self.ok(self.get(f"groups/{group['id']}/"))["items"][0]["sku"], "SPHO06001")


STEVIA_CONTENT = {
    "about": {"blocks": [{"type": "p", "text": "Each sachet contains 3 g of mix. Both catalog SKUs are the with-stevia "
                                              "variant. The box size controls the number of portions."}]},
    "full_list": "Organic Barley (Hordeum vulgare) Grass Powder with Stevia (Stevia rebaudiana)",
    "quick_facts": [{"label": "Sweetener", "value": "Stevia", "icon": "info", "enabled": True},
                    {"label": "Pack options", "value": "10 or 30 x 3 g sachets", "icon": "info", "enabled": True}],
    "talking_points": [{"text": "A stevia-sweetened young barley grass powder in 10- and 30-sachet boxes.", "enabled": True}],
    "customer_questions": [{"question": "Do the 10- and 30-sachet boxes differ?", "enabled": True,
                            "response": "Both listed versions are with stevia and use 3 g sachets. They differ in the number of sachets."}],
    "seo": {"title": "Barley | Santé", "description": "A stevia-sweetened young barley grass powder in 10- and 30-sachet boxes."},
}


class LoaderBase(PimBase):
    """The pic_load_partner_brands command, on a small Santé tree (Daily-C family and a barley sachet)."""

    def setUp(self):
        super().setUp()
        go = lambda row: editorial.publish_now(row, self.user)  # noqa: E731
        cat = go(m.ProductCategory.objects.create(catalog=self.catalog, code="drinks", slug="drinks", name="Drinks"))
        self.daily = {"category_id": cat.pk}
        go(m.ProductFamily.objects.create(catalog=self.catalog, category=cat, slug="daily-c", name="Daily-C"))
        sachet_cat = go(m.ProductCategory.objects.create(catalog=self.catalog, code="barley", slug="barley", name="Barley"))
        sfam = {"id": go(m.ProductFamily.objects.create(
            catalog=self.catalog, category=sachet_cat, slug="powder", name="Powder",
            short_description="A stevia-sweetened young barley grass powder in 10- and 30-sachet boxes.",
            content=dict(STEVIA_CONTENT))).pk}
        stevia = m.Ingredient.objects.create(catalog=self.catalog, slug="stevia", name="Stevia")
        editorial.publish_now(stevia, self.user)
        family = m.ProductFamily.objects.get(pk=sfam["id"])
        m.FamilyIngredient.objects.create(family=family, ingredient=stevia)
        go(family)  # published again: its snapshot now lists Stevia
        self.plain = {}
        for code, n in (("SPHN01002", 10), ("SPHN01004", 30)):
            product = make_product(code=code, name=f"Plain {n}")
            row = m.ProductVariant.objects.create(
                catalog=self.catalog, family_id=sfam["id"], product=product, slug=f"plain-{n}", servings=67, sachets=n,
                overrides={"set": {"nutrition": {"serving_size": "3 g", "servings": "67", "rows": []}}, "hidden": []})
            self.plain[code] = editorial.publish_now(row, self.user)

    def load(self, *args):
        out = StringIO()
        call_command("pic_load_partner_brands", *args, stdout=out)
        return out.getvalue()

    def counts(self):
        return (m.ProductCategory.objects.count(), m.ProductFamily.objects.count(), m.ProductVariant.objects.count())

    def production_sachets(self, plain_image=None):
        """The production shape of the Santé Barley Sachets card: ONE family, the display group "Santé Barley
        Sachets" (pack x sweetener) and its 4 variants (10/30 x with Stevia / No Added Sweetener). The plain
        variants are the setUp ones (SPHN01002 / SPHN01004); `plain_image` = {code: catalog photo key}."""
        go = lambda row: editorial.publish_now(row, self.user)  # noqa: E731
        family = self.plain["SPHN01002"].family
        for code, image in (plain_image or {}).items():
            make = m.ProductVariant.objects.get(product__code=code).product
            make.image_key = image
            make.save()
            go(m.ProductVariant.objects.get(product__code=code))
        rows = {}
        for code, n in (("SPHN01001", 10), ("SPHN01003", 30)):
            product = make_product(code=code, name=f"With stevia {n}")
            rows[code] = go(m.ProductVariant.objects.create(
                catalog=self.catalog, family=family, product=product, slug=f"with-stevia-{n}", servings=n, sachets=n))
        for code in ("SPHN01002", "SPHN01004"):
            rows[code] = m.ProductVariant.objects.get(product__code=code)
        spec = (("SPHN01001", "10", "stevia"), ("SPHN01002", "10", "plain"),
                ("SPHN01003", "30", "stevia"), ("SPHN01004", "30", "plain"))
        group = m.ProductDisplayGroup.objects.create(
            catalog=self.catalog, category=family.category, slug="sante-barley-sachets", title="Santé Barley Sachets",
            default_variant=rows["SPHN01001"],
            option_groups=[{"key": "pack", "label": "Pack", "values": [{"key": "10", "label": "10 sachets"}, {"key": "30", "label": "30 sachets"}]},
                           {"key": "sweetener", "label": "Sweetener", "values": [{"key": "stevia", "label": "With Stevia"}, {"key": "plain", "label": "No Added Sweetener"}]}])
        for i, (code, pack, sweet) in enumerate(spec, start=1):
            m.ProductDisplayGroupItem.objects.create(group=group, variant=rows[code], options={"pack": pack, "sweetener": sweet}, order=i)
        go(group)
        return group



class LoaderTests(LoaderBase):
    def test_dry_run_writes_nothing_apply_is_idempotent_and_audited(self):
        before = self.counts()
        text = self.load()
        self.assertIn("Dry run, would write: 65 created, 13 updated.", text)
        self.assertEqual(self.counts(), before)
        self.assertIn("Santé category Drinks (code drinks) used", text)
        first = self.load("--apply")
        self.assertIn("Wrote: 65 created, 13 updated.", first)
        self.assertEqual(self.counts(), (before[0] + 4, before[1] + 11, before[2] + 16))
        again = self.load("--apply")
        self.assertIn("Wrote: 0 created, 0 updated.", again)
        from apps.operators.models import OperatorAuditEntry

        self.assertEqual(OperatorAuditEntry.objects.filter(action="pic_partner_brands_loaded").count(), 1)

    def test_loaded_content(self):
        self.load("--apply")
        tabs = dict(m.ProductCategory.objects.filter(slug__startswith="partner-").values_list("slug", "tab"))
        self.assertEqual(tabs, {"partner-beauty": "partner", "partner-wellness": "partner",
                                "partner-baby-food": "partner", "partner-drinks": "partner"})
        self.assertFalse(m.ProductCategory.objects.filter(name__icontains="specialty").exists())
        self.assertEqual(m.ProductFamily.objects.get(slug="choco-barley").category.code, "drinks")
        group = m.ProductDisplayGroup.objects.get(slug="nutri-del-instant-cereal")
        self.assertEqual((group.category.slug, group.items.count(), group.default_variant.sku),
                         ("partner-baby-food", 6, "SPHO05007"))
        self.assertEqual(group.option_groups[0]["label"], "Flavour")
        self.assertEqual(group.option_groups[0]["values"][0], {"key": "apple-banana-carrots", "label": "Apple, Banana & Carrots"})
        self.assertEqual(group.status, "published")
        self.assertEqual(m.ProductVariant.objects.get(sku="SPHO06001").packaging, "L-Glutathione 500 mg, 30 caps")
        self.assertEqual(m.ProductVariant.objects.get(sku="SPHO07001").packaging, "Moringa + mangosteen, 400 mg x 60 caps")
        self.assertEqual(m.ProductVariant.objects.get(sku="SPHB02001").packaging, "15 g x 10 sachets")
        self.assertTrue(all(len(p) <= 80 for p in m.ProductVariant.objects.values_list("packaging", flat=True)))
        nutri = m.ProductFamily.objects.get(slug="nutri-del-instant-cereal")
        self.assertEqual(nutri.variants.count(), 6)
        self.assertEqual(nutri.short_description, "Rice-based infant cereal, made in the Philippines. HALAL certified, "
                                                  "FDA registered. No added sugar or salt, no artificial colors or preservatives.")
        plus = m.ProductVariant.objects.get(slug="daily-c-plus")
        self.assertEqual((plus.sku, plus.product, plus.overrides["set"]["shop_sku"], plus.family.category_id),
                         ("", None, "SPHV15008", self.daily["category_id"]))
        self.assertNotEqual(plus.family_id, m.ProductFamily.objects.get(slug="daily-c").pk)
        names = " ".join(m.ProductFamily.objects.values_list("name", flat=True)).lower()
        self.assertNotIn("olifera", names + " oleifera")
        self.assertEqual(m.ProductFamily.objects.get(slug="salvicare").name, "Salvicare")
        for n, code in ((10, "SPHN01002"), (30, "SPHN01004")):
            row = m.ProductVariant.objects.get(product__code=code)
            self.assertEqual(row.servings, n)
            self.assertEqual(row.published_data["overrides"]["set"]["hidden_ingredients"], ["stevia"])
            self.assertEqual(row.published_data["overrides"]["set"]["nutrition"]["servings"], str(n))

    def test_partner_content_set_is_filled_by_the_editor_rules_and_stays_info_only(self):
        """PIC-PRODUCT-CONTENT: short description by ingredient names, a precaution paragraph, two FAQs and the
        Claims Guide Disclaimer row for every partner family; the Nutri-del precaution is the WHO-backed line.
        Nothing becomes a catalog product, so nothing reaches the store, quote or order."""
        import json

        from apps.catalog.models import CatalogProduct
        from apps.education.management.commands.pic_load_partner_brands import DEFAULT_CONTENT

        spec = json.loads(DEFAULT_CONTENT.read_text(encoding="utf-8"))
        products_before = CatalogProduct.objects.count()
        self.load("--apply")
        self.assertEqual(CatalogProduct.objects.count(), products_before)
        self.assertFalse(m.ProductVariant.objects.filter(slug="gluta-white-500", product__isnull=False).exists())
        for entry in spec["families"]:
            fam = m.ProductFamily.objects.get(slug=entry["slug"])
            self.assertEqual(fam.status, "published")
            self.assertEqual(fam.faqs.filter(status="published").count(), 2)
            claims = fam.distributor_items.get(kind="claims")
            self.assertEqual(claims.data, {"disclaimers": [entry.get("disclaimer") or spec["disclaimer"]]})
            self.assertTrue(claims.published_data["data"]["disclaimers"])
            self.assertTrue(all(v.product_id is None for v in fam.variants.all()))
        gluta = m.ProductFamily.objects.get(slug="gluta-white-500")
        self.assertEqual(gluta.short_description, "L-glutathione 500 mg, 30 capsules.")
        self.assertEqual(gluta.content["usage"]["precautions"], spec["precautions"])
        nutri = m.ProductFamily.objects.get(slug="nutri-del-instant-cereal")
        self.assertEqual(nutri.content["usage"]["precautions"][0],
                         "Complementary food, given in addition to breast milk. Follow your paediatrician's advice on when to start.")
        self.assertTrue(nutri.short_description.startswith("Rice-based infant cereal"))  # the existing text stays
        text = " ".join(m.ProductFamily.objects.exclude(slug__in=("powder", "daily-c")).values_list("short_description", flat=True)).lower()
        for banned in ("whiten", "lightening", "immune", "skin"):
            self.assertNotIn(banned, text)
        # what members read is the published snapshot, which carries the new text
        self.assertEqual(gluta.published_data["short_description"], "L-glutathione 500 mg, 30 capsules.")
        self.assertEqual(gluta.published_data["content"]["usage"]["precautions"], spec["precautions"])

    def test_partner_content_never_overwrites_staff_text_and_is_idempotent(self):
        self.load("--apply")
        fam = m.ProductFamily.objects.get(slug="gluta-white-500")
        fam.short_description = "Staff text."
        fam.content = {"usage": {"precautions": ["Staff precaution."]}}
        fam.save()
        editorial.publish_now(fam, self.user)
        faq = fam.faqs.get(question__startswith="What is in")
        faq.answer_blocks = [{"type": "p", "text": "Staff answer."}]
        faq.save()
        editorial.publish_now(faq, self.user)
        text = self.load("--apply")
        self.assertIn("Wrote: 0 created, 0 updated.", text)
        self.assertIn("staff text kept: short description, precautions", text)
        fam.refresh_from_db()
        faq.refresh_from_db()
        self.assertEqual((fam.short_description, fam.content["usage"]["precautions"]), ("Staff text.", ["Staff precaution."]))
        self.assertEqual(faq.answer_blocks[0]["text"], "Staff answer.")

    def test_no_content_file_loads_the_brands_only(self):
        text = self.load("--apply", "--content-file", "")
        self.assertIn("Wrote: 32 created, 2 updated.", text)
        self.assertFalse(m.ProductFaq.objects.exists())

    def test_the_six_flavours_are_one_partner_card(self):
        self.load("--apply")
        cat = Catalog.objects.get(template_key="sante")

        def of_catalog(_site):
            pic.load_alts(cat)
            return cat
        with mock.patch.object(pic, "catalog_of", of_catalog):
            got = pic.catalog_out(None, tab="partner")
        self.assertEqual((got["tabs"]["partner"], got["total"]), (9, 9))
        baby = next(c for c in got["categories"] if c["slug"] == "partner-baby-food")
        self.assertEqual(baby["count"], 1)
        card = next(p for p in got["products"] if p["category"] == "partner-baby-food")
        self.assertEqual((card["name"], card["group"]["count"], card["partner_brand"]), ("Nutri-del Instant Cereal", 6, True))
        self.assertEqual(card["slug"], "nutri-del-apple-banana-carrots")  # opens on its default flavour

    def test_plain_sachets_show_no_stevia_and_the_stevia_variants_are_untouched(self):
        stevia_product = make_product(code="SPHN01001", name="With stevia")
        stevia = editorial.publish_now(m.ProductVariant.objects.create(
            catalog=self.catalog, family=self.plain["SPHN01002"].family, product=stevia_product, slug="with-stevia",
            servings=10), self.user)
        stamp = (stevia.overrides, stevia.updated_at, stevia.servings)
        self.load("--apply")
        stevia.refresh_from_db()
        self.assertEqual((stevia.overrides, stevia.updated_at, stevia.servings), stamp)
        cat = Catalog.objects.get(template_key="sante")
        pic.load_alts(cat)
        names = lambda slug: [c["name"] for c in pic._ingredients_out(  # noqa: E731
            *(lambda r: (r.family.published_data, r.published_data, cat))(pic._lookup(cat, slug)))["cards"]]
        self.assertEqual(names("plain-10"), [])
        self.assertEqual(names("with-stevia"), ["Stevia"])

    def test_plain_sachet_pages_carry_no_stevia_text_and_stevia_pages_keep_theirs(self):
        stevia = editorial.publish_now(m.ProductVariant.objects.create(
            catalog=self.catalog, family=self.plain["SPHN01002"].family, product=make_product(code="SPHN01001", name="S"),
            slug="with-stevia", servings=10), self.user)
        self.load("--apply")
        cat = Catalog.objects.get(template_key="sante")
        pic.load_alts(cat)
        flat = lambda x: __import__("json").dumps(x).lower()  # noqa: E731
        for slug in ("plain-10", "plain-30"):
            row = pic._lookup(cat, slug)
            fam, var = row.family.published_data, row.published_data
            self.assertNotIn("stevia", flat(pic._val(fam, var, "quick_facts")))
            self.assertIn({"label": "Sweetener", "value": "No Added Sweetener", "icon": "info", "enabled": True},
                          pic._val(fam, var, "quick_facts"))
            self.assertIn({"label": "Pack options", "value": "10 or 30 x 3 g sachets", "icon": "info", "enabled": True},
                          pic._val(fam, var, "quick_facts"))
            self.assertEqual(pic._val(fam, var, "full_list"), "Organic Barley (Hordeum vulgare) Grass Powder")
            for key in ("short_description", "about", "talking_points", "customer_questions", "seo"):
                self.assertNotIn("stevia", flat(pic._val(fam, var, key)), key)
            self.assertIn("no added sweetener", pic._val(fam, var, "short_description").lower())
        stevia = pic._lookup(cat, "with-stevia")
        fam, var = stevia.family.published_data, stevia.published_data
        self.assertIn("with stevia (stevia rebaudiana)", pic._val(fam, var, "full_list").lower())
        self.assertIn("stevia", flat(pic._val(fam, var, "quick_facts")))
        self.assertIn("stevia-sweetened", pic._val(fam, var, "short_description"))
        self.assertEqual(m.ProductFamily.objects.get(slug="powder").content, STEVIA_CONTENT)  # the shared family text

    def test_nothing_else_is_touched_and_a_rerun_changes_nothing(self):
        other = editorial.publish_now(m.ProductVariant.objects.create(
            catalog=self.catalog, family=self.plain["SPHN01002"].family, product=make_product(code="SPHN09999", name="O"),
            slug="other", servings=7, overrides={"set": {"short_description": "Mine"}, "hidden": []}), self.user)
        stamp = (other.overrides, other.updated_at, other.servings, other.published_data)
        self.load("--apply")
        other.refresh_from_db()
        self.assertEqual((other.overrides, other.updated_at, other.servings, other.published_data), stamp)
        fam = m.ProductFamily.objects.get(slug="powder")
        self.assertEqual(fam.content, STEVIA_CONTENT)
        self.assertIn("stevia-sweetened", fam.short_description)
        self.assertIn("Wrote: 0 created, 0 updated.", self.load("--apply"))

    def test_photos_come_from_files_and_missing_ones_stay_blank(self):
        import tempfile
        from pathlib import Path

        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "SPHO06001.png").write_bytes(png)
            (Path(folder) / "SPHN01004.png").write_bytes(png)
            keys = iter(f"pic/stored-{i}.png" for i in range(9))
            with mock.patch("apps.catalog.media.save", side_effect=lambda *a, **k: next(keys)) as saved, \
                    mock.patch("apps.catalog.media.configured", return_value=True):
                text = self.load("--images-dir", folder, "--apply")
                self.assertEqual(saved.call_count, 2)
                self.assertIn("Source: https://partner-api.mysante.com/images/uploads/media-1791887835-0f05aa18.jpg", text)
                self.assertIn("photo SPHO06002: no file, left blank (placeholder)", text)
                self.load("--images-dir", folder, "--apply")
                self.assertEqual(saved.call_count, 2)  # re-run stores nothing again
        self.assertEqual(m.ProductVariant.objects.get(sku="SPHO06001").image_key.startswith("pic/stored-"), True)
        self.assertEqual(m.ProductVariant.objects.get(sku="SPHO06002").image_key, "")
        self.assertTrue(m.ProductVariant.objects.get(product__code="SPHN01004").overrides["set"]["primary_image"]
                        .startswith("pic/stored-"))

    def test_apply_with_photos_needs_the_media_store(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "SPHO06001.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
            with mock.patch("apps.catalog.media.configured", return_value=False), self.assertRaises(CommandError):
                self.load("--images-dir", folder, "--apply")

    def test_never_creates_the_drinks_category(self):
        m.ProductCategory.objects.filter(code="drinks").update(code="other")
        with self.assertRaises(CommandError):
            self.load()
        self.assertFalse(m.ProductCategory.objects.filter(code="drinks").exists())

    def test_needs_the_existing_daily_c_family(self):
        m.ProductFamily.objects.filter(slug="daily-c").update(name="Other")
        with self.assertRaises(CommandError):
            self.load()


class ProductionShapeTests(LoaderBase):
    """The loader against the production shape: one sachet family inside the display group, never a card per variant."""

    def cat(self):
        cat = Catalog.objects.get(template_key="sante")
        pic.load_alts(cat)
        return cat

    def snapshot(self, model):
        return {r.pk: (r.updated_at, r.published_data) for r in model.objects.all()}

    def test_plain_options_show_no_stevia_text_inside_the_group_and_the_group_is_unchanged(self):
        group = self.production_sachets()
        group.refresh_from_db()
        before_group = (group.updated_at, group.published_data)
        self.load("--apply")
        group.refresh_from_db()
        self.assertEqual((group.updated_at, group.published_data), before_group)
        self.assertEqual(m.ProductDisplayGroup.objects.filter(slug="sante-barley-sachets").count(), 1)
        cat = self.cat()
        for slug, plain in (("plain-10", True), ("plain-30", True), ("with-stevia-10", False), ("with-stevia-30", False)):
            row = pic._lookup(cat, slug)
            fam, var = row.family.published_data, row.published_data
            block = pic._group_block(cat, row)
            self.assertEqual((block["slug"], block["selected"], len(block["items"])), ("sante-barley-sachets", slug, 4))
            self.assertEqual([og["key"] for og in block["option_groups"]], ["pack", "sweetener"])
            text = " ".join(str(pic._val(fam, var, k)) for k in ("short_description", "full_list", "quick_facts", "about")).lower()
            self.assertEqual("stevia" in text, not plain, slug)
        self.assertEqual(m.ProductVariant.objects.get(slug="plain-10").servings, 10)

    def test_the_group_card_is_one_card_and_never_a_card_per_sachet_variant(self):
        self.production_sachets()
        self.load("--apply")
        cat = self.cat()
        with mock.patch.object(pic, "catalog_of", lambda _site: cat):
            got = pic.catalog_out(None, tab="sante")
        cards = [c for c in got["products"] if c["slug"].startswith(("plain-", "with-stevia-"))]
        self.assertEqual([(c["name"], c["group"]["count"]) for c in cards], [("Santé Barley Sachets", 4)])

    def test_existing_images_are_never_overwritten_and_no_canister_fallback_is_used(self):
        import tempfile
        from pathlib import Path

        self.production_sachets(plain_image={"SPHN01004": "catalog/own-30.png"})
        canister = make_product(code="SPHN01006", name="Canister")
        canister.image_key = "catalog/canister.png"
        canister.save()
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "SPHN01004.png").write_bytes(png)
            with mock.patch("apps.catalog.media.save", return_value="pic/new.png") as saved, \
                    mock.patch("apps.catalog.media.configured", return_value=True):
                self.load("--images-dir", folder, "--apply")
                self.assertEqual(saved.call_count, 0)
        for code in ("SPHN01002", "SPHN01004"):
            self.assertNotIn("primary_image", m.ProductVariant.objects.get(product__code=code).overrides["set"])
        self.assertEqual(m.ProductVariant.objects.get(product__code="SPHN01004").product.image_key, "catalog/own-30.png")
        row = pic._lookup(self.cat(), "plain-10")  # no photo anywhere: the page keeps its placeholder
        self.assertEqual(pic._card(row)["image"], None)

    def test_the_loader_needs_nothing_from_the_kit_script_and_adds_no_santé_card_or_group(self):
        group = self.production_sachets()
        sante_cats = set(m.ProductCategory.objects.filter(tab="sante").values_list("pk", flat=True))
        groups_before = self.snapshot(m.ProductDisplayGroup)
        self.load("--apply")
        self.assertEqual(set(m.ProductCategory.objects.filter(tab="sante").values_list("pk", flat=True)), sante_cats)
        after = self.snapshot(m.ProductDisplayGroup)
        self.assertEqual({k: after[k] for k in groups_before}, groups_before)  # the existing group is untouched
        self.assertEqual(set(after) - set(groups_before), {m.ProductDisplayGroup.objects.get(slug="nutri-del-instant-cereal").pk})
        choco = m.ProductFamily.objects.get(slug="choco-barley")
        plus = m.ProductVariant.objects.get(slug="daily-c-plus")
        self.assertEqual((choco.category.code, plus.family.category.code), ("drinks", "drinks"))
        self.assertFalse(hasattr(choco.variants.get(), "display_group_item") and choco.variants.get().display_group_item)
        self.assertFalse(m.ProductDisplayGroupItem.objects.filter(variant=plus).exists())
        self.assertEqual(m.ProductDisplayGroup.objects.get(slug="sante-barley-sachets").pk, group.pk)

    def test_text_the_production_variant_already_overrides_is_kept_byte_for_byte(self):
        """Production: Coach Ed's own overrides on the plain sachets. Only nutrition.servings and the hidden
        Stevia ingredient may change; every text key he set stays exactly as it is."""
        own = {
            "short_description": "Own short, with a comma, no stevia.", "full_list": "Organic Barley (Hordeum vulgare) Grass Leaf Powder.",
            "quick_facts": [{"label": "Sweetener", "value": "No added sweetener", "icon": "info", "enabled": True}],
            "about": {"blocks": [{"type": "p", "text": "Own about."}]}, "seo": {"title": "Own", "description": "Own seo."},
            "talking_points": [{"text": "Own point.", "enabled": True}],
            "customer_questions": [{"question": "Own?", "enabled": True, "response": "Own answer."}],
            "primary_image": "pic/media/own.png",
            "nutrition": {"serving_size": "3 g", "servings": "67", "rows": []},
        }
        self.production_sachets()
        for code in ("SPHN01002", "SPHN01004"):
            row = m.ProductVariant.objects.get(product__code=code)
            row.overrides = {"set": dict(own), "hidden": []}
            row.save()
            editorial.publish_now(row, self.user)
        self.load("--apply")
        for code, n in (("SPHN01002", 10), ("SPHN01004", 30)):
            row = m.ProductVariant.objects.get(product__code=code)
            got = dict(row.overrides["set"])
            self.assertEqual(got.pop("hidden_ingredients"), ["stevia"])
            self.assertEqual(got.pop("nutrition"), {"serving_size": "3 g", "servings": str(n), "rows": []})
            self.assertEqual(got, {k: v for k, v in own.items() if k != "nutrition"})
            self.assertEqual(row.servings, n)
        self.assertIn("Wrote: 0 created, 0 updated.", self.load("--apply"))
