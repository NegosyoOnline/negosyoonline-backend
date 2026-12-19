"""Load the partner-brand and new Santé info-only products into the Santé Product Information Center.

    manage.py pic_load_partner_brands                                  # dry run: rolled back, writes nothing
    manage.py pic_load_partner_brands --images-dir DIR                 # dry run, also checks the photo files
    manage.py pic_load_partner_brands --apply [--images-dir DIR] [--operator USER]
    manage.py pic_load_partner_brands --content-file ""                # brands only, no content set

PIC-INFO-ONLY (Manager, 2026-12-16): the partner categories (tab "partner"), the new products as info-only
variants (name, pack size, code, shop link, photo; no ingredients, nutrition, directions or claims), and the
plain barley sachet fix (servings, no Stevia card, main photo). Content is apps/education/data/
pic_partner_brands_2026-12-16.json. The run goes through the editor's own rules (staff_pim._save) and publishes
what it writes; it is idempotent (a second run changes nothing) and records one OperatorAuditEntry.

PIC-PRODUCT-CONTENT (z8uq9mwhme): after the products, the reduced content set of apps/education/data/
pic_partner_content_2026-12-20.json is added to each partner family (short description by ingredient names, precaution
paragraph, two FAQs, the Claims Guide Disclaimer row). It only fills what is empty: a text or precaution a staff member
already wrote, and an existing FAQ or disclaimer, are kept as they are and reported. Same editor rules, one run, one audit
entry. Partner products stay info-only: this adds no catalog product, price, stock or order button.

`--images-dir` is a folder of `<CODE>.jpg|png|webp` files taken from each product's public Santé shop page; each
photo is stored through the public media store (apps/catalog/media.py) and added to the PIC media library. A code
with no file stays blank (the storefront shows its placeholder). The source URL of every photo is printed.
Output never holds a token or a file key.
"""
import hashlib
import json
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.catalog import media
from apps.catalog.management.image_files import read_images
from apps.catalog.models import CatalogProduct
from apps.common.errors import ApiError
from apps.education import editorial, staff_kinds, staff_pim
from apps.education import models as m
from apps.education.staff_tools import MEDIA_FOLDER
from apps.operators import audit

DEFAULT_FILE = Path(__file__).resolve().parents[2] / "data" / "pic_partner_brands_2026-12-16.json"
DEFAULT_CONTENT = Path(__file__).resolve().parents[2] / "data" / "pic_partner_content_2026-12-20.json"
ACTOR = editorial.SystemActor()
KINDS = staff_kinds.KINDS


def _set(row):
    return (row.overrides or {}).get("set") or {}


