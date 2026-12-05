"""Loads Coach Ed's Product Information workbook (converted to JSON by scripts/pim_workbook_to_json.py)
into the Santé Product Information Center, through the SAME code path as the editor: every row becomes
the body the editor would receive and goes through staff_pim._clean (staff_kinds Kind config and
staff_validate checks), then editorial submit -> approve -> publish with the system actor (every *_by
column stays null). Nothing is guessed: a row that does not validate is rejected with its tab, row and
reason, and the rows that depend on it are rejected too, naming it.

    manage.py pim_load_workbook FILE.json                      dry run (the whole load, then rolled back)
    manage.py pim_load_workbook FILE.json --apply [--manifest PATH] [--operator USER] [--allow-rejected]
    manage.py pim_load_workbook --reverse MANIFEST.json

See docs/runbooks/pim-workbook-load.md. Text only: media file names, videos and private files are
refused here, not loaded.
"""
import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass, field

from django.apps import apps as django_apps
from django.core.serializers.json import DjangoJSONEncoder
from django.db import IntegrityError, transaction
from django.utils.text import slugify

from apps.catalog.models import CatalogProduct
from apps.common.errors import ApiError

from . import editorial, staff_pim
from . import models as m
from . import staff_validate as v
from .staff_kinds import KINDS, catalog, scoped

FORMAT = "pim-workbook/1"
MANIFEST_FORMAT = "pim-manifest/1"
ACTOR = editorial.SystemActor()

# The kinds, in the order a load reports them, and the tab each row of the workbook belongs to.
KIND_ORDER = ("categories", "ingredients", "topics", "families", "variants", "research", "product-research",
              "product-topics", "faqs", "distributor-items", "marketing-resources", "certifications")
TAB_KIND = {
    "Categories": "categories",
    "Products": "families", "Highlights": "families", "Benefits": "families", "Quick Facts": "families",
    "Nutrition": "families", "Usage Steps": "families", "Product Ingredients": "families",
    "Distributor Talk": "families", "Variants": "variants", "Ingredients": "ingredients",
    "FAQs": "faqs", "Claims Guide": "distributor-items", "Health Topics": "topics",
    "Product Topics": "product-topics", "Research": "research", "Certifications": "certifications",
    "Marketing Resources": "marketing-resources", "Videos": "families",
}
# The four Santé categories (apps/catalog/services.py CATEGORIES), named as the approved store design names
# them (storefront education.ts CATEGORIES). Created only when no non-sample row has the code.
CATEGORIES = (("barley", "Santé Barley"), ("drinks", "Santé Special Drinks"),
              ("essentials", "Santé Essentials"), ("beauty", "Santé Beauty"))
MEDIA_COLUMNS = {
    "Products": ("About image (file name)", "Primary product image (file name)", "Gallery images (file names)",
                 "Nutrition label image (file name)"),
    "Usage Steps": ("Step image (file name)", "Step video (file name)"),
    "Ingredients": ("Image (file name)",), "Health Topics": ("Image (file name)",),
    "Research": ("PDF (file name)",), "Certifications": ("Logo (file name)", "Certificate PDF (file name)"),
    "Marketing Resources": ("File (file name)", "Thumbnail (file name)"),
}
CLAIM_TYPES = {"approved": "approved", "recommended": "recommended", "needs context": "needs_context",
               "avoid": "avoid", "disclaimer": "disclaimers"}


def describe(error):
    """One line for an ApiError: each failing field and its message."""
    if error.fields:
        return "; ".join(f"{name}: {' '.join(messages)}" for name, messages in error.fields.items())
    return error.message


# cell readers -------------------------------------------------------------------------------------------

def as_text(value, column):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, str):
        raise v.bad("Use text.", column)
    return value


def yes_no(value, column):
    if value is None:
        return None
    if isinstance(value, str) and value.strip().lower() in ("yes", "no"):
        return value.strip().lower() == "yes"
    raise v.bad("Use Yes or No.", column)


def whole(value, column, *, text_ok=True):
    """A whole number: a number cell, or text of digits (never rounded)."""
    if value is None:
        return None
    if isinstance(value, str) and text_ok and value.isdigit():
        return int(value)
    return value  # a validator refuses anything that is not an int


def lines(value, column):
    """'One per line' cells: each non-empty line, trimmed."""
    value = as_text(value, column)
    return None if value is None else [line.strip() for line in value.split("\n") if line.strip()]


def commas(value, column):
    value = as_text(value, column)
    return None if value is None else [part.strip() for part in value.split(",") if part.strip()]


def paragraphs(value, column):
    """Long text: paragraphs are separated by a blank line (workbook instruction 7)."""
    value = as_text(value, column)
    if value is None:
        return None
    parts = [p.strip() for p in value.replace("\r\n", "\n").split("\n\n")]
    return [{"type": "p", "text": p} for p in parts if p]


def put(body, key, value):
    if value is not None:
        body[key] = value
    return body


# before-state of a row, for the manifest and --reverse ---------------------------------------------------

def model_label(model):
    return model._meta.label


def dump(row):
    data = {f.attname: f.value_from_object(row) for f in row._meta.concrete_fields if not f.primary_key}
    state = {"fields": json.loads(json.dumps(data, cls=DjangoJSONEncoder)),
             "m2m": {f.name: sorted(getattr(row, f.name).values_list("pk", flat=True))
                     for f in row._meta.many_to_many}}
    if isinstance(row, m.ProductFamily):
        state["ingredient_links"] = [[link.ingredient_id, link.order]
                                     for link in row.ingredient_links.order_by("order", "pk")]
    return state


