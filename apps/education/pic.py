"""The Product Information Center read side: the resolver and the member responses.

Everything here reads `published_data` snapshots only (never the editable columns). Content is
master content of the site's Catalog; the site only decides WHICH catalog (catalog_key_for) and
which store articles are shown. No prices, stock, cart or order controls are ever returned.
"""
from contextvars import ContextVar

from django.db.models import Q
from django.http import HttpResponse
from django.utils.text import slugify

from apps.catalog import media
from apps.catalog.models import Catalog
from apps.catalog.services import catalog_key_for
from apps.common import private_files
from apps.common.errors import ApiError
from apps.members.types import is_distributor

from . import models as m
from . import restricted
from .order_link import member_ref_code, order_out, shop_url

PAGE_SIZE = 10
SORTS = ("featured", "name_asc", "name_desc", "recent")
TABS = ("sante", "partner")
MODULES = ("qa", "guide", "research", "marketing", "claims")
SCOPES = {"finished_product", "ingredient", "nutrient", "plant_source", "different_formulation", "general"}

# Keys a variant may override (value from `set`) or intentionally hide (listed in `hidden`).
FAMILY_TOP = {"tagline", "short_description"}


def not_found():
    return ApiError("not_found", "Not found.", status=404, event="object_not_found", reason="missing")


def forbidden():
    return ApiError("forbidden", "Not allowed.", status=403)


# resolver -----------------------------------------------------------------------------------

def resolve(family, variant, key):
    """(value, source) of one inheritable key. `family` and `variant` are published snapshots.
    source: "variant" (override set), "hidden" (intentionally hidden, value None) or "family"."""
    overrides = variant.get("overrides") or {}
    if key in (overrides.get("hidden") or []):
        return None, "hidden"
    values = overrides.get("set") or {}
    if key in values:
        return values[key], "variant"
    return (family.get(key) if key in FAMILY_TOP else (family.get("content") or {}).get(key)), "family"


def is_hidden(variant, key):
    return key in ((variant.get("overrides") or {}).get("hidden") or [])


def _val(family, variant, key):
    value, _ = resolve(family, variant, key)
    return value


# helpers ------------------------------------------------------------------------------------

def live(queryset):
    return queryset.filter(published_at__isnull=False).exclude(status=m.PIC_ARCHIVED)


_ALTS = ContextVar("pic_media_alts", default=None)
_IDS = ContextVar("pic_media_ids", default=None)
_VIDEOS = ContextVar("pic_media_videos", default=None)  # video media rows by key: {url, name}
PREVIEW = ContextVar("pic_preview", default=False)  # the staff preview only: images also carry id and key


def load_alts(catalog):
    """The alt text of the catalog's media rows, read once per member call: an image shows its
    media row's alt unless the field overrides it (gallery items do)."""
    rows = list(m.PicMedia.objects.filter(catalog=catalog, kind=m.PicMedia.IMAGE).values_list("key", "alt", "pk"))
    _ALTS.set({key: alt for key, alt, _ in rows if alt})
    _IDS.set({key: pk for key, _, pk in rows})
    from apps.training.video import bunny_embed_url

    videos = {}
    for key, url, name in m.PicMedia.objects.filter(catalog=catalog, kind=m.PicMedia.VIDEO).values_list(
            "key", "url", "name"):
        embed = bunny_embed_url(url)  # Bunny Stream only; any other link is never sent to a member
        if embed:
            videos[key] = {"url": embed, "name": name}
    _VIDEOS.set(videos)


def catalog_of(site):
    key = catalog_key_for(site)
    catalog = Catalog.objects.filter(template_key=key).first() if key else None
    if catalog is None:
        raise not_found()
    load_alts(catalog)
    return catalog


def image(key, alt=""):
    url = media.url_for(key)
    if not url:
        return None
    out = {"url": url, "alt": (_ALTS.get() or {}).get(key) or alt}
    if PREVIEW.get():
        out.update(id=(_IDS.get() or {}).get(key), key=key)
    return out


def _txt(value):
    return value if isinstance(value, str) else ""


def _on(rows):
    """Repeatable rows the editor has not switched off (`enabled` false)."""
    rows = rows if isinstance(rows, list) else []
    return [r for r in rows if not (isinstance(r, dict) and r.get("enabled") is False)]


def _highlight(item):
    return item if isinstance(item, str) else (item.get("text") if isinstance(item, dict) else None)


def live_variants(catalog):
    # an info-only variant (no catalog product) is always live; a product-linked one needs an active product
    return live(m.ProductVariant.objects.filter(catalog=catalog).filter(
        Q(product__isnull=True) | Q(product__is_active=True))).filter(
        family__published_at__isnull=False, family__category__published_at__isnull=False,
    ).exclude(family__status=m.PIC_ARCHIVED).exclude(family__category__status=m.PIC_ARCHIVED).select_related(
        "family", "family__category", "product")


def _lookup(catalog, slug):
    row = live_variants(catalog).filter(slug=slug).first() if isinstance(slug, str) else None
    if row is None:
        raise not_found()
    return row


