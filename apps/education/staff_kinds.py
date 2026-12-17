"""The record kinds of the HQ Product Information editor: their writable fields, relationships,
labels and how they are read (BE-2). Data, not behaviour: staff_pim.py does the routing and the
saving, staff_validate.py checks every value.
"""
import re

from django.db import transaction
from django.db.models import Count

from apps.catalog.models import Catalog, CatalogProduct
from apps.common import private_files
from apps.common.errors import ApiError

from . import editorial, pic, restricted
from . import models as m
from . import staff_validate as v

CATALOG_KEY = "sante"
CERT_SCOPES = ("product", "facility", "company")
ROW_READONLY = {"id", "label", "status", "is_sample", "live", "created_at", "updated_at", "reviewed_at",
                "published_at", "created_by", "updated_by", "reviewed_by", "published_by", "fields",
                "inherited", "has_unpublished_changes", "product", "info_only", "sku_label", "topic_id", "research_id", "file_restricted", "preview_restricted",
                "reviewer", "last_reviewed", "variant_count", "family_count", "category_name", "category", "faqs",
                "distributor_items", "doi_url", "pubmed_url", "families", "item_count", "group"}


def catalog():
    row = Catalog.objects.filter(template_key=CATALOG_KEY).first()
    if row is None:
        raise ApiError("not_found", "The Santé catalog does not exist.", status=404)
    return row


def scoped(model, catalog_row):
    """Every row of the Santé catalog; child rows through their family."""
    if hasattr(model, "catalog"):
        return model.objects.filter(catalog=catalog_row)
    return model.objects.filter(family__catalog=catalog_row)


class Kind:
    def __init__(self, name, model, label, **config):
        self.name, self.model, self.label = name, model, label
        self.plain = config.get("plain", {})          # name -> check
        # name -> (kind name, required[, model attribute when it differs from the wire name])
        self.fks = {n: (c[0], c[1], c[2] if len(c) > 2 else n) for n, c in config.get("fks", {}).items()}
        # name -> kind name, or (kind name, model attribute)
        self.many = {n: (c, n) if isinstance(c, str) else c for n, c in config.get("many", {}).items()}
        self.special = config.get("special", {})      # name -> fn(row, value, field, attrs) -> attrs
        self.required = config.get("required", ())
        self.create_only = config.get("create_only", ())
        self.locked_fks = config.get("locked_fks", ())
        self.unique = config.get("unique", ())
        self.heavy = set(config.get("heavy", ()))     # left out of list rows
        self.select = config.get("select", ())
        self.search = config.get("search", ())
        self.filters = config.get("filters", {})
        self.text_filters = config.get("text_filters", {})  # name -> (lookup, check)
        self.annotate = config.get("annotate", {})          # name -> aggregate, counted into list rows
        self.reviewed_many = set(config.get("reviewed_many", ()))  # links kept on the other row: it is re-reviewed
        self.check = config.get("check")              # fn(state) before the row is saved
        self.after = config.get("after")              # fn(state, row) after it is saved
        self.through = config.get("through", {})      # name -> (through model, fk to row, fk to target)
        self.extra = config.get("extra")              # fn(data, row, full)
        self.writable = {*self.plain, *self.fks, *self.many, *self.special}
        self.aliases = {"family_id": "family"} if "family" in self.fks else {}
        if name == "groups":
            self.aliases = {"category_id": "category"}

    def get_many(self, row, name):
        if name in self.through:
            through, owner, target = self.through[name]
            return [getattr(link, target) for link in
                    through.objects.filter(**{owner: row}).select_related(target).order_by("order", "pk")]
        return list(getattr(row, self.many[name][1]).all())

    def set_many(self, row, name, objs):
        """True when the relationship changed."""
        if name in self.through:
            through, owner, target = self.through[name]
            if [o.pk for o in self.get_many(row, name)] == [o.pk for o in objs]:
                return False
            through.objects.filter(**{owner: row}).delete()
            through.objects.bulk_create([through(**{owner: row, target: o, "order": i})
                                         for i, o in enumerate(objs, start=1)])
            return True
        if {o.pk for o in self.get_many(row, name)} == {o.pk for o in objs}:
            return False
        getattr(row, self.many[name][1]).set(objs)
        return True


KINDS = {}


def _lookup(kind_name, value, field):
    if isinstance(value, bool) or not isinstance(value, int):
        raise v.bad("Use an id.", field)
    found = scoped(KINDS[kind_name].model, catalog()).filter(pk=value).first()
    if found is None:
        raise v.bad("No such record.", field)
    return found


