"""Product articles: validation of the body blocks, the owner writes, the member reads and the
stored pictures. Every function takes the site first and filters by it, so an article of another
site is never found (404).

Pictures live in the public media store (apps/catalog/media.py) under the article's own folder,
`product-articles/<public id with - for _>/`. An image block may only name a key from that folder.
"""
from django.db import transaction

from apps.catalog import media, services as catalog_services
from apps.catalog.services import IMAGE_MESSAGES
from apps.common import private_files
from apps.common.errors import ApiError

from .models import DRAFT, PUBLISHED, ProductArticle

TITLE_MAX, SUMMARY_MAX = 120, 200
MAX_BLOCKS, HEADING_MAX, TEXT_MAX, ALT_MAX, CAPTION_MAX = 40, 200, 5000, 200, 200
INVALID_MSG = "Some values are missing or invalid."
IMAGE_NOT_CONFIGURED_MSG = "Pictures cannot be stored yet: the image store is not configured."
IMAGE_NOT_SAVED_MSG = "The picture could not be stored. Try again."
BLOCK_KEYS = {
    "heading": {"type", "text"},
    "text": {"type", "text"},
    "image": {"type", "image_key", "alt", "caption"},
}


def _not_found():
    return ApiError("not_found", "Not found.", status=404, event="object_not_found", reason="missing")


def _invalid(fields):
    return ApiError("invalid_request", INVALID_MSG, fields={k: [v] for k, v in fields.items()})


def folder_for(article):
    return "product-articles/" + article.public_id.replace("_", "-")


def _str(value, maximum, *, required=False):
    if not isinstance(value, str):
        return None
    value = value.strip()
    if len(value) > maximum or (required and not value):
        return None
    return value


def clean_body(blocks, article):
    """The checked blocks, or ApiError 400 naming the first wrong one. Plain text only."""
    if not isinstance(blocks, list) or len(blocks) > MAX_BLOCKS:
        raise _invalid({"body": f"Use a list of up to {MAX_BLOCKS} blocks."})
    out = []
    for index, block in enumerate(blocks, start=1):
        where = f"Block {index}: "
        if not isinstance(block, dict) or block.get("type") not in BLOCK_KEYS:
            raise _invalid({"body": where + "type must be heading, text or image."})
        kind = block["type"]
        extra = set(block) - BLOCK_KEYS[kind]
        if extra:
            raise _invalid({"body": where + "unknown key " + ", ".join(sorted(map(str, extra))) + "."})
        if kind in ("heading", "text"):
            maximum = HEADING_MAX if kind == "heading" else TEXT_MAX
            text = _str(block.get("text"), maximum, required=True)
            if text is None:
                raise _invalid({"body": where + f"text must be 1 to {maximum} characters."})
            out.append({"type": kind, "text": text})
            continue
        key = block.get("image_key")
        if not isinstance(key, str) or not key.startswith(folder_for(article) + "/"):
            raise _invalid({"body": where + "image_key must be a picture uploaded for this article."})
        alt = _str(block.get("alt", ""), ALT_MAX)
        caption = _str(block.get("caption", ""), CAPTION_MAX)
        if alt is None or caption is None:
            raise _invalid({"body": where + f"alt and caption use up to {ALT_MAX} characters."})
        out.append({"type": "image", "image_key": key, "alt": alt, "caption": caption})
    return out


def _body_keys(body):
    return {b["image_key"] for b in body if b.get("type") == "image" and b.get("image_key")}


def _product(site, product_id):
    product = catalog_services.products_for_site(site).filter(public_id=product_id).first() if isinstance(product_id, str) else None
    if product is None:
        raise _invalid({"product_id": "Choose one of the active products."})
    return product


def clean(site, data, article):
    """Checked values of a create or update (`article` is the existing row, or a fresh unsaved
    one on create so the picture folder is known)."""
    creating = article.pk is None
    out, errors = {}, {}
    if "title" in data or creating:
        title = _str(data.get("title"), TITLE_MAX, required=True)
        if title is None:
            errors["title"] = f"Use 1 to {TITLE_MAX} characters."
        else:
            out["title"] = title
    if "summary" in data:
        summary = _str(data["summary"], SUMMARY_MAX)
        if summary is None:
            errors["summary"] = f"Use up to {SUMMARY_MAX} characters."
        else:
            out["summary"] = summary
    if "status" in data:
        if data["status"] in (DRAFT, PUBLISHED):
            out["status"] = data["status"]
        else:
            errors["status"] = "Choose draft or published."
    if "sort_order" in data:
        order = data["sort_order"]
        if isinstance(order, int) and not isinstance(order, bool) and 1 <= order <= 100000:
            out["sort_order"] = order
        else:
            errors["sort_order"] = "Use a whole number from 1."
    if errors:
        raise _invalid(errors)
    if "product_id" in data or creating:
        out["product"] = _product(site, data.get("product_id"))
    if "body" in data:
        out["body"] = clean_body(data["body"], article)
    return out


def _product_out(product):
    return {"id": product.public_id, "code": product.code, "name": product.name, "category": product.category}