def _code(row):
    """The variant's code: its catalog product's, or its own `sku` when it is info-only."""
    return row.product.code if row.product is not None else row.sku


def _shop_fields(row):
    """partner_brand, info_only and shop_url of a card or detail (PIC-INFO-ONLY). The shop link is the
    official Santé shop page of the code, or of the `shop_sku` override. No price or stock, ever."""
    override = ((row.published_data.get("overrides") or {}).get("set") or {}).get("shop_sku")
    code = override if isinstance(override, str) and override.strip() else _code(row)
    return {"partner_brand": (row.family.category.published_data.get("tab") == "partner"),
            "info_only": row.product is None, "shop_url": shop_url(code)}


def _product_name(variant_snap):
    return variant_snap["product"]["name"]


def _primary_key(fam, var):
    """The chosen primary image key (spec 19.2), "" when none is set or the editor hid it."""
    return _txt(_val(fam, var, "primary_image"))


def _card(row, group=None):
    fam, var, cat = row.family.published_data, row.published_data, row.family.category.published_data
    first = _primary_key(fam, var) or (var["product"]["image_keys"] or [""])[0]
    name = _product_name(var)
    short = _val(fam, var, "short_description") or var["product"].get("short_description") or ""
    card = {
        "slug": var["slug"], "name": name, "variant_label": var["variant_label"], "packaging": var["packaging"],
        "short_description": _txt(short), "image": image(first, name),
        "badge": "featured" if var["featured"] else ("new" if var["is_new"] else None),
        "category": cat["slug"], "is_sample": row.is_sample, "group": None,
        **_shop_fields(group.rep if group is not None else row),
    }
    if group is not None:  # one card for the whole display group, opening on its representative variant
        snap = group.snap
        card.update(
            name=snap["title"], variant_label="", packaging="",
            short_description=_txt(snap.get("description")) or card["short_description"],
            image=image(first, snap["title"]), category=group.row.category.published_data["slug"],
            is_sample=group.row.is_sample,
            group={"slug": snap["slug"], "title": snap["title"], "cue": group.cue(), "count": len(group.members)})
    return card


# display groups (several variants as one card; display only, every member keeps its own detail) --

def _plural(label):
    word = label.strip().lower()
    if word.endswith("s") and not word.endswith("ss"):
        return word
    if word.endswith(("ss", "x", "z", "ch", "sh")):
        return word + "es"
    if word.endswith("y") and len(word) > 1 and word[-2] not in "aeiou":
        return word[:-1] + "ies"
    return word + "s"


def live_groups(catalog):
    """Published display groups whose category is live, in display order."""
    return live(m.ProductDisplayGroup.objects.filter(
        catalog=catalog, category__published_at__isnull=False)).exclude(
        category__status=m.PIC_ARCHIVED).select_related("category").order_by("order", "pk")


class _Group:
    """A live group and its live members (variant rows, in the group's published order) with each
    member's published item. Reads the published snapshot only."""

    def __init__(self, row, members):
        self.row, self.snap, self.members = row, row.published_data, members
        wanted = self.snap.get("default_variant_id")
        self.rep = next((r for r, _ in members if r.pk == wanted), members[0][0])

    def option_groups(self):
        """The option groups with only the values a live member uses; a group left with no value goes."""
        used = {}
        for _, item in self.members:
            for key, value in (item.get("options") or {}).items():
                used.setdefault(key, set()).add(value)
        out = []
        for og in self.snap.get("option_groups") or []:
            values = [v for v in og.get("values") or [] if v.get("key") in used.get(og.get("key"), ())]
            if values:
                out.append({"key": og["key"], "label": og["label"], "values": values})
        return out

    def cue(self):
        return " \u00b7 ".join(f"{len(og['values'])} {_plural(og['label'])}"
                              for og in self.option_groups() if len(og["values"]) >= 2)


def _groups(catalog, rows):
    """[_Group] of the live groups that have at least one live member among `rows`. A variant
    is shown in one group only: the first live group (by order) that lists it."""
    by_pk = {r.pk: r for r in rows}
    out, taken = [], set()
    for group in live_groups(catalog):
        members = [(by_pk[i["variant_id"]], i) for i in group.published_data.get("items") or []
                   if i.get("variant_id") in by_pk and i["variant_id"] not in taken]
        if members:
            taken.update(r.pk for r, _ in members)
            out.append(_Group(group, members))
    return out


def _group_block(catalog, row):
    """The detail's `group` key: the live group this live variant belongs to, or None."""
    if not live_groups(catalog).exists():
        return None
    group = next((g for g in _groups(catalog, list(live_variants(catalog))) if any(r.pk == row.pk for r, _ in g.members)),
                 None)
    if group is None:
        return None
    options = group.option_groups()
    kept = {og["key"] for og in options}
    return {
        "slug": group.snap["slug"], "title": group.snap["title"], "description": _txt(group.snap.get("description")),
        "selected": row.published_data["slug"], "default": group.rep.published_data["slug"],
        "option_groups": options,
        "items": [{"slug": r.published_data["slug"],
                   "options": {k: v for k, v in (item.get("options") or {}).items() if k in kept}}
                  for r, item in group.members],
    }