def lookup_many(kind_name, values, field):
    if not isinstance(values, list) or len(values) > 300 or any(
            isinstance(i, bool) or not isinstance(i, int) for i in values):
        raise v.bad("Use a list of ids.", field)
    ids = list(dict.fromkeys(values))
    found = {r.pk: r for r in scoped(KINDS[kind_name].model, catalog()).filter(pk__in=ids)}
    if len(found) != len(ids):
        raise v.bad("Some of these records do not exist.", field)
    return [found[i] for i in ids]


lookup = _lookup


# labels ---------------------------------------------------------------------------------------

def _variant_label(row):
    name = row.product.name if row.product is not None else row.family.name
    return f"{name} ({row.variant_label})" if row.variant_label else name


LABELS = {
    "categories": lambda r: r.name, "families": lambda r: r.name, "variants": _variant_label,
    "ingredients": lambda r: r.name, "topics": lambda r: r.name, "research": lambda r: r.title,
    "product-topics": lambda r: f"{r.family.name} / {r.topic.name}",
    "product-research": lambda r: f"{r.family.name} / {r.publication.title[:60]}", "faqs": lambda r: r.question[:80],
    "distributor-items": lambda r: f"{r.get_kind_display()}: {r.family.name}",
    "marketing-resources": lambda r: r.title, "certifications": lambda r: r.name,
    "groups": lambda r: r.title,
}


def label_of(kind_name, row):
    return LABELS[kind_name](row)


def ref(kind_name, row):
    return {"id": row.pk, "label": label_of(kind_name, row)}


# special writes -------------------------------------------------------------------------------

def _video_keys(sections):
    """[(path, key)] of every video media key a content or override section holds."""
    found = []
    for section, value in (sections or {}).items():
        if section == "videos" and isinstance(value, list):
            found += [(f"{section}[{i}].key", r["key"]) for i, r in enumerate(value) if r.get("key")]
        elif section == "featured_video" and value:
            found.append((section, value))
        elif section == "usage" and isinstance(value, dict):
            found += [(f"usage.steps[{i}].video_key", r["video_key"])
                      for i, r in enumerate(value.get("steps") or []) if r.get("video_key")]
        elif section == "gallery" and isinstance(value, list):
            found += [(f"gallery[{i}].key", r["key"]) for i, r in enumerate(value)
                      if r.get("kind") == "video" and r.get("key")]
    return found


def _assert_video_rows(sections, prefix):
    """A video key must name a video row of the media library (a Bunny Stream link): a missing row or
    a row of another kind is a 400 on that field."""
    wanted = _video_keys(sections)
    have = set(m.PicMedia.objects.filter(catalog=catalog(), kind=m.PicMedia.VIDEO,
                                         key__in=[k for _, k in wanted]).values_list("key", flat=True))
    for path, key in wanted:
        if key not in have:
            raise v.bad("Choose a video from the media library.", f"{prefix}.{path}")


def _content(row, value, field, attrs):
    patch = v.content_patch(row.content if row else {}, value)
    _assert_video_rows({k: patch[k] for k in value if k in patch}, "content")
    return {"content": patch}


def _overrides(row, value, field, attrs):
    patch = v.overrides_patch(row.overrides if row else {}, value)
    _assert_video_rows({k: patch["set"][k] for k in value if k in patch["set"]}, "overrides")
    return {"overrides": patch}


def _info_only(row, value, field, attrs):
    """`info_only: true` on create makes a variant with no catalog product (PIC-INFO-ONLY): its own `sku`
    and `image_key`, no price, stock or order. Fixed at create."""
    if not isinstance(value, bool):
        raise v.bad("Use true or false.", field)
    if row is not None and value != (row.product is None):
        raise v.bad("This cannot be changed after the variant is created.", field, code="field_locked", status=409)
    return {"_info_only": True} if value else {}


def _sku(row, value, field, attrs):
    if attrs.get("_info_only") or (row is not None and row.product is None):
        if value in (None, ""):  # blank: the shop link then comes from the shop_sku override
            return {"sku": ""}
        code = v.sku_code(value, field)
        taken = (m.ProductVariant.objects.filter(catalog=catalog(), sku=code).exclude(pk=row.pk if row else None).exists()
                 or CatalogProduct.objects.filter(catalog=catalog(), code=code).exists())
        if taken:
            raise v.bad("That SKU is already used.", field, code="sku_taken", status=409)
        return {"sku": code}
    code = v.text(64, required=True)(value, field).upper()
    if row is not None:
        if code != row.product.code:
            raise v.bad("The SKU cannot be changed after the variant is created.", field, code="sku_locked", status=409)
        return {}
    product = CatalogProduct.objects.filter(catalog=catalog(), code=code).first()
    if product is None:
        raise v.bad("No catalog product has this SKU.", field)
    if m.ProductVariant.objects.filter(product=product).exists():
        raise v.bad("That catalog product already has a variant.", field, code="sku_taken", status=409)
    return {"product": product}


