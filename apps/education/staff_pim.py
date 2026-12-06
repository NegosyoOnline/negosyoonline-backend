"""The HQ staff API of the Product Information editor (PIC BE-2, contract section S).

Mounted by apps.operators.staff_views under /staff/v1/pim/ on the hq host: the same staff
session (both steps), the same allowed Origin (no form token), the same no-store answers as the
other staff routes. Any active staff user may draft, review and publish (ONE-STAFF); a session
whose user is not is_staff gets 403. There is no Django admin.

    GET/POST   {kind}/                      list (q, status, category, family, cursor -> {rows, next}) / create
    GET/PATCH  {kind}/{id}/                 read one / save (partial); editing sends a row back to draft
    POST       {kind}/{id}/status/          {status}: the workflow (409 invalid_transition)
    POST       families/{id}/new-variant/   {slug, sku, variant_label, packaging, name?}
    POST       variants/{id}/duplicate/     {slug, sku, family?, variant_label?, packaging?}
    GET        variants/{id}/preview/       the member detail shape from the draft
    POST       marketing-resources/{id}/file/   multipart `file` + `kind` (file|preview): restricted upload
    POST       bulk-assign/                 {target, ids, field, values, add}
    GET        media/ , GET me/
    POST       media/video/upload/       owner route only (staff: 403): {name, size, alt?} -> {media, upload}
    GET        media/{id}/video/status/  owner route only (staff: 403): {media, status}

kind: categories families variants ingredients topics product-topics research faqs
distributor-items marketing-resources certifications groups. Relationships are written as id lists and
read as [{id, label}]. Writes are validated in staff_validate.py; kinds are described in
staff_kinds.py. Content rows are master content of the Santé catalog (never per site).
Errors: {"error": {code, message, field?, fields?}}.
"""
import json

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import JsonResponse

from apps.common.errors import ApiError, error_body

from . import editorial
from . import models as m
from . import pim_video
from . import staff_tools as tools
from . import staff_validate as v
from .staff_kinds import KINDS, ROW_READONLY, catalog, lookup, lookup_many, out, scoped

MAX_BODY = 1024 * 1024
PAGE = 50


def _body(request):
    if (request.content_type or "").startswith("multipart/"):
        return {}
    if int(request.META.get("CONTENT_LENGTH") or 0) > MAX_BODY:
        raise ApiError("payload_too_large", "That request is too large.", status=413)
    try:
        data = json.loads(request.body or b"{}")
    except ValueError:
        raise v.bad("Send a JSON object.") from None
    if not isinstance(data, dict):
        raise v.bad("Send a JSON object.")
    return data


def _respond(data, status=200):
    response = JsonResponse(data, status=status)
    response["Cache-Control"] = "no-store"
    return response


def _error(refusal):
    body = error_body(refusal.code, refusal.message, refusal.fields)
    if refusal.fields and len(refusal.fields) == 1:
        body["error"]["field"] = next(iter(refusal.fields))
    return _respond(body, refusal.status)


def _row(kind, pk, lock=False):
    queryset = scoped(kind.model, catalog())
    if lock:
        queryset = queryset.select_for_update()
    found = queryset.filter(pk=int(pk)).first() if pk.isdigit() else None
    if found is None:
        raise ApiError("not_found", "Not found.", status=404)
    return found


# list ---------------------------------------------------------------------------------------

def _list(kind, params):
    queryset = scoped(kind.model, catalog()).select_related(
        "created_by", "updated_by", "reviewed_by", "published_by", *kind.select)
    status = params.get("status")
    if status:
        if status not in dict(m.PIC_STATUSES):
            raise v.bad("Unknown status.", "status")
        queryset = queryset.filter(status=status)
    for name, lookup_name in kind.filters.items():
        value = params.get(name)
        if value:
            if not value.isdigit():
                raise v.bad("Use an id.", name)
            queryset = queryset.filter(**{lookup_name: int(value)}).distinct()
    for name, (lookup_name, check) in kind.text_filters.items():
        value = params.get(name)
        if value:
            queryset = queryset.filter(**{lookup_name: check(value, name)}).distinct()
    if kind.annotate:
        queryset = queryset.annotate(**kind.annotate)
    needle = (params.get("q") or "").strip()
    if needle:
        query = Q()
        for name in kind.search:
            query |= Q(**{f"{name}__icontains": needle})
        queryset = queryset.filter(query).distinct()
    cursor = params.get("cursor") or "0"
    if not cursor.isdigit():
        raise ApiError("invalid_cursor", "That page marker is not valid.")
    start = int(cursor)
    page = list(queryset.order_by(*kind.model._meta.ordering)[start:start + PAGE + 1])
    return {"rows": [out(kind, r, full=False) for r in page[:PAGE]],
            "next": str(start + PAGE) if len(page) > PAGE else None}


# write --------------------------------------------------------------------------------------

def _locked(name, kind):
    code = "family_locked" if name == "family" and kind.name == "variants" else "field_locked"
    return v.bad("This cannot be changed after it is created.", name, code=code, status=409)