class _Entry:
    """One catalog card: an ungrouped variant or a whole group."""

    def __init__(self, row=None, group=None):
        self.row, self.group = row, group
        self.rows = [r for r, _ in group.members] if group else [row]
        self.category = group.row.category if group else row.family.category
        first = min(self.rows, key=lambda r: (r.order, r.pk))
        self.position = (first.order, first.pk)
        self.newest = max((r.created_at, r.pk) for r in self.rows)
        self.name = (group.snap["title"] if group else _product_name(row.published_data)).lower()
        self.tab = self.category.published_data.get("tab") or "sante"

    def card(self):
        return _card(self.group.rep, self.group) if self.group else _card(self.row)

    def matches(self, needle, ingredient_slugs):
        if any(_matches(r, needle, ingredient_slugs) for r in self.rows):
            return True
        if self.group is None:
            return False
        texts = [self.group.snap["title"], *[v.get("label", "") for og in self.group.snap.get("option_groups") or []
                                              for v in og.get("values") or []]]
        return any(needle in t.lower() for t in texts if t)


# 1. catalog ---------------------------------------------------------------------------------

def catalog_out(site, *, category=None, q=None, sort=None, tab=None):
    catalog = catalog_of(site)
    if sort not in (None, "") and sort not in SORTS:
        raise ApiError("invalid_request", "Unknown sort.", fields={"sort": ["Unknown sort."]})
    if tab not in (None, "") and tab not in TABS:
        raise ApiError("invalid_request", "Unknown tab.", fields={"tab": ["Unknown tab."]})
    tab = tab or "sante"
    variants = list(live_variants(catalog))
    groups = _groups(catalog, variants)
    claimed = {r.pk for g in groups for r, _ in g.members}
    rows = [_Entry(row=r) for r in variants if r.pk not in claimed] + [_Entry(group=g) for g in groups]
    tabs = {t: sum(1 for r in rows if r.tab == t) for t in TABS}  # counted before category and search filters
    rows = [r for r in rows if r.tab == tab]
    cats = {}
    for row in rows:
        cats.setdefault(row.category.pk, [row.category, 0])[1] += 1
    categories = [{"slug": "all", "name": "All Products", "icon": "leaf", "count": len(rows)}]
    for cat, count in sorted(cats.values(), key=lambda pair: (pair[0].order, pair[0].pk)):
        snap = cat.published_data
        categories.append({"slug": snap["slug"], "name": snap["name"], "icon": snap["icon"], "count": count})
    selected = category or "all"
    banner = None
    if selected != "all":
        match = next((c for c, _ in cats.values() if c.published_data["slug"] == selected), None)
        if match is None:
            raise not_found()
        snap = match.published_data
        banner = {"title": snap["name"], "description": snap["description"],
                  "image": image(snap["banner_key"], snap["name"]), "icon": snap["icon"]}
        rows = [r for r in rows if r.category.pk == match.pk]
    needle = (q or "").strip().lower()
    if needle:
        ingredient_slugs = set(live(m.Ingredient.objects.filter(catalog=catalog, name__icontains=needle))
                               .values_list("slug", flat=True))
        rows = [r for r in rows if r.matches(needle, ingredient_slugs)]
    sort = sort or "featured"
    if sort == "name_asc":
        rows.sort(key=lambda r: r.name)
    elif sort == "name_desc":
        rows.sort(key=lambda r: r.name, reverse=True)
    elif sort == "recent":
        rows.sort(key=lambda r: r.newest, reverse=True)
    else:
        rows.sort(key=lambda r: r.position)
    return {"categories": categories, "selected": selected, "banner": banner,
            "products": [r.card() for r in rows], "total": len(rows), "tab": tab, "tabs": tabs}


def _matches(row, needle, ingredient_slugs):
    fam, var, cat = row.family.published_data, row.published_data, row.family.category.published_data
    haystack = [_product_name(var), fam["name"], cat["name"], var["variant_label"], var["packaging"],
                *[str(k) for k in fam.get("keywords") or []]]
    if any(needle in h.lower() for h in haystack if h):
        return True
    return bool(ingredient_slugs & set(fam.get("ingredient_slugs") or []))


# 2. detail ----------------------------------------------------------------------------------

def _blocks(value):
    return value if isinstance(value, list) else []


def _about(fam, var):
    about = _val(fam, var, "about")
    if not about or not _blocks(about.get("blocks")):
        return None
    return {"blocks": about["blocks"], "image": image(about.get("image_key", ""), _product_name(var))}


def _quick_facts(fam, var, cat):
    if is_hidden(var, "quick_facts"):
        return []
    rows = [{"label": "Category", "value": cat["name"], "icon": "info"}]
    if var["variant_label"]:
        rows.append({"label": "Variant", "value": var["variant_label"], "icon": "info"})
    if var["packaging"]:
        rows.append({"label": "Packaging", "value": var["packaging"], "icon": "info"})
    for item in _on(_blocks(_val(fam, var, "quick_facts"))):
        if isinstance(item, dict) and item.get("label") and item.get("value"):
            rows.append({"label": item["label"], "value": str(item["value"]), "icon": item.get("icon") or "info"})
    return rows


