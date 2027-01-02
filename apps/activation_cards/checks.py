"""The card switch needs the Membership Pack, the credential encryption key and the go-live moment."""
from django.conf import settings
from django.core.checks import Error, register

from apps.activation_cards import services
from apps.payments import crypto


@register(deploy=True)
def check_activation_cards(app_configs, **kwargs):
    if not settings.ACTIVATION_CARDS_ENABLED:
        return []
    found = []
    if not crypto.key_ready():
        found.append(Error(
            "ACTIVATION_CARDS_ENABLED is on but the credential encryption key is missing or invalid.",
            hint="Set PAYMENT_CREDENTIALS_ENCRYPTION_KEY to a Fernet key on the api service.",
            id="activation_cards.E001",
        ))
    if not settings.PACK_ENABLED:
        found.append(Error(
            "ACTIVATION_CARDS_ENABLED is on but PACK_ENABLED is not.",
            hint="Cards are used by Membership Pack registrations; turn PACK_ENABLED on first.",
            id="activation_cards.E002",
        ))
    if services.pack_live_at() is None:
        found.append(Error(
            "ACTIVATION_CARDS_ENABLED is on but ACTIVATION_CARDS_PACK_LIVE_AT is missing, unreadable or has no zone.",
            hint="Set it to the moment the canister pack went live, with its zone, e.g. 2027-01-02T20:00:00+08:00.",
            id="activation_cards.E003",
        ))
    return found
