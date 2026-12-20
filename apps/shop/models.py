"""Santé shop orders and the evidence kept with them (port of TWCinc's negosyoonline_storefront
models, in this codebase's pack pattern).

Every row belongs to one site. Shop orders are never deleted. Order lines, proof submissions and
order events are append-only: no update, no delete, not even by queryset. Money is integer
centavos. There is no per-order billing: an order keeps its unique number and `created_at`."""
from django.db import models
from django.db.models import Q
from django.utils import timezone

from apps.common.ids import new_public_id
from apps.shop import constants as C


class ImmutableRecordError(Exception):
    pass


def new_order_id():
    return new_public_id("sho")


def new_review_id():
    return new_public_id("review")


def new_proof_id():
    return new_public_id("shp")


class ShopOrder(models.Model):
    public_id = models.CharField(max_length=40, unique=True, default=new_order_id, editable=False)
    site = models.ForeignKey("sites.Site", on_delete=models.PROTECT, related_name="shop_orders")
    order_number = models.CharField(max_length=8)  # SO00001
    buyer_kind = models.CharField(max_length=12, choices=C.BUYER_KINDS)
    member = models.ForeignKey(
        "members.Member", null=True, blank=True, on_delete=models.PROTECT, related_name="shop_orders"
    )
    ship_mode = models.CharField(max_length=10, choices=C.SHIP_MODES)
    # Set only for ship_mode "different": the member whose lines' earnings are recorded.
    credited_member = models.ForeignKey(
        "members.Member", null=True, blank=True, on_delete=models.PROTECT,
        related_name="credited_shop_orders",
    )
    receiver_name = models.CharField(max_length=C.RECEIVER_NAME_MAX)
    receiver_mobile = models.CharField(max_length=13)
    contact_email = models.EmailField(max_length=254, blank=True)
    delivery_address = models.JSONField(default=dict)  # province, city, barangay, line, zip, landmark
    payment_status = models.CharField(max_length=16, choices=C.PAYMENT_STATUSES)
    # How it is paid: "direct" (transfer with proof) or "xendit" (hosted invoice on the site's own key,
    # the only way an affiliate pays). Adapted from apps/pack/models.py PackOrder.
    payment_method = models.CharField(max_length=8, default=C.DIRECT)
    xendit_external_id = models.CharField(max_length=64, unique=True, null=True, blank=True)
    xendit_invoice_id = models.CharField(max_length=64, blank=True, default="")
    xendit_invoice_url = models.URLField(max_length=500, blank=True, default="")
    xendit_paid_method = models.CharField(max_length=32, blank=True, default="")
    xendit_paid_channel = models.CharField(max_length=32, blank=True, default="")
    xendit_expires_at = models.DateTimeField(null=True, blank=True)
    currency = models.CharField(max_length=3, default=C.CURRENCY)
    subtotal_centavos = models.PositiveBigIntegerField()
    shipping_charged_centavos = models.PositiveBigIntegerField(default=0)
    shipping_computed_centavos = models.PositiveBigIntegerField(null=True, blank=True)
    shipping_policy = models.CharField(max_length=8, choices=C.SHIPPING_POLICIES)
    total_centavos = models.PositiveBigIntegerField()
    quote_fingerprint = models.CharField(max_length=64)
    idempotency_key = models.CharField(max_length=64)
    # SHA-256 of the token the placing buyer holds; the raw token is answered once.
    view_token_hash = models.CharField(max_length=64)
    verified_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancel_note = models.CharField(max_length=C.NOTE_MAX, blank=True)
    courier = models.CharField(max_length=C.COURIER_MAX, blank=True)
    tracking_no = models.CharField(max_length=C.TRACKING_MAX, blank=True)
    shipped_on = models.DateField(null=True, blank=True)
    delivered_on = models.DateField(null=True, blank=True)
    shipment_recorded_at = models.DateTimeField(null=True, blank=True)  # set when the owner records the shipment
    returned_at = models.DateTimeField(null=True, blank=True)  # returned to sender (one-way)
    state_version = models.PositiveIntegerField(default=1)  # every write that changes the order bumps it
    campaign = models.CharField(max_length=20, blank=True, default="")  # "sale_1212" for a 12.12 sale order
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.UniqueConstraint(fields=["site", "order_number"], name="shop_order_number_uniq"),
            models.UniqueConstraint(fields=["site", "idempotency_key"], name="shop_order_idem_uniq"),
            models.CheckConstraint(
                condition=~Q(payment_status=C.CANCELLED) | ~Q(cancel_note=""),
                name="shop_order_cancel_needs_note",
            ),
            models.CheckConstraint(
                condition=Q(delivered_on__isnull=True) | Q(shipped_on__isnull=False),
                name="shop_order_delivered_needs_shipped",
            ),
            models.CheckConstraint(
                condition=Q(shipped_on__isnull=True) | Q(payment_status=C.VERIFIED),
                name="shop_order_shipped_needs_verified",
            ),
            models.CheckConstraint(
                condition=(
                    Q(buyer_kind=C.GUEST, member__isnull=True)
                    | Q(buyer_kind__in=[C.MEMBER, C.AFFILIATE], member__isnull=False)
                ),
                name="shop_order_buyer_matches_member",
            ),
            models.CheckConstraint(
                condition=Q(buyer_kind=C.MEMBER) | Q(ship_mode=C.GUEST),
                name="shop_order_ship_mode_needs_member",  # an affiliate's order is always ship_mode guest
            ),
            models.CheckConstraint(condition=Q(payment_method__in=C.PAYMENT_METHODS), name="shop_order_method"),
            models.CheckConstraint(
                condition=Q(payment_method=C.DIRECT) | Q(xendit_external_id__isnull=False),
                name="shop_order_xendit_has_ref",
            ),
            models.CheckConstraint(
                condition=Q(total_centavos=models.F("subtotal_centavos") + models.F("shipping_charged_centavos")),
                name="shop_order_total_adds_up",
            ),
        ]

    def __str__(self):
        return self.order_number

    def delete(self, *args, **kwargs):
        raise ImmutableRecordError("Shop orders are never deleted.")

    def add_event(self, kind, *, note="", actor_type="system", actor_ref=None, actor_label=""):
        return ShopOrderEvent.objects.create(
            order=self, kind=kind, note=note, actor_type=actor_type, actor_ref=actor_ref,
            actor_label=actor_label,
        )


