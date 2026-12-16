"""The editor's actions beyond create and save (BE-2): the workflow transitions, the draft preview,
duplicate variant, bulk assign, the media picker and the restricted file upload (decision D2)."""
import secrets

from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.utils.text import slugify

from apps.catalog import media
from apps.common import private_files
from apps.common.errors import ApiError

from . import editorial, pic, restricted
from . import models as m
from . import staff_validate as v
from .staff_kinds import KINDS, catalog, lookup_many, out

# workflow -------------------------------------------------------------------------------------


def _invalid(message):
    return ApiError("invalid_transition", message, status=409)


def transition(row, target, user):
    """Move a row along draft -> pending_review -> approved -> published -> archived (and back to
    draft from pending_review/approved, or from archived). Publish only from approved. The caller
    holds the transaction and the row lock."""
    if target not in dict(m.PIC_STATUSES):
        raise v.bad("Choose a status.", "status")
    current = row.status
    try:
        if target == m.PIC_PENDING:
            return editorial.submit(row, user)
        if target == m.PIC_APPROVED:
            return editorial.approve(row, user)
        if target == m.PIC_PUBLISHED:
            return editorial.publish(row, user)
        if target == m.PIC_ARCHIVED:
            if current == m.PIC_ARCHIVED:
                raise _invalid("It is already archived.")
            return editorial.archive(row, user)
        if current in (m.PIC_PENDING, m.PIC_APPROVED):
            return editorial.mark_edited(row, user)
        if current == m.PIC_ARCHIVED:
            return editorial.restore(row, user)
        raise _invalid(f"A {current} row cannot go back to draft; edit it instead.")
    except ApiError as refusal:
        if refusal.code == "invalid_state":
            raise _invalid(refusal.message) from None
        raise


# preview --------------------------------------------------------------------------------------

def preview(variant):
    """The member detail shape of a variant from its current DRAFT. The draft rows it uses (the
    variant, family, category, ingredients, topics, research, FAQs, certifications, distributor
    items, marketing resources) are written as a published snapshot inside a transaction that is
    always rolled back, and the member resolver (pic.build_detail) is run on that. Nothing is
    published and no member can see it; nothing is duplicated from pic.py."""
    family, category = variant.family, variant.family.category
    if m.PIC_ARCHIVED in (variant.status, family.status, category.status):
        raise ApiError("preview_unavailable", "The variant, its family or its category is archived.", status=409)
    now = timezone.now()
    with transaction.atomic():
        def stage(row):
            if row.status == m.PIC_ARCHIVED:
                return
            row.published_data, row.published_at = editorial.snapshot(row), now
            row.save(update_fields=["published_data", "published_at"])

        topic_links = list(m.ProductTopic.objects.filter(family=family).select_related("topic"))
        publications = {p.pk: p for p in m.ResearchPublication.objects.filter(product_links__family=family)}
        for link in topic_links:
            publications.update({p.pk: p for p in link.publications.all()})
        for row in (category, family, variant, *(i.ingredient for i in family.ingredient_links.select_related("ingredient")),
                    *(link.topic for link in topic_links), *topic_links, *publications.values(),
                    *m.ProductResearchLink.objects.filter(family=family), *m.ProductFaq.objects.filter(family=family), *m.DistributorItem.objects.filter(family=family),
                    *m.MarketingResource.objects.filter(families=family),
                    *m.Certification.objects.filter(families=family)):
            stage(row)
        staged = pic.live_variants(variant.catalog).filter(pk=variant.pk).first()
        if staged is None:
            transaction.set_rollback(True)
            raise ApiError("preview_unavailable", "The catalog product of this variant is not active.", status=409)
        token = pic.PREVIEW.set(True)
        try:
            result = pic.build_detail(variant.catalog, staged, site=None, distributor=True)
        finally:
            pic.PREVIEW.reset(token)
        transaction.set_rollback(True)
    return {**result, "preview": True}


# duplicate ------------------------------------------------------------------------------------

def duplicate_body(source, body):
    """The create body of a copy of a variant: its overrides and display settings, a new slug and SKU,
    no official order link (that is per packaging) and never featured or new. Into another family
    with `family`."""
    allowed = {"slug", "sku", "family", "variant_label", "packaging", "order"}
    unknown = [k for k in body if k not in allowed]
    if unknown:
        raise v.bad("Unknown field.", unknown[0])
    info_only = source.product is None  # a copy of an info-only variant is info-only; shop_sku is per code
    overrides = {**(source.overrides or {}).get("set", {}),
                 **{k: {v.HIDDEN: True} for k in (source.overrides or {}).get("hidden", [])}}
    if info_only:
        overrides.pop("shop_sku", None)
    return {
        **({"info_only": True} if info_only else {}),
        "family": body.get("family", source.family_id),
        "slug": body.get("slug"), "sku": body.get("sku"),
        "variant_label": body.get("variant_label", source.variant_label),
        "packaging": body.get("packaging", source.packaging),
        "order": body.get("order", source.order),
        "overrides": overrides,
    }


