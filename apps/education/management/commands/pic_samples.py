"""Development samples of the Product Information Center.

    manage.py pic_samples

Refuses unless settings.DEBUG. Builds, from the real catalog products already in this database
(never created here), the Santé Barley Canister family in full (three packagings, one with the
canister image set) and one sparse product, every row is_sample=True and published through the
normal review steps by a local staff user. All text is marked as a development sample and holds
no health claim or study. Images are the Santé catalog's own product photos already loaded locally
(catalog_seed_sante --images-dir), registered as PIC media rows; with none loaded the images stay null.
Two sample files (a member download and a distributor resource) go to the local private store, so the
member-gated file route can be seen; without a private store they are skipped. Never run on staging or
production. Safe to run again (updates in place).
"""
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from apps.catalog.models import Catalog, CatalogProduct
from apps.common import private_files
from apps.education import editorial, restricted
from apps.education import models as m
from apps.education.order_link import storefront_url

SAMPLE = "Development sample: not verified."
BARLEY_CODES = {"canister": "SPHN01005", "sachets_10": "SPHN01001", "sachets_30": "SPHN01003"}
SPARSE_CODE = "SPHN03003"
# Catalog codes that exist on Santé's site (mapping.json, santé_code_exact present, 2026-12-04). Only these get
# their own storefront order URL; every other code uses the global link. Codes are never "fixed" (SPHPO1002 has a letter O).
ON_SANTE_SITE = {"SPHB01001", "SPHB01002", "SPHB03001", "SPHK06001", "SPHN01001", "SPHN01003", "SPHN01005",
                 "SPHN01006", "SPHN02001", "SPHN03003"}


def order_url_for(code):
    return storefront_url(code) if code in ON_SANTE_SITE else ""


SAMPLE_PDF = (b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
              b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 100]>>endobj\ntrailer<</Root 1 0 R>>\n%%EOF")


def _blocks(*texts):
    return [{"type": "p", "text": t} for t in texts]