def _gallery_rows(fam, var):
    """The gallery's rows (key, alt, kind, and the Media Library's optional caption and new flag), primary first."""
    if is_hidden(var, "gallery"):
        return []
    custom = (var.get("overrides") or {}).get("set", {}).get("gallery")
    if custom is None:
        custom = [{"key": k, "kind": "primary" if i == 0 else "photo"}
                  for i, k in enumerate(var["product"]["image_keys"])]
    primary = _primary_key(fam, var)
    if primary:  # the chosen primary leads the gallery and is the only one marked primary
        rest = [i for i in custom if i.get("key") != primary]
        found = next((i for i in custom if i.get("key") == primary), {"key": primary})
        custom = [{**found, "kind": "primary"}, *[{**i, "kind": "photo" if i.get("kind") == "primary" else i.get("kind")}
                                                   for i in rest]]
    return custom


def _gallery(fam, var):
    name = _product_name(var)
    custom = _gallery_rows(fam, var)
    videos = _VIDEOS.get() or {}
    out = []
    for item in custom:
        if item.get("key") in videos:  # a video row of the media library: its link, not a stored file
            entry = {"url": videos[item["key"]]["url"], "alt": item.get("alt") or videos[item["key"]]["name"],
                     "kind": "video"}
            if PREVIEW.get():
                entry.update(id=(_IDS.get() or {}).get(item["key"]), key=item["key"])
            out.append(entry)
            continue
        url = media.url_for(item.get("key"))
        if url:
            entry = {"url": url, "alt": item.get("alt") or (_ALTS.get() or {}).get(item.get("key")) or name,
                     "kind": item.get("kind") or "photo"}
            if PREVIEW.get():
                entry.update(id=(_IDS.get() or {}).get(item.get("key")), key=item.get("key"))
            out.append(entry)
    return out


def _ingredient_card(snap):
    return {"slug": snap["slug"], "name": snap["name"], "image": image(snap["image_key"], snap["name"]),
            "short": snap["short"], "detail_blocks": snap["detail_blocks"], "role": snap["role"],
            "precautions": snap["precautions"]}


def _ingredients_out(fam, var, catalog):
    if is_hidden(var, "ingredients"):
        return None
    skipped = _val(fam, var, "hidden_ingredients")  # slugs this variant does not list (e.g. a plain pack: no stevia)
    skipped = {x for x in skipped if isinstance(x, str)} if isinstance(skipped, list) else set()
    slugs = [s for s in (fam.get("ingredient_slugs") or []) if s not in skipped]
    by_slug = {}
    if slugs:
        by_slug = {r.published_data["slug"]: r.published_data
                   for r in live(m.Ingredient.objects.filter(catalog=catalog, slug__in=slugs))}
    cards = [_ingredient_card(by_slug[s]) for s in slugs if s in by_slug]
    nutrition = _val(fam, var, "nutrition")
    if nutrition:
        nutrition = {"serving_size": nutrition.get("serving_size", ""), "servings": nutrition.get("servings", ""),
                     "rows": [{k: v for k, v in r.items() if k != "enabled"} if isinstance(r, dict) else r
                              for r in _on(nutrition.get("rows") or [])],
                     "label_image": image(nutrition.get("label_image_key", ""), "Nutrition label")}
    full_list = _txt(_val(fam, var, "full_list"))
    dietary = [d for d in (_val(fam, var, "dietary") or []) if isinstance(d, str)]
    if not (cards or nutrition or full_list or dietary):
        return None
    return {"cards": cards, "full_list": full_list, "nutrition": nutrition or None, "dietary": dietary}


def _video(key, *, title="", description="", poster_key="", transcript=""):
    """A video of the media library (a link, never a file) or None when the key is not one."""
    row = (_VIDEOS.get() or {}).get(key) if isinstance(key, str) else None
    if row is None:
        return None
    return {"title": title or row["name"], "description": description, "url": row["url"],
            "poster": image(poster_key, title or row["name"]), "transcript": transcript}


def _videos_out(fam, var):
    """The member videos. The Featured video (Overview) shows on its own: it leads the list with
    featured=true whether or not it is also an Education video (then that item, once, keeps its text)."""
    featured = _txt(_val(fam, var, "featured_video"))
    out, lead = [], None
    for item in _on(_blocks(_val(fam, var, "videos"))):
        video = _video(item.get("key"), title=_txt(item.get("title")), description=_txt(item.get("description")),
                       poster_key=_txt(item.get("poster_key")), transcript=_txt(item.get("transcript")))
        if not video:
            continue
        if featured and item.get("key") == featured and lead is None:
            lead = {**video, "featured": True}
        else:
            out.append({**video, "featured": False})
    if lead is None and featured and (video := _video(featured)):
        lead = {**video, "featured": True}
    return ([lead] if lead else []) + out