def _clean(kind, body, row):
    """(plain attrs, foreign rows, many-to-many row lists) of a body, all checked."""
    if "variant_id" in body:
        raise v.bad("Relations are family-level: send family_id.", "variant_id", code="family_only")
    body = {kind.aliases.get(k, k): value for k, value in body.items()}
    unknown = [k for k in body if k not in kind.writable and k not in ROW_READONLY]
    if unknown:
        raise v.bad("Unknown field.", unknown[0])
    attrs, fks, many = {}, {}, {}
    for name, check in kind.plain.items():
        if name in body:
            attrs[name] = check(body[name], name)
            if row is not None and name in kind.create_only and attrs.pop(name) != getattr(row, name):
                raise _locked(name, kind)
    for name, (target, _, attr) in kind.fks.items():
        if name in body:
            fks[attr] = lookup(target, body[name], name)
            if row is not None and fks[attr].pk != getattr(row, f"{attr}_id") and name in kind.locked_fks:
                raise _locked(name, kind)
    for name, (target, _) in kind.many.items():
        if name in body:
            many[name] = lookup_many(target, body[name], name)
    for name, check in kind.special.items():
        if name in body:
            attrs.update(check(row, body[name], name, attrs))
    if row is None:
        missing = [name for name in kind.required if name not in body]
        if missing:
            raise v.bad("This is required.", missing[0])
    return attrs, fks, many


def _unique(kind, row, attrs, fks):
    for fields in kind.unique:
        lookup_by = {}
        for name in fields:
            if name in attrs:
                lookup_by[name] = attrs[name]
            elif name in fks:
                lookup_by[f"{name}_id"] = fks[name].pk
            elif row is not None:
                lookup_by[name if name in kind.plain else f"{name}_id"] = (
                    getattr(row, name) if name in kind.plain else getattr(row, f"{name}_id"))
        if len(lookup_by) < len(fields):
            continue
        found = scoped(kind.model, catalog()).filter(**lookup_by)
        if row is not None:
            found = found.exclude(pk=row.pk)
        if found.exists():
            raise v.bad("That value is already used.", fields[-1],
                        code="slug_taken" if fields == ("slug",) else "duplicate", status=409)


def _rename_product(row, name, user):
    """Write a variant's name to its catalog product (one shared catalog: every Santé site reads it).
    Bumps the product revision; the owner's write also appends the catalog revision row (HQ staff
    has no catalog revision source, so none is written for it). The variant's live snapshot gets
    the new name at once, so member pages need no republish. True when the name changed."""
    from apps.catalog import services as catalog_services
    from apps.catalog.models import CatalogProduct

    product = CatalogProduct.objects.select_for_update().get(pk=row.product_id)
    if product.name == name:
        return False
    product.name = name
    product.revision += 1
    product.save(update_fields=["name", "revision", "updated_at"])
    if isinstance(user, editorial.OwnerActor):
        catalog_services._append_revision(product, **catalog_services._owner_writer(user.account, user.site))
    if row.published_data:
        row.published_data = {**row.published_data, "product": {**row.published_data["product"], "name": name}}
        row.save(update_fields=["published_data"])
    row.product = product
    return True


def _save(kind, row, body, user):
    """Create (row None) or update one row. The caller holds the transaction. A changed row goes
    back to draft through editorial.mark_edited (by/at recorded, the live snapshot untouched)."""
    attrs, fks, many = _clean(kind, body, row)
    new_name = attrs.pop("_product_name", None)  # variants: the linked catalog product's name
    _unique(kind, row, attrs, fks)
    state = {"attrs": attrs, "fks": fks, "many": many, "row": row}
    if kind.check:
        kind.check(state)
    creating = row is None
    fields = {k: x for k, x in attrs.items() if not k.startswith("_")}  # "_x": written by the kind's `after`
    if creating:
        extra = {"catalog": catalog()} if hasattr(kind.model, "catalog") else {}
        row = kind.model(created_by=editorial.by(user), updated_by=editorial.by(user), **fields, **fks, **extra)
        row.save()
        changed = True
    else:
        if row.status == m.PIC_ARCHIVED and (attrs or fks or many or new_name is not None):
            raise ApiError("invalid_transition", "An archived row must be restored to draft first.", status=409)
        changed = False
        if new_name is not None:
            _rename_product(row, new_name, user)  # live at once, so a rename alone is not an edit
        for name, value in {**fields, **fks}.items():
            if getattr(row, name) != value:
                setattr(row, name, value)
                changed = True
        if changed:
            row.save()
    for name, objs in many.items():
        before = kind.get_many(row, name) if name in kind.reviewed_many else []
        if kind.set_many(row, name, objs):
            changed = True
            if name in kind.reviewed_many:  # the link is kept on the other row: it goes back to review
                touched = {o.pk: o for o in (*before, *objs)}
                for pk in {o.pk for o in before} ^ {o.pk for o in objs}:
                    if touched[pk].status != m.PIC_ARCHIVED:
                        editorial.mark_edited(touched[pk], user)
    if kind.after and kind.after(state, row):
        changed = True
    if creating or not changed:
        return row
    return editorial.mark_edited(row, user)