class EvidenceQuerySet(models.QuerySet):
    """A queryset write would skip AppendOnly's checks, so a queryset refuses every write."""

    def _refuse(self, *args, **kwargs):
        raise ImmutableRecordError(f"{self.model.__name__} rows are append-only.")

    update = delete = bulk_create = bulk_update = _refuse


class AppendOnly(models.Model):
    objects = EvidenceQuerySet.as_manager()

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ImmutableRecordError(f"{type(self).__name__} rows are append-only.")
        kwargs["force_insert"] = True  # an existing pk is an IntegrityError, never an UPDATE
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ImmutableRecordError(f"{type(self).__name__} rows are append-only.")


class ShopOrderLine(AppendOnly):
    """One product of an order, copied from the catalog snapshot at placement."""

    order = models.ForeignKey(ShopOrder, on_delete=models.PROTECT, related_name="lines")
    position = models.PositiveSmallIntegerField()
    product_id = models.CharField(max_length=40)  # the catalog product's public id
    code = models.CharField(max_length=64)
    name = models.CharField(max_length=120)
    revision = models.PositiveIntegerField()
    srp_centavos = models.PositiveBigIntegerField()
    earnings_rate = models.DecimalField(max_digits=5, decimal_places=4)
    quantity = models.PositiveSmallIntegerField()
    line_srp_total_centavos = models.PositiveBigIntegerField()
    line_earnings_centavos = models.PositiveBigIntegerField()
    line_members_total_centavos = models.PositiveBigIntegerField()
    line_charged_centavos = models.PositiveBigIntegerField()  # SRP or members total, per ship mode

    class Meta:
        ordering = ["order", "position"]
        constraints = [
            models.UniqueConstraint(fields=["order", "position"], name="shop_line_position_uniq"),
            models.CheckConstraint(
                condition=Q(quantity__gte=C.QTY_MIN, quantity__lte=C.QTY_MAX), name="shop_line_qty_range"
            ),
        ]


class ShopProofSubmission(AppendOnly):
    """The payment proof of an order: one per order, sent with the order. A snapshot of the
    account paid to, since the account may later be edited or removed."""

    public_id = models.CharField(max_length=40, unique=True, default=new_proof_id, editable=False)
    order = models.OneToOneField(ShopOrder, on_delete=models.PROTECT, related_name="proof")
    account_public_id = models.CharField(max_length=40)
    account_kind = models.CharField(max_length=8)
    account_provider_name = models.CharField(max_length=60)
    account_name = models.CharField(max_length=120)
    account_number_last4 = models.CharField(max_length=4)
    reference_number = models.CharField(max_length=C.REFERENCE_MAX)
    amount_sent_centavos = models.PositiveIntegerField()  # advisory: the owner compares it by eye
    file_key = models.CharField(max_length=255)
    content_type = models.CharField(max_length=32)
    size = models.PositiveIntegerField()
    submitted_at = models.DateTimeField(default=timezone.now, editable=False)
    ip_advisory = models.CharField(max_length=45, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(amount_sent_centavos__gt=0, amount_sent_centavos__lte=C.MAX_AMOUNT_CENTAVOS),
                name="shop_proof_amount_range",
            ),
        ]


