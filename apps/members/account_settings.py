"""The member's Account settings page (ClickUp z8uq9mpgyw): profile, avatar, alternative email and the
legal acceptances. Flow adapted from TWCinc app/accounts/views/settings.py (save_profile, save_photo,
the alternative-email flow) and its UserLegalAcceptance model; fitted to the site-scoped member
session. Every function takes the site and the member the session already proved; nothing here reads
a member from a request body."""
import io
import logging
from datetime import date

from django.db.models import Q
from django.utils import timezone

from apps.common import private_files
from apps.common.errors import ApiError

from . import contacts, referral, sante_ref
from .models import GENDERS, LEGAL_DOCUMENTS, Member, MemberLegalAcceptance

logger = logging.getLogger(__name__)

NAME_MIN, NAME_MAX = 1, 120
AGE_MIN, AGE_MAX = 18, 120
AVATAR_MAX_BYTES = 5 * 1024 * 1024
AVATAR_EDGE = 512  # the stored picture: a centred square, at most this many pixels a side
AVATAR_MAX_PIXELS = 40_000_000  # a JPEG; refused before decoding, a decompression-bomb guard
AVATAR_MAX_PIXELS_FULL = 8_000_000  # a PNG or WebP: always decoded at full size, so it costs far more memory
AVATAR_MAX_DECODED = 12_000_000  # what a JPEG may still measure once reduced: a long, narrow one is hardly reduced
AVATAR_TYPES = ("image/jpeg", "image/png", "image/webp")
DOCUMENTS = tuple(key for key, _ in LEGAL_DOCUMENTS)
GENDER_KEYS = tuple(key for key, _ in GENDERS)


def _invalid(field, message, code="invalid_request"):
    return ApiError(code, "Some values are missing or invalid.", fields={field: [message]})


# -- the page's data ----------------------------------------------------------------------------


def current_versions():
    """The version of each document a member accepts today: the policy set's one version."""
    from apps.pack import policies  # lazy: pack imports members

    return {document: policies.POLICY_VERSION for document in DOCUMENTS}


def _latest_acceptances(member):
    latest = {}
    for row in MemberLegalAcceptance.objects.filter(member=member).order_by("-accepted_at", "-pk"):
        latest.setdefault(row.document, row)
    return latest


def legal_status(site, member):
    versions, latest = current_versions(), _latest_acceptances(member)
    out = {}
    for document in DOCUMENTS:
        row = latest.get(document)
        out[document] = {
            "accepted": row is not None and row.version == versions[document],
            "version": row.version if row else "",
            "accepted_at": row.accepted_at.isoformat() if row else None,
            "current_version": versions[document],
        }
    from apps.pack.models import PackAgreementAcceptance  # lazy: pack imports members
    from apps.sante import agreement as sante_agreement

    accepted = (PackAgreementAcceptance.objects.select_related("version")
                .filter(site=site, order__member=member).order_by("-accepted_at", "-pk").first())
    active = sante_agreement.active_version()
    out["membership_agreement"] = {
        "accepted": accepted is not None,
        "version": accepted.version.version_label if accepted else "",
        "accepted_at": accepted.accepted_at.isoformat() if accepted else None,
        "current_version": str(active.pk) if active else "",
        "available": accepted is not None or _agreement_target(site, member) is not None,
    }
    return out


def _agreement_target(site, member, *, lock=False):
    """The member's order a Membership Agreement acceptance attaches to (ClickUp z8uq9mtbr3, S5): the order of
    the member's registration on this site when it has no acceptance, else the member's oldest paid, not returned
    order on this site with no acceptance. None when there is none. With `lock` the order row is locked."""
    from apps.pack import constants as C  # lazy: pack imports members
    from apps.pack.models import PackOrder, SanteRegistration

    def pick(qs):
        return qs.select_for_update(of=("self",)).first() if lock else qs.first()

    free = PackOrder.objects.filter(site_id=site.pk, member=member, acceptance__isnull=True)
    reg = SanteRegistration.objects.filter(site_id=site.pk, member=member).first()
    if reg is not None:
        order = pick(free.filter(pk=reg.pack_order_id))
        if order is not None:
            return order
    return pick(free.filter(payment_status__in=C.PAYMENT_OK, returned_at__isnull=True).order_by("created_at", "pk"))


def sante_member_id(site, member):
    """The Santé ID of the member's latest registration that is not purged, or None."""
    from apps.pack.models import SanteRegistration  # lazy: pack imports members

    row = (SanteRegistration.objects.filter(site=site, member=member, details_purged_at__isnull=True)
           .order_by("-created_at", "-pk").first())
    return (row.sante_member_id or None) if row else None


