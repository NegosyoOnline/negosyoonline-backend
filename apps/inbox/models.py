"""The inbox's three records. `body` is the only column in the database that holds message
text."""
from django.conf import settings
from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower
from django.utils import timezone

from apps.common.ids import new_public_id
from apps.inbox.switch import SMS


_OWNER = (
    Q(owner_kind="hq", site__isnull=True, account__isnull=True)
    | Q(owner_kind="site", site__isnull=False, account__isnull=True)
    | Q(owner_kind="account", site__isnull=True, account__isnull=False)
)


# Contacts and groups have a fourth owner: one distributor member of a Santé site (DISTRIBUTOR-SMS, z8uq9mn1r8).
# The conversations table keeps the three above; a distributor's conversations live in apps.inquiries.
_CONTACT_OWNER = (
    Q(owner_kind="hq", site__isnull=True, account__isnull=True, member__isnull=True)
    | Q(owner_kind="site", site__isnull=False, account__isnull=True, member__isnull=True)
    | Q(owner_kind="account", site__isnull=True, account__isnull=False, member__isnull=True)
    | Q(owner_kind="member", site__isnull=False, account__isnull=True, member__isnull=False)
)


def new_conversation_id():
    return new_public_id("conv")


def new_message_id():
    return new_public_id("msg")


class Platform(models.TextChoices):
    SMS = SMS, "SMS"


class Conversation(models.Model):
    class Owner(models.TextChoices):
        HQ = "hq", "NegosyoOnline"
        SITE = "site", "A Site"
        ACCOUNT = "account", "A Subscriber"

    public_id = models.CharField(max_length=40, unique=True, default=new_conversation_id, editable=False)
    owner_kind = models.CharField(max_length=8, choices=Owner.choices)
    site = models.ForeignKey("sites.Site", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    account = models.ForeignKey("accounts.Account", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    platform = models.CharField(max_length=16, choices=Platform.choices)
    line = models.ForeignKey("notifications.SmsDevice", on_delete=models.PROTECT, related_name="+")
    contact = models.CharField(max_length=32)
    can_reply = models.BooleanField(default=False)
    unread_count = models.PositiveIntegerField(default=0)
    last_message_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["-last_message_at"], name="inbox_conv_latest")]
        constraints = [
            models.CheckConstraint(
                name="inbox_conversation_owner",
                condition=_OWNER,
            ),
            models.CheckConstraint(name="inbox_conversation_platform", condition=Q(platform=SMS)),
            models.UniqueConstraint(
                name="inbox_conversation_one_per_hq_contact",
                fields=["platform", "line", "contact"], condition=Q(owner_kind="hq"),
            ),
            models.UniqueConstraint(
                name="inbox_conversation_one_per_site_contact",
                fields=["site", "platform", "line", "contact"], condition=Q(owner_kind="site"),
            ),
            models.UniqueConstraint(
                name="inbox_conversation_one_per_account_contact",
                fields=["account", "platform", "line", "contact"], condition=Q(owner_kind="account"),
            ),
        ]

    def __str__(self):
        return self.public_id


class ConversationMessage(models.Model):
    class Direction(models.TextChoices):
        IN = "in", "Received"
        OUT = "out", "Sent by staff"

    class Kind(models.TextChoices):
        REPLY = "reply", "Reply"
        COMPOSE = "compose", "Composed"

    public_id = models.CharField(max_length=40, unique=True, default=new_message_id, editable=False)
    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, related_name="messages")
    platform = models.CharField(max_length=16, choices=Platform.choices)
    direction = models.CharField(max_length=3, choices=Direction.choices)
    body = models.TextField()
    clipped = models.BooleanField(default=False)
    gateway_ref = models.CharField(max_length=100, blank=True)
    device = models.ForeignKey("notifications.SmsDevice", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    sim_slot = models.PositiveSmallIntegerField(null=True, blank=True)
    author = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    kind = models.CharField(max_length=8, blank=True, choices=Kind.choices)
    occurred_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        constraints = [
            models.CheckConstraint(name="inbox_message_platform", condition=Q(platform=SMS)),
            models.UniqueConstraint(
                name="inbox_message_once_per_phone",
                fields=["device", "gateway_ref"], condition=Q(direction="in"),
            ),
        ]

    def __str__(self):
        return self.public_id


class InboxAccess(models.Model):
    operator = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="inbox_access")
    platform = models.CharField(max_length=16, choices=Platform.choices)
    can_send = models.BooleanField(default=False)
    can_bulk = models.BooleanField(default=False)
    granted_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    granted_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(name="inbox_access_one_per_operator_platform", fields=["operator", "platform"]),
            models.CheckConstraint(name="inbox_access_bulk_needs_send", condition=Q(can_bulk=False) | Q(can_send=True)),
        ]


