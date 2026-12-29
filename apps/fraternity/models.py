"""The fraternity portal's own tables. Every row belongs to one fraternity site; a row and the rows
it points at belong to the same site (checked where they are written).

A person becomes a `members.Member` (and so can sign in) only when an admin approves their claim.
Imported people are roster rows, never Members."""
from django.db import models
from django.db.models import F, Q
from django.utils import timezone

from apps.common.ids import new_public_id

FIRST_BATCH, LAST_BATCH = 1, 35

MEMBER, ADMIN = "member", "admin"
ROLES = [(MEMBER, "Member"), (ADMIN, "Fraternity admin")]
ACTIVE, SUSPENDED = "active", "suspended"
PROFILE_STATUSES = [(ACTIVE, "Active"), (SUSPENDED, "Suspended")]
PENDING, APPROVED, REJECTED = "pending", "approved", "rejected"
REVIEW_STATES = [(PENDING, "Pending"), (APPROVED, "Approved"), (REJECTED, "Rejected")]
PROVED_EMAIL, PROVED_MOBILE = "email", "mobile"
PROVED = [(PROVED_EMAIL, "Email"), (PROVED_MOBILE, "Mobile")]
DRAFT, PUBLISHED, ARCHIVED, CANCELLED = "draft", "published", "archived", "cancelled"
ANNOUNCEMENT_STATES = [(DRAFT, "Draft"), (PUBLISHED, "Published"), (ARCHIVED, "Archived")]
EVENT_STATES = [(DRAFT, "Draft"), (PUBLISHED, "Published"), (CANCELLED, "Cancelled"), (ARCHIVED, "Archived")]
HERITAGE_STATES = ANNOUNCEMENT_STATES
GOING, MAYBE, NOT_GOING = "going", "maybe", "not_going"
RSVP_ANSWERS = [(GOING, "Going"), (MAYBE, "Maybe"), (NOT_GOING, "Not going")]
TEXT, PHOTO, DOCUMENT = "text", "photo", "document"
HERITAGE_KINDS = [(TEXT, "Text"), (PHOTO, "Photo"), (DOCUMENT, "Document")]
AUDIENCE_ALL, AUDIENCE_BATCHES = "all", "batches"
AUDIENCES = [(AUDIENCE_ALL, "All opted-in members"), (AUDIENCE_BATCHES, "Chosen batches")]
MODE_TEST, MODE_LIVE = "test", "live"
MODES = [(MODE_TEST, "Test"), (MODE_LIVE, "Live")]


def _profile_id():
    return new_public_id("frp")


def _roster_id():
    return new_public_id("frr")


def _claim_id():
    return new_public_id("frc")


def _batch_change_id():
    return new_public_id("frb")


def _announcement_id():
    return new_public_id("fra")


def _event_id():
    return new_public_id("fre")


def _heritage_id():
    return new_public_id("frh")


def _audit_id():
    return new_public_id("frl")


def _campaign_id():
    return new_public_id("frs")


def _site(related_name):
    return models.ForeignKey("sites.Site", on_delete=models.PROTECT, related_name=related_name)


def _public_id(make):
    return models.CharField(max_length=40, unique=True, default=make, editable=False)


def _by(related_name):
    """An admin's (or author's) profile; null = an operator or nobody."""
    return models.ForeignKey(
        "fraternity.FraternityProfile", null=True, blank=True, on_delete=models.SET_NULL, related_name=related_name)


def _batch_check(field, name):
    return models.CheckConstraint(
        condition=Q(**{f"{field}__gte": FIRST_BATCH, f"{field}__lte": LAST_BATCH}), name=name)


def _choice_check(field, choices, name):
    return models.CheckConstraint(condition=Q(**{f"{field}__in": [key for key, _ in choices]}), name=name)


class _Row(models.Model):
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class FraternityProfile(_Row):
    public_id = _public_id(_profile_id)
    site = _site("fraternity_profiles")
    member = models.OneToOneField("members.Member", on_delete=models.PROTECT, related_name="fraternity_profile")
    first_name = models.CharField(max_length=60)
    last_name = models.CharField(max_length=59)  # "first last" must fit Member.full_name (120)
    batch = models.PositiveSmallIntegerField()
    role = models.CharField(max_length=8, choices=ROLES, default=MEMBER)
    status = models.CharField(max_length=10, choices=PROFILE_STATUSES, default=ACTIVE)
    status_reason = models.CharField(max_length=200, blank=True)  # why an admin suspended or restored
    city = models.CharField(max_length=80, blank=True)
    profession = models.CharField(max_length=80, blank=True)
    business = models.CharField(max_length=120, blank=True)
    link = models.URLField(max_length=200, blank=True)
    share_contact = models.BooleanField(default=False)
    sms_opt_in = models.BooleanField(default=False)
    sms_opt_in_at = models.DateTimeField(null=True, blank=True)  # when the current value was last set
    approved_at = models.DateTimeField(default=timezone.now)
    approved_by = _by("approved_profiles")

    class Meta:
        ordering = ["last_name", "first_name", "pk"]
        indexes = [models.Index(fields=["site", "status", "batch"], name="fraternity_profile_dir")]
        constraints = [
            _batch_check("batch", "fraternity_profile_batch"),
            _choice_check("role", ROLES, "fraternity_profile_role"),
            _choice_check("status", PROFILE_STATUSES, "fraternity_profile_status"),
        ]

    @property
    def full_name(self):
        return f"{self.first_name} {self.last_name}".strip()