class Run:
    def __init__(self, doc, images, apply, say, content=None):
        self.doc, self.images, self.apply, self.say, self.content_doc = doc, images, apply, say, content
        self.catalog = staff_kinds.catalog()
        self.changes = []  # [(kind, id, outcome)]
        self.created_media = []  # keys stored in the public store (removed again if the run fails)

    # editor writes -----------------------------------------------------------------------------------
    def put(self, kind_name, row, body, holds, label):
        """Create `row` with `body`, or update it when it is not live or `holds(row)` is false. Goes through
        the editor's own rules, then publishes."""
        if row is not None and row.status == m.PIC_PUBLISHED and row.published_at and holds(row):
            self.say(f"  unchanged  {label}")
            return row
        if row is not None and row.status == m.PIC_ARCHIVED:
            row = editorial.restore(row, ACTOR)
        saved = staff_pim._save(KINDS[kind_name], row, body, ACTOR)
        saved = editorial.publish_now(type(saved).objects.get(pk=saved.pk), ACTOR)
        outcome = "created" if row is None else "updated"
        self.changes.append((kind_name, saved.pk, outcome))
        self.say(f"  {outcome:<10} {label}")
        return type(saved).objects.get(pk=saved.pk)

    def next_order(self, model, **scope):
        last = model.objects.filter(**scope).order_by("-order").first()
        return (last.order if last else 0) + 1

    # photos ------------------------------------------------------------------------------------------
    def photo(self, code, name, source):
        """The media key of the shop photo of `code`: the library row already made for it, a newly stored
        file, or "" (no file: placeholder). Prints the source URL. A dry run stores nothing."""
        title = f"{name} (shop photo {code})"
        row = m.PicMedia.objects.filter(catalog=self.catalog, name=title).first()
        if row is not None:
            self.say(f"    photo {code}: already in the media library")
            return row.key
        found = self.images.get(code)
        if found is None:
            self.say(f"    photo {code}: no file, left blank (placeholder). Source: {source or 'none, the shop page has no photo'}")
            return ""
        content, content_type = found
        self.say(f"    photo {code}: {'storing' if self.apply else 'would store'} {len(content)} bytes. Source: {source}")
        if not self.apply:
            return f"dry-run/{code.lower()}.img"  # stands in for the stored key so the dry run reports like the run
        key = media.save(content, content_type, folder=MEDIA_FOLDER)
        self.created_media.append(key)
        m.PicMedia.objects.create(catalog=self.catalog, key=key, name=title, alt=name, kind=m.PicMedia.IMAGE,
                                  size=len(content), created_by=None)
        return key

    # categories --------------------------------------------------------------------------------------
    def category(self, spec, tab):
        row = m.ProductCategory.objects.filter(catalog=self.catalog, slug=spec["slug"]).first()
        body = {"slug": spec["slug"], "name": spec["name"], "icon": spec["icon"], "tab": tab}
        if row is None:
            body.update(code=spec["code"], order=self.next_order(m.ProductCategory, catalog=self.catalog))
        return self.put("categories", row, body,
                        lambda r: (r.name, r.icon, r.tab) == (spec["name"], spec["icon"], tab),
                        f"category {spec['name']} ({tab})")

    def code_category(self, code):
        """An existing Santé category by its code. Never created here: a missing one stops the run."""
        found = m.ProductCategory.objects.filter(catalog=self.catalog, code=code).first()
        if found is None:
            raise CommandError(f"The Santé category with code '{code}' does not exist; this command never creates it.")
        self.say(f"  Santé category {found.name} (code {code}) used")
        return found

    # families and variants ---------------------------------------------------------------------------
    def family(self, spec, category):
        row = m.ProductFamily.objects.filter(catalog=self.catalog, slug=spec["slug"]).first()
        text = spec.get("short_description") or ""
        body = {"category": category.pk, "slug": spec["slug"], "name": spec["name"]}
        if text:
            body["short_description"] = text
        if row is None:
            body["order"] = self.next_order(m.ProductFamily, catalog=self.catalog, category=category)
        return self.put("families", row, body,
                        lambda r: (r.name, r.category_id, r.short_description) == (spec["name"], category.pk, text or r.short_description),
                        f"family {spec['name']}")

    def variant(self, family, spec, name):
        sku, slug, shop_sku = spec["sku"], spec["slug"], spec.get("shop_sku")
        row = m.ProductVariant.objects.filter(catalog=self.catalog, slug=slug).first()
        product = CatalogProduct.objects.filter(catalog=self.catalog, code=sku).first() if sku else None
        body = {"family": family.pk, "slug": slug, "sku": sku, "packaging": spec["packaging"],
                "variant_label": spec["variant_label"]}
        key = ""
        if product is None:  # info-only: its own code and photo
            if row is None:
                body["info_only"] = True
            key = (row.image_key if row is not None else "") or self.photo(spec.get("image_code") or sku, name,
                                                                          spec.get("image_source"))
            if key:
                body["image_key"] = key
        else:
            self.say(f"    {sku} is a catalog product: linked, not info-only")
        if shop_sku:
            body["overrides"] = {"shop_sku": shop_sku}
        if row is None:
            body["order"] = self.next_order(m.ProductVariant, catalog=self.catalog, family=family)

        def holds(r):
            return ((r.packaging, r.variant_label) == (spec["packaging"], spec["variant_label"])
                    and (product is not None or (r.sku == sku and r.image_key == (key or r.image_key)))
                    and (not shop_sku or _set(r).get("shop_sku") == shop_sku))
        label = f"variant {sku or shop_sku} {name} {spec['variant_label']}".strip()
        return self.put("variants", row, body, holds, f"{label} [{spec['packaging'] or 'no pack size'}]")

    # one card with the flavours as options (a display group) ------------------------------------------
    def group(self, spec, category, variant_specs, rows):
        key = spec["option_key"]
        options = [{"key": key, "label": spec["option_label"],
                    "values": [{"key": v["option_value"], "label": v["variant_label"]} for v in variant_specs]}]
        items = [{"variant_id": r.pk, "options": {key: v["option_value"]}, "order": i}
                 for i, (r, v) in enumerate(zip(rows, variant_specs), start=1)]
        default = next(r for r, v in zip(rows, variant_specs) if v["sku"] == spec["default"])
        row = m.ProductDisplayGroup.objects.filter(catalog=self.catalog, slug=spec["slug"]).first()
        body = {"category": category.pk, "slug": spec["slug"], "title": spec["title"], "option_groups": options,
                "items": items, "default_variant_id": default.pk}
        if row is None:
            body["order"] = self.next_order(m.ProductDisplayGroup, catalog=self.catalog, category=category)

        def holds(r):
            return (r.title == spec["title"] and r.option_groups == options and r.default_variant_id == default.pk
                    and [(i.variant_id, i.options, i.order) for i in r.items.all()]
                    == [(i["variant_id"], i["options"], i["order"]) for i in items])
        self.put("groups", row, body, holds, f"display group {spec['title']} ({len(items)} {spec['option_label'].lower()}s)")

    # plain sachets -----------------------------------------------------------------------------------
    def plain_text(self, row):
        """The variant-level text of a plain (No Added Sweetener) sachet page: the family's with-Stevia wording
        replaced by neutral wording from the same facts. Written as overrides of THIS variant only; the shared
        family text, which the with-Stevia variants use, is never changed. Keys the family does not carry
        (or no longer says Stevia in) are left alone, and so is every key the variant already overrides."""
        spec, fam = self.doc.get("plain_sachet_text"), row.family
        if not spec:
            return {}
        content = fam.content or {}
        out = {}
        facts = content.get("quick_facts")
        if isinstance(facts, list) and any(isinstance(f, dict) and f.get("label") == spec["sweetener_label"] for f in facts):
            out["quick_facts"] = [{**f, "value": spec["sweetener_value"]} if isinstance(f, dict) and f.get("label") == spec["sweetener_label"]
                                  else f for f in facts]
        full = content.get("full_list")
        if isinstance(full, str) and spec["full_list_remove"] in full:
            out["full_list"] = full.replace(spec["full_list_remove"], "")
        about = content.get("about")
        old, new = spec["about_replace"]
        if isinstance(about, dict) and old in json.dumps(about, ensure_ascii=False):
            out["about"] = json.loads(json.dumps(about, ensure_ascii=False).replace(old, new))
        if "stevia" in (fam.short_description or "").lower():
            out["short_description"] = spec["short_description"]
        if "stevia" in json.dumps(content.get("talking_points") or []).lower():
            out["talking_points"] = spec["talking_points"]
        if "stevia" in json.dumps(content.get("customer_questions") or []).lower():
            out["customer_questions"] = spec["customer_questions"]
        seo = content.get("seo")
        if isinstance(seo, dict) and "stevia" in (seo.get("description") or "").lower():
            out["seo"] = {**seo, "description": spec["seo_description"]}
        # Text the variant already overrides is the editor's own (production): never rewritten.
        return {k: v for k, v in out.items() if k not in _set(row)}

    def plain_sachets(self):
        doc, catalog = self.doc, self.catalog
        stevia = m.Ingredient.objects.filter(catalog=catalog, name__iexact=doc["hide_ingredient_name"]).first()
        for spec in doc["plain_sachets"]:
            sku, servings = spec["sku"], spec["servings"]
            row = m.ProductVariant.objects.filter(catalog=catalog, product__code=sku).select_related("product").first()
            if row is None:
                self.say(f"  {sku}: no PIC variant here, skipped (nothing to fix)")
                continue
            want = {}
            product = row.product
            owns = (_set(row).get("primary_image") or row.image_key
                    or any(getattr(product, f) for f in ("image_key", "image_key_2", "image_key_3", "image_key_4", "image_key_5")))
            if owns:  # the production photo stays as it is: never overwritten, no fallback
                self.say(f"    {sku}: already has its own photo, left as it is")
            else:  # only the product's own public shop photo; with none, the page keeps its placeholder
                key = self.photo(sku, product.name, spec.get("image_source"))
                if key:
                    want["primary_image"] = key
            if stevia is not None:
                want["hidden_ingredients"] = [stevia.slug]
            nutrition = _set(row).get("nutrition")
            if isinstance(nutrition, dict) and nutrition.get("servings") not in (None, "", servings, str(servings)):
                want["nutrition"] = {**nutrition, "servings": type(nutrition["servings"])(servings)}
            want.update(self.plain_text(row))

            def holds(r, want=want, servings=servings):
                return r.servings == servings and all(_set(r).get(k) == v for k, v in want.items())
            body = {"servings": servings, "overrides": {k: v for k, v in want.items() if _set(row).get(k) != v}}
            self.put("variants", row, body, holds,
                     f"plain sachet {sku}: servings {servings}, {'no Stevia card' if stevia else 'no Stevia ingredient here'}, "
                     f"{'photo as it was' if owns else ('main photo set' if want.get('primary_image') else 'no photo available')}")

    # the reduced content set (PIC-PRODUCT-CONTENT) -----------------------------------------------------
    def partner_content(self):
        spec = self.content_doc
        for entry in spec["families"]:
            row = m.ProductFamily.objects.filter(catalog=self.catalog, slug=entry["slug"]).first()
            if row is None:
                raise CommandError(f"The partner family '{entry['slug']}' is not here: load the products first.")
            self.family_content(row, entry, spec)
            for faq in entry["faqs"]:
                self.faq(row, faq)
            self.disclaimer(row, entry.get("disclaimer") or spec["disclaimer"])

    def family_content(self, row, entry, spec):
        """Short description and precautions, only where the family has none; a staff edit is kept."""
        body, keep = {}, []
        text = entry.get("short_description") or ""
        if text and not row.short_description:
            body["short_description"] = text
        elif text and row.short_description != text:
            keep.append("short description")
        want = entry.get("precautions") or spec["precautions"]
        usage = (row.content or {}).get("usage") or {}
        current = usage.get("precautions") or []
        if not current:
            body["content"] = {"usage": {**usage, "precautions": want}}
        elif current != want:
            keep.append("precautions")
        note = f" (staff text kept: {', '.join(keep)})" if keep else ""
        if not body:
            self.say(f"  unchanged  content {row.name}{note}")
            return row
        return self.put("families", row, body, lambda r: False, f"content {row.name}{note}")

    def faq(self, family, spec):
        row = m.ProductFaq.objects.filter(family=family, question=spec["question"], is_sample=False).first()
        body = {"family": family.pk, "question": spec["question"], "category": spec["group"],
                "answer_blocks": [{"type": "p", "text": spec["answer"]}]}
        if row is None:
            body["order"] = self.next_order(m.ProductFaq, family=family)
        return self.put("faqs", row, body, lambda r: True, f"FAQ {family.name}: {spec['question']}")

    def disclaimer(self, family, text):
        """The Claims Guide Disclaimer row. An existing claims item keeps its other rows and any disclaimer."""
        items = list(m.DistributorItem.objects.filter(family=family, kind=m.DistributorItem.CLAIMS, is_sample=False)
                     .order_by("order", "pk"))
        row = items[0] if items else None
        data = dict(row.data or {}) if row is not None else {}
        body = {"data": {**data, "disclaimers": data.get("disclaimers") or [text]}}
        if row is None:
            body.update(family=family.pk, kind=m.DistributorItem.CLAIMS, order=1)
        return self.put("distributor-items", row, body, lambda r: bool((r.data or {}).get("disclaimers")),
                        f"Claims Guide disclaimer {family.name}")

    # the run -----------------------------------------------------------------------------------------
    def run(self):
        doc, say = self.doc, self.say
        say("Partner categories")
        for spec in doc["partner_categories"]:
            self.category(spec, "partner")
        daily = m.ProductFamily.objects.filter(catalog=self.catalog, name__iexact=doc["daily_c_family_name"]).select_related("category").first()
        if daily is None:
            raise CommandError("The existing Daily-C family was not found: Daily-C Plus needs its category.")
        say("Products")
        for spec in doc["families"]:
            if spec["category"] == "@daily-c":
                category = daily.category
            elif spec["category"].startswith("@code:"):
                category = self.code_category(spec["category"][len("@code:"):])
            else:
                category = m.ProductCategory.objects.get(catalog=self.catalog, slug=spec["category"])
            family = self.family(spec, category)
            rows = [self.variant(family, var, spec["name"]) for var in spec["variants"]]
            if spec.get("group"):
                self.group(spec["group"], category, spec["variants"], rows)
        say("Plain No Added Sweetener sachets")
        self.plain_sachets()
        if self.content_doc:
            say("Partner content set")
            self.partner_content()
        return self