class Command(BaseCommand):
    help = "Create development sample content (DEBUG only)."

    def handle(self, *args, **options):
        if not settings.DEBUG:
            raise CommandError("pic_samples refuses to run unless DEBUG is on. Never run it on staging or production.")
        catalog = Catalog.objects.filter(template_key="sante").first()
        products = {p.code: p for p in CatalogProduct.objects.filter(catalog=catalog)} if catalog else {}
        if BARLEY_CODES["canister"] not in products:
            raise CommandError("The Santé catalog has no Barley Canister product (SPHN01005); load the catalog first.")
        user, _ = get_user_model().objects.get_or_create(
            username="pic-samples", defaults={"is_staff": True, "is_active": True})
        if not user.is_staff:
            user.is_staff = True
            user.save(update_fields=["is_staff"])
        self.catalog, self.user = catalog, user
        self.build(products)
        self.stdout.write("Sample content ready (is_sample=True).")

    # -- helpers --------------------------------------------------------------------------
    def put(self, model, lookup, **values):
        row, _ = model.objects.update_or_create(defaults={**values, "is_sample": True}, **lookup)
        return editorial.publish_now(row, self.user)

    def again(self, row):
        row.refresh_from_db()
        return editorial.publish_now(row, self.user)

    def image_keys(self, products):
        """The product photo keys the seeded catalog already holds (barley first), in a stable order."""
        ordered = [products[code] for code in (*BARLEY_CODES.values(), SPARSE_CODE) if code in products]
        ordered += [p for code, p in sorted(products.items()) if p not in ordered]
        keys = []
        for product in ordered:
            for key in (product.image_key, product.image_key_2, product.image_key_3, product.image_key_4,
                        product.image_key_5):
                if key and key not in keys:
                    keys.append(key)
        return keys

    def register_media(self, products, keys):
        owner = {}
        for product in products.values():
            for key in (product.image_key, product.image_key_2, product.image_key_3, product.image_key_4,
                        product.image_key_5):
                owner.setdefault(key, product)
        for key in keys:
            m.PicMedia.objects.update_or_create(
                catalog=self.catalog, key=key,
                defaults={"name": f"{owner[key].name} photo", "alt": f"{owner[key].name} (development sample)",
                          "kind": m.PicMedia.IMAGE, "created_by": self.user})

    def sample_file(self, resource):
        """A tiny sample PDF in the private store for a resource (kept on a re-run); None without a store."""
        if restricted.is_private(resource.file_key):
            return resource.file_key
        if not private_files.available():
            self.stdout.write("No private file store here (set PRIVATE_FILES_DIR): sample files skipped.")
            return None
        return private_files.save(restricted.FOLDER, SAMPLE_PDF, "application/pdf")

    def sample_group(self, category, variants):
        """The packagings as ONE display group (a card with a Pack selector and one fixed sweetener)."""
        if len(variants) < 2:
            return
        group, _ = m.ProductDisplayGroup.objects.update_or_create(
            catalog=self.catalog, slug="barley-sample-group",
            defaults={"category": category, "title": "Barley (sample group)", "description": SAMPLE, "order": 1,
                      "is_sample": True,
                      "option_groups": [
                          {"key": "pack", "label": "Pack", "values": [
                              {"key": key, "label": key.replace("_", " ")} for key, _ in variants]},
                          {"key": "sweetener", "label": "Sweetener", "values": [{"key": "stevia", "label": "With Stevia"}]}]})
        group.items.all().delete()
        for order, (key, variant) in enumerate(variants, start=1):
            m.ProductDisplayGroupItem.objects.create(group=group, variant=variant, order=order,
                                                     options={"pack": key, "sweetener": "stevia"})
        group.default_variant = variants[0][1]
        group.save(update_fields=["default_variant"])
        self.put(m.ProductDisplayGroup, {"pk": group.pk})

    def build(self, products):
        c = self.catalog
        keys = self.image_keys(products)
        primary = keys[0] if keys else ""
        self.register_media(products, keys)
        barley = self.put(m.ProductCategory, {"catalog": c, "slug": "santebarley"}, code="barley", name="Santé Barley",
                          icon="leaf", description="Plant-based nutrition for your daily wellness routine. " + SAMPLE, order=1,
                          banner_key=primary)
        essentials = self.put(m.ProductCategory, {"catalog": c, "slug": "essentials"}, code="essentials",
                              name="Daily Wellness", icon="sparkle", description=SAMPLE, order=2,
                              banner_key=keys[1] if len(keys) > 1 else primary)
        barley_grass = self.put(m.Ingredient, {"catalog": c, "slug": "barley-grass-sample"}, name="Barley grass (sample)",
                                short=SAMPLE, detail_blocks=_blocks(SAMPLE), role="Sample role", precautions=[SAMPLE],
                                image_key=keys[1] if len(keys) > 1 else primary)
        topic = self.put(m.HealthTopic, {"catalog": c, "slug": "daily-wellness-sample"}, name="Daily Wellness (sample)",
                         icon="leaf", short_description=SAMPLE, intro=SAMPLE, why_it_matters=SAMPLE,
                         general_precautions=["Consult a healthcare professional. " + SAMPLE], order=1)
        topic2 = self.put(m.HealthTopic, {"catalog": c, "slug": "digestive-sample"}, name="Gut & Digestive Health (sample)",
                          icon="gut", short_description=SAMPLE, intro=SAMPLE, why_it_matters=SAMPLE, order=2)
        pub = self.put(m.ResearchPublication, {"catalog": c, "title": "Development sample publication (not a real study)"},
                       authors="Sample", year=2024, journal="Sample journal", study_type="narrative_review",
                       scope="ingredient", subject="Barley grass", summary=SAMPLE, findings=SAMPLE,
                       limitations="Not a real publication. Ingredient research is not proof for the finished product.")
        pub.topics.set([topic, topic2])
        pub.ingredients.set([barley_grass])
        pub = self.again(pub)  # re-snapshot with its links

        family = self.put(
            m.ProductFamily, {"catalog": c, "slug": "sante-barley-with-stevia"}, category=barley,
            name="Santé Barley with Stevia", tagline="Barley grass drink for your everyday routine. " + SAMPLE,
            short_description="A powdered barley grass drink designed to complement your everyday nutrition. " + SAMPLE,
            keywords=["barley", "powdered drink"], order=1,
            content={
                "about": {"blocks": _blocks(SAMPLE, "This text stands in for the verified product description.")},
                "highlights": [{"text": t, "icon": "leaf", "enabled": True} for t in
                               ("Sample highlight one", "Sample highlight two", "Sample highlight three")],
                "quick_facts": [{"label": "Form", "value": "Powder", "icon": "info"},
                                {"label": "Flavor", "value": "With stevia (sample)", "icon": "info"}],
                "health_intro": "Explore the nutritional properties of this product and its relevance to different areas of "
                                "health and wellness. " + SAMPLE,
                "research_summary": SAMPLE,
                "full_list": "Sample ingredient list. " + SAMPLE,
                "dietary": [],
                "nutrition": {"serving_size": "Sample", "servings": "Sample",
                              "rows": [{"label": "Sample row", "amount": "0", "unit": "g", "dv": ""}]},
                "usage": {"steps": [{"title": "Measure", "text": SAMPLE}, {"title": "Mix", "text": SAMPLE},
                                    {"title": "Enjoy", "text": SAMPLE}],
                    "recommended": SAMPLE, "storage": SAMPLE, "precautions": [SAMPLE]},
                "quality": {"blocks": _blocks(SAMPLE)},
            })
        m.FamilyIngredient.objects.get_or_create(family=family, ingredient=barley_grass, defaults={"order": 1})
        family = self.again(family)  # snapshot with its ingredient

        grouped = []
        for order, (key, label, pack) in enumerate(
                [("canister", "With Stevia", "200g canister"), ("sachets_10", "With Stevia", "10 sachets"),
                 ("sachets_30", "With Stevia", "30 sachets")], start=1):
            product = products.get(BARLEY_CODES[key])
            if product is None:
                continue
            variant = self.put(m.ProductVariant, {"catalog": c, "product": product}, family=family,
                     slug=f"sante-barley-{key.replace('_', '-')}", variant_label=label, packaging=pack, order=order,
                     featured=(key == "canister"), is_new=False, order_url=order_url_for(product.code),
                     overrides={"set": ({"highlights": [{"text": "Canister sample highlight", "icon": "leaf", "enabled": True}],
                                         **({"gallery": [{"key": k, "kind": "primary" if i == 0 else "photo"}
                                                         for i, k in enumerate(keys[:3])]} if keys else {})}
                                        if key == "canister" else {}),
                                "hidden": ["usage"] if key == "sachets_30" else []})
            grouped.append((key, variant))
        self.sample_group(barley, grouped)

        for n, tp in enumerate((topic, topic2), start=1):
            link = self.put(m.ProductTopic, {"family": family, "topic": tp}, summary=SAMPLE, order=n,
                            nutrients=[{"name": "Sample nutrient", "note": SAMPLE}],
                            research_says=[{"text": SAMPLE, "scope": "ingredient"}],
                            evidence={"types": ["narrative_review"], "limitations": SAMPLE,
                                      "establishes_product_benefit": False},
                            practical=_blocks(SAMPLE), precautions=[SAMPLE],
                            talking_guide=[{"q": "Sample question?", "a": "Sample approved response."}],
                            claims_to_avoid=["Any claim to treat, cure or prevent a disease."])
            link.publications.set([pub])
            self.again(link)
        self.put(m.ProductResearchLink, {"family": family, "publication": pub}, order=1,
                 interpretation=_blocks(SAMPLE), evidence_scope="ingredient", limitations=SAMPLE)
        self.put(m.ProductFaq, {"family": family, "question": "Sample question?"}, answer_blocks=_blocks(SAMPLE),
                 category="General", order=1)
        self.put(m.DistributorItem, {"family": family, "kind": "qa", "order": 1},
                 data={"question": "Sample customer question?", "response": "Sample approved response.",
                       "explanation": SAMPLE, "topic": "Daily Wellness (sample)", "source": "sample",
                       "internal_notes": "never published"})
        self.put(m.DistributorItem, {"family": family, "kind": "guide", "order": 1},
                 data={"title": "Introduction", "blocks": _blocks(SAMPLE)})
        self.put(m.DistributorItem, {"family": family, "kind": "claims", "order": 1},
                 data={"approved": [SAMPLE], "recommended": [SAMPLE], "needs_context": [SAMPLE],
                       "avoid": ["Unsupported disease claims"], "disclaimers": ["Not a medicine."]})
        res = self.put(m.MarketingResource, {"catalog": c, "title": "Sample caption sheet"}, type="caption",
                       description=SAMPLE, copy_text="Sample caption text.", member_visible=False, order=1,
                       thumb_key=primary)
        res.families.set([family])
        res.refresh_from_db()
        key = self.sample_file(res)  # a distributor-only file: private store, served by the gated route
        if key:
            res.file_key, res.preview_key, res.size_bytes = key, key, len(SAMPLE_PDF)
            res.save(update_fields=["file_key", "preview_key", "size_bytes"])
        self.again(res)
        download = self.put(m.MarketingResource, {"catalog": c, "title": "Sample product sheet"}, type="pdf",
                            description=SAMPLE, member_visible=True, order=2, thumb_key=primary)
        download.families.set([family])
        download.refresh_from_db()
        key = self.sample_file(download)  # an approved member download
        if key:
            download.file_key, download.size_bytes = key, len(SAMPLE_PDF)
            download.save(update_fields=["file_key", "size_bytes"])
        self.again(download)
        cert = self.put(m.Certification, {"catalog": c, "name": "Sample certification (not real)"}, scope="facility",
                        issuer="Sample issuer", order=1)
        cert.families.set([family])
        self.again(cert)

        sparse = products.get(SPARSE_CODE)
        if sparse is not None:
            fam = self.put(m.ProductFamily, {"catalog": c, "slug": "daily-c-sample"}, category=essentials,
                           name="Daily-C", short_description="", order=2)
            self.put(m.ProductVariant, {"catalog": c, "product": sparse}, family=fam, slug="daily-c", packaging="100 capsules",
                     order=1, order_url=order_url_for(sparse.code))