def setup(member, legal):
    checks = {
        "mobile": member.mobile_state == "verified",
        "email": member.email_state == "verified",
        "agreements": legal["terms"]["accepted"] and legal["privacy"]["accepted"],
    }
    return {**checks, "percent": round(sum(checks.values()) / len(checks) * 100)}


def snapshot(site, member):
    """The settings fields GET /account/ adds to the contact fields it always answered."""
    legal = legal_status(site, member)
    handle = referral.ensure_username(member)
    return {
        "full_name": member.full_name,
        "gender": member.gender,
        "birth_date": member.birth_date.isoformat() if member.birth_date else None,
        "alt_email_masked": contacts.mask("email", member.alt_email) if member.alt_email else "",
        "alt_email_verified": bool(member.alt_email) and member.alt_email_verified_at is not None,
        "has_avatar": bool(member.avatar_key),
        "membership_type": member.membership_type,
        "member_since": member.created_at.isoformat(),
        "sante_member_id": sante_member_id(site, member),
        "sante_ref_code": member.sante_ref_code,
        "referral_username": handle,
        "username_locked": bool(handle),  # set once: only the store owner changes it afterwards
        "setup": setup(member, legal),
        "legal": legal,
    }


# -- profile ------------------------------------------------------------------------------------


def _birth_date(raw):
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        born = date.fromisoformat(raw)
    except ValueError:
        raise _invalid("birth_date", "Enter a valid date of birth.") from None
    today = timezone.localdate()
    if born >= today:
        raise _invalid("birth_date", "Your date of birth must be in the past.")
    age = today.year - born.year - ((today.month, today.day) < (born.month, born.day))
    if not AGE_MIN <= age <= AGE_MAX:
        raise _invalid("birth_date", f"You must be {AGE_MIN} to {AGE_MAX} years old.")
    return born


def save_profile(site, member, *, full_name, gender, birth_date):
    name = " ".join((full_name or "").split())
    if not NAME_MIN <= len(name) <= NAME_MAX:
        raise _invalid("full_name", f"Enter your full name, up to {NAME_MAX} characters.")
    gender = (gender or "").strip()
    if gender and gender not in GENDER_KEYS:
        raise _invalid("gender", "Choose one of the options.")
    born = _birth_date(birth_date)
    Member.objects.filter(pk=member.pk, site=site).update(
        full_name=name, gender=gender, birth_date=born, updated_at=timezone.now())
    member.refresh_from_db()
    return member


def save_sante_ref(site, member, *, value):
    """Store the member's own Santé referral code (a bare code or a pasted Santé link; "" clears)."""
    try:
        code = sante_ref.clean_sante_ref(value)
    except ValueError as error:
        raise _invalid("sante_ref_code", str(error)) from None
    Member.objects.filter(pk=member.pk, site=site).update(sante_ref_code=code, updated_at=timezone.now())
    member.refresh_from_db()
    return member


def save_username(site, member, *, value):
    """The member's own referral username (z8uq9mq7x3); rules and errors in referral.set_username."""
    from apps.common import throttle

    throttle.hit("member-username", member.pk, limit=30, window=3600)
    referral.set_username(site, member, value)
    member.refresh_from_db()
    return member


# -- avatar -------------------------------------------------------------------------------------


def _avatar_error(message, code="invalid_image"):
    return ApiError(code, message, fields={"image": [message]})


