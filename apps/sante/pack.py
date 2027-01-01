"""What a Santé site's buyers may ask about the Membership Pack: its price, whether it can be
bought, the agreement and the accounts to pay. Reads only; checkout is a later slice.

The price is a code constant, not a catalog product. Money is integer centavos.
"""
from apps.common import private_files
from apps.pack import constants as C, offer
from apps.payments import services as payments
from apps.payments.models import SitePaymentAccount
from apps.sante import agreement

PRICE_CENTAVOS = C.PRICE_CENTAVOS  # PHP 1,488.00, the regular price
CURRENCY = "PHP"


def accounts(site):
    """The accounts a buyer may pay to: none while direct transfer is off or none is set up."""
    if not payments.any_method(site):
        return []
    return [payments.account_out(row) for row in payments.active_accounts(site)]


def sale_out(now=None):
    """The Upgrade Sale window: open until SALE_ENDS (exclusive, Jan 1 2027 00:00 Manila)."""
    now = now or C.sale_clock()
    return {"open": C.sale_open(now), "ends_at": C.SALE_ENDS.isoformat()}


def packages_out(now=None, contents=C.CONTENTS_BOXES):
    """The packages on offer now: all three inside the sale window, only `regular` after it. `contents` is
    what `regular` is now (apps/pack/offer.py)."""
    now = now or C.sale_clock()
    out = [
        {"code": code, "item": C.PACKAGES[code][1], "price_centavos": C.PACKAGES[code][0],
         "retail_centavos": C.PACKAGES[code][2]}
        for code in C.packages_open(now)
    ]
    if contents == C.CONTENTS_CANISTER:
        for row in out:
            if row["code"] == C.REGULAR:
                row.update(item=C.CANISTER_ITEM, retail_centavos=C.CANISTER_RETAIL_CENTAVOS)
    return out


def pack_out(site):
    """The pack as the site's buyers see it. Available only with a payment account to pay to
    and a published agreement version (TWCinc: acceptance.available and the payment method)."""
    pay_to = accounts(site)
    methods = payments.methods_available(site)  # what buyers may choose now; Xendit only when offered and working
    active = agreement.active_version()
    now = C.sale_clock()
    contents = offer.contents_now(site, now)
    return {
        "price_centavos": PRICE_CENTAVOS,
        "contents": contents,
        "packages": packages_out(now, contents),
        "sale": sale_out(now),
        "currency": CURRENCY,
        "methods": {"direct": bool(pay_to), "xendit": methods["xendit"]},
        "available": (bool(pay_to) or methods["xendit"]) and active is not None,
        "agreement": (
            {"id": active.pk, "label": active.version_label, "effective_date": active.effective_date.isoformat()}
            if active else None
        ),
        "payment_accounts": pay_to,
    }


def qr_of(site, account_id):
    """(bytes, content type) of an active account's QR code on this site, or None."""
    row = SitePaymentAccount.objects.filter(
        site=site, public_id=account_id, removed_at__isnull=True
    ).exclude(qr_file_key="").first()
    if row is None or not payments.any_method(site):
        return None
    try:
        data = private_files.read(row.qr_file_key)
    except Exception:  # noqa: BLE001 - an unreadable object reads as missing
        return None
    content_type = private_files.sniff(data[:16])
    return (data, content_type) if content_type.startswith("image/") else None