class ShopOrderEvent(AppendOnly):
    """The audit trail of an order."""

    order = models.ForeignKey(ShopOrder, on_delete=models.PROTECT, related_name="events")
    kind = models.CharField(max_length=16, choices=C.EVENT_KINDS)
    actor_type = models.CharField(max_length=10, choices=C.ACTOR_TYPES)
    actor_ref = models.PositiveBigIntegerField(null=True, blank=True)
    actor_label = models.CharField(max_length=254, blank=True)
    note = models.CharField(max_length=C.NOTE_MAX, blank=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        ordering = ["created_at", "pk"]


class ProductReview(models.Model):
    """A buyer's review of one line of their own delivered order. It is created only by the buyer's
    call (apps/shop/product_reviews.py): never seeded, never by an admin. One per order line. The
    Subscriber may hide or show it and never changes its words. Reviews are kept, never deleted.
    The text is stored as plain text; whatever shows it must treat it as data."""

    public_id = models.CharField(max_length=40, unique=True, default=new_review_id, editable=False)
    site = models.ForeignKey("sites.Site", on_delete=models.PROTECT, related_name="product_reviews")
    order = models.ForeignKey(ShopOrder, on_delete=models.PROTECT, related_name="product_reviews")
    order_line = models.OneToOneField(ShopOrderLine, on_delete=models.PROTECT, related_name="review")
    product_id = models.CharField(max_length=40)  # the catalog product's public id
    rating = models.PositiveSmallIntegerField()
    body = models.TextField(blank=True, default="")
    display_name = models.CharField(max_length=C.REVIEW_NAME_MAX)
    is_hidden = models.BooleanField(default=False)
    hidden_at = models.DateTimeField(null=True, blank=True)
    edited_at = models.DateTimeField(null=True, blank=True)  # set by the one edit
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [models.Index(fields=["site", "product_id", "is_hidden", "-created_at"], name="shop_review_product_idx")]
        constraints = [
            models.CheckConstraint(
                condition=Q(rating__gte=C.RATING_MIN, rating__lte=C.RATING_MAX), name="shop_review_rating_range"
            ),
            models.CheckConstraint(
                condition=(Q(is_hidden=True, hidden_at__isnull=False) | Q(is_hidden=False, hidden_at__isnull=True)),
                name="shop_review_hidden_matches_time",
            ),
        ]

    def delete(self, *args, **kwargs):
        raise ImmutableRecordError("Product reviews are never deleted.")


class ShopCampaignStock(models.Model):
    """Component units left for one campaign of one site (apps/shop/sale_1212.py). Placement locks the rows
    and deducts the cart's component totals; an unpaid order's units come back once (apps/shop/sale_stock.py)."""

    site = models.ForeignKey("sites.Site", on_delete=models.CASCADE, related_name="campaign_stock")
    campaign = models.CharField(max_length=20)
    component_code = models.CharField(max_length=64)
    units_left = models.PositiveIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["site", "campaign", "component_code"], name="shop_campaign_stock_uniq"),
        ]


class ShopSettings(models.Model):
    """The store's shop settings, one row per site (no row = defaults). `free_shipping_min_centavos`:
    an affiliate order whose charged subtotal reaches it ships free; no row means PHP 1,500 (quote.DEFAULT_FREE_SHIPPING_MIN_CENTAVOS), a saved 0 means always free."""

    site = models.OneToOneField("sites.Site", on_delete=models.CASCADE, related_name="shop_settings")
    free_shipping_min_centavos = models.PositiveIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)


def new_recipient_id():
    return new_public_id("shr")


class ShopRecipient(models.Model):
    """An affiliate's saved receiver (TWCinc's recipient book): name, mobile and the delivery address
    (line, barangay, city, province, zip, landmark). Archived, never deleted. Site and member scoped."""

    public_id = models.CharField(max_length=40, unique=True, default=new_recipient_id, editable=False)
    site = models.ForeignKey("sites.Site", on_delete=models.PROTECT, related_name="shop_recipients")
    member = models.ForeignKey("members.Member", on_delete=models.PROTECT, related_name="shop_recipients")
    name = models.CharField(max_length=C.RECEIVER_NAME_MAX)
    mobile = models.CharField(max_length=13)
    email = models.EmailField(max_length=254, blank=True)  # optional: where order updates go for orders placed with this receiver
    address = models.JSONField(default=dict)
    archived_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        ordering = ["name", "pk"]