# bulk assign ----------------------------------------------------------------------------------

FIELDS = {  # field -> kind of the values
    "topic_ids": "topics", "research_ids": "research", "ingredient_ids": "ingredients",
    "faq_ids": "faqs", "resource_ids": "marketing-resources", "certification_ids": "certifications",
}


def _links(model, other, family, values, add, user):
    """Topic and research links of a family (editorial rows). Adding creates the missing links as
    DRAFTS (an archived one is restored to draft) and they need review; removing deletes an
    unpublished link and archives a published one."""
    existing = {getattr(r, f"{other}_id"): r for r in model.objects.filter(family=family)}
    did = False
    for value in values:
        link = existing.get(value.pk)
        if add:
            if link is None:
                extra = {"order": len(existing) + 1} if model is m.ProductResearchLink else {}
                model.objects.create(family=family, **{other: value}, created_by=editorial.by(user), updated_by=editorial.by(user), **extra)
                did = True
            elif link.status == m.PIC_ARCHIVED:
                editorial.restore(link, user)
                did = True
        elif link is not None and link.status != m.PIC_ARCHIVED:
            if link.published_at is not None:
                editorial.archive(link, user)
            else:
                link.delete()
            did = True
    return did


def _apply_topics(family, values, add, user):
    return _links(m.ProductTopic, "topic", family, values, add, user)


def _apply_research(family, values, add, user):
    return _links(m.ProductResearchLink, "publication", family, values, add, user)


def _apply_ingredients(family, values, add, user):
    kind = KINDS["families"]
    current = kind.get_many(family, "ingredients")
    have = {o.pk for o in current}
    if add:
        objs = current + [o for o in values if o.pk not in have]
    else:
        drop = {o.pk for o in values}
        objs = [o for o in current if o.pk not in drop]
    if kind.set_many(family, "ingredients", objs):
        editorial.mark_edited(family, user)
        return True
    return False


def _apply_faqs(family, values, add, user):
    """A FAQ belongs to one family: adding copies the chosen FAQs (as drafts) into this family unless
    it already has one with the same question; removing takes out this family's FAQs with the same
    question (an unpublished one is deleted, a published one archived)."""
    did = False
    own = list(m.ProductFaq.objects.filter(family=family))
    for faq in values:
        same = [f for f in own if f.question == faq.question and f.status != m.PIC_ARCHIVED]
        if add and not same:
            m.ProductFaq.objects.create(family=family, question=faq.question, answer_blocks=faq.answer_blocks,
                                        category=faq.category, order=len(own) + 1, created_by=editorial.by(user), updated_by=editorial.by(user))
            did = True
        elif not add:
            for found in same:
                if found.published_at is not None:
                    editorial.archive(found, user)
                else:
                    found.delete()
                did = True
    return did


def _shared(family, values, add, user):
    """Marketing resources and certifications list their families: link or unlink this one."""
    did = False
    for row in values:
        if row.status == m.PIC_ARCHIVED:
            continue
        linked = row.families.filter(pk=family.pk).exists()
        if add and not linked:
            row.families.add(family)
        elif not add and linked:
            row.families.remove(family)
        else:
            continue
        editorial.mark_edited(row, user)
        did = True
    return did


APPLY = {"topic_ids": _apply_topics, "research_ids": _apply_research, "ingredient_ids": _apply_ingredients,
         "faq_ids": _apply_faqs, "resource_ids": _shared, "certification_ids": _shared}


def bulk_assign(body, user):
    """{target: "families", ids: [family ids], field: topic_ids|research_ids|ingredient_ids|faq_ids|
    resource_ids|certification_ids, values: [ids], add: bool} -> {changed, skipped: [{id, reason}]}.
    `changed` counts families that changed; an archived family or one with nothing to do is skipped.
    Rows that change go back to draft where they are reviewed content."""
    unknown = [k for k in body if k not in ("target", "ids", "field", "values", "add")]
    if unknown:
        raise v.bad("Unknown field.", unknown[0])
    if body.get("target") != "families":
        raise v.bad('The target is "families".', "target")
    field = body.get("field")
    if field not in FIELDS:
        raise v.bad("Choose a field: " + ", ".join(FIELDS) + ".", "field")
    if not isinstance(body.get("add"), bool):
        raise v.bad("Use true to add or false to remove.", "add")
    with transaction.atomic():
        families = lookup_many("families", body.get("ids"), "ids")
        values = lookup_many(FIELDS[field], body.get("values"), "values")
        if not families or not values:
            raise v.bad("Choose at least one family and one value.", "ids" if not families else "values")
        locked = {f.pk: f for f in m.ProductFamily.objects.select_for_update().filter(pk__in=[f.pk for f in families])}
        changed, skipped = 0, []
        for family in (locked[f.pk] for f in families):
            if family.status == m.PIC_ARCHIVED:
                skipped.append({"id": family.pk, "reason": "family_archived"})
            elif APPLY[field](family, values, body["add"], user):
                changed += 1
            else:
                skipped.append({"id": family.pk, "reason": "no_change"})
        return {"changed": changed, "skipped": skipped}