def _check_variant(state):
    """Only an info-only variant has its own photo (a product-linked one shows its catalog product's)."""
    row, attrs = state["row"], state["attrs"]
    info_only = bool(attrs.get("_info_only")) or (row is not None and row.product is None)
    if not info_only and attrs.get("image_key"):
        raise v.bad("Only an info-only variant has its own photo.", "image_key")


NAME_MSG = "Use 1 to 120 characters."


def _name(row, value, field, attrs):
    """The variant's display name is the linked catalog product's: checked here like the catalog's
    own `name` (trimmed, 1 to 120), written by staff_pim._save to the product. A new variant takes
    the product of its SKU, so it has no name to send."""
    if row is None or row.product is None:  # an info-only variant is named by its family
        raise v.bad("Unknown field.", field)
    if not isinstance(value, str):
        raise v.bad(NAME_MSG, field)
    value = value.strip()
    if not 1 <= len(value) <= 120:
        raise v.bad(NAME_MSG, field)
    v._plain(value, field)
    return {"_product_name": value}


def _related_topics(row, value, field, attrs):
    topics = lookup_many("topics", value, field)
    return {"related_topics": [t.slug for t in topics if row is None or t.pk != row.pk]}


def _sort_order(row, value, field, attrs):
    return {"order": v.integer(1, 9999)(value, field)}


def _relevance(row, value, field, attrs):
    return {"summary": v.text(300)(value, field)}


def _evidence(key, check):
    def apply(row, value, field, attrs):
        current = dict(attrs.get("evidence") or (row.evidence if row else None) or {})
        current[key] = check(value, field)
        return {"evidence": current}
    return apply


def _approved_responses(row, value, field, attrs):
    rows = v.rows({"question": v.text(300, required=True), "response": v.text(2000)}, 30)(value, field)
    return {"talking_guide": [{"q": r["question"], "a": r.get("response", "")} for r in rows]}


def _text_rows(attr):
    def apply(row, value, field, attrs):
        rows = v.rows({"text": v.text(300, required=True)}, 30)(value, field)
        return {attr: [r["text"] for r in rows]}
    return apply


def _distributor_data(row, value, field, attrs):
    kind = attrs.get("kind") or (row.kind if row else None)
    schema = {
        m.DistributorItem.QA: {"question": v.text(500, required=True), "response": v.text(3000),
                               "explanation": v.text(3000), "topic": v.text(120), "source": v.text(300),
                               "internal_notes": v.text(3000)},
        m.DistributorItem.GUIDE: {"title": v.text(200), "blocks": v.blocks},
        m.DistributorItem.CLAIMS: {k: v.strings(30, 300) for k in
                                   ("approved", "recommended", "needs_context", "avoid", "disclaimers")},
    }[kind]
    return {"data": v.obj(schema)(value, field)}


# display groups ---------------------------------------------------------------------------------

OPTION_KEY_RE = re.compile(r"^[a-z0-9]+([_-][a-z0-9]+)*$")


def OPTION_KEY(value, field):
    """An option or value key: lower-case letters and digits, single _ or - between, at most 40."""
    value = v.text(40, required=True)(value, field)
    if not OPTION_KEY_RE.fullmatch(value):
        raise v.bad("Use lower-case letters and numbers, with single hyphens or underscores between them.", field)
    return value


def _option_groups(row, value, field, attrs):
    """[{key, label, values: [{key, label}]}]: shape, unique keys, plain text."""
    if not isinstance(value, list) or len(value) > 6:
        raise v.bad("Use a list of at most 6 option groups.", field)
    out, seen = [], set()
    for i, raw in enumerate(value):
        path = f"{field}[{i}]"
        one = v.obj({"key": OPTION_KEY, "label": v.text(60, required=True),
                     "values": lambda val, f: _option_values(val, f)})(raw, path)
        for name in ("key", "label", "values"):
            if name not in one:
                raise v.bad("This is required.", f"{path}.{name}")
        if one["key"] in seen:
            raise v.bad("This option key is already used.", f"{path}.key")
        seen.add(one["key"])
        out.append({"key": one["key"], "label": one["label"], "values": one["values"]})
    return {"option_groups": out}