def _media_library_out(fam, var, cat):
    """The product's Media Library, in the shape of the member Media Library (apps/media_library/api.py) so the page draws the same cards:
    its photos and videos (gallery, then the video list), each with the editor's optional `caption` and `new` flag. Every item is in the
    one category "Product media" and in the product's own category. No file is stored here: a photo is its public media file, a video its Bunny player link."""
    name = _product_name(var)
    out, seen = [], set()
    base = {"category": "product", "category_label": "Product media", "product_category": cat["slug"],
            "product_category_label": cat["name"], "crop_ratio": "", "width": 0, "height": 0, "file_size": 0,
            "duration_seconds": 0, "published_at": None, "file_url": "", "thumb_url": "", "poster_url": "",
            "embed_url": ""}

    def add(kind, title, raw, **fields):
        item = raw if isinstance(raw, dict) else {}
        out.append({**base, "id": f"{kind[0]}{len(out) + 1}", "title": title, "asset_type": kind,
                    "caption": _txt(item.get("caption")), "is_new": item.get("new") is True, **fields})

    videos = _VIDEOS.get() or {}
    for item in _gallery_rows(fam, var):
        key = item.get("key")
        if key in videos:
            embed = videos[key]["url"]
            if embed not in seen:
                seen.add(embed)
                add("video", item.get("alt") or videos[key]["name"], item, embed_url=embed)
            continue
        url = media.url_for(key)
        if url and url not in seen:
            seen.add(url)
            add("image", item.get("alt") or (_ALTS.get() or {}).get(key) or name, item, file_url=url, thumb_url=url)
    raw = {i.get("key"): i for i in _on(_blocks(_val(fam, var, "videos"))) if isinstance(i, dict)}
    by_url = {v["url"]: k for k, v in videos.items()}
    for v in _videos_out(fam, var):
        if v["url"] in seen:
            continue
        seen.add(v["url"])
        poster = (v["poster"] or {}).get("url", "")
        add("video", v["title"], raw.get(by_url.get(v["url"])), embed_url=v["url"], thumb_url=poster, poster_url=poster)
    return out


def _benefits_out(fam, var):
    return [{"title": b.get("title", ""), "text": b.get("text", ""), "icon": b.get("icon") or None}
            for b in _on(_blocks(_val(fam, var, "benefits"))) if isinstance(b, dict) and b.get("title")]


def _seo_out(fam, var, name, short):
    seo = _val(fam, var, "seo") or {}
    return {"title": _txt(seo.get("title")) or name, "description": _txt(seo.get("description")) or short[:200]}


def _education_out(fam, var):
    """Talking points and customer questions of the product (distributors only, see build_detail)."""
    points = [p["text"] for p in _on(_blocks(_val(fam, var, "talking_points")))
              if isinstance(p, dict) and p.get("text")]
    questions = [{"question": q["question"], "response": q.get("response", "")}
                 for q in _on(_blocks(_val(fam, var, "customer_questions")))
                 if isinstance(q, dict) and q.get("question")]
    return {"talking_points": points, "customer_questions": questions} if (points or questions) else None


def _usage_out(fam, var):
    usage = _val(fam, var, "usage")
    if not usage:
        return None
    steps = [{"n": i, "title": s.get("title", ""), "text": s.get("text", ""),
              "image": image(s.get("image_key", ""), s.get("title", "")),
              **({"video": video} if (video := _video(s.get("video_key", ""))) else {})}  # video: additive, only when set
             for i, s in enumerate(_on(usage.get("steps") or []), start=1)]
    out = {"steps": steps, "recommended": _txt(usage.get("recommended")), "storage": _txt(usage.get("storage")),
           "precautions": list(usage.get("precautions") or [])}
    return out if (steps or out["recommended"] or out["storage"] or out["precautions"]) else None


def _certs(family_id, catalog):
    rows = live(m.Certification.objects.filter(catalog=catalog, families=family_id))
    return [{"name": s["name"], "issuer": s["issuer"], "number": s["number"], "issued": s["issued"],
             "expires": s["expires"], "verify_url": s["verify_url"], "logo": image(s["logo_key"], s["name"]),
             "scope": s["scope"]} for s in (r.published_data for r in rows)]


def _quality_out(fam, var, family_id, catalog):
    quality = _val(fam, var, "quality")
    blocks = _blocks((quality or {}).get("blocks"))
    certs = [] if is_hidden(var, "certifications") else _certs(family_id, catalog)
    return {"blocks": blocks, "certifications": certs} if (blocks or certs) else None