class FraternityPassword(_Row):
    """A member's way in: the Django password hash and nothing else. No row until the person has set
    one. Never exported, answered or logged."""

    site = _site("fraternity_passwords")
    profile = models.OneToOneField(FraternityProfile, on_delete=models.CASCADE, related_name="password")
    password = models.CharField(max_length=128)  # Django's encoded hash, never the password
    set_at = models.DateTimeField()


class FraternityRosterEntry(_Row):
    """A person on the organisation's own list. It gives no access by itself."""

    public_id = _public_id(_roster_id)
    site = _site("fraternity_roster")
    first_name = models.CharField(max_length=60)
    last_name = models.CharField(max_length=59)
    batch = models.PositiveSmallIntegerField()
    email = models.EmailField(max_length=254, blank=True)  # lowercase
    mobile = models.CharField(max_length=16, blank=True)  # E.164
    profile = models.OneToOneField(
        FraternityProfile, null=True, blank=True, on_delete=models.SET_NULL, related_name="roster_entry")

    class Meta:
        ordering = ["last_name", "first_name", "pk"]
        constraints = [
            _batch_check("batch", "fraternity_roster_batch"),
            models.UniqueConstraint(fields=["site", "email"], condition=~Q(email=""), name="fraternity_roster_email"),
            models.UniqueConstraint(
                fields=["site", "mobile"], condition=~Q(mobile=""), name="fraternity_roster_mobile"),
        ]


class FraternityClaim(_Row):
    """A request to be let in, written only after one contact was proved by a code. Every claim is
    decided by an admin."""

    public_id = _public_id(_claim_id)
    site = _site("fraternity_claims")
    first_name = models.CharField(max_length=60)
    last_name = models.CharField(max_length=59)
    batch = models.PositiveSmallIntegerField()
    email = models.EmailField(max_length=254)
    mobile = models.CharField(max_length=16)
    note = models.CharField(max_length=500, blank=True)
    proved_channel = models.CharField(max_length=8, choices=PROVED)
    proved_at = models.DateTimeField()
    password = models.CharField(max_length=128, blank=True)  # Django hash waiting for approval; pending only
    match = models.ForeignKey(
        FraternityRosterEntry, null=True, blank=True, on_delete=models.SET_NULL, related_name="claims")
    state = models.CharField(max_length=10, choices=REVIEW_STATES, default=PENDING)
    decided_at = models.DateTimeField(null=True, blank=True)
    decided_by = _by("decided_claims")
    reason = models.CharField(max_length=200, blank=True)

    class Meta:
        ordering = ["created_at", "pk"]
        indexes = [models.Index(fields=["site", "state", "created_at"], name="fraternity_claim_queue")]
        constraints = [
            _batch_check("batch", "fraternity_claim_batch"),
            _choice_check("state", REVIEW_STATES, "fraternity_claim_state"),
            _choice_check("proved_channel", PROVED, "fraternity_claim_proved"),
            models.UniqueConstraint(
                fields=["site", "email"], condition=Q(state=PENDING), name="fraternity_claim_one_pending"),
            models.CheckConstraint(
                condition=Q(state=PENDING) | Q(password=""), name="fraternity_claim_password_pending"),
        ]


class FraternityBatchChange(_Row):
    public_id = _public_id(_batch_change_id)
    site = _site("fraternity_batch_changes")
    profile = models.ForeignKey(FraternityProfile, on_delete=models.PROTECT, related_name="batch_changes")
    from_batch = models.PositiveSmallIntegerField()
    to_batch = models.PositiveSmallIntegerField()
    state = models.CharField(max_length=10, choices=REVIEW_STATES, default=PENDING)
    decided_at = models.DateTimeField(null=True, blank=True)
    decided_by = _by("decided_batch_changes")

    class Meta:
        ordering = ["created_at", "pk"]
        constraints = [
            _batch_check("from_batch", "fraternity_batch_from"),
            _batch_check("to_batch", "fraternity_batch_to"),
            _choice_check("state", REVIEW_STATES, "fraternity_batch_state"),
            models.UniqueConstraint(
                fields=["profile"], condition=Q(state=PENDING), name="fraternity_batch_one_pending"),
        ]


class FraternityAnnouncement(_Row):
    public_id = _public_id(_announcement_id)
    site = _site("fraternity_announcements")
    title = models.CharField(max_length=140)
    body = models.TextField(max_length=5000)
    state = models.CharField(max_length=10, choices=ANNOUNCEMENT_STATES, default=DRAFT)
    published_at = models.DateTimeField(null=True, blank=True)
    author = _by("announcements")

    class Meta:
        ordering = ["-published_at", "-created_at", "-pk"]
        indexes = [models.Index(fields=["site", "state", "published_at"], name="fraternity_announce_list")]
        constraints = [_choice_check("state", ANNOUNCEMENT_STATES, "fraternity_announce_state")]