def prepare_avatar(upload):
    """The re-encoded picture (JPEG bytes, a centred square) of an uploaded file, or ApiError. The
    type is judged by the file's first bytes (the declared type must agree) and the picture is
    decoded and written again, so metadata and anything appended to the file are dropped."""
    from PIL import Image, ImageOps, UnidentifiedImageError

    try:
        raw, content_type = private_files.check(upload, allowed=AVATAR_TYPES, max_bytes=AVATAR_MAX_BYTES)
    except private_files.FileRefused as refused:
        if refused.reason == private_files.TOO_LARGE:
            raise _avatar_error("The photo must be 5 MB or smaller.", "image_too_large") from None
        raise _avatar_error("Use a JPEG, PNG or WebP photo.", "invalid_image_type") from None
    try:
        image = Image.open(io.BytesIO(raw))
        limit = AVATAR_MAX_PIXELS if content_type == "image/jpeg" else AVATAR_MAX_PIXELS_FULL
        if image.width * image.height > limit:
            raise _avatar_error("This photo is too large. Use a smaller one.", "image_too_large")
        image.draft("RGB", (2 * AVATAR_EDGE, 2 * AVATAR_EDGE))  # a JPEG is decoded already reduced; else nothing
        if image.width * image.height > AVATAR_MAX_DECODED:
            raise _avatar_error("This photo is too large. Use a smaller one.", "image_too_large")
        image = ImageOps.exif_transpose(image)
        if image.mode in ("RGBA", "LA", "P"):
            rgba = image.convert("RGBA")
            flat = Image.new("RGB", rgba.size, (255, 255, 255))
            flat.paste(rgba, mask=rgba.getchannel("A"))
            image = flat
        else:
            image = image.convert("RGB")
        edge = min(AVATAR_EDGE, *image.size)
        image = ImageOps.fit(image, (edge, edge), method=Image.Resampling.LANCZOS)
        out = io.BytesIO()
        image.save(out, "JPEG", quality=88, optimize=True)
    except ApiError:
        raise
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        raise _avatar_error("We could not read this photo. Try another one.") from None
    return out.getvalue()


def _avatar_folder(site, member):
    return f"member-avatars/{site.pk}/{member.pk}"


def save_avatar(site, member, upload):
    content = prepare_avatar(upload)
    try:
        key = private_files.save(_avatar_folder(site, member), content, "image/jpeg")
    except private_files.StoreError:
        raise ApiError("store_unavailable", "We could not save your photo. Please try again shortly.",
                       status=503) from None
    old = member.avatar_key
    try:
        Member.objects.filter(pk=member.pk, site=site).update(avatar_key=key, updated_at=timezone.now())
    except BaseException:
        private_files.discard(key)
        raise
    private_files.discard(old)
    member.avatar_key = key
    return member


def read_avatar(site, member):
    """(bytes, content type) of the member's own picture, or None."""
    if not member.avatar_key or not member.avatar_key.startswith(_avatar_folder(site, member) + "/"):
        return None
    try:
        return private_files.read(member.avatar_key), "image/jpeg"
    except private_files.StoreError:
        logger.warning("member avatar could not be read, site %s", site.public_id)
        raise ApiError("store_unavailable", "We could not load your photo.", status=503) from None


def delete_avatar(site, member):
    old = member.avatar_key
    if old:
        Member.objects.filter(pk=member.pk, site=site).update(avatar_key="", updated_at=timezone.now())
        private_files.discard(old)
        member.avatar_key = ""
    return member


# -- alternative email --------------------------------------------------------------------------


def _alt_taken(site, member, value):
    return (Member.objects.filter(site=site).filter(Q(email=value) | Q(alt_email=value))
            .exclude(pk=member.pk).exists())


# -- legal acceptance ---------------------------------------------------------------------------


def _accept_membership_agreement(site, member, version):
    """The member accepts the Membership Agreement in Account settings (S5/S6): one acceptance per member on the
    site, written with the active version at that instant. Already accepted writes nothing."""
    from django.db import transaction

    from apps.pack import records
    from apps.pack.models import PackAgreementAcceptance
    from apps.sante import agreement as sante_agreement
    from apps.sante.models import MembershipAgreement

    with transaction.atomic():
        MembershipAgreement.objects.select_for_update().filter(pk=1).first()
        active = sante_agreement.active_version()
        if active is None:
            raise ApiError("not_available", "The Membership Agreement is not available right now.", status=409)
        if (version or "").strip() != str(active.pk):
            raise ApiError("version_mismatch", "This version is out of date. Reload the page and review it again.",
                           fields={"version": ["This version is out of date."]})
        if PackAgreementAcceptance.objects.filter(site=site, order__member=member).exists():
            return
        order = _agreement_target(site, member, lock=True)  # re-checked under the order lock
        if order is None:
            raise ApiError("not_available", "There is no membership order to attach this to.", status=409)
        records.write_acceptance(order, active, timezone.now())


def accept_legal(site, member, *, document, version):
    if document == "membership_agreement":
        return _accept_membership_agreement(site, member, version)
    if document not in DOCUMENTS:
        raise _invalid("document", "Choose terms, privacy or the membership agreement.")
    current = current_versions()[document]
    if (version or "").strip() != current:
        raise ApiError("version_mismatch", "This version is out of date. Reload the page and review it again.",
                       fields={"version": ["This version is out of date."]})
    latest = _latest_acceptances(member).get(document)
    if latest is None or latest.version != current:  # accepting twice writes one row
        MemberLegalAcceptance.objects.create(site=site, member=member, document=document, version=current)