def card_out(row, relevance=None):
    """ResearchCard from a published publication row. `relevance` is the family's relevance_map:
    product_relevance is its entry for this study, null when the family has no published link."""
    s = row.published_data
    links = {
        "doi": f"https://doi.org/{s['doi']}" if s["doi"] else None,
        "pubmed": f"https://pubmed.ncbi.nlm.nih.gov/{s['pubmed_id']}/" if s["pubmed_id"] else None,
        "url": s["url"] or None, "document": media.url_for(s["document_key"]),
    }
    return {"id": row.pk, "title": s["title"], "year": s["year"], "published_on": s.get("published_on"),
            "authors": s["authors"], "journal": s["journal"],
            "study_type": s["study_type"], "scope": s["scope"], "subject": s["subject"], "topics": s["topics"],
            "summary": s["summary"], "findings": s["findings"], "limitations": s["limitations"], "links": links,
            "product_relevance": (relevance or {}).get(row.pk)}


def family_publications(catalog, family_id):
    """Publications of a family: linked by a PUBLISHED product-research link, in link order."""
    links = live(m.ProductResearchLink.objects.filter(family_id=family_id))
    return live(m.ResearchPublication.objects.filter(catalog=catalog, product_links__in=links)
                ).order_by("product_links__order", "pk")


def relevance_map(family_id):
    """{publication id: product_relevance} from the family's published links (additive field of a
    ResearchCard in product context)."""
    return {link.publication_id: {"interpretation": link.published_data["interpretation"],
                                  "evidence_scope": link.published_data["evidence_scope"],
                                  "limitations": link.published_data["limitations"]}
            for link in live(m.ProductResearchLink.objects.filter(family_id=family_id))}


def _health_out(fam, var, family_id):
    if is_hidden(var, "health"):
        return None
    links = live(m.ProductTopic.objects.filter(family_id=family_id, topic__published_at__isnull=False)
                 .exclude(topic__status=m.PIC_ARCHIVED)).select_related("topic")
    topics = [{"slug": t.topic.published_data["slug"], "name": t.topic.published_data["name"],
               "icon": t.topic.published_data["icon"], "summary": t.published_data["summary"]
               or t.topic.published_data["short_description"], "reviewed": bool(t.published_data["reviewed"])}
              for t in links]
    return {"intro": _txt(_val(fam, var, "health_intro")), "topics": topics} if topics else None


def _faqs_out(var, family_id):
    if is_hidden(var, "faqs"):
        return []
    return [{"q": s["question"], "a_blocks": s["answer_blocks"], "category": s["category"] or None}
            for s in (r.published_data for r in live(m.ProductFaq.objects.filter(family_id=family_id)))]


def _distributor_tiles(family_id, catalog, has_research):
    kinds = set(live(m.DistributorItem.objects.filter(family_id=family_id)).values_list("kind", flat=True))
    has_marketing = live(m.MarketingResource.objects.filter(catalog=catalog, families=family_id)).exists()
    present = {"qa": "qa" in kinds, "guide": "guide" in kinds, "research": has_research,
               "marketing": has_marketing, "claims": "claims" in kinds}
    tiles = [t for t in MODULES if present[t]]
    return {"tiles": tiles} if tiles else None


def _downloads(family_id, catalog):
    out = []
    for row in live(m.MarketingResource.objects.filter(catalog=catalog, families=family_id, member_visible=True)):
        s = row.published_data
        url = restricted.url_for(row.pk, restricted.FILE, s["file_key"])
        if url:
            out.append({"title": s["title"], "type": s["type"], "size_bytes": s["size_bytes"], "url": url})
    return out


def _related(row, fam, var, catalog):
    wanted = [s for s in (_val(fam, var, "related") or []) if isinstance(s, str) and s != var["slug"]]
    pool = live_variants(catalog).exclude(pk=row.pk)
    if wanted:
        picked = {r.published_data["slug"]: r for r in pool.filter(slug__in=wanted)}
        rows = [picked[s] for s in wanted if s in picked]
    else:
        rows = list(pool.filter(family_id=row.family_id).order_by("order", "pk")[:6])
        if len(rows) < 4:
            more = pool.filter(family__category_id=row.family.category_id).exclude(family_id=row.family_id)
            rows += list(more.order_by("order", "pk")[:6 - len(rows)])
    out = []
    for r in rows:
        s = r.published_data
        out.append({"slug": s["slug"], "name": _product_name(s), "variant_label": s["variant_label"],
                    "packaging": s["packaging"], "image": image((s["product"]["image_keys"] or [""])[0],
                                                                _product_name(s))})
    return out


def _store_articles(site, product_id):
    from .models import PUBLISHED, ProductArticle

    rows = ProductArticle.objects.filter(site=site, product_id=product_id, status=PUBLISHED)
    return [{"id": a.public_id, "title": a.title, "summary": a.summary, "cover_url": media.url_for(a.cover_key)}
            for a in rows]


def detail_out(site, member, slug):
    catalog = catalog_of(site)
    return build_detail(catalog, _lookup(catalog, slug), site=site, distributor=is_distributor(member),
                        ref_code=member_ref_code(member))