class FraternityEvent(_Row):
    public_id = _public_id(_event_id)
    site = _site("fraternity_events")
    title = models.CharField(max_length=140)
    description = models.TextField(max_length=5000, blank=True)
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField(null=True, blank=True)
    location = models.CharField(max_length=200, blank=True)
    state = models.CharField(max_length=10, choices=EVENT_STATES, default=DRAFT)

    class Meta:
        ordering = ["starts_at", "pk"]
        indexes = [models.Index(fields=["site", "state", "starts_at"], name="fraternity_event_list")]
        constraints = [
            _choice_check("state", EVENT_STATES, "fraternity_event_state"),
            models.CheckConstraint(
                condition=Q(ends_at__isnull=True) | Q(ends_at__gte=F("starts_at")),
                name="fraternity_event_ends_after_start"),
        ]


class FraternityRsvp(_Row):
    site = _site("fraternity_rsvps")
    event = models.ForeignKey(FraternityEvent, on_delete=models.PROTECT, related_name="rsvps")
    profile = models.ForeignKey(FraternityProfile, on_delete=models.PROTECT, related_name="rsvps")
    answer = models.CharField(max_length=10, choices=RSVP_ANSWERS)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["event", "profile"], name="fraternity_rsvp_once"),
            _choice_check("answer", RSVP_ANSWERS, "fraternity_rsvp_answer"),
        ]


class FraternityHeritageItem(_Row):
    public_id = _public_id(_heritage_id)
    site = _site("fraternity_heritage")
    kind = models.CharField(max_length=10, choices=HERITAGE_KINDS)
    title = models.CharField(max_length=140)
    body = models.TextField(max_length=10000, blank=True)
    file_key = models.CharField(max_length=160, blank=True)  # private; never in an answer
    content_type = models.CharField(max_length=40, blank=True)
    size = models.PositiveIntegerField(default=0)
    position = models.PositiveIntegerField(default=0)
    state = models.CharField(max_length=10, choices=HERITAGE_STATES, default=DRAFT)

    class Meta:
        ordering = ["position", "pk"]
        indexes = [models.Index(fields=["site", "state", "position"], name="fraternity_heritage_list")]
        constraints = [
            _choice_check("kind", HERITAGE_KINDS, "fraternity_heritage_kind"),
            _choice_check("state", HERITAGE_STATES, "fraternity_heritage_state"),
        ]


class FraternityAudit(models.Model):
    """Who did what, append-only. Ids, codes and counts only: never a name, a contact or free text."""

    public_id = _public_id(_audit_id)
    site = _site("fraternity_audit")
    actor = models.ForeignKey(
        FraternityProfile, null=True, blank=True, on_delete=models.PROTECT, related_name="audit_entries")
    action = models.CharField(max_length=48)
    target = models.CharField(max_length=40, blank=True)  # a public id
    detail = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [models.Index(fields=["site", "created_at"], name="fraternity_audit_list")]

    def save(self, *args, **kwargs):
        if self.pk is not None and not self._state.adding:
            raise ValueError("The fraternity audit is never edited.")
        return super().save(*args, **kwargs)


class FraternitySmsCampaign(_Row):
    public_id = _public_id(_campaign_id)
    site = _site("fraternity_sms_campaigns")
    author = _by("sms_campaigns")
    text = models.CharField(max_length=480)
    audience = models.CharField(max_length=8, choices=AUDIENCES)
    batches = models.JSONField(default=list, blank=True)
    mode = models.CharField(max_length=4, choices=MODES, default=MODE_TEST)
    state = models.CharField(max_length=20)
    counts = models.JSONField(default=dict, blank=True)
    request_id = models.CharField(max_length=64)
    bulk_batch = models.ForeignKey(
        "notifications.StoreBulkBatch", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.UniqueConstraint(fields=["site", "request_id"], name="fraternity_sms_request_once"),
            _choice_check("audience", AUDIENCES, "fraternity_sms_audience"),
            _choice_check("mode", MODES, "fraternity_sms_mode"),
        ]


class FraternitySmsRecipient(_Row):
    site = _site("fraternity_sms_recipients")
    campaign = models.ForeignKey(FraternitySmsCampaign, on_delete=models.CASCADE, related_name="recipients")
    profile = models.ForeignKey(FraternityProfile, on_delete=models.PROTECT, related_name="sms_recipients")
    masked_number = models.CharField(max_length=20)
    state = models.CharField(max_length=20)
    reason = models.CharField(max_length=40, blank=True)

    class Meta:
        ordering = ["pk"]
        constraints = [
            models.UniqueConstraint(fields=["campaign", "profile"], name="fraternity_sms_recipient_once"),
        ]