class Command(BaseCommand):
    help = "Load the partner-brand and new info-only PIC products (dry run by default)."

    def add_arguments(self, parser):
        parser.add_argument("--file", default=str(DEFAULT_FILE), help="the content JSON")
        parser.add_argument("--content-file", default=str(DEFAULT_CONTENT),
                            help="the partner content set JSON; an empty value loads the brands only")
        parser.add_argument("--images-dir", default="", help="folder of <CODE>.jpg|png|webp shop photos")
        parser.add_argument("--apply", action="store_true", help="write; without it, a dry run")
        parser.add_argument("--operator", default="", help="username of an active staff user, for the audit entry")

    def handle(self, *args, **options):
        try:
            raw = Path(options["file"]).read_bytes()
            doc = json.loads(raw.decode("utf-8"))
        except (OSError, ValueError):
            raise CommandError("The content file could not be read.") from None
        sha = hashlib.sha256(raw).hexdigest()
        content, content_sha = None, ""
        if options["content_file"]:
            try:
                content_raw = Path(options["content_file"]).read_bytes()
                content = json.loads(content_raw.decode("utf-8"))
            except (OSError, ValueError):
                raise CommandError("The content set file could not be read.") from None
            content_sha = hashlib.sha256(content_raw).hexdigest()
        operator = None
        if options["operator"]:
            operator = get_user_model().objects.filter(username=options["operator"], is_active=True,
                                                       is_staff=True).first()
            if operator is None:
                raise CommandError("--operator must name an active staff user.")
        images = read_images(options["images_dir"]) if options["images_dir"] else {}
        apply = options["apply"]
        if apply and images and not media.configured():
            raise CommandError("--apply with photos needs the media store: it is not configured.")
        self.stdout.write(f"Content file sha256: {sha}")
        if content_sha:
            self.stdout.write(f"Partner content set sha256: {content_sha}")
        self.stdout.write(f"Mode: {'APPLY' if apply else 'dry run (nothing is written)'}")
        run = None
        try:
            with transaction.atomic():
                run = Run(doc, images, apply, self.stdout.write, content)
                run.run()
                created = sum(1 for _, _, outcome in run.changes if outcome == "created")
                updated = len(run.changes) - created
                if apply and run.changes:  # the audit row stands or falls with the writes
                    audit.record(operator, "pic_partner_brands_loaded", target_type="pic_partner_brands",
                                 target_id=sha[:32], detail={
                                     "file_sha256": sha, "content_file_sha256": content_sha, "created": created, "updated": updated,
                                     "rows": [{"kind": k, "id": i, "outcome": o} for k, i, o in run.changes]})
                if not apply:
                    transaction.set_rollback(True)
        except ApiError as refusal:
            self._discard(run)
            raise CommandError(f"Refused by the editor's rules: {refusal.message}") from None
        except Exception:
            self._discard(run)
            raise
        self.stdout.write(f"{'Wrote' if apply else 'Dry run, would write'}: {created} created, {updated} updated.")
        if apply and not run.changes:
            self.stdout.write("Nothing to write: everything is already loaded as the file says.")

    @staticmethod
    def _discard(run):
        for key in (run.created_media if run else []):
            media.discard(key)
