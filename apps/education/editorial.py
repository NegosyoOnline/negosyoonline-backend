"""Editorial workflow and publish snapshots of the Product Information Center (PIC) content.

draft -> pending_review -> approved -> published (and archived). Any HQ staff user may review
and publish (ONE-STAFF: no reviewer role), but a row must be reviewed before it is published,
and reviewed_by / published_by (with their dates) are kept. Publishing writes `published_data`,
the only thing the member API reads. Editing a published row (`mark_edited`) returns it to draft
without touching the live snapshot, so a draft never replaces the published version.

No stored HTML: `assert_plain` refuses any value that looks like a tag.
"""
import re

from django.db import transaction
from django.utils import timezone

from apps.common.errors import ApiError

from . import models as m

HTML_TAG = re.compile(r"<\s*/?\s*[A-Za-z!]")
BLOCK_TYPES = {"p", "h", "list"}


def _forbidden():
    return ApiError("forbidden", "Only HQ staff can do this.", status=403)


def _invalid(message):
    return ApiError("invalid_request", message, fields={"content": [message]})


class OwnerActor:
    """The Santé catalog owner acting through the dashboard (PIC-EDITOR-INSIDE-DASH): the Account
    and its own catalog-owner Site. It is not an operators.User, so every `*_by` column stays null
    for its actions; its writes are audited as AccountAuditEvent "pic.<action>" by the caller."""

    is_active = True
    is_staff = False

    def __init__(self, account, site):
        self.account, self.site = account, site


class SystemActor:
    """A management command that loads reviewed content (manage.py pim_load_workbook): not a person,
    so every `*_by` column stays null. The command records its own run as an OperatorAuditEntry."""

    is_active = True
    is_staff = True


def by(actor):
    """What goes into a `*_by` staff column: the HQ User itself, null for the owner or the loader."""
    return None if isinstance(actor, (OwnerActor, SystemActor)) else actor


def require_staff(user):
    """ONE-STAFF: any active HQ staff user, or the catalog-owner Account on its own site.
    Never any other Site owner or a member."""
    if isinstance(user, OwnerActor):
        from apps.sante.services import is_catalog_writer  # lazy: sante imports education

        if is_catalog_writer(user.site):
            return
        raise _forbidden()
    if user is None or not getattr(user, "is_active", False) or not getattr(user, "is_staff", False):
        raise _forbidden()