CONTACT_OWNERS = [*Conversation.Owner.choices, ("member", "A distributor")]


def new_contact_id():
    return new_public_id("cont")


def new_group_id():
    return new_public_id("grp")


AUTO_FILL_CHOICES = [
    ("member", "Members"),
    ("distributor", "Distributors"),
    ("executive_director", "Executive Directors"),
    ("diamond_ed", "Diamond ED"),
]  # AUTO-GROUPS (z8uq9mn888): the Santé status a store group fills itself from


class ContactGroup(models.Model):
    public_id = models.CharField(max_length=40, unique=True, default=new_group_id, editable=False)
    owner_kind = models.CharField(max_length=8, choices=CONTACT_OWNERS)
    site = models.ForeignKey("sites.Site", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    account = models.ForeignKey("accounts.Account", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    member = models.ForeignKey("members.Member", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    name = models.CharField(max_length=60)
    auto_fill = models.CharField(max_length=20, blank=True, default="", choices=AUTO_FILL_CHOICES)
    # LEGACY-INVITE-GROUPS (z8uq9mry2j): a flagged store group loses every contact whose mobile matches a Member of the
    # same site (apps/inbox/legacy_invite_groups.py). Set only by the inbox_legacy_invite_groups command; no screen.
    drop_members = models.BooleanField(default=False, db_default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(name="inbox_group_owner", condition=_CONTACT_OWNER),
            models.CheckConstraint(
                name="inbox_group_drop_members_site_only", condition=Q(drop_members=False) | Q(owner_kind="site"),
            ),
            models.CheckConstraint(
                name="inbox_group_auto_fill_site_only", condition=Q(auto_fill="") | Q(owner_kind="site"),
            ),
            models.UniqueConstraint(
                fields=["site", "auto_fill"], name="inbox_group_one_auto_fill_per_site",
                condition=Q(owner_kind="site") & ~Q(auto_fill=""),
            ),
            models.UniqueConstraint(
                Lower("name"), name="inbox_group_one_name_per_hq", condition=Q(owner_kind="hq"),
            ),
            models.UniqueConstraint(
                Lower("name"), "site", name="inbox_group_one_name_per_site", condition=Q(owner_kind="site"),
            ),
            models.UniqueConstraint(
                Lower("name"), "member", name="inbox_group_one_name_per_member", condition=Q(owner_kind="member"),
            ),
        ]

    def __str__(self):
        return self.public_id


class Contact(models.Model):
    """A name kept with a mobile number, until HQ staff (an HQ row) or the store owner (a site row) delete it.
    A site's rows also go with the site's data. No other job removes it."""

    public_id = models.CharField(max_length=40, unique=True, default=new_contact_id, editable=False)
    owner_kind = models.CharField(max_length=8, choices=CONTACT_OWNERS)
    site = models.ForeignKey("sites.Site", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    account = models.ForeignKey("accounts.Account", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    member = models.ForeignKey("members.Member", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    first_name = models.CharField(max_length=80)
    last_name = models.CharField(max_length=80, blank=True)
    mobile = models.CharField(max_length=13)
    groups = models.ManyToManyField(ContactGroup, blank=True, related_name="contacts")
    auto_created = models.BooleanField(default=False)  # made by AUTO-GROUPS from a member, not typed by the owner
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    created_by_account = models.ForeignKey(
        "accounts.Account", null=True, blank=True, on_delete=models.PROTECT, related_name="+",
    )  # the store owner who made a site contact
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(name="inbox_contact_owner", condition=_CONTACT_OWNER),
            models.CheckConstraint(
                name="inbox_contact_creator",
                condition=(
                    Q(owner_kind="hq", created_by__isnull=False)
                    | Q(owner_kind="site", site__isnull=False, created_by_account__isnull=False)
                    | Q(owner_kind="account")
                    | Q(owner_kind="member")
                ),
            ),
            models.UniqueConstraint(
                name="inbox_contact_one_number_per_hq", fields=["mobile"], condition=Q(owner_kind="hq"),
            ),
            models.UniqueConstraint(
                name="inbox_contact_one_number_per_site", fields=["site", "mobile"], condition=Q(owner_kind="site"),
            ),
            models.UniqueConstraint(
                name="inbox_contact_one_number_per_member", fields=["member", "mobile"], condition=Q(owner_kind="member"),
            ),
        ]

    def __str__(self):
        return self.public_id


def new_batch_id():
    return new_public_id("bulk")


class BulkBatch(models.Model):
    """One announcement to a list of numbers. Its text and counts are kept 365 days; its
    numbers are rows of `BulkRecipient` only while it runs."""

    class State(models.TextChoices):
        WAITING = "waiting"
        SENDING = "sending"
        STOPPED = "stopped"
        FINISHED = "finished"

    class Source(models.TextChoices):
        GROUPS = "groups"
        FILE = "file"
        PASTED = "pasted"

    ACTIVE = ("waiting", "sending")

    public_id = models.CharField(max_length=40, unique=True, default=new_batch_id, editable=False)
    platform = models.CharField(max_length=16, choices=Platform.choices, default=SMS)
    owner_kind = models.CharField(max_length=8, default="hq")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    stopped_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    request_id = models.CharField(max_length=64)
    text = models.CharField(max_length=160)  # as typed, without the opt-out line
    source = models.CharField(max_length=8, choices=Source.choices)
    group_count = models.PositiveSmallIntegerField(default=0)  # how many groups, never which
    state = models.CharField(max_length=8, choices=State.choices, default=State.WAITING)
    local_day = models.DateField()  # the Manila day it was confirmed
    lines_read = models.PositiveIntegerField()
    duplicates = models.PositiveIntegerField()
    refused = models.PositiveIntegerField()
    opted_out = models.PositiveIntegerField()
    size = models.PositiveIntegerField()
    left_out = models.PositiveIntegerField()
    sent = models.PositiveIntegerField(default=0)
    failed = models.PositiveIntegerField(default=0)
    not_sent = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    stopped_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(name="inbox_bulk_platform", condition=Q(platform=SMS)),
            models.CheckConstraint(name="inbox_bulk_owner", condition=Q(owner_kind="hq")),
            models.UniqueConstraint(
                name="inbox_bulk_one_running", fields=["platform"], condition=Q(state__in=["waiting", "sending"]),
            ),
            models.UniqueConstraint(name="inbox_bulk_one_request", fields=["created_by", "request_id"]),
        ]

    def __str__(self):
        return self.public_id


class BulkRecipient(models.Model):
    """A number of a running batch. Deleted once the batch is over."""

    class State(models.TextChoices):
        WAITING = "waiting"
        QUEUED = "queued"  # a send record exists; the phone has not reported
        SENT = "sent"
        FAILED = "failed"
        NOT_SENT = "not_sent"

    batch = models.ForeignKey(BulkBatch, on_delete=models.CASCADE, related_name="recipients")
    position = models.PositiveIntegerField()
    mobile = models.CharField(max_length=13)
    state = models.CharField(max_length=8, choices=State.choices, default=State.WAITING)
    reason = models.CharField(max_length=40, blank=True)
    send_record = models.CharField(max_length=40, blank=True)  # the SmsMessage public id

    class Meta:
        constraints = [models.UniqueConstraint(name="inbox_bulk_one_position", fields=["batch", "position"])]
        indexes = [models.Index(fields=["mobile"], name="inbox_bulk_recipient_mobile")]


class DoNotText(models.Model):
    """A number that replied STOP. A full number with no name, kept until the person asks
    otherwise; no job and no command removes it."""

    platform = models.CharField(max_length=16, choices=Platform.choices, default=SMS)
    mobile = models.CharField(max_length=13)
    message = models.ForeignKey(ConversationMessage, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(name="inbox_dnt_platform", condition=Q(platform=SMS)),
            models.UniqueConstraint(name="inbox_dnt_one_number", fields=["platform", "mobile"]),
        ]


class LegacyInviteRemoval(models.Model):
    """One contact taken out of one flagged group because a Member of the site holds its number (z8uq9mry2j).
    Kept so the removal can be undone. Holds no mobile number; the contact row holds it while it exists."""

    SOURCES = [("trigger", "Trigger"), ("nightly", "Nightly"), ("sweep", "Sweep")]

    group = models.ForeignKey(ContactGroup, on_delete=models.CASCADE, related_name="+")
    contact = models.ForeignKey(Contact, on_delete=models.CASCADE, related_name="+")
    member = models.ForeignKey("members.Member", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    source = models.CharField(max_length=8, choices=SOURCES)
    removed_at = models.DateTimeField(default=timezone.now)
    undone_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["removed_at", "pk"]
        indexes = [models.Index(fields=["group", "undone_at"], name="inbox_lirem_group_undone")]
