"""The store's Santé activation cards (ClickUp z8uq9n2uth) and their history. Every row belongs to
one site. The PIN is kept only as Fernet ciphertext, under the key of the store's Xendit key
(apps/payments/crypto.py); the history holds no PIN and no ID number."""
from django.db import models
from django.db.models import Q
from django.utils import timezone

from apps.common.ids import new_public_id
from apps.pack.models import AppendOnly

FREE, HELD, USED, NOT_WORKING = "free", "held", "used", "not_working"
STATUSES = (FREE, HELD, USED, NOT_WORKING)


def new_card_id():
    return new_public_id("acd")


class ActivationCard(models.Model):
    public_id = models.CharField(max_length=40, unique=True, default=new_card_id, editable=False)
    site = models.ForeignKey("sites.Site", on_delete=models.PROTECT, related_name="activation_cards")
    id_number = models.CharField(max_length=64)
    pin_encrypted = models.TextField(blank=True, default="")  # empty: loaded as used, or erased
    package = models.CharField(max_length=64, blank=True, default="")
    status = models.CharField(max_length=12, default=FREE)
    list_order = models.PositiveIntegerField()  # the order cards are handed out
    # The registration the card is held for, was used by, or was set aside for.
    registration = models.ForeignKey(
        "pack.SanteRegistration", on_delete=models.PROTECT, null=True, blank=True, related_name="activation_cards"
    )
    held_at = models.DateTimeField(null=True, blank=True)
    held_by = models.CharField(max_length=254, blank=True, default="")
    used_at = models.DateTimeField(null=True, blank=True)
    used_by = models.CharField(max_length=254, blank=True, default="")
    set_aside_at = models.DateTimeField(null=True, blank=True)
    set_aside_by = models.CharField(max_length=254, blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        indexes = [models.Index(fields=["site", "status", "list_order"], name="acard_site_status_order")]
        constraints = [
            models.UniqueConstraint(fields=["site", "id_number"], name="acard_site_id_number_uniq"),
            models.UniqueConstraint(fields=["registration"], condition=Q(status=HELD), name="acard_one_held_per_reg"),
            models.UniqueConstraint(fields=["registration"], condition=Q(status=USED), name="acard_one_used_per_reg"),
            models.CheckConstraint(condition=Q(status__in=STATUSES), name="acard_status_valid"),
            # Free: no registration. Held: one. Used: one and the time, or neither and no PIN (the
            # card was already used when the list was loaded).
            models.CheckConstraint(
                condition=(
                    Q(status=FREE, registration__isnull=True)
                    | Q(status=HELD, registration__isnull=False)
                    | Q(status=USED, registration__isnull=False, used_at__isnull=False)
                    | Q(status=USED, registration__isnull=True, used_at__isnull=True, pin_encrypted="")
                    | Q(status=NOT_WORKING)
                ),
                name="acard_status_registration",
            ),
        ]

    def __str__(self):
        return self.public_id


class ActivationCardEvent(AppendOnly):
    """One change of one card: what, who, when, why. Never a PIN."""

    site = models.ForeignKey("sites.Site", on_delete=models.PROTECT, related_name="activation_card_events")
    card = models.ForeignKey(ActivationCard, on_delete=models.PROTECT, related_name="events")
    change = models.CharField(max_length=16)
    actor_type = models.CharField(max_length=16)
    actor_ref = models.PositiveBigIntegerField(null=True, blank=True)
    actor_label = models.CharField(max_length=254, blank=True, default="")
    reason = models.CharField(max_length=40, blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        ordering = ["created_at", "pk"]