def assert_plain(value, path="content"):
    """Plain text only: refuse HTML-looking strings anywhere in the value (blocks, JSON, text)."""
    if isinstance(value, str):
        if HTML_TAG.search(value):
            raise _invalid(f"{path}: HTML is not allowed, use plain text.")
    elif isinstance(value, dict):
        for key, item in value.items():
            assert_plain(item, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            assert_plain(item, f"{path}[{index}]")


def check_blocks(blocks, path="blocks"):
    """Long text is a list of {type: p|h|list, text?, items?}."""
    if not isinstance(blocks, list):
        raise _invalid(f"{path}: use a list of blocks.")
    for block in blocks:
        if not isinstance(block, dict) or block.get("type") not in BLOCK_TYPES:
            raise _invalid(f"{path}: each block needs type p, h or list.")
        if block["type"] == "list":
            items = block.get("items")
            if not isinstance(items, list) or not all(isinstance(i, str) for i in items):
                raise _invalid(f"{path}: a list block needs items (strings).")
        elif not isinstance(block.get("text"), str):
            raise _invalid(f"{path}: a p or h block needs text.")


# snapshots ----------------------------------------------------------------------------------

def _iso(value):
    return value.isoformat() if value else None


def _category(row):
    return {"slug": row.slug, "code": row.code, "name": row.name, "icon": row.icon,
            "banner_key": row.banner_key, "description": row.description, "order": row.order,
            "tab": row.tab}


def _family(row):
    links = row.ingredient_links.select_related("ingredient").order_by("order", "pk")
    return {"slug": row.slug, "name": row.name, "category_id": row.category_id,
            "category_slug": row.category.slug, "tagline": row.tagline,
            "short_description": row.short_description, "keywords": list(row.keywords or []),
            "content": row.content or {}, "ingredient_slugs": [link.ingredient.slug for link in links],
            "order": row.order}


def _variant(row):
    product = row.product
    snap = {"slug": row.slug, "family_id": row.family_id, "variant_label": row.variant_label,
            "packaging": row.packaging, "order_url": row.order_url, "order": row.order,
            "featured": row.featured, "is_new": row.is_new, "overrides": row.overrides or {},
            "sachets": row.sachets, "servings": row.servings,
            "created_at": _iso(row.created_at)}
    if product is None:  # info-only variant: the family names it, `sku` and `image_key` stand in for the product
        snap.update(sku=row.sku, image_key=row.image_key,
                    product={"id": None, "name": row.family.name, "short_description": "",
                             "image_keys": [row.image_key] if row.image_key else []})
        return snap
    snap["product"] = {"id": product.public_id, "name": product.name,
                       "short_description": product.short_description,
                       "image_keys": [k for k in (product.image_key, product.image_key_2, product.image_key_3,
                                                  product.image_key_4, product.image_key_5) if k]}
    return snap


def _display_group(row):
    items = list(row.items.select_related("variant").order_by("order", "pk"))
    default = row.default_variant
    return {"slug": row.slug, "title": row.title, "description": row.description,
            "category_id": row.category_id, "category_slug": row.category.slug,
            "option_groups": row.option_groups or [],
            "items": [{"variant_id": i.variant_id, "slug": i.variant.slug, "options": i.options or {},
                       "order": i.order} for i in items],
            "default_variant_id": default.pk if default and any(i.variant_id == default.pk for i in items) else None,
            "default": default.slug if default and any(i.variant_id == default.pk for i in items) else None,
            "order": row.order}


def _ingredient(row):
    return {"slug": row.slug, "name": row.name, "image_key": row.image_key, "short": row.short,
            "detail_blocks": row.detail_blocks or [], "role": row.role,
            "precautions": row.precautions or [], "order": row.order}


def _topic(row):
    return {"slug": row.slug, "name": row.name, "icon": row.icon, "image_key": row.image_key,
            "short_description": row.short_description, "intro": row.intro,
            "why_it_matters": row.why_it_matters, "general_precautions": row.general_precautions or [],
            "related_topics": row.related_topics or [], "order": row.order,
            "nutritional_concepts": row.nutritional_concepts or []}


def _publication(row):
    return {"id": row.pk, "title": row.title, "authors": row.authors, "year": row.year,
            "published_on": _iso(row.published_on), "journal": row.journal, "doi": row.doi, "pubmed_id": row.pubmed_id, "url": row.url,
            "document_key": row.document_key, "study_type": row.study_type, "scope": row.scope,
            "subject": row.subject, "summary": row.summary, "findings": row.findings,
            "limitations": row.limitations, "population": row.population,
            "formulation_studied": row.formulation_studied, "order": row.order,
            "topics": list(row.topics.order_by("order", "pk").values_list("name", flat=True)),
            "ingredient_slugs": list(row.ingredients.values_list("slug", flat=True))}


def _product_topic(row):
    return {"summary": row.summary, "nutrients": row.nutrients or [], "research_says": row.research_says or [],
            "evidence": row.evidence or {}, "practical": row.practical or [],
            "talking_guide": row.talking_guide or [], "precautions": row.precautions or [],
            "claims_to_avoid": row.claims_to_avoid or [], "featured": row.featured, "order": row.order,
            "publication_ids": list(row.publications.values_list("pk", flat=True)),
            "ingredient_ids": list(row.ingredients.values_list("pk", flat=True)),
            "reviewed": row.reviewed_at is not None}


def _research_link(row):
    return {"publication_id": row.publication_id, "interpretation": row.interpretation or [],
            "evidence_scope": row.evidence_scope, "limitations": row.limitations, "featured": row.featured,
            "order": row.order}


def _faq(row):
    return {"question": row.question, "answer_blocks": row.answer_blocks or [], "category": row.category,
            "order": row.order}


INTERNAL_KEYS = {"internal_notes"}


def _distributor(row):
    data = {k: v for k, v in (row.data or {}).items() if k not in INTERNAL_KEYS}  # never published
    return {"kind": row.kind, "data": data, "order": row.order}


def _resource(row):
    return {"title": row.title, "type": row.type, "thumb_key": row.thumb_key, "file_key": row.file_key,
            "preview_key": row.preview_key, "description": row.description, "size_bytes": row.size_bytes,
            "copy_text": row.copy_text, "member_visible": row.member_visible, "order": row.order}


def _certification(row):
    return {"name": row.name, "issuer": row.issuer, "number": row.number, "issued": _iso(row.issued),
            "expires": _iso(row.expires), "verify_url": row.verify_url, "logo_key": row.logo_key,
            "document_key": row.document_key, "scope": row.scope, "order": row.order}


SNAPSHOTS = {
    m.ProductCategory: _category, m.ProductFamily: _family, m.ProductVariant: _variant,
    m.Ingredient: _ingredient, m.HealthTopic: _topic, m.ResearchPublication: _publication,
    m.ProductTopic: _product_topic, m.ProductFaq: _faq, m.DistributorItem: _distributor,
    m.MarketingResource: _resource, m.Certification: _certification, m.ProductResearchLink: _research_link,
    m.ProductDisplayGroup: _display_group,
}


def snapshot(row):
    """The JSON that publish stores. Checked to be plain text."""
    data = SNAPSHOTS[type(row)](row)
    assert_plain(data)
    return data


# transitions --------------------------------------------------------------------------------

def _fresh(row):
    return type(row).objects.select_for_update().get(pk=row.pk)


def _is_live(row):
    return row is not None and row.published_at is not None and row.status != m.PIC_ARCHIVED


def _wrong_state(row, wanted):
    return ApiError("invalid_state", f"A {row.status} row cannot do this; it must be {wanted}.", status=409)


@transaction.atomic
def mark_edited(row, user):
    """Call after a content edit: records who, and sends a reviewed or published row back to
    draft. The live snapshot is untouched, so members keep seeing the published version."""
    require_staff(user)
    row = _fresh(row)
    if row.status == m.PIC_ARCHIVED:
        raise _wrong_state(row, "restored first")
    row.status = m.PIC_DRAFT
    row.updated_by = by(user)
    row.save(update_fields=["status", "updated_by", "updated_at"])
    return row


@transaction.atomic
def submit(row, user):
    require_staff(user)
    row = _fresh(row)
    if row.status != m.PIC_DRAFT:
        raise _wrong_state(row, "draft")
    row.status = m.PIC_PENDING
    row.updated_by = by(user)
    row.save(update_fields=["status", "updated_by", "updated_at"])
    return row


@transaction.atomic
def approve(row, user):
    require_staff(user)
    row = _fresh(row)
    if row.status != m.PIC_PENDING:
        raise _wrong_state(row, "pending review")
    row.status, row.reviewed_by, row.reviewed_at = m.PIC_APPROVED, by(user), timezone.now()
    row.save(update_fields=["status", "reviewed_by", "reviewed_at", "updated_at"])
    return row


def _check_parents(row):
    if isinstance(row, m.ProductFamily) and not _is_live(row.category):
        raise _invalid("Publish the category first.")
    if isinstance(row, m.ProductDisplayGroup) and not _is_live(row.category):
        raise _invalid("Publish the category first.")
    if isinstance(row, m.ProductResearchLink):
        if not _is_live(row.family):
            raise _invalid("Publish the family first.")
        if not _is_live(row.publication):
            raise _invalid("Publish the publication first.")
    if isinstance(row, m.ProductVariant):
        if not _is_live(row.family):
            raise _invalid("Publish the family first.")
        if (row.product is not None and row.product.catalog_id != row.catalog_id) or row.family.catalog_id != row.catalog_id:
            raise _invalid("The product, family and variant must be of the same catalog.")


@transaction.atomic
def publish(row, user):
    """approved -> published: writes the snapshot members read."""
    require_staff(user)
    row = _fresh(row)
    if row.status != m.PIC_APPROVED or row.reviewed_at is None:
        raise _wrong_state(row, "approved (reviewed)")
    _check_parents(row)
    row.published_data = snapshot(row)
    row.status, row.published_by, row.published_at = m.PIC_PUBLISHED, by(user), timezone.now()
    row.save(update_fields=["published_data", "status", "published_by", "published_at", "updated_at"])
    return row


@transaction.atomic
def archive(row, user):
    """Takes the row off the member API (the snapshot is dropped) and keeps the content."""
    require_staff(user)
    row = _fresh(row)
    row.status, row.published_data, row.published_at = m.PIC_ARCHIVED, None, None
    row.updated_by = by(user)
    row.save(update_fields=["status", "published_data", "published_at", "updated_by", "updated_at"])
    return row


@transaction.atomic
def restore(row, user):
    """archived -> draft."""
    require_staff(user)
    row = _fresh(row)
    if row.status != m.PIC_ARCHIVED:
        raise _wrong_state(row, "archived")
    row.status, row.updated_by = m.PIC_DRAFT, by(user)
    row.save(update_fields=["status", "updated_by", "updated_at"])
    return row


def publish_now(row, user):
    """Review-before-publish in one go for a single staff user (submit, approve, publish): each
    step still runs and is recorded. Used by the dev sample command."""
    row = mark_edited(row, user) if row.status not in (m.PIC_DRAFT, m.PIC_ARCHIVED) else row
    if row.status == m.PIC_ARCHIVED:
        row = restore(row, user)
    return publish(approve(submit(row, user), user), user)