def _blocks_out(body, *, owner):
    blocks = []
    for block in body or []:
        if block.get("type") == "image":
            item = {"type": "image", "image_url": media.url_for(block.get("image_key")),
                    "alt": block.get("alt", ""), "caption": block.get("caption", "")}
            if owner:
                item["image_key"] = block.get("image_key", "")
            blocks.append(item)
        else:
            blocks.append({"type": block.get("type"), "text": block.get("text", "")})
    return blocks


def article_out(article):
    """What the owner sees."""
    return {
        "id": article.public_id, "product": _product_out(article.product), "title": article.title,
        "summary": article.summary, "cover_url": media.url_for(article.cover_key),
        "body": _blocks_out(article.body, owner=True), "status": article.status,
        "sort_order": article.sort_order, "created_at": article.created_at, "updated_at": article.updated_at,
    }


def member_row_out(article):
    return {
        "id": article.public_id, "title": article.title, "summary": article.summary,
        "cover_url": media.url_for(article.cover_key),
        "product": {"name": article.product.name, "category": article.product.category},
    }


def member_article_out(article):
    return {
        **member_row_out(article), "body": _blocks_out(article.body, owner=False),
        "updated_at": article.updated_at,
    }


# owner ----------------------------------------------------------------------

def list_for_owner(site):
    return ProductArticle.objects.filter(site=site).select_related("product")


def products_for_picker(site):
    return [_product_out(p) for p in catalog_services.products_for_site(site)]


def get_for_owner(site, article_id):
    article = ProductArticle.objects.select_related("product").filter(site=site, public_id=article_id).first()
    if article is None:
        raise _not_found()
    return article


@transaction.atomic
def create_article(site, data):
    draft = ProductArticle(site=site)
    values = clean(site, data, draft)
    for name, value in values.items():
        setattr(draft, name, value)
    draft.save()
    return draft


def update_article(site, article_id, data):
    with transaction.atomic():
        article = ProductArticle.objects.select_for_update().filter(site=site, public_id=article_id).first()
        if article is None:
            raise _not_found()
        old_keys = _body_keys(article.body)
        values = clean(site, data, article)
        for name, value in values.items():
            setattr(article, name, value)
        article.save()
        if "body" in values:
            gone = old_keys - _body_keys(article.body)
            transaction.on_commit(lambda: [media.discard(k) for k in gone])
    return ProductArticle.objects.select_related("product").get(pk=article.pk)


def delete_article(site, article_id):
    with transaction.atomic():
        article = ProductArticle.objects.select_for_update().filter(site=site, public_id=article_id).first()
        if article is None:
            raise _not_found()
        keys = _body_keys(article.body) | ({article.cover_key} if article.cover_key else set())
        article.delete()
        transaction.on_commit(lambda: [media.discard(k) for k in keys])


def _store(article, upload):
    """Check and store one picture in the article's folder; returns its key."""
    if not media.configured():
        raise ApiError("image_store_not_configured", IMAGE_NOT_CONFIGURED_MSG, status=503)
    try:
        content, content_type = private_files.check(
            upload, allowed=private_files.IMAGE_TYPES, max_bytes=media.MAX_BYTES
        )
    except private_files.FileRefused as refused:
        raise _invalid({"file": IMAGE_MESSAGES[refused.reason]}) from None
    try:
        return media.save(content, content_type, folder=folder_for(article))
    except media.StoreError:
        raise ApiError("image_not_saved", IMAGE_NOT_SAVED_MSG, status=502) from None


def upload_image(site, article_id, upload):
    """Store a body picture; the editor puts the returned key in an image block."""
    article = get_for_owner(site, article_id)
    key = _store(article, upload)
    return {"image_key": key, "image_url": media.url_for(key)}


def set_cover(site, article_id, upload):
    article = get_for_owner(site, article_id)
    key = _store(article, upload)
    try:
        with transaction.atomic():
            article = ProductArticle.objects.select_for_update().filter(site=site, public_id=article_id).first()
            if article is None:
                raise _not_found()
            old = article.cover_key
            article.cover_key = key
            article.save(update_fields=["cover_key", "updated_at"])
            transaction.on_commit(lambda: media.discard(old))
    except BaseException:
        media.discard(key)
        raise
    return get_for_owner(site, article_id)


@transaction.atomic
def clear_cover(site, article_id):
    article = ProductArticle.objects.select_for_update().filter(site=site, public_id=article_id).first()
    if article is None:
        raise _not_found()
    if article.cover_key:
        old, article.cover_key = article.cover_key, ""
        article.save(update_fields=["cover_key", "updated_at"])
        transaction.on_commit(lambda: media.discard(old))
    return get_for_owner(site, article_id)


# members --------------------------------------------------------------------

def published_for_members(site):
    return ProductArticle.objects.filter(site=site, status=PUBLISHED).select_related("product")


def member_article(site, article_id):
    article = published_for_members(site).filter(public_id=article_id).first()
    if article is None:
        raise _not_found()
    return article