def _option_values(value, field):
    if not isinstance(value, list) or not 1 <= len(value) <= 20:
        raise v.bad("Use 1 to 20 values.", field)
    out, seen = [], set()
    for i, raw in enumerate(value):
        path = f"{field}[{i}]"
        one = v.obj({"key": OPTION_KEY, "label": v.text(80, required=True)})(raw, path)
        for name in ("key", "label"):
            if name not in one:
                raise v.bad("This is required.", f"{path}.{name}")
        if one["key"] in seen:
            raise v.bad("This value key is already used.", f"{path}.key")
        seen.add(one["key"])
        out.append(one)
    return out


def _group_items(row, value, field, attrs):
    """The members, as {variant, options, order}; `sku`, `name` and `variant_label` are echoes and ignored."""
    if not isinstance(value, list) or len(value) > 60:
        raise v.bad("Use a list of at most 60 members.", field)
    out = []
    for i, raw in enumerate(value):
        path = f"{field}[{i}]"
        if not isinstance(raw, dict):
            raise v.bad("Use an object.", path)
        extra = set(raw) - {"variant_id", "options", "order", "sku", "name", "variant_label"}
        if extra:
            raise v.bad(f"Unknown key: {min(extra)}.", f"{path}.{min(extra)}")
        if "variant_id" not in raw:
            raise v.bad("This is required.", f"{path}.variant_id")
        options = raw.get("options", {})
        if not isinstance(options, dict) or any(not isinstance(k, str) or not isinstance(x, str)
                                               for k, x in options.items()):
            raise v.bad("Use an object of option key to value key.", f"{path}.options")
        out.append({"variant": lookup("variants", raw["variant_id"], f"{path}.variant_id"), "options": options,
                    "order": v.integer(1, 9999)(raw.get("order", i + 1), f"{path}.order")})
    return {"_items": out}


def _default_variant(row, value, field, attrs):
    if value is None:
        return {"_default": None}
    return {"_default": lookup("variants", value, field)}


def _group_state(state):
    """The option groups, members and default that the saved group will have: what was sent, else
    what is stored."""
    row, attrs = state["row"], state["attrs"]
    groups = attrs["option_groups"] if "option_groups" in attrs else (row.option_groups if row else []) or []
    if "_items" in attrs:
        items = [(i["variant"], i["options"], i["order"]) for i in attrs["_items"]]
    elif row is not None:
        items = [(i.variant, i.options or {}, i.order) for i in row.items.select_related("variant")]
    else:
        items = []
    if "_default" in attrs:
        default = attrs["_default"]
    else:
        default = row.default_variant if row else None
    return groups, items, default


def _check_group(state):
    """Cross-field checks, each error keyed by the field to fix."""
    row = state["row"]
    groups, items, default = _group_state(state)
    sent_items = "_items" in state["attrs"]
    category = state["fks"].get("category") or (row.category if row else None)
    allowed = {og["key"]: {val["key"] for val in og["values"]} for og in groups}
    seen_combos, seen_variants = {}, set()
    for i, (variant, options, _) in enumerate(items):
        base = f"items[{i}]"
        if variant.pk in seen_variants:
            raise v.bad("This variant is listed twice.", f"{base}.variant_id", code="duplicate")
        seen_variants.add(variant.pk)
        if category is not None and variant.family.category_id != category.pk:
            raise v.bad("This product is in another category than the group.", f"{base}.variant_id",
                        code="variant_category")
        other = m.ProductDisplayGroupItem.objects.filter(variant=variant).exclude(
            group_id=row.pk if row else None).select_related("group").first()
        if other is not None and sent_items:
            raise v.bad(f"This variant is already in the group {other.group.title}.", f"{base}.variant_id",
                        code="variant_in_group", status=409)
        for key, value in options.items():
            if key not in allowed:
                raise v.bad("No such option.", f"{base}.options.{key}")
            if value not in allowed[key]:
                raise v.bad("No such value for this option.", f"{base}.options.{key}")
        for key in allowed:
            if key not in options:
                raise v.bad("Choose a value for this option.", f"{base}.options.{key}")
        combo = tuple(sorted(options.items()))
        if combo in seen_combos:
            raise v.bad("Another member already has this combination.", f"{base}.options", code="duplicate_combination")
        seen_combos[combo] = i
    if default is not None and default.pk not in seen_variants:
        raise v.bad("The default must be a member of the group.", "default_variant_id")


