"""An affiliate's saved receivers (port of TWCinc's recipient book, app/commerce/views/ajax.py): name,
mobile and a delivery address in this codebase's shape. The affiliate's own, this site only; archived,
never deleted. The address is validated like a placed order's (province the ZIP dataset knows)."""
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.utils import timezone

from apps.common.errors import ApiError
from apps.common.phones import normalise_ph_mobile
from apps.shop import constants as C, placement
from apps.shop.models import ShopRecipient


def active(site, member):
    return ShopRecipient.objects.filter(site=site, member=member, archived_at__isnull=True)


def row(r):
    return {"id": r.public_id, "name": r.name, "mobile": r.mobile, "email": r.email, "address": r.address}


def clean_email(raw):
    """The optional receiver email: trimmed and lower-cased; blank is fine, anything else must be an address."""
    email = str(raw or "").strip().lower()
    if email:
        validate_email(email)
    return email


def email_for(site, member, public_id):
    """The email saved on this member's own active recipient, "" when none, blank, archived or not theirs."""
    if not public_id:
        return ""
    return active(site, member).filter(public_id=str(public_id)).values_list("email", flat=True).first() or ""


def add(site, member, name, mobile, address, email=""):
    errors = {}
    name = " ".join(str(name or "").split())
    if not 1 <= len(name) <= C.RECEIVER_NAME_MAX:
        errors["name"] = "Enter the receiver's name."
    try:
        mobile = normalise_ph_mobile(str(mobile or "").strip())
    except ValueError:
        errors["mobile"] = "Enter a valid Philippine mobile number."
    try:
        email = clean_email(email)
    except ValidationError:
        errors["email"] = "Enter a valid email address."
    if errors:
        raise placement._invalid(errors, "invalid_receiver")
    clean = placement.clean_address(None, C.GUEST, address)  # raises 422 invalid_address
    with transaction.atomic():
        if active(site, member).select_for_update().count() >= C.RECIPIENTS_MAX:
            raise ApiError("too_many_recipients", "You can keep up to 50 saved receivers. Remove one first.", status=422)
        return ShopRecipient.objects.create(site=site, member=member, name=name, mobile=mobile, email=email, address=clean)


def archive(site, member, public_id):
    updated = active(site, member).filter(public_id=public_id).update(archived_at=timezone.now())
    if not updated:
        raise ApiError("not_found", "Not found.", status=404)
