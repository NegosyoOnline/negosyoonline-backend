"""The signed reference in the Xendit return address (PACK-SUCCESS-THEN-LOGIN): it names one order of
one site so the return page can say how its payment stands with no cookie. Signed, not stored, good for
7 days. It is no session: only checkout/payment-status/ reads it. Never log it."""
from django.core import signing

from apps.pack import constants as C
from apps.pack.models import PackOrder

SALT = "apps.pack.return-ref"


def sign(order):
    return signing.dumps({"o": order.public_id, "s": order.site_id}, salt=SALT)


def read(site, value):
    """The site's Xendit order this reference names, else None (bad, tampered, expired, another site's)."""
    if not value or len(value) > C.RETURN_REF_MAX_LENGTH:
        return None
    try:
        data = signing.loads(value, salt=SALT, max_age=C.RETURN_REF_SECONDS)
    except (signing.BadSignature, ValueError):
        return None
    if not isinstance(data, dict) or data.get("s") != site.pk:
        return None
    return PackOrder.objects.select_related("site", "member").filter(
        site=site, public_id=str(data.get("o")), payment_method=C.XENDIT
    ).first()