def _after_group(state, row):
    """Writes the members and the default (after the row exists). True when either changed."""
    attrs = state["attrs"]
    changed = False
    if "_items" in attrs:
        wanted = [(i["variant"].pk, i["options"], i["order"]) for i in attrs["_items"]]
        current = [(i.variant_id, i.options or {}, i.order) for i in row.items.order_by("order", "pk")]
        if wanted != current:
            row.items.all().delete()
            m.ProductDisplayGroupItem.objects.bulk_create(
                [m.ProductDisplayGroupItem(group=row, variant=i["variant"], options=i["options"], order=i["order"])
                 for i in attrs["_items"]])
            changed = True
    if "_default" in attrs:
        default = attrs["_default"]
        if (default.pk if default else None) != row.default_variant_id:
            row.default_variant = default
            row.save(update_fields=["default_variant"])
            changed = True
    return changed


def _group_extra(data, row, full):
    data["item_count"] = _count(row, "n_items", "items")
    data["category_name"] = row.category.name
    if not full:
        return
    data["option_groups"] = row.option_groups or []
    data["default_variant_id"] = row.default_variant_id
    data["items"] = [{"variant_id": i.variant_id, "sku": i.variant.product.code if i.variant.product else i.variant.sku,
                      "name": i.variant.product.name if i.variant.product else i.variant.family.name,
                      "variant_label": i.variant.variant_label, "options": i.options or {}, "order": i.order}
                     for i in row.items.select_related("variant", "variant__product", "variant__family").order_by("order", "pk")]


# checks and after-save hooks ------------------------------------------------------------------

def _check_resource(state):
    row, attrs = state["row"], state["attrs"]
    state["old_keys"] = {n: getattr(row, n) for n in ("file_key", "preview_key")} if row else {}

    def final(name, default):
        return attrs[name] if name in attrs else (getattr(row, name) if row else default)

    visible = final("member_visible", False)
    for name in ("file_key", "preview_key"):
        if restricted.is_private(attrs.get(name)):
            raise v.bad("Upload a restricted file with the file route; its key cannot be set here.", name)
        key = final(name, "")
        if key and not restricted.is_private(key) and not visible:
            raise v.bad("A distributor-only file must be uploaded as a restricted file, not set by public key.", name,
                        code="restricted_file_required")


def _after_resource(state, row):
    for name, old in (state.get("old_keys") or {}).items():
        if old and restricted.is_private(old) and getattr(row, name) != old:
            transaction.on_commit(lambda key=old: private_files.discard(key))


def _check_certification(state):
    row, attrs = state["row"], state["attrs"]
    issued = attrs.get("issued", row.issued if row else None)
    expires = attrs.get("expires", row.expires if row else None)
    if issued and expires and expires < issued:
        raise v.bad("The expiry date is before the issue date.", "expires")


# reading ----------------------------------------------------------------------------------------

def _variant_extra(data, row, full):
    product = row.product
    data["info_only"] = product is None
    if product is None:
        data["sku"] = row.sku
        data["product"] = None
    else:
        data["sku"] = product.code
        data["product"] = {"id": product.public_id, "code": product.code, "name": product.name}
    data["overrides"] = v.overrides_out(row.overrides)
    data["category"] = ref("categories", row.family.category)
    data["category_name"] = row.family.category.name
    link = getattr(row, "display_group_item", None)
    data["group"] = {"id": link.group_id, "title": link.group.title} if link else None
    if not full:
        data.pop("overrides")
        return
    family = pic_family(row.family)
    internal = row.overrides or {}
    data["fields"], data["inherited"] = {}, {}
    for key in v.OVERRIDE_KEYS:
        value, source = pic.resolve(family, {"overrides": internal}, key)
        data["fields"][key] = {"value": value, "source": source}
        data["inherited"][key] = pic.resolve(family, {}, key)[0]


def pic_family(family):
    """The family as the resolver reads it: its top fields and `content`."""
    return {"tagline": family.tagline, "short_description": family.short_description,
            "content": family.content or {}}


def _count(row, annotated, relation):
    value = getattr(row, annotated, None)
    return value if value is not None else getattr(row, relation).count()


def _category_extra(data, row, full):
    data["family_count"] = _count(row, "n_families", "families")


def _family_extra(data, row, full):
    data["variant_count"] = _count(row, "n_variants", "variants")
    if full:  # owned by the family, written through their own kinds (family_id) or bulk-assign
        data["faqs"] = [ref("faqs", f) for f in row.faqs.all()]
        data["distributor_items"] = [ref("distributor-items", d) for d in row.distributor_items.all()]


