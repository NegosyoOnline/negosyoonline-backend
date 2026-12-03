"""The member's Account settings page (ClickUp z8uq9mpgyw): profile, avatar, alternative email and the
legal acceptances. Flow adapted from TWCinc app/accounts/views/settings.py (save_profile, save_photo,
the alternative-email flow) and its UserLegalAcceptance model; fitted to the site-scoped member
session. Every function takes the site and the member the session already proved; nothing here reads
a member from a request body."""
import io
import logging
from datetime import date

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from apps.common import private_files
from apps.common.errors import ApiError

from . import contacts, messaging, otp
from .models import GENDERS, LEGAL_DOCUMENTS, Member, MemberLegalAcceptance

logger = logging.getLogger(__name__)

NAME_MIN, NAME_MAX = 1, 120
AGE_MIN, AGE_MAX = 18, 120
AVATAR_MAX_BYTES = 5 * 1024 * 1024
AVATAR_EDGE = 512  # the stored picture: a centred square, at most this many pixels a side
AVATAR_MAX_PIXELS = 40_000_000  # refused before decoding; a decompression-bomb guard
AVATAR_TYPES = ("image/jpeg", "image/png", "image/webp")
DOCUMENTS = tuple(key for key, _ in LEGAL_DOCUMENTS)
GENDER_KEYS = tuple(key for key, _ in GENDERS)
ALT_SAME_AS_EMAIL = "This is already your email."
ALT_SAME = "This is already your alternative email."
ALT_IN_USE = "This email is already used by another member."
ALT_NONE = "You have no alternative email."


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

    agreement = (PackAgreementAcceptance.objects.select_related("version")
                 .filter(site=site, order__member=member).order_by("-accepted_at", "-pk").first())
    out["membership_agreement"] = {
        "accepted": agreement is not None, "version": agreement.version.version_label if agreement else "",
    }
    return out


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


# -- avatar -------------------------------------------------------------------------------------


def _avatar_error(message, code="invalid_image"):
    return ApiError(code, message, fields={"image": [message]})


def prepare_avatar(upload):
    """The re-encoded picture (JPEG bytes, a centred square) of an uploaded file, or ApiError. The
    type is judged by the file's first bytes (the declared type must agree) and the picture is
    decoded and written again, so metadata and anything appended to the file are dropped."""
    from PIL import Image, ImageOps, UnidentifiedImageError

    try:
        raw, _ = private_files.check(upload, allowed=AVATAR_TYPES, max_bytes=AVATAR_MAX_BYTES)
    except private_files.FileRefused as refused:
        if refused.reason == private_files.TOO_LARGE:
            raise _avatar_error("The photo must be 5 MB or smaller.", "image_too_large") from None
        raise _avatar_error("Use a JPEG, PNG or WebP photo.", "invalid_image_type") from None
    try:
        image = Image.open(io.BytesIO(raw))
        if image.width * image.height > AVATAR_MAX_PIXELS:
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


def _in_use():
    return ApiError("contact_in_use", ALT_IN_USE, status=409, fields={"alt_email": [ALT_IN_USE]})


def alt_email_send(site, member, *, session_raw, raw_value, ip=None):
    value = contacts.clean_email(raw_value, "alt_email")
    if value == member.email:
        raise _invalid("alt_email", ALT_SAME_AS_EMAIL, "same_contact")
    if value == member.alt_email and member.alt_email_verified_at is not None:
        raise _invalid("alt_email", ALT_SAME, "same_contact")
    otp.throttle_signed_in(member, ip)  # the in-use probe spends the member budget like a send
    if _alt_taken(site, member, value):
        raise _in_use()
    ch, code = otp.open_challenge(site, purpose="alt_email", channel="email", target=value,
                                  binding_raw=session_raw, member=member)
    if code is None:  # the delivery-target cap turned it into a decoy: answer as a limit
        raise otp.rate_limited()
    err = messaging.outcome_error(messaging.deliver_code(ch, code))
    if err is not None:
        raise err
    return value


def alt_email_verify(site, member, *, session_raw, code, ip=None):
    otp.throttle_verify(ip)
    ch = otp.verify_challenge(site, purpose="alt_email", binding_raw=session_raw, code=code)
    if ch.member_id != member.pk:
        raise otp.error("expired")
    now = timezone.now()
    try:
        with transaction.atomic():
            m = Member.objects.select_for_update().get(pk=member.pk, site=site)
            if ch.target == m.email or _alt_taken(site, m, ch.target):
                raise _in_use()
            had = bool(m.alt_email)
            m.alt_email, m.alt_email_verified_at = ch.target, now
            m.save(update_fields=["alt_email", "alt_email_verified_at", "updated_at"])
    except IntegrityError:
        raise _in_use() from None
    messaging.send_alt_email_notice(site, m, "changed" if had else "added")
    return m


def alt_email_remove(site, member):
    if not member.alt_email:
        raise ApiError("no_alt_email", ALT_NONE, status=409)
    with transaction.atomic():
        m = Member.objects.select_for_update().get(pk=member.pk, site=site)
        m.alt_email, m.alt_email_verified_at = "", None
        m.save(update_fields=["alt_email", "alt_email_verified_at", "updated_at"])
    messaging.send_alt_email_notice(site, m, "removed")
    return m


# -- legal acceptance ---------------------------------------------------------------------------


def accept_legal(site, member, *, document, version):
    if document not in DOCUMENTS:
        raise _invalid("document", "Choose terms or privacy.")
    current = current_versions()[document]
    if (version or "").strip() != current:
        raise ApiError("version_mismatch", "This version is out of date. Reload the page and review it again.",
                       fields={"version": ["This version is out of date."]})
    latest = _latest_acceptances(member).get(document)
    if latest is None or latest.version != current:  # accepting twice writes one row
        MemberLegalAcceptance.objects.create(site=site, member=member, document=document, version=current)