def build_detail(catalog, row, *, site, distributor, ref_code=""):
    """The member detail shape of one variant row (reads its snapshot). `site` None (the staff
    preview) shows no store articles. `ref_code` is the signed-in member's own Santé code (never shared across members)."""
    load_alts(catalog)
    fam, var, cat = row.family.published_data, row.published_data, row.family.category.published_data
    name = _product_name(var)
    pubs = family_publications(catalog, row.family_id)
    pub_total = pubs.count()
    relevance = relevance_map(row.family_id)
    pub_cards = [] if is_hidden(var, "research") else [card_out(p, relevance) for p in pubs[:PAGE_SIZE]]
    research = None
    if pub_total and not is_hidden(var, "research"):
        research = {"summary": _txt(_val(fam, var, "research_summary")), "count": pub_total,
                    "publications": pub_cards}
    highlights = [h for h in (_highlight(i) for i in _on(_val(fam, var, "highlights") or []))
                  if isinstance(h, str) and h][:5]
    advantages = [t for t in (_highlight(i) for i in _on(_val(fam, var, "advantages") or [])) if isinstance(t, str) and t]
    short = _txt(_val(fam, var, "short_description") or var["product"].get("short_description"))
    return {
        "slug": var["slug"], "name": name, "variant_label": var["variant_label"], "packaging": var["packaging"],
        "tagline": _txt(_val(fam, var, "tagline")),
        "short_description": _txt(_val(fam, var, "short_description") or var["product"].get("short_description")),
        "is_sample": row.is_sample,
        "category": {"slug": cat["slug"], "name": cat["name"]},
        "gallery": _gallery(fam, var), "highlights": highlights, "advantages": advantages,
        "nutrition_facts_image": image(_txt(_val(fam, var, "nutrition_facts_image")), f"{name} nutrition facts"),
        "quick_facts": _quick_facts(fam, var, cat),
        "order": order_out(var["order_url"], ref_code, _code(row) if row.product is not None else ""), "about": _about(fam, var),
        "health": _health_out(fam, var, row.family_id),
        "ingredients": _ingredients_out(fam, var, catalog), "usage": _usage_out(fam, var),
        "quality": _quality_out(fam, var, row.family_id, catalog), "research": research,
        "faqs": _faqs_out(var, row.family_id),
        "distributor": _distributor_tiles(row.family_id, catalog, bool(pub_total)) if distributor else None,
        "downloads": _downloads(row.family_id, catalog), "related": _related(row, fam, var, catalog),
        "store_articles": _store_articles(site, row.product_id) if site is not None and row.product_id else [],
        **_shop_fields(row),
        # additive (PIC BE-3)
        "benefits": _benefits_out(fam, var), "videos": _videos_out(fam, var),
        "sachets": var.get("sachets"), "servings": var.get("servings"),
        "seo": _seo_out(fam, var, name, short),
        "distributor_education": _education_out(fam, var) if distributor else None,
        "group": _group_block(catalog, row),
        "media_library": _media_library_out(fam, var, cat),
    }


# 3. health topic in product context ----------------------------------------------------------

def topic_out(site, member, slug, topic_slug):
    catalog = catalog_of(site)
    row = _lookup(catalog, slug)
    link = live(m.ProductTopic.objects.filter(family_id=row.family_id, topic__catalog=catalog,
                                              topic__slug=topic_slug, topic__published_at__isnull=False)
                ).exclude(topic__status=m.PIC_ARCHIVED).select_related("topic").first()
    if link is None or is_hidden(row.published_data, "health"):
        raise not_found()
    t, p = link.topic.published_data, link.published_data
    var, cat = row.published_data, row.family.category.published_data
    name = _product_name(var)
    refs = live(m.ResearchPublication.objects.filter(pk__in=p["publication_ids"], catalog=catalog)).order_by("pk")
    related = live(m.HealthTopic.objects.filter(catalog=catalog, slug__in=t["related_topics"])) if t["related_topics"] else []
    distributor = is_distributor(member)
    return {
        "product": {"slug": var["slug"], "name": name, "category": {"slug": cat["slug"], "name": cat["name"]}},
        "topic": {"slug": t["slug"], "name": t["name"], "icon": t["icon"]},
        "nutritional_concepts": t.get("nutritional_concepts") or [],
        "intro": t["intro"], "why_it_matters": t["why_it_matters"], "nutrients": p["nutrients"],
        "research_says": p["research_says"],
        "evidence": {"types": (p["evidence"] or {}).get("types", []),
                     "limitations": (p["evidence"] or {}).get("limitations", ""),
                     "establishes_product_benefit": bool((p["evidence"] or {}).get("establishes_product_benefit"))},
        "practical": p["practical"],
        "talking_guide": p["talking_guide"] if distributor else None,
        "precautions": [*t["general_precautions"], *p["precautions"]],
        "claims_to_avoid": None,  # editor guide only; never sent to the storefront (z8uq9mqqua)
        "references": [card_out(r, relevance_map(row.family_id)) for r in refs],
        "related_topics": [{"slug": r.published_data["slug"], "name": r.published_data["name"],
                            "icon": r.published_data["icon"]} for r in related],
    }


# 4. research --------------------------------------------------------------------------------

def _product_ref(row):
    return {"slug": row.published_data["slug"], "name": _product_name(row.published_data)}