def restore(model, pk, state):
    row = model.objects.filter(pk=pk).first()
    if row is None:
        return False
    values = {}
    for f in model._meta.concrete_fields:
        if f.primary_key or f.attname not in state["fields"]:
            continue
        values[f.attname] = f.to_python(state["fields"][f.attname])
    model.objects.filter(pk=pk).update(**values)  # update(): updated_at is restored, not touched
    for name, ids in state["m2m"].items():
        getattr(row, name).set(ids)
    if "ingredient_links" in state:
        row.ingredient_links.all().delete()
        m.FamilyIngredient.objects.bulk_create([
            m.FamilyIngredient(family=row, ingredient_id=i, order=o) for i, o in state["ingredient_links"]])
    return True


# the load -----------------------------------------------------------------------------------------------

@dataclass
class Family:
    key: str
    ref: str
    row: dict
    position: int
    rejected: str = ""
    obj: object = None
    sections: dict = field(default_factory=dict)
    children: list = field(default_factory=list)   # (tab, row number) of rows that feed this family
    bad: dict = field(default_factory=dict)         # tab -> first refused row of that tab for this family
    variant_slug: str = ""                          # the slug related products point at


class Load:
    def __init__(self, document):
        if not isinstance(document, dict) or document.get("format") != FORMAT or not isinstance(
                document.get("tabs"), dict):
            raise ApiError("invalid_file", f"This is not a {FORMAT} file.")
        self.tabs = document["tabs"]
        self.catalog = catalog()  # refuses (not_found) when the Santé catalog is missing
        self.rejected = {}                 # (tab, row) -> reason
        self.notes = []                    # collisions and skipped sections
        self.counts = {k: defaultdict(int) for k in KIND_ORDER}
        self.created = []                  # (model label, pk) in creation order
        self.updated = {}                  # (model label, pk) -> before state
        self.fams = {}
        self.ingredients, self.topics, self.publications = {}, {}, {}
        self.pending = []
        self.kept_links = defaultdict(set)  # family key -> pks of the research links the workbook keeps

    # bookkeeping ----------------------------------------------------------------------------------------
    def rows(self, tab):
        return self.tabs.get(tab) or []

    def fail(self, tab, row, reason):
        self.rejected.setdefault((tab, row["_row"] if isinstance(row, dict) else row), reason)

    def ok(self, tab, row):
        return (tab, row["_row"]) not in self.rejected

    def attempt(self, tab, row, fn):
        """Run one row in its own savepoint. A refusal rolls the row back and is recorded."""
        self.pending = []
        try:
            with transaction.atomic():
                result = fn()
            for entry in self.pending:
                self.tally(*entry)
            return result
        except ApiError as refusal:
            self.fail(tab, row, describe(refusal))
        except IntegrityError:
            self.fail(tab, row, "That conflicts with an existing record.")
        finally:
            self.pending = []
        return None

    def tally(self, kind, row, outcome, before):
        self.counts[kind][outcome] += 1
        label = (model_label(type(row)), row.pk)
        if outcome == "created":
            self.created.append(label)
        elif outcome in ("updated", "archived") and label not in self.updated:
            self.updated[label] = before

    # matching --------------------------------------------------------------------------------------------
    def find(self, kind_name, column, value, tab, row, **extra):
        """The existing row of the Santé catalog with this natural key (case-insensitive), never a sample.
        A sample with the same key is never touched or reused: it is reported."""
        model = KINDS[kind_name].model
        found = list(scoped(model, self.catalog).filter(**{f"{column}__iexact": value}, **extra))
        real = [r for r in found if not r.is_sample]
        for sample in (r for r in found if r.is_sample):
            self.notes.append(f"{tab} row {row['_row']}: '{value}' has the same name as sample row id "
                              f"{sample.pk} ({kind_name}); the sample is left alone.")
        if len(real) > 1:
            raise v.bad(f"More than one existing {kind_name} row is named '{value}'.", column)
        return real[0] if real else None

    # one editor save -------------------------------------------------------------------------------------
    @staticmethod
    def differs(kind, row, attrs, fks, many):
        for name, value in attrs.items():
            if getattr(row, name) != value:
                return True
        for attr, obj in fks.items():
            if getattr(row, f"{attr}_id") != obj.pk:
                return True
        for name, objs in many.items():
            current = [o.pk for o in kind.get_many(row, name)]
            wanted = [o.pk for o in objs]
            if (current != wanted) if name in kind.through else (set(current) != set(wanted)):
                return True
        return False

    @staticmethod
    def current(row):
        """Published, reviewed, and the live snapshot is what the row says now."""
        if row.status != m.PIC_PUBLISHED or row.reviewed_at is None or row.published_at is None:
            return False
        try:
            return editorial.snapshot(row) == row.published_data
        except ApiError:
            return False

    def upsert(self, kind_name, existing, body):
        """Validate `body` with the editor's rules, then create or update and publish it. Returns
        (row, outcome)."""
        kind = KINDS[kind_name]
        attrs, fks, many = staff_pim._clean(kind, body, existing)
        staff_pim._unique(kind, existing, attrs, fks)
        if existing is not None and self.current(existing) and not self.differs(kind, existing, attrs, fks, many):
            self.pending.append((kind_name, existing, "unchanged", None))
            return existing, "unchanged"
        before = dump(existing) if existing is not None else None
        if existing is not None and existing.status == m.PIC_ARCHIVED:
            existing = editorial.restore(existing, ACTOR)
        row = staff_pim._save(kind, existing, body, ACTOR)
        row = type(row).objects.get(pk=row.pk)
        row = editorial.publish_now(row, ACTOR)
        outcome = "created" if existing is None else "updated"
        self.pending.append((kind_name, row, outcome, before))
        return row, outcome

    def archive_extras(self, kind_name, queryset, keep_ids):
        """'Replace per family': an existing row of the family that the workbook no longer has goes off
        the member API (archived, content kept, before-state in the manifest)."""
        for row in queryset.filter(is_sample=False).exclude(status=m.PIC_ARCHIVED).exclude(pk__in=keep_ids):
            before = dump(row)
            editorial.archive(row, ACTOR)
            self.tally(kind_name, row, "archived", before)

    # reading the workbook ---------------------------------------------------------------------------------
    def media_refused(self, tab, row):
        for column in MEDIA_COLUMNS.get(tab, ()):
            if row.get(column) is not None:
                self.fail(tab, row, f"{column}: media files are not loaded by this command (text only); "
                                    "leave the cell empty and add the file in the editor.")
                return True
        return False

    def lookup_name(self, tab, row, column, names):
        """The family a row names; unknown names are a refusal at the row."""
        name = row.get(column)
        if not isinstance(name, str):
            raise v.bad("This is required.", column)
        entry = names.get(name.strip().lower())
        if entry is None:
            raise v.bad(f"No product named '{name}' in the Products tab.", column)
        return entry

    def run(self):
        self.read_products()
        self.load_categories()
        self.load_ingredients()
        self.load_topics()
        self.gather_sections()
        self.load_families()
        self.load_variants()
        self.load_research()
        self.load_product_topics()
        self.load_faqs()
        self.load_claims()
        self.load_resources()
        self.load_certifications()
        for tab in self.rows("Videos"):
            self.fail("Videos", tab, "Videos are not loaded by this command (Bunny links are added in the editor).")
        return self

    # families: the Products tab and everything that feeds a family's content ----------------------------
    def read_products(self):
        for position, row in enumerate(self.rows("Products"), start=1):
            name = row.get("Product name")
            if not isinstance(name, str):
                self.fail("Products", row, "Product name: This is required.")
                continue
            key = name.strip().lower()
            if key in self.fams:
                self.fail("Products", row, f"Product name: duplicate of Products row {self.fams[key].row['_row']}.")
                continue
            self.fams[key] = Family(key=key, ref=f"Products row {row['_row']}", row=row, position=position)
            self.media_refused("Products", row)
        # the slug related products point at: the first variant of the family (Variants tab order)
        for row in self.rows("Variants"):
            name, sku = row.get("Product"), row.get("SKU")
            entry = self.fams.get(name.strip().lower()) if isinstance(name, str) else None
            if entry is None or entry.variant_slug or not isinstance(sku, str):
                continue
            product = CatalogProduct.objects.filter(catalog=self.catalog, code=sku).first()
            if product is not None:
                entry.variant_slug = self.variant_slug(product)

    def variant_slug(self, product):
        existing = m.ProductVariant.objects.filter(product=product, is_sample=False).first()
        return existing.slug if existing else slugify(product.name)

    def gather(self, tab, build):
        """Read one child tab. `build(row)` returns (section, item) and raises ApiError for a bad cell, so a
        refusal names the row. A section loads whole or not at all (see close_sections)."""
        for row in self.rows(tab):
            entry = None
            try:
                entry = self.lookup_name(tab, row, "Product", self.fams)
                if self.media_refused(tab, row):
                    raise ApiError("invalid_request", self.rejected[(tab, row["_row"])])
                section, item = build(row)
            except ApiError as refusal:
                self.fail(tab, row, describe(refusal))
                if entry is not None:
                    entry.bad.setdefault(tab, row["_row"])
                    entry.children.append((tab, row["_row"]))
                continue
            data = entry.sections.setdefault(section, {"items": [], "rows": []})
            data["items"].append(item)
            data["rows"].append((tab, row["_row"]))
            entry.children.append((tab, row["_row"]))

    def close_sections(self):
        """If one row of a tab was refused for a family, that family's other rows of the tab are refused too,
        naming it, and the sections they feed are not loaded (never half a nutrition table)."""
        for entry in self.fams.values():
            for tab, first in entry.bad.items():
                for name, data in list(entry.sections.items()):
                    mine = [r for r in data["rows"] if r[0] == tab]
                    if not mine:
                        continue
                    for t, n in mine:
                        self.fail(t, n, f"Blocked by {tab} row {first}: a section is loaded whole or not at all.")
                    del entry.sections[name]
                    self.notes.append(f"{entry.row.get('Product name')}: section '{name}' not loaded "
                                      f"({tab} row {first} was refused).")

    def gather_sections(self):
        C = v.CONTENT

        def optional(row, column):
            return as_text(row.get(column), column)

        def highlight(r):
            item = put({"text": optional(r, "Highlight text")}, "icon", optional(r, "Icon")) | {"enabled": True}
            C["highlights"]([item], "Highlights")
            return "highlights", item

        def benefit(r):
            item = put(put({"title": optional(r, "Benefit title")}, "text", optional(r, "Benefit text")),
                       "icon", optional(r, "Icon")) | {"enabled": True}
            C["benefits"]([item], "Benefits")
            return "benefits", item

        def fact(r):
            item = put({"label": optional(r, "Label"), "value": optional(r, "Value")},
                       "icon", optional(r, "Icon")) | {"enabled": True}
            C["quick_facts"]([item], "Quick Facts")
            return "quick_facts", item

        def nutrition(r):
            item = {"label": optional(r, "Nutrient")}
            for column, key in (("Amount", "amount"), ("Unit", "unit"), ("% Daily Value", "dv")):
                put(item, key, r.get(column))
            item["enabled"] = True
            C["nutrition"]({"rows": [item]}, "Nutrition")
            return "nutrition_rows", item

        def step(r):
            item = put(put({}, "title", optional(r, "Step title")), "text", optional(r, "Step text"))
            item["enabled"] = True
            C["usage"]({"steps": [item]}, "Usage Steps")
            return "usage_steps", item

        def talk(r):
            kind = (optional(r, "Type") or "").lower()
            body = optional(r, "Talking point OR customer question")
            if kind == "talking point":
                item, section = {"text": body, "enabled": True}, "talking_points"
            elif kind == "customer question":
                item = put({"question": body, "enabled": True}, "response",
                           optional(r, "Approved response (questions only)"))
                section = "customer_questions"
            else:
                raise v.bad("Use Talking point or Customer question.", "Type")
            C[section]([item], "Distributor Talk")
            return section, item

        def claim(r):
            key = CLAIM_TYPES.get((optional(r, "Type") or "").lower())
            if key is None:
                raise v.bad("Use Approved, Recommended, Needs context, Avoid or Disclaimer.", "Type")
            text = optional(r, "Claim text")
            v.strings(30, 300)([text if text is not None else ""], "Claim text")
            return "claims", {"key": key, "text": text}

        def link(r):
            name = optional(r, "Ingredient name")
            ingredient = self.ingredients.get((name or "").lower())
            if ingredient is None:
                raise v.bad(f"No ingredient named '{name}' in the Ingredients tab.", "Ingredient name")
            if ingredient["rejected"]:
                raise v.bad(f"Depends on Ingredients row {ingredient['row']}, which was rejected.", "Ingredient name")
            order = whole(r.get("Order"), "Order")
            if isinstance(order, bool) or not isinstance(order, int) or order < 1:
                raise v.bad("Use a whole number from 1.", "Order")
            return "ingredients", {"ingredient": ingredient, "order": order}

        for tab, build in (("Highlights", highlight), ("Benefits", benefit), ("Quick Facts", fact),
                           ("Nutrition", nutrition), ("Usage Steps", step), ("Distributor Talk", talk),
                           ("Claims Guide", claim), ("Product Ingredients", link)):
            self.gather(tab, build)
        for entry in self.fams.values():  # an ingredient listed twice for one product
            data = entry.sections.get("ingredients")
            seen = {}
            for item, (tab, number) in zip(data["items"] if data else [], data["rows"] if data else []):
                first = seen.setdefault(item["ingredient"]["name"].lower(), number)
                if first != number:
                    self.fail(tab, number, f"Ingredient name: listed twice for this product (row {first}).")
                    entry.bad.setdefault(tab, number)
        self.close_sections()

    def family_content(self, entry):
        """The content sections of a family, from its Products row and the child tabs."""
        row, content = entry.row, {}

        def set_(key, value):
            if value is not None and value != [] and value != {}:
                content[key] = value
        set_("about", put({}, "blocks", paragraphs(row.get("About this product"), "About this product")))
        set_("dietary", commas(row.get("Dietary labels"), "Dietary labels"))
        set_("full_list", as_text(row.get("Full ingredients list"), "Full ingredients list"))
        set_("quality", put({}, "blocks", paragraphs(row.get("Quality / manufacturing"), "Quality / manufacturing")))
        set_("health_intro", as_text(row.get("Health intro"), "Health intro"))
        set_("research_summary", as_text(row.get("Research summary"), "Research summary"))
        seo = put(put({}, "title", as_text(row.get("SEO title"), "SEO title")), "description",
                  as_text(row.get("SEO description"), "SEO description"))
        set_("seo", seo)
        related = commas(row.get("Related products"), "Related products")
        if related:
            slugs = []
            for name in related:
                target = self.fams.get(name.lower())
                if target is None:
                    raise v.bad(f"No product named '{name}' in the Products tab.", "Related products")
                if not target.variant_slug:
                    raise v.bad(f"'{name}' has no variant to link to (Variants tab).", "Related products")
                slugs.append(target.variant_slug)
            content["related"] = slugs

        def live(name):
            data = entry.sections.get(name)
            return data["items"] if data and not data.get("blocked") else []
        set_("highlights", live("highlights"))
        set_("benefits", live("benefits"))
        set_("quick_facts", live("quick_facts"))
        set_("talking_points", live("talking_points"))
        set_("customer_questions", live("customer_questions"))
        nutrition = put(put({}, "serving_size", as_text(row.get("Serving size"), "Serving size")),
                        "servings", row.get("Servings per pack"))
        put(nutrition, "rows", live("nutrition_rows") or None)
        set_("nutrition", nutrition)
        usage = put(put({}, "recommended", as_text(row.get("Recommended use"), "Recommended use")),
                    "storage", as_text(row.get("Storage"), "Storage"))
        put(usage, "precautions", lines(row.get("Precautions"), "Precautions"))
        put(usage, "steps", live("usage_steps") or None)
        set_("usage", usage)
        return content

    # ingredients and topics: reused by families ----------------------------------------------------------
    def duplicate(self, tab, row, seen, key, column):
        """The second row with the same natural key is refused (the first one wins)."""
        first = seen.setdefault(key.strip().lower(), row["_row"])
        if first != row["_row"]:
            self.fail(tab, row, f"{column}: duplicate of {tab} row {first}.")
            return True
        return False

    def load_categories(self):
        """Make sure the four categories exist. One that exists (non-sample) is left exactly as it is, whatever
        its name; a missing one is created and published. A code held only by a sample is left to the families,
        which are rejected naming it."""
        for order, (code, name) in enumerate(CATEGORIES, start=1):
            found = list(m.ProductCategory.objects.filter(catalog=self.catalog, code=code))
            if any(not c.is_sample for c in found):
                self.counts["categories"]["unchanged"] += 1
                continue
            if found:
                continue
            self.pending = []
            try:
                with transaction.atomic():
                    self.upsert("categories", None, {"code": code, "slug": slugify(name), "name": name, "order": order})
                for entry in self.pending:
                    self.tally(*entry)
            except (ApiError, IntegrityError) as refusal:
                self.notes.append(f"Category '{code}' was not created: "
                                  f"{describe(refusal) if isinstance(refusal, ApiError) else 'conflict'}")
            finally:
                self.pending = []

    def load_ingredients(self):
        seen = {}
        for position, row in enumerate(self.rows("Ingredients"), start=1):
            name = row.get("Ingredient name")
            if not isinstance(name, str):
                self.fail("Ingredients", row, "Ingredient name: This is required.")
                continue
            if self.duplicate("Ingredients", row, seen, name, "Ingredient name"):
                continue
            if self.media_refused("Ingredients", row):
                reason = self.rejected[("Ingredients", row["_row"])]
                self.ingredients[name.strip().lower()] = {
                    "name": name, "row": row["_row"], "obj": None, "rejected": reason}
                continue

            def go(row=row, name=name, position=position):
                existing = self.find("ingredients", "name", name, "Ingredients", row)
                body = {"name": name, "order": position}
                put(body, "role", as_text(row.get("Role"), "Role"))
                put(body, "short", as_text(row.get("Short description"), "Short description"))
                put(body, "detail_blocks", paragraphs(row.get("Details"), "Details"))
                put(body, "precautions", lines(row.get("Precautions"), "Precautions"))
                if existing is None:
                    body["slug"] = slugify(name)
                return self.upsert("ingredients", existing, body)[0]
            obj = self.attempt("Ingredients", row, go)
            self.ingredients[name.strip().lower()] = {
                "name": name, "row": row["_row"], "obj": obj,
                "rejected": "" if obj is not None else self.rejected.get(("Ingredients", row["_row"]), "refused")}

    def load_topics(self):
        seen = {}
        for position, row in enumerate(self.rows("Health Topics"), start=1):
            name = row.get("Topic name")
            if not isinstance(name, str):
                self.fail("Health Topics", row, "Topic name: This is required.")
                continue
            if self.duplicate("Health Topics", row, seen, name, "Topic name") or self.media_refused(
                    "Health Topics", row):
                continue

            def go(row=row, name=name, position=position):
                existing = self.find("topics", "name", name, "Health Topics", row)
                body = {"name": name, "order": position}
                put(body, "icon", as_text(row.get("Icon"), "Icon"))
                put(body, "short_description", as_text(row.get("Short description"), "Short description"))
                put(body, "intro", as_text(row.get("Intro"), "Intro"))
                put(body, "why_it_matters", as_text(row.get("Why it matters"), "Why it matters"))
                put(body, "general_precautions", lines(row.get("General precautions"), "General precautions"))
                if existing is None:
                    body["slug"] = slugify(name)
                return self.upsert("topics", existing, body)[0]
            self.topics[name.strip().lower()] = {"row": row["_row"], "obj": self.attempt("Health Topics", row, go)}

    # families ----------------------------------------------------------------------------------------------
    def load_families(self):
        categories = {}
        for entry in self.fams.values():
            row = entry.row
            if (("Products", row["_row"]) in self.rejected):
                entry.rejected = self.rejected[("Products", row["_row"])]
                self.cascade(entry)
                continue

            def go(entry=entry, row=row):
                code = as_text(row.get("Category"), "Category")
                if not code:
                    raise v.bad("This is required.", "Category")
                if code not in categories:
                    found = list(m.ProductCategory.objects.filter(catalog=self.catalog, code=code))
                    real = [c for c in found if not c.is_sample]
                    if not real:
                        held = " (the only row with this code is a sample)" if found else ""
                        raise v.bad(f"The category '{code}' does not exist in the Santé catalog{held}. "
                                    "Publish it in the editor first.", "Category")
                    categories[code] = real[0]
                existing = self.find("families", "name", row["Product name"], "Products", row)
                body = {"name": row["Product name"], "category": categories[code].pk, "order": entry.position}
                put(body, "tagline", as_text(row.get("Tagline"), "Tagline"))
                put(body, "short_description", as_text(row.get("Short description"), "Short description"))
                put(body, "keywords", commas(row.get("Keywords"), "Keywords"))
                body["content"] = self.family_content(entry)
                links = entry.sections.get("ingredients")
                if links and not links.get("blocked"):
                    ordered = sorted(zip(links["items"], links["rows"]), key=lambda p: (p[0]["order"], p[1][1]))
                    objs = [p[0]["ingredient"]["obj"] for p in ordered]
                    body["ingredients"] = [o.pk for o in objs]
                if existing is None:
                    body["slug"] = slugify(row["Product name"])
                return self.upsert("families", existing, body)[0]
            entry.obj = self.attempt("Products", row, go)
            if entry.obj is None:
                entry.rejected = self.rejected.get(("Products", row["_row"]), "")
                self.cascade(entry)

    def cascade(self, entry):
        """Rows that feed a rejected family are refused too, naming it."""
        for tab, number in entry.children:
            self.fail(tab, number, f"Depends on {entry.ref}, which was rejected.")

    def family_of(self, tab, row, column="Product"):
        entry = self.lookup_name(tab, row, column, self.fams)
        if entry.rejected or entry.obj is None:
            raise v.bad(f"Depends on {entry.ref}, which was rejected.", column)
        return entry

    def families_named(self, tab, row, column, names):
        entries = []
        for name in names:
            target = self.fams.get(name.lower())
            if target is None:
                raise v.bad(f"No product named '{name}' in the Products tab.", column)
            if target.rejected or target.obj is None:
                raise v.bad(f"Depends on {target.ref}, which was rejected.", column)
            entries.append(target)
        return entries

    # variants -----------------------------------------------------------------------------------------------
    def load_variants(self):
        for position, row in enumerate(self.rows("Variants"), start=1):
            def go(row=row, position=position):
                entry = self.family_of("Variants", row)
                sku = as_text(row.get("SKU"), "SKU")
                if not sku:
                    raise v.bad("This is required.", "SKU")
                product = CatalogProduct.objects.filter(catalog=self.catalog, code=sku).first()
                if product is None:
                    raise v.bad("No catalog product has this SKU.", "SKU")
                shown = row.get("Catalog name")
                if shown is not None and shown != product.name:
                    raise v.bad(f"The workbook says '{shown}' but the shop product is '{product.name}'.",
                                "Catalog name")
                existing = m.ProductVariant.objects.filter(product=product).first()
                if existing is not None and existing.is_sample:
                    raise v.bad(f"The shop product already has a sample variant (id {existing.pk}); "
                                "samples are never reused.", "SKU")
                body = {"family": entry.obj.pk, "sku": sku, "order": position}
                put(body, "variant_label", as_text(row.get("Variant label"), "Variant label"))
                put(body, "packaging", as_text(row.get("Packaging"), "Packaging"))
                put(body, "sachets", whole(row.get("Sachets"), "Sachets", text_ok=False))
                put(body, "servings", whole(row.get("Servings"), "Servings", text_ok=False))
                put(body, "featured", yes_no(row.get("Featured"), "Featured"))
                put(body, "is_new", yes_no(row.get("New"), "New"))
                if existing is None:
                    body["slug"] = slugify(product.name)
                return self.upsert("variants", existing, body)[0]
            self.attempt("Variants", row, go)

    # research and its links ---------------------------------------------------------------------------------
    def load_research(self):
        link_order, seen = defaultdict(int), {}
        for position, row in enumerate(self.rows("Research"), start=1):
            title = row.get("Title")
            if not isinstance(title, str):
                self.fail("Research", row, "Title: This is required.")
                continue
            if self.duplicate("Research", row, seen, title, "Title") or self.media_refused("Research", row):
                continue

            def go(row=row, title=title, position=position):
                products = self.families_named("Research", row, "Linked products",
                                               commas(row.get("Linked products"), "Linked products") or [])
                topic_names = commas(row.get("Linked topics"), "Linked topics") or []
                topics = []
                for name in topic_names:
                    topic = self.topics.get(name.lower())
                    if topic is None:
                        raise v.bad(f"No topic named '{name}' in the Health Topics tab.", "Linked topics")
                    if topic["obj"] is None:
                        raise v.bad(f"Depends on Health Topics row {topic['row']}, which was rejected.",
                                    "Linked topics")
                    topics.append(topic["obj"])
                existing = self.find("research", "title", title, "Research", row)
                body = {"title": title, "order": position, "topics": [t.pk for t in topics]}
                for column, key in (("Authors", "authors"), ("Journal", "journal"), ("DOI", "doi"), ("URL", "url"),
                                    ("Study type", "study_type"), ("Scope", "scope"), ("Population", "population"),
                                    ("Formulation studied", "formulation_studied"), ("Summary", "summary"),
                                    ("Findings", "findings"), ("Limitations", "limitations")):
                    put(body, key, as_text(row.get(column), column))
                put(body, "year", whole(row.get("Year"), "Year"))
                put(body, "pubmed_id", row.get("PubMed ID"))
                publication, _ = self.upsert("research", existing, body)
                self.publications[title.lower()] = {"obj": publication, "topics": {t.pk for t in topics}}
                for target in products:
                    link_order[target.key] += 1
                    link = m.ProductResearchLink.objects.filter(family=target.obj, publication=publication,
                                                                is_sample=False).first()
                    saved, _ = self.upsert("product-research", link, {
                        "family": target.obj.pk, "research": publication.pk, "sort_order": link_order[target.key]})
                    self.kept_links[target.key].add(saved.pk)
                return publication
            self.attempt("Research", row, go)
        if not any(tab == "Research" for tab, _ in self.rejected):  # a refused study may be one of the links
            for entry in self.fams.values():
                if entry.obj is not None:
                    self.archive_extras("product-research",
                                        m.ProductResearchLink.objects.filter(family=entry.obj),
                                        self.kept_links[entry.key])

    # product topics -------------------------------------------------------------------------------------------
    def load_product_topics(self):
        order = defaultdict(int)
        kept = defaultdict(set)
        for row in self.rows("Product Topics"):
            def go(row=row):
                entry = self.family_of("Product Topics", row)
                name = as_text(row.get("Topic name"), "Topic name")
                topic = self.topics.get((name or "").lower())
                if topic is None:
                    raise v.bad(f"No topic named '{name}' in the Health Topics tab.", "Topic name")
                if topic["obj"] is None:
                    raise v.bad(f"Depends on Health Topics row {topic['row']}, which was rejected.", "Topic name")
                order[entry.key] += 1
                existing = m.ProductTopic.objects.filter(family=entry.obj, topic=topic["obj"], is_sample=False).first()
                body = {"family": entry.obj.pk, "topic": topic["obj"].pk, "sort_order": order[entry.key]}
                put(body, "relevance", as_text(row.get("Relevance summary"), "Relevance summary"))
                nutrients = lines(row.get("Key nutrients (name: note)"), "Key nutrients (name: note)")
                if nutrients:
                    body["nutrients"] = [dict(zip(("name", "note"), [p.strip() for p in line.split(":", 1)]))
                                         for line in nutrients]
                says = lines(row.get("What research says"), "What research says")
                if says:
                    body["research_says"] = [{"text": line} for line in says]
                put(body, "limitations", as_text(row.get("Evidence limitations"), "Evidence limitations"))
                proves = "Research proves THIS product's benefit?"
                put(body, "establishes_product_benefit", yes_no(row.get(proves), proves))
                avoid = lines(row.get("Claims to avoid"), "Claims to avoid")
                if avoid:
                    body["claims_to_avoid"] = [{"text": line} for line in avoid]
                precautions = lines(row.get("Precautions"), "Precautions")
                if precautions:
                    body["precautions"] = [{"text": line} for line in precautions]
                put(body, "featured", yes_no(row.get("Featured"), "Featured"))
                # a study linked to both this product and this topic is a reference of the product topic
                refs = [p["obj"].pk for p in self.publications.values()
                        if topic["obj"].pk in p["topics"] and m.ProductResearchLink.objects.filter(
                            family=entry.obj, publication=p["obj"], is_sample=False).exists()]
                if refs:
                    body["reference_ids"] = refs
                saved = self.upsert("product-topics", existing, body)[0]
                kept[entry.key].add(saved.pk)
                return saved
            self.attempt("Product Topics", row, go)
        self.archive_family_extras("product-topics", m.ProductTopic, "Product Topics", kept)

    def archive_family_extras(self, kind_name, model, tab, kept, extra=None):
        failed = {self.lookup_key(r) for r in self.rows(tab) if (tab, r["_row"]) in self.rejected}
        for entry in self.fams.values():
            if entry.obj is None or entry.key in failed:
                continue
            queryset = model.objects.filter(family=entry.obj, **(extra or {}))
            self.archive_extras(kind_name, queryset, kept.get(entry.key, set()))

    def lookup_key(self, row):
        name = row.get("Product")
        return name.strip().lower() if isinstance(name, str) else ""

    # faqs, claims ---------------------------------------------------------------------------------------------
    def load_faqs(self):
        order, kept, seen = defaultdict(int), defaultdict(set), {}
        for row in self.rows("FAQs"):
            def go(row=row):
                entry = self.family_of("FAQs", row)
                question = as_text(row.get("Question"), "Question")
                if not question:
                    raise v.bad("This is required.", "Question")
                first = seen.setdefault((entry.key, question.lower()), row["_row"])
                if first != row["_row"]:
                    raise v.bad(f"duplicate of FAQs row {first}.", "Question")
                order[entry.key] += 1
                existing = m.ProductFaq.objects.filter(family=entry.obj, question=question, is_sample=False).first()
                body = {"family": entry.obj.pk, "question": question, "order": order[entry.key]}
                put(body, "answer_blocks", paragraphs(row.get("Answer"), "Answer"))
                put(body, "category", as_text(row.get("FAQ group"), "FAQ group"))
                saved = self.upsert("faqs", existing, body)[0]
                kept[entry.key].add(saved.pk)
                return saved
            self.attempt("FAQs", row, go)
        self.archive_family_extras("faqs", m.ProductFaq, "FAQs", kept)

    def load_claims(self):
        kept = defaultdict(set)
        for entry in self.fams.values():
            data = entry.sections.get("claims")
            if not data or data.get("blocked") or entry.obj is None:
                continue
            claims = defaultdict(list)
            for item in data["items"]:
                claims[item["key"]].append(item["text"])
            first = data["rows"][0]

            wanted = dict(claims)

            def go(entry=entry, claims=wanted):
                items = list(m.DistributorItem.objects.filter(
                    family=entry.obj, kind=m.DistributorItem.CLAIMS, is_sample=False).order_by("order", "pk"))
                existing = items[0] if items else None
                body = {"family": entry.obj.pk, "kind": m.DistributorItem.CLAIMS, "order": 1, "data": claims}
                saved = self.upsert("distributor-items", existing, body)[0]
                kept[entry.key].add(saved.pk)
                return saved
            self.attempt(first[0], {"_row": first[1]}, go)
            if (first[0], first[1]) in self.rejected:
                for t, n in data["rows"]:
                    self.fail(t, n, f"Blocked by {first[0]} row {first[1]}: {self.rejected[(first[0], first[1])]}")
        for entry in self.fams.values():
            data = entry.sections.get("claims")
            if entry.obj is None or (data and (data.get("blocked") or any(r in self.rejected for r in data["rows"]))):
                continue
            self.archive_extras("distributor-items",
                                m.DistributorItem.objects.filter(family=entry.obj, kind=m.DistributorItem.CLAIMS),
                                kept.get(entry.key, set()))

    # marketing resources and certifications ------------------------------------------------------------------
    def load_resources(self):
        seen = {}
        for position, row in enumerate(self.rows("Marketing Resources"), start=1):
            title = row.get("Title")
            if not isinstance(title, str):
                self.fail("Marketing Resources", row, "Title: This is required.")
                continue
            if self.duplicate("Marketing Resources", row, seen, title, "Title") or self.media_refused(
                    "Marketing Resources", row):
                continue

            def go(row=row, title=title, position=position):
                products = self.families_named("Marketing Resources", row, "Linked products",
                                               commas(row.get("Linked products"), "Linked products") or [])
                existing = self.find("marketing-resources", "title", title, "Marketing Resources", row)
                body = {"title": title, "order": position}
                put(body, "type", as_text(row.get("Type"), "Type"))
                put(body, "description", as_text(row.get("Description"), "Description"))
                put(body, "copy_text", as_text(row.get("Caption / copy text"), "Caption / copy text"))
                put(body, "member_visible", yes_no(row.get("Visible to members too?"), "Visible to members too?"))
                if products:
                    body["families"] = [p.obj.pk for p in products]
                return self.upsert("marketing-resources", existing, body)[0]
            self.attempt("Marketing Resources", row, go)

    def load_certifications(self):
        seen = {}
        for position, row in enumerate(self.rows("Certifications"), start=1):
            name = row.get("Certificate name")
            if not isinstance(name, str):
                self.fail("Certifications", row, "Certificate name: This is required.")
                continue
            if self.duplicate("Certifications", row, seen, name, "Certificate name") or self.media_refused(
                    "Certifications", row):
                continue

            def go(row=row, name=name, position=position):
                names = commas(row.get("Linked products"), "Linked products")
                products = (self.families_named("Certifications", row, "Linked products", names) if names
                            else [e for e in self.fams.values() if e.obj is not None])  # blank = all
                existing = self.find("certifications", "name", name, "Certifications", row)
                body = {"name": name, "order": position, "families": [p.obj.pk for p in products]}
                for column, key in (("Issuer", "issuer"), ("Verify URL", "verify_url"), ("Scope", "scope"),
                                    ("Issued (YYYY-MM-DD)", "issued"), ("Expires (YYYY-MM-DD)", "expires")):
                    put(body, key, row.get(column))
                put(body, "number", row.get("Number"))
                return self.upsert("certifications", existing, body)[0]
            self.attempt("Certifications", row, go)

    # reporting --------------------------------------------------------------------------------------------------
    def rejected_by_kind(self):
        out = defaultdict(int)
        for tab, _ in self.rejected:
            out[TAB_KIND[tab]] += 1
        return out

    def report(self, *, dry_run):
        rejected = self.rejected_by_kind()
        out = ["DRY RUN: the whole load ran and was rolled back; nothing was written." if dry_run
               else "APPLIED: everything below was written in one transaction.",
               "",
               f"{'kind':<22}{'created':>8}{'updated':>9}{'unchanged':>11}{'archived':>10}{'rejected':>10}"]
        for kind in KIND_ORDER:
            c = self.counts[kind]
            out.append(f"{kind:<22}{c['created']:>8}{c['updated']:>9}{c['unchanged']:>11}{c['archived']:>10}"
                       f"{rejected.get(kind, 0):>10}")
        out += ["", "rows per tab (accepted / in the file / rejected)"]
        for tab, rows in self.tabs.items():
            bad = sum(1 for r in rows if (tab, r["_row"]) in self.rejected)
            out.append(f"  {tab:<22}{len(rows) - bad:>4} / {len(rows):<4} / {bad}")
        out += ["", f"rejected rows: {len(self.rejected)}"]
        tabs = list(self.tabs)
        order = sorted(self.rejected.items(), key=lambda p: (tabs.index(p[0][0]) if p[0][0] in tabs else 99, p[0][1]))
        out += [f"  {tab} row {number}: {reason}" for (tab, number), reason in order]
        if self.notes:
            out += ["", "notes"] + [f"  {note}" for note in self.notes]
        return "\n".join(out)