def _research_extra(data, row, full):
    data["doi_url"] = f"https://doi.org/{row.doi}" if row.doi else None
    data["pubmed_url"] = f"https://pubmed.ncbi.nlm.nih.gov/{row.pubmed_id}/" if row.pubmed_id else None
    if full:
        families = m.ProductFamily.objects.filter(research_links__publication=row).exclude(
            research_links__status=m.PIC_ARCHIVED).distinct()
        data["families"] = [ref("families", f) for f in families]


def _check_research(state):
    """The year follows the full publication date; a year that disagrees with it is refused."""
    row, attrs = state["row"], state["attrs"]
    day = attrs["published_on"] if "published_on" in attrs else (row.published_on if row else None)
    if day is None:
        return
    if "year" in attrs and attrs["year"] != day.year:
        raise v.bad("The year must match the publication date.", "year")
    attrs["year"] = day.year


def _topic_extra(data, row, full):
    if full:
        topics = m.HealthTopic.objects.filter(catalog=row.catalog, slug__in=row.related_topics or [])
        data["related_topics"] = [ref("topics", t) for t in topics]
    else:
        data.pop("related_topics", None)


def _product_topic_extra(data, row, full):
    data["relevance"], data["sort_order"] = row.summary, row.order
    if not full:
        return
    evidence = row.evidence or {}
    data.update({
        "evidence_types": evidence.get("types", []), "limitations": evidence.get("limitations", ""),
        "establishes_product_benefit": bool(evidence.get("establishes_product_benefit")),
        "approved_responses": [{"question": t.get("q", ""), "response": t.get("a", "")}
                               for t in row.talking_guide or []],
        "claims_to_avoid": [{"text": t} for t in row.claims_to_avoid or []],
        "precautions": [{"text": t} for t in row.precautions or []]})


def _resource_extra(data, row, full):
    for name in ("file_key", "preview_key"):
        private = restricted.is_private(data[name])
        data[name.replace("_key", "_restricted")] = private
        if private:
            data[name] = ""


def has_unpublished_changes(row):
    """True when the row was never published (or is archived), or its draft differs from the live
    snapshot. A row still `published` has not been edited since (every edit sends it back to draft),
    so only the other statuses are compared."""
    if row.published_data is None:
        return True
    if row.status == m.PIC_PUBLISHED:
        return False
    try:
        return editorial.snapshot(row) != row.published_data
    except ApiError:
        return True


def out(kind, row, *, full=True):
    """The wire form of a row: its fields, relationships as {id, label}, and the audit trail."""
    def name_of(user):
        return user.get_username() if user else None

    def stamp(value):
        return value.isoformat() if value else None

    data = {
        "id": row.pk, "label": kind.label(row), "status": row.status, "is_sample": row.is_sample,
        "has_unpublished_changes": has_unpublished_changes(row),
        "live": row.published_at is not None and row.status != m.PIC_ARCHIVED,
        "created_at": stamp(row.created_at), "updated_at": stamp(row.updated_at),
        "reviewed_at": stamp(row.reviewed_at), "published_at": stamp(row.published_at),
        "created_by": name_of(row.created_by), "updated_by": name_of(row.updated_by),
        "reviewed_by": name_of(row.reviewed_by), "published_by": name_of(row.published_by),
        "reviewer": name_of(row.reviewed_by), "last_reviewed": stamp(row.reviewed_at),
    }
    for name in kind.plain:
        if full or name not in kind.heavy:
            value = getattr(row, name)
            data[name] = value.isoformat() if hasattr(value, "isoformat") else value
    for name in kind.special:
        if name in ("content", "related_topics") and not full:
            continue
        if name == "content":
            data["content"] = row.content or {}
        elif name == "related_topics":
            data["related_topics"] = row.related_topics or []
    for name, (target, _, attr) in kind.fks.items():
        data[name] = ref(target, getattr(row, attr))
        data[f"{name}_id"] = getattr(row, f"{attr}_id")
    if full:
        for name, (target, _) in kind.many.items():
            data[name] = [ref(target, o) for o in kind.get_many(row, name)]
    if kind.extra:
        kind.extra(data, row, full)
    return data