def _write(kind, row_id, body, user):
    with transaction.atomic():
        row = _row(kind, row_id, lock=True) if row_id else None
        saved = _save(kind, row, body, user)
        return out(kind, kind.model.objects.get(pk=saved.pk))


# routing ------------------------------------------------------------------------------------

def _me(user):
    if isinstance(user, editorial.OwnerActor):
        account = user.account
        return {"id": account.pk, "name": getattr(account, "name", "") or account.email, "email": account.email or None,
                "is_staff": False, "role": "store_owner"}
    return {"id": user.pk, "name": user.get_username(), "email": user.email or None, "is_staff": True}


def _not_allowed():
    return ApiError("method_not_allowed", "Method not allowed.", status=405)


def _media(request, user, parts):
    method = request.method
    if parts == ["media", "video", "upload"]:
        if method != "POST":
            raise _not_allowed()
        return pim_video.start(_body(request), user), 201
    if len(parts) == 4 and parts[1].isdigit() and parts[2:] == ["video", "status"]:
        if method != "GET":
            raise _not_allowed()
        return pim_video.status(parts[1], user), 200
    if len(parts) == 3:
        if parts[2] == "file" and method == "GET":
            return tools.media_file(parts[1]), 200
        raise ApiError("not_found", "Not found.", status=404)
    if len(parts) == 1:
        if method == "GET":
            return tools.media_list(request.GET), 200
        if method == "POST":
            return tools.media_create(request, _body(request), user), 201
    else:
        if method == "GET":
            return tools.media_out(tools.media_row(parts[1])), 200
        if method == "PATCH":
            return tools.media_patch(parts[1], _body(request)), 200
    raise _not_allowed()


def _route(request, user, parts):
    """(answer, status) of one call. `answer` may be a ready response."""
    method = request.method
    if parts == ["me"]:
        return _me(user), 200
    if parts and parts[0] == "media" and len(parts) <= 4:
        return _media(request, user, parts)
    if parts == ["bulk-assign"]:
        if method != "POST":
            raise _not_allowed()
        return tools.bulk_assign(_body(request), user), 200
    kind = KINDS.get(parts[0]) if parts else None
    if kind is None or len(parts) > 3:
        raise ApiError("not_found", "Not found.", status=404)
    if len(parts) == 1:
        if method == "GET":
            return _list(kind, request.GET), 200
        if method == "POST":
            return _write(kind, None, _body(request), user), 201
    elif len(parts) == 2:
        if method == "GET":
            return out(kind, _row(kind, parts[1])), 200
        if method == "PATCH":
            return _write(kind, parts[1], _body(request), user), 200
    else:
        pk, action = parts[1], parts[2]
        if action == "status" and method == "POST":
            with transaction.atomic():
                row = tools.transition(_row(kind, pk, lock=True), _body(request).get("status"), user)
                return out(kind, kind.model.objects.get(pk=row.pk)), 200
        if action == "preview" and method == "GET" and kind.name == "variants":
            return tools.preview(_row(kind, pk)), 200
        if action == "new-variant" and method == "POST" and kind.name == "families":
            body = _body(request)
            body.pop("name", None)  # the display name is the linked catalog product's: no column here
            return _write(KINDS["variants"], None, {**body, "family": _row(kind, pk).pk}, user), 201
        if action == "duplicate" and method == "POST" and kind.name == "variants":
            body = tools.duplicate_body(_row(kind, pk), _body(request))
            return _write(kind, None, body, user), 201
        if action == "file" and method == "POST" and kind.name == "marketing-resources":
            return tools.upload_file(request, _row(kind, pk), user), 200
        if action not in ("status", "preview", "new-variant", "duplicate", "file"):
            raise ApiError("not_found", "Not found.", status=404)
    raise _not_allowed()


def serve(request, actor, rest, audit=None):
    """One call, for either actor: an HQ staff User (handle, below) or the catalog-owner
    editorial.OwnerActor (apps/education/api_owner_pim.py). `audit(request, parts, answer)` runs
    after a successful write."""
    try:
        editorial.require_staff(actor)
        parts = [p for p in rest.split("/") if p]
        if audit is not None and request.method not in ("GET", "HEAD"):
            with transaction.atomic():  # the owner's write and its audit row stand or fall together
                answer, status = _route(request, actor, parts)
                audit(request, parts, answer)
        else:
            answer, status = _route(request, actor, parts)
        return answer if hasattr(answer, "status_code") else _respond(answer, status)
    except ApiError as refusal:
        return _error(refusal)
    except IntegrityError:
        return _error(ApiError("conflict", "That conflicts with an existing record.", status=409))


def handle(request, user, rest):
    """One call under /staff/v1/pim/. `user` is the staff user of a session that passed both steps."""
    return serve(request, user, rest)