def sha256(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


def read_document(path):
    try:
        raw = open(path, "rb").read()
        return hashlib.sha256(raw).hexdigest(), json.loads(raw.decode("utf-8"))
    except (OSError, ValueError):
        raise ApiError("invalid_file", "The file could not be read as JSON.") from None


def run(document, *, apply, allow_rejected=False):
    """One load. A dry run is the same code, rolled back. Returns the Load (counts, rejections, ids)."""
    with transaction.atomic():
        load = Load(document).run()
        if not apply or (load.rejected and not allow_rejected):
            transaction.set_rollback(True)
    return load


def manifest_of(load, sha):
    return {"format": MANIFEST_FORMAT, "file_sha256": sha,
            "created": [{"model": label, "id": pk} for label, pk in load.created],
            "updated": [{"model": label, "id": pk, "before": before} for (label, pk), before in load.updated.items()]}


def reverse(manifest):
    """Restore every updated row from its before-state, then delete the created rows (newest first).
    One transaction. Returns (restored, deleted, missing)."""
    if manifest.get("format") != MANIFEST_FORMAT:
        raise ApiError("invalid_file", f"This is not a {MANIFEST_FORMAT} file.")
    restored = deleted = missing = 0
    with transaction.atomic():
        for entry in manifest["updated"]:
            if restore(django_apps.get_model(entry["model"]), entry["id"], entry["before"]):
                restored += 1
            else:
                missing += 1
        for entry in reversed(manifest["created"]):
            count, _ = django_apps.get_model(entry["model"]).objects.filter(pk=entry["id"]).delete()
            deleted += 1 if count else 0
            missing += 0 if count else 1
    return restored, deleted, missing
