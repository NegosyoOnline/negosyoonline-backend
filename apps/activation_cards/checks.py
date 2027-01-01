"""The card switch needs the Membership Pack and the credential encryption key."""
from django.conf import settings
from django.core.checks import Error, register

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
    return found