def research_out(site, slug, *, topic=None, ingredient=None, year=None, study_type=None, scope=None, page=1):
    catalog = catalog_of(site)
    row = _lookup(catalog, slug)
    product = _product_ref(row)
    if is_hidden(row.published_data, "research"):
        return {"product": product, "publications": [], "total": 0, "page": 1, "filters": _empty_filters()}
    base = family_publications(catalog, row.family_id)
    qs = base
    if topic:
        qs = qs.filter(topics__slug=topic, topics__published_at__isnull=False)
    if ingredient:
        qs = qs.filter(ingredients__slug=ingredient)
    if year:
        qs = qs.filter(year=year)
    if study_type:
        qs = qs.filter(study_type=study_type)
    if scope:
        qs = qs.filter(scope=scope)
    qs = qs.distinct()
    total = qs.count()
    page = max(1, int(page or 1))
    relevance = relevance_map(row.family_id)
    cards = [card_out(r, relevance) for r in qs[(page - 1) * PAGE_SIZE: page * PAGE_SIZE]]
    ids = base.values("pk")
    filters = {
        "topics": [{"slug": t.published_data["slug"], "name": t.published_data["name"]}
                   for t in live(m.HealthTopic.objects.filter(publications__in=ids)).distinct()],
        "ingredients": [{"slug": i.published_data["slug"], "name": i.published_data["name"]}
                        for i in live(m.Ingredient.objects.filter(publications__in=ids)).distinct()],
        "years": sorted({y for y in base.values_list("year", flat=True) if y}, reverse=True),
        "study_types": sorted({s for s in base.values_list("study_type", flat=True) if s}),
        "scopes": sorted({s for s in base.values_list("scope", flat=True) if s}),
    }
    return {"product": product, "publications": cards, "total": total, "page": page, "filters": filters}


def _empty_filters():
    return {"topics": [], "ingredients": [], "years": [], "study_types": [], "scopes": []}


# 5. distributor's corner --------------------------------------------------------------------

def distributor_out(site, member, slug, module, page=1):
    catalog = catalog_of(site)
    row = _lookup(catalog, slug)  # an unknown or unpublished product is 404 before any 403
    if module not in MODULES:
        raise not_found()
    if not is_distributor(member):
        raise forbidden()
    if module == "research":
        return research_out(site, slug, page=page)
    product = _product_ref(row)
    if module == "marketing":
        items = []
        for r in live(m.MarketingResource.objects.filter(catalog=catalog, families=row.family_id)):
            s = r.published_data
            items.append({"title": s["title"], "type": s["type"], "thumb": media.url_for(s["thumb_key"]),
                          "description": s["description"], "size_bytes": s["size_bytes"],
                          "preview_url": restricted.url_for(r.pk, restricted.PREVIEW, s["preview_key"]),
                          "download_url": restricted.url_for(r.pk, restricted.FILE, s["file_key"]),
                          "copy_text": s["copy_text"] or None})
        return {"product": product, "items": items}
    rows = [r.published_data["data"] for r in live(m.DistributorItem.objects.filter(
        family_id=row.family_id, kind=module))]
    if module == "qa":
        return {"product": product, "items": [
            {"question": d.get("question", ""), "response": d.get("response", ""),
             "explanation": d.get("explanation", ""), "topic": d.get("topic", ""),
             "source": d.get("source", "")} for d in rows]}
    if module == "guide":
        return {"product": product, "sections": [
            {"title": d.get("title", ""), "blocks": d.get("blocks", [])} for d in rows]}
    out = {"approved": [], "recommended": [], "needs_context": [], "avoid": [], "disclaimers": []}
    for d in rows:
        for key, values in out.items():
            values.extend(d.get(key) or [])
    return {"product": product, **out}


# 6. restricted files (D2) ---------------------------------------------------------------------

def resource_file(site, member, resource_id, part):
    """The bytes of a restricted marketing file, for the member-gated route. 404 for anything
    that is not a published restricted file of this catalog (checked before the 403); a file that
    is not member-visible is for distributors only."""
    catalog = catalog_of(site)
    kind = restricted.URL_KIND.get(part)
    row = live(m.MarketingResource.objects.filter(catalog=catalog, pk=resource_id)).first() if kind else None
    key = ((row.published_data or {}).get(f"{kind}_key") if row else "") or ""
    if row is None or not restricted.is_private(key):
        raise not_found()
    if not row.published_data.get("member_visible") and not is_distributor(member):
        raise forbidden()
    try:
        data = private_files.read(key)
    except Exception:  # noqa: BLE001 - a missing or unreachable object reads as unavailable
        raise ApiError("file_unavailable", "The file is not available right now.", status=503) from None
    content_type = private_files.sniff(data[:16]) or "application/octet-stream"
    name = f"{slugify(row.published_data.get('title', '')) or 'resource'}{private_files.EXT.get(content_type, '')}"
    response = HttpResponse(data, content_type=content_type)
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    response["Content-Disposition"] = f'attachment; filename="{name}"' if kind == restricted.FILE else f'inline; filename="{name}"'
    return response