# media library ----------------------------------------------------------------------------------

PAGE = 60
PUBLIC_MAX_BYTES = 10 * 1024 * 1024
MEDIA_FOLDER = "pic/media"
MEDIA_TYPES = ("application/pdf", "image/jpeg", "image/png", "image/webp")
MEDIA_READONLY = {"id", "key", "kind", "size", "url", "restricted"}


def media_out(row):
    url = row.url if row.kind == m.PicMedia.VIDEO else (None if row.restricted else media.url_for(row.key))
    return {"id": row.pk, "key": row.key, "name": row.name, "alt": row.alt,
            "kind": row.kind, "size": row.size, "url": url, "restricted": row.restricted}


def media_list(params):
    queryset = m.PicMedia.objects.filter(catalog=catalog())
    kind = params.get("kind")
    if kind:
        if kind not in dict(m.PicMedia.KINDS):
            raise v.bad("Choose image, document or video.", "kind")
        queryset = queryset.filter(kind=kind)
    needle = (params.get("q") or "").strip()
    if needle:
        queryset = queryset.filter(Q(name__icontains=needle) | Q(alt__icontains=needle) | Q(key__icontains=needle))
    cursor = params.get("cursor") or "0"
    if not cursor.isdigit():
        raise ApiError("invalid_cursor", "That page marker is not valid.")
    start = int(cursor)
    page = list(queryset[start:start + PAGE + 1])
    return {"rows": [media_out(r) for r in page[:PAGE]], "next": str(start + PAGE) if len(page) > PAGE else None}


def media_row(pk):
    row = m.PicMedia.objects.filter(catalog=catalog(), pk=int(pk)).first() if pk.isdigit() else None
    if row is None:
        raise ApiError("not_found", "Not found.", status=404)
    return row


def media_file(pk):
    """The bytes of any media row (public or restricted), streamed to staff only: the HQ editor shows
    images through the staff API because its CSP allows no other image host. No signed URL."""
    row = media_row(pk)
    if row.kind == m.PicMedia.VIDEO:
        raise ApiError("not_found", "A video link has no file.", status=404)
    try:
        if row.restricted:
            data, content_type = private_files.read(row.key), ""
        else:
            data, content_type = media._read_public(row.key)  # the store's own reader
    except Exception:  # noqa: BLE001 - a missing or unreachable object reads as unavailable
        raise ApiError("file_unavailable", "The file is not available right now.", status=503) from None
    content_type = private_files.sniff(data[:16]) or content_type or "application/octet-stream"
    name = f"{slugify(row.name) or 'file'}{private_files.EXT.get(content_type, '')}"
    response = HttpResponse(data, content_type=content_type)
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    response["Content-Disposition"] = f'inline; filename="{name}"'
    return response


def media_patch(pk, body):
    unknown = [k for k in body if k not in ("name", "alt") and k not in MEDIA_READONLY]
    if unknown:
        raise v.bad("Only the name and the alt text can change.", unknown[0])
    row = media_row(pk)
    if "name" in body:
        row.name = v.text(200, required=True)(body["name"], "name")
    if "alt" in body:
        row.alt = v.text(300)(body["alt"], "alt")
    row.save(update_fields=["name", "alt"])
    return media_out(row)


def media_create(request, body, user):
    """Upload (multipart: file, name, alt, restricted), register a key already in the public store
    ({kind, key, name, alt}) or add a video link ({kind: "video", url, name, alt})."""
    if request.content_type.startswith("multipart/"):
        return _media_upload(request, user)
    unknown = [k for k in body if k not in ("kind", "key", "url", "name", "alt")]
    if unknown:
        raise v.bad("Unknown field.", unknown[0])
    kind = body.get("kind")
    name, alt = v.text(200, required=True)(body.get("name"), "name"), v.text(300)(body.get("alt"), "alt")
    if kind == m.PicMedia.VIDEO:
        url = v.bunny_video_url(body.get("url"), "url")
        if not url:
            raise v.bad("Give the Bunny Stream video link.", "url")
        row = m.PicMedia.objects.create(catalog=catalog(), key=f"video/{secrets.token_hex(12)}", name=name,
                                        alt=alt, kind=kind, url=url, created_by=editorial.by(user))
    elif kind in (m.PicMedia.IMAGE, m.PicMedia.DOCUMENT):
        key = v.media_key(body.get("key"), "key")
        if not key:
            raise v.bad("Upload a file, or give the key of one already in the store.", "key")
        if m.PicMedia.objects.filter(catalog=catalog(), key=key).exists():
            raise v.bad("That key is already in the library.", "key", code="duplicate", status=409)
        row = m.PicMedia.objects.create(catalog=catalog(), key=key, name=name, alt=alt, kind=kind, created_by=editorial.by(user))
    else:
        raise v.bad("Choose image, document or video.", "kind")
    return media_out(row)