def _define():
    text, integer, boolean, media = v.text, v.integer, v.boolean, v.media_key
    order = integer(1, 9999)

    def add(name, model, **config):
        KINDS[name] = Kind(name, model, LABELS[name], **config)

    add("categories", m.ProductCategory, required=("code", "slug", "name"), create_only=("code",),
        plain={"code": v.slug(20), "slug": v.slug(60), "name": text(80, required=True), "icon": v.icon,
               "banner_key": media, "description": text(300), "order": order,
               "tab": v.choice(("sante", "partner"))},
        unique=(("slug",), ("code",)), search=("name", "slug", "code"), extra=_category_extra,
        annotate={"n_families": Count("families", distinct=True)})
    add("families", m.ProductFamily, required=("category", "slug", "name"),
        plain={"slug": v.slug(80), "name": text(120, required=True), "tagline": text(200),
               "short_description": text(2000), "keywords": v.strings(20, 60), "order": order},
        special={"content": _content}, fks={"category": ("categories", True)},
        many={"ingredients": "ingredients", "resources": ("marketing-resources", "resources"),
              "certifications": ("certifications", "certifications")},
        through={"ingredients": (m.FamilyIngredient, "family", "ingredient")},
        reviewed_many=("resources", "certifications"), extra=_family_extra,
        annotate={"n_variants": Count("variants", distinct=True)},
        heavy=("short_description",), unique=(("slug",),), select=("category",),
        search=("name", "slug", "tagline"),
        filters={"category": "category_id", "ingredient": "ingredient_links__ingredient_id"})
    add("variants", m.ProductVariant, required=("family", "slug", "sku"),
        plain={"slug": v.slug(80), "variant_label": text(120), "packaging": text(80),
               "order_url": v.order_url, "order": order, "featured": boolean, "is_new": boolean, "image_key": media,
               "sachets": integer(0, 1000, null=True), "servings": integer(0, 1000, null=True)},
        special={"overrides": _overrides, "info_only": _info_only, "sku": _sku, "name": _name},
        fks={"family": ("families", True)}, check=_check_variant,
        locked_fks=("family",), unique=(("slug",),), extra=_variant_extra,
        select=("family", "product", "family__category", "display_group_item__group"),
        search=("slug", "variant_label", "product__name", "product__code",
                                              "family__name"),
        filters={"category": "family__category_id", "family": "family_id"})
    add("groups", m.ProductDisplayGroup, required=("category", "slug", "title"),
        plain={"slug": v.slug(80), "title": text(120, required=True), "description": text(2000), "order": order},
        special={"option_groups": _option_groups, "items": _group_items, "default_variant_id": _default_variant},
        fks={"category": ("categories", True)}, check=_check_group, after=_after_group, extra=_group_extra,
        annotate={"n_items": Count("items", distinct=True)}, heavy=("description",), unique=(("slug",),),
        select=("category",), search=("title", "slug"), filters={"category": "category_id"})
    add("ingredients", m.Ingredient, required=("slug", "name"),
        plain={"slug": v.slug(80), "name": text(120, required=True), "image_key": media, "short": text(300),
               "detail_blocks": v.blocks, "role": text(200), "precautions": v.strings(20, 300), "order": order},
        heavy=("detail_blocks", "precautions"), unique=(("slug",),), search=("name", "slug"),
        filters={"family": "family_links__family_id"})
    add("topics", m.HealthTopic, required=("slug", "name"),
        plain={"slug": v.slug(80), "name": text(120, required=True), "icon": v.icon, "image_key": media,
               "short_description": text(300), "intro": text(5000), "why_it_matters": text(5000),
               "general_precautions": v.strings(20, 300), "order": order,
               "nutritional_concepts": v.rows({"name": text(120, required=True), "note": text(500)}, 30)},
        special={"related_topics": _related_topics}, many={"reference_ids": ("research", "publications")},
        reviewed_many=("reference_ids",),
        heavy=("intro", "why_it_matters", "general_precautions", "nutritional_concepts"),
        unique=(("slug",),), extra=_topic_extra, search=("name", "slug"),
        filters={"family": "product_links__family_id"})
    add("research", m.ResearchPublication, required=("title",),
        plain={"title": text(300, required=True), "authors": text(300),
               "year": integer(1800, 2100, null=True), "published_on": v.iso_date, "journal": text(200),
               "doi": lambda value, field: _doi(value, field), "pubmed_id": lambda x, f: _pubmed(x, f),
               "url": v.external_url, "document_key": media, "study_type": v.choice(m.PIC_STUDY_TYPES, blank=True),
               "scope": v.choice(v.SCOPES), "subject": text(200), "summary": text(5000),
               "findings": text(5000), "limitations": text(5000), "population": text(300),
               "formulation_studied": text(200), "order": order},
        many={"topics": "topics", "ingredients": "ingredients"}, check=_check_research, extra=_research_extra,
        heavy=("summary", "findings", "limitations"), search=("title", "authors", "journal", "doi", "pubmed_id"),
        filters={"topic": "topics__pk", "ingredient": "ingredients__pk", "year": "year",
                 "family": "product_links__family_id"},
        text_filters={"study_type": ("study_type", v.choice(m.PIC_STUDY_TYPES)),
                      "scope": ("scope", v.choice(v.SCOPES))})
    add("product-topics", m.ProductTopic, required=("family", "topic"),
        plain={"featured": boolean, "nutrients": v.rows({"name": text(120, required=True), "note": text(300)}, 30),
               "research_says": v.rows({"text": text(1000, required=True), "scope": v.choice(v.SCOPES)}, 30),
               "practical": v.blocks},
        special={"relevance": _relevance, "sort_order": _sort_order,
                 "evidence_types": _evidence("types", v.tokens(m.PIC_STUDY_TYPES, 10)),
                 "limitations": _evidence("limitations", text(1000)),
                 "establishes_product_benefit": _evidence("establishes_product_benefit", boolean),
                 "approved_responses": _approved_responses, "claims_to_avoid": _text_rows("claims_to_avoid"),
                 "precautions": _text_rows("precautions")},
        fks={"family": ("families", True), "topic": ("topics", True)}, locked_fks=("family", "topic"),
        many={"ingredient_ids": ("ingredients", "ingredients"), "reference_ids": ("research", "publications")},
        unique=(("family", "topic"),), select=("family", "topic"), extra=_product_topic_extra,
        heavy=("nutrients", "research_says", "practical"),
        search=("family__name", "topic__name", "summary"), filters={"family": "family_id", "topic": "topic_id"})
    add("product-research", m.ProductResearchLink, required=("family", "research"),
        plain={"interpretation": v.blocks, "evidence_scope": v.choice(v.SCOPES), "limitations": text(2000),
               "featured": boolean},
        special={"sort_order": _sort_order},
        fks={"family": ("families", True), "research": ("research", True, "publication")},
        locked_fks=("family", "research"), unique=(("family", "publication"),), select=("family", "publication"),
        extra=lambda data, row, full: data.update({"sort_order": row.order}),
        heavy=("interpretation",), search=("family__name", "publication__title"),
        filters={"family": "family_id", "research": "publication_id"})
    add("faqs", m.ProductFaq, required=("family", "question"),
        plain={"question": text(300, required=True), "answer_blocks": v.blocks, "category": text(30),
               "order": order},
        fks={"family": ("families", True)}, heavy=("answer_blocks",), select=("family",),
        search=("question", "family__name"), filters={"family": "family_id"},
        text_filters={"category": ("category", text(30, required=True))})
    add("distributor-items", m.DistributorItem, required=("family", "kind"), create_only=("kind",),
        plain={"kind": v.choice((m.DistributorItem.QA, m.DistributorItem.GUIDE, m.DistributorItem.CLAIMS)),
               "order": order},
        special={"data": _distributor_data}, fks={"family": ("families", True)}, select=("family",),
        search=("family__name",), filters={"family": "family_id"},
        text_filters={"kind": ("kind", v.choice((m.DistributorItem.QA, m.DistributorItem.GUIDE,
                                                 m.DistributorItem.CLAIMS)))},
        extra=lambda data, row, full: (data.update({"data": row.data or {}}) if full else None))
    add("marketing-resources", m.MarketingResource, required=("title",),
        plain={"title": text(200, required=True), "type": text(30), "thumb_key": media, "file_key": media,
               "preview_key": media, "description": text(300),
               "size_bytes": integer(0, 2 ** 40, null=True), "copy_text": text(5000),
               "member_visible": boolean, "order": order},
        many={"families": "families"}, check=_check_resource, after=_after_resource, extra=_resource_extra,
        heavy=("copy_text",), search=("title", "type", "description"), filters={"family": "families__pk"},
        text_filters={"type": ("type", text(30, required=True))})
    add("certifications", m.Certification, required=("name",),
        plain={"name": text(200, required=True), "issuer": text(200), "number": text(100),
               "issued": v.iso_date, "expires": v.iso_date, "verify_url": v.external_url, "logo_key": media,
               "document_key": media, "scope": v.choice(CERT_SCOPES), "order": order},
        many={"families": "families"}, check=_check_certification, search=("name", "issuer", "number"),
        filters={"family": "families__pk"}, text_filters={"scope": ("scope", v.choice(CERT_SCOPES))})


def _doi(value, field):
    value = v.text(120)(value, field)
    if value and not v.DOI.fullmatch(value):
        raise v.bad("Use a DOI such as 10.1000/xyz123 (no https://doi.org/ prefix).", field)
    return value


def _pubmed(value, field):
    value = v.text(20, number=True)(value, field)
    if value and not value.isdigit():
        raise v.bad("A PubMed ID is digits only.", field)
    return value


_define()