def _media_upload(request, user):
    upload = request.FILES.get("file")
    if upload is None:
        raise v.bad("Choose a file.", "file")
    restrict = str(request.POST.get("restricted") or "").strip().lower() in ("1", "true", "yes", "on")
    name = v.text(200)(request.POST.get("name") or getattr(upload, "name", "") or "", "name") or "File"
    alt = v.text(300)(request.POST.get("alt"), "alt")
    limit = restricted.MAX_BYTES if restrict else PUBLIC_MAX_BYTES
    try:
        content, content_type = private_files.check(upload, allowed=MEDIA_TYPES, max_bytes=limit)
    except private_files.FileRefused as refused:
        if refused.reason == private_files.TOO_LARGE:
            raise v.bad(f"The file is over {limit // (1024 * 1024)} MB.", "file") from None
        raise v.bad("Use a PDF, JPEG, PNG or WebP file.", "file") from None
    if restrict and not private_files.available():
        raise ApiError("file_store_unavailable", "Restricted file storage is not available here.", status=503)
    if not restrict and not media.configured():
        raise ApiError("file_store_unavailable", "The media store is not configured.", status=503)
    try:
        key = (private_files.save(restricted.FOLDER, content, content_type) if restrict
               else media.save(content, content_type, folder=MEDIA_FOLDER))
    except Exception:  # noqa: BLE001 - the store's own message is never shown
        raise ApiError("file_store_unavailable", "The file could not be stored.", status=503) from None
    try:
        row = m.PicMedia.objects.create(
            catalog=catalog(), key=key, name=name, alt=alt, restricted=restrict, size=len(content),
            kind=m.PicMedia.DOCUMENT if content_type == "application/pdf" else m.PicMedia.IMAGE, created_by=editorial.by(user))
    except Exception:
        (private_files.discard if restrict else media.discard)(key)
        raise
    return media_out(row)


# restricted file upload (D2) ------------------------------------------------------------------

def upload_file(request, row, user):
    """POST multipart `file` + `kind` (file|preview) to a marketing resource: the file goes to the
    private store (type sniffed, 20 MB), never to a public URL."""
    kind = request.POST.get("kind", restricted.FILE)
    if kind not in (restricted.FILE, restricted.PREVIEW):
        raise v.bad("Choose file or preview.", "kind")
    upload = request.FILES.get("file")
    if upload is None:
        raise v.bad("Choose a file.", "file")
    if row.status == m.PIC_ARCHIVED:
        raise ApiError("invalid_transition", "An archived row must be restored to draft first.", status=409)
    try:
        content, content_type = private_files.check(
            upload, allowed=restricted.ALLOWED_TYPES, max_bytes=restricted.MAX_BYTES)
    except private_files.FileRefused as refused:
        if refused.reason == private_files.TOO_LARGE:
            raise v.bad("The file is over 20 MB.", "file") from None
        raise v.bad("Use a PDF, JPEG, PNG or WebP file.", "file") from None
    if not private_files.available():
        raise ApiError("file_store_unavailable", "Restricted file storage is not available here.", status=503)
    try:
        key = private_files.save(restricted.FOLDER, content, content_type)
    except Exception:  # noqa: BLE001 - the store's own message is never shown
        raise ApiError("file_store_unavailable", "The file could not be stored.", status=503) from None
    name = f"{kind}_key"
    try:
        with transaction.atomic():
            locked = type(row).objects.select_for_update().get(pk=row.pk)
            old = getattr(locked, name)
            setattr(locked, name, key)
            fields = [name]
            if kind == restricted.FILE:
                locked.size_bytes = len(content)
                fields.append("size_bytes")
            locked.save(update_fields=fields)
            locked = editorial.mark_edited(locked, user)
            if restricted.is_private(old):
                transaction.on_commit(lambda: private_files.discard(old))
    except Exception:
        private_files.discard(key)
        raise
    data = out(KINDS["marketing-resources"], type(row).objects.get(pk=row.pk))
    response = JsonResponse(data, status=200)
    response["Cache-Control"] = "no-store"
    return response
