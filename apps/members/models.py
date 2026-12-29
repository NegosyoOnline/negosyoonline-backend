"""A Santé Member: the buyer of one Santé site, a new kind of identity that is never a
NegosyoOnline Subscriber `Account`. Every row belongs to one site. Write these tables through
services.py and sessions.py, never directly."""
from django.db import models
from django.db.models.functions import Lower
from django.utils import timezone

from apps.common.ids import new_public_id

VERIFIED, PENDING, UNVERIFIED = "verified", "pending", "unverified"
# A contact is pending until a code sent to it is used; the first one marks it verified. An
# email may also be "unverified": on file, but not yet a way to sign in (TWCinc's channel rule).
MOBILE_STATES = [(VERIFIED, "Verified"), (PENDING, "Pending verification")]
EMAIL_STATES = [(VERIFIED, "Verified"), (UNVERIFIED, "Not verified"), (PENDING, "Pending verification")]
ONBOARDING = "onboarding"
DISTRIBUTOR_CLAIM = "distributor_claim"
FRATERNITY_CLAIM = "fraternity_claim"
SOURCES = [
    (ONBOARDING, "Membership Pack order"),
    (DISTRIBUTOR_CLAIM, "Distributor claim"),
    (FRATERNITY_CLAIM, "Fraternity claim"),
]  # operator_test waits for HQ and a test site
MEMBER_TYPE, DISTRIBUTOR_TYPE = "member", "distributor"
AFFILIATE_TYPE = "affiliate"  # = apps.members.types.AFFILIATE
MEMBERSHIP_TYPES = [(MEMBER_TYPE, "Member"), (DISTRIBUTOR_TYPE, "Distributor"), (AFFILIATE_TYPE, "Affiliate")]
SIGN_OUT, CONTACT_CHANGE, RECOVERY, DEACTIVATED = "sign_out", "contact_change", "recovery", "deactivated"
REVOKE_REASONS = [(SIGN_OUT, "Signed out"), (CONTACT_CHANGE, "Contact change"), (RECOVERY, "Recovery"),
                  (DEACTIVATED, "Set inactive by the store owner")]
OTP_PURPOSES = [
    ("signin", "Sign-in"), ("email_verify", "Email verification"),
    ("current_proof", "Current contact proof"), ("replacement_proof", "Replacement contact proof"),
    ("onboarding", "Onboarding"), ("cod_confirmation", "COD confirmation"),
    ("withdrawal", "Withdrawal confirmation"), ("payout_destination", "Payout account confirmation"),
    ("claim", "Distributor claim"), ("alt_email", "Alternative email"),
    ("alt_email_security", "Alternative email security check"),
]
SMS, EMAIL = "sms", "email"
OTP_CHANNELS = [(SMS, "SMS"), (EMAIL, "Email")]
OTP_DELIVERY = [("sending", "sending"), ("sent", "sent"), ("failed", "failed"), ("held", "held")]
CONTACT_FIELDS = [("mobile", "Mobile"), ("email", "Email")]
AUDIT_KINDS = [
    ("self_service", "Self-service change"), ("subscriber_recovery", "Subscriber recovery"),
    ("first_verification", "First verification"),
]
ACTOR_TYPES = [
    ("member", "Member"), ("subscriber", "Subscriber"), ("operator", "Operator"), ("system", "System"),
]
GENDERS = [("male", "Male"), ("female", "Female"), ("unspecified", "Prefer not to say")]
LEGAL_DOCUMENTS = [("terms", "Terms of Use"), ("privacy", "Privacy Policy")]
HOLD_KINDS = [("recovery", "Recovery hold"), ("payout_fallback", "Payout account change hold")]


class ImmutableRecordError(Exception):
    pass


def new_member_id():
    return new_public_id("mem")


class Member(models.Model):
    public_id = models.CharField(max_length=40, unique=True, default=new_member_id, editable=False)
    site = models.ForeignKey("sites.Site", on_delete=models.PROTECT, related_name="members")
    full_name = models.CharField(max_length=120)
    mobile = models.CharField(max_length=16)  # E.164: +639XXXXXXXXX for a Philippine number, +CC... overseas
    mobile_state = models.CharField(max_length=10, choices=MOBILE_STATES, default=PENDING)
    mobile_verified_at = models.DateTimeField(null=True, blank=True)
    email = models.EmailField(max_length=254)  # always lowercase
    email_state = models.CharField(max_length=10, choices=EMAIL_STATES, default=PENDING)
    email_verified_at = models.DateTimeField(null=True, blank=True)
    delivery_address = models.JSONField(default=dict, blank=True)  # line, barangay, city, province, zip, landmark
    source = models.CharField(max_length=24, choices=SOURCES, default=ONBOARDING)
    membership_type = models.CharField(max_length=12, choices=MEMBERSHIP_TYPES, default=MEMBER_TYPE)
    # Promotional text consent (z8uq9mbreu): a label and a filter only; nothing refuses a text for it.
    promo_sms_ok = models.BooleanField(default=False)
    promo_sms_at = models.DateTimeField(null=True, blank=True)  # when the current value was last set
    promo_sms_version = models.CharField(max_length=16, blank=True)  # wording version shown when set to true
    # Partner HQ referral tracking (z8uq9mnumq): the handle used in ?ref=, unique per site ignoring case
    # when set (apps/members/referral.py), and the member who referred this one (first referred paid order).
    referral_username = models.CharField(max_length=80, blank=True, default="")
    referred_by = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="referrals")
    # The Diamond the owner set for a member (z8uq9mtbrq): a Legacy Diamond ED's username, text like the invite's own
    # diamond_username (an unclaimed Legacy Diamond ED can be chosen); "" = none set, the card derives it from the sponsor.
    diamond_username = models.CharField(max_length=80, blank=True, default="", db_default="")
    # Account settings (z8uq9mpgyw). Every new NOT NULL column has a db_default, so code from before
    # members.0010 still inserts rows after a rollback.
    gender = models.CharField(max_length=12, blank=True, choices=GENDERS, default="", db_default="")
    birth_date = models.DateField(null=True, blank=True)
    alt_email = models.EmailField(max_length=254, blank=True, default="", db_default="")  # lowercase; "" = none
    alt_email_verified_at = models.DateTimeField(null=True, blank=True)
    avatar_key = models.CharField(max_length=120, blank=True, default="", db_default="")  # private Blob key
    # The member's own Santé referral code (the random alphanumeric Santé issues, e.g. MjE5Njc0), asked for in
    # Settings; the "Order on Santé Official Website" button appends it as ref=. "" = not added.
    sante_ref_code = models.CharField(max_length=64, blank=True, default="", db_default="")
    # When a Legacy distributor confirmed their username (claim finish or the post-claim confirm step); null until then.
    username_confirmed_at = models.DateTimeField(null=True, blank=True)
    # Santé Mobile App confirmation (z8uq9mwyub): set once by the member's "I already have the app"; null until then.
    sante_app_confirmed_at = models.DateTimeField(null=True, blank=True)
    twc_home_confirmed_at = models.DateTimeField(null=True, blank=True)
    # The member's first sign-in (the first session ever created for them); set once, never moved. The owner's
    # Orders page uses it to tell "has signed in to the dashboard" from "not yet".
    first_signed_in_at = models.DateTimeField(null=True, blank=True)
    # Set inactive by the store owner (z8uq9mtbwh): null = active. While set the member cannot sign in or claim, and her sessions
    # were revoked. Nothing else changes (orders, links and the downline stay as they are).
    deactivated_at = models.DateTimeField(null=True, blank=True)
    deactivated_by = models.ForeignKey(
        "accounts.Account", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["created_at", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["site", "alt_email"], condition=~models.Q(alt_email=""),
                name="members_member_site_alt_email"),
            models.CheckConstraint(
                condition=models.Q(alt_email=Lower("alt_email")), name="members_member_alt_email_lowercase"),
            models.UniqueConstraint(
                Lower("referral_username"), "site", condition=~models.Q(referral_username=""),
                name="members_member_site_referral_username"),
            models.UniqueConstraint(fields=["site", "mobile"], name="members_member_site_mobile"),
            models.UniqueConstraint(fields=["site", "email"], name="members_member_site_email"),
            models.CheckConstraint(
                condition=models.Q(email=Lower("email")), name="members_member_email_lowercase"
            ),
            models.CheckConstraint(
                condition=models.Q(mobile__regex=r"^\+[1-9][0-9]{7,14}$"),
                name="members_member_mobile_normalised",
            ),
        ]

    def __str__(self):
        return self.public_id


class MemberLegalAcceptance(models.Model):
    """A member's acceptance of one policy document (terms or privacy) at one version. Append-only:
    the latest row per document wins. Nothing blocks the dashboard on it."""

    site = models.ForeignKey("sites.Site", on_delete=models.PROTECT, related_name="member_legal_acceptances")
    member = models.ForeignKey(Member, on_delete=models.PROTECT, related_name="legal_acceptances")
    document = models.CharField(max_length=8, choices=LEGAL_DOCUMENTS)
    version = models.CharField(max_length=16)
    accepted_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        ordering = ["-accepted_at", "-pk"]
        indexes = [models.Index(fields=["member", "document"], name="members_legal_member_doc")]

    def save(self, *args, **kwargs):
        if self.pk is not None and not self._state.adding:
            raise ImmutableRecordError("Legal acceptance rows are append-only.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ImmutableRecordError("Legal acceptance rows are append-only.")


class MemberSession(models.Model):
    """A member's sign-in. Only the SHA-256 of the token is stored; the token itself is shown
    once, to the storefronts server, which keeps it in its own host-only cookie."""

    site = models.ForeignKey("sites.Site", on_delete=models.PROTECT, related_name="member_sessions")
    member = models.ForeignKey(Member, on_delete=models.PROTECT, related_name="sessions")
    token_hash = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    expires_at = models.DateTimeField()  # fixed from sign-in; use never extends it
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoke_reason = models.CharField(max_length=16, blank=True, choices=REVOKE_REASONS)
    ip_advisory = models.CharField(max_length=45, blank=True)  # the visitor's address, never trusted

    class Meta:
        indexes = [models.Index(fields=["member", "revoked_at"], name="members_session_open")]


class MemberOtpChallenge(models.Model):
    """A six-digit code: HMAC-SHA256 (keyed with SECRET_KEY) stored, 10 minutes, single use, 5 wrong guesses burn it, bound to
    one browser (or to the member session). A decoy has no member and a code_hash that can never
    match. The row holds the contact it was sent to, so retention deletes it soon after expiry."""

    site = models.ForeignKey("sites.Site", on_delete=models.PROTECT, related_name="member_otp_challenges")
    member = models.ForeignKey(
        Member, null=True, blank=True, on_delete=models.PROTECT, related_name="otp_challenges"
    )
    purpose = models.CharField(max_length=24, choices=OTP_PURPOSES)
    channel = models.CharField(max_length=8, choices=OTP_CHANNELS)
    target = models.CharField(max_length=254)
    requested_contact = models.CharField(max_length=254)  # as typed; send limits key on it
    code_hash = models.CharField(max_length=64)
    binding_hash = models.CharField(max_length=64)
    expires_at = models.DateTimeField()
    attempts = models.PositiveSmallIntegerField(default=0)
    used_at = models.DateTimeField(null=True, blank=True)
    superseded_at = models.DateTimeField(null=True, blank=True)
    delivery = models.CharField(max_length=8, default="sending", choices=OTP_DELIVERY)
    sms_message_id = models.PositiveBigIntegerField(null=True, blank=True)  # filled by the SMS slice
    replacement_for = models.CharField(max_length=8, blank=True, choices=CONTACT_FIELDS)
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        indexes = [
            models.Index(
                fields=["site", "binding_hash", "purpose", "used_at", "superseded_at"],
                name="members_otp_open",
            ),
            models.Index(fields=["site", "requested_contact", "created_at"], name="members_otp_contact"),
            models.Index(fields=["site", "target", "created_at"], name="members_otp_target"),
            models.Index(fields=["sms_message_id"], name="members_otp_sms"),
        ]


class MemberRecoveryCheck(models.Model):
    """A Subscriber's recovery checklist result. Append-only except used_at."""

    site = models.ForeignKey("sites.Site", on_delete=models.PROTECT, related_name="member_recovery_checks")
    member = models.ForeignKey(Member, on_delete=models.PROTECT, related_name="recovery_checks")
    actor_account_id = models.PositiveBigIntegerField()
    actor_email_masked = models.CharField(max_length=254)
    items = models.JSONField(default=dict)
    passed = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)

    def save(self, *args, **kwargs):
        if (
            self.pk is not None and not self._state.adding
            and list(kwargs.get("update_fields") or []) != ["used_at"]
        ):
            raise ImmutableRecordError("A recovery check changes only when it is used.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ImmutableRecordError("Recovery checks are never deleted.")


class MemberContactAudit(models.Model):
    """Append-only history of every contact change: who, when, and the checklist result. The
    contacts are stored masked."""

    site = models.ForeignKey("sites.Site", on_delete=models.PROTECT, related_name="member_contact_audits")
    member = models.ForeignKey(Member, on_delete=models.PROTECT, related_name="contact_audits")
    kind = models.CharField(max_length=24, choices=AUDIT_KINDS)
    field = models.CharField(max_length=8, choices=CONTACT_FIELDS)
    old_masked = models.CharField(max_length=254, blank=True)
    new_masked = models.CharField(max_length=254, blank=True)
    actor_type = models.CharField(max_length=12, choices=ACTOR_TYPES)
    actor_ref = models.PositiveBigIntegerField(null=True, blank=True)
    actor_label = models.CharField(max_length=254, blank=True)
    recovery_check = models.ForeignKey(
        MemberRecoveryCheck, null=True, blank=True, on_delete=models.PROTECT, related_name="audits"
    )
    ip_advisory = models.CharField(max_length=45, blank=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        ordering = ["-created_at", "-pk"]

    def save(self, *args, **kwargs):
        if self.pk is not None and not self._state.adding:
            raise ImmutableRecordError("Member contact audit rows are append-only.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ImmutableRecordError("Member contact audit rows are append-only.")


class MemberAddressEvent(models.Model):
    """Append-only history of the member's own delivery-address edits: the address before and
    after (the six address keys) and the advisory IP. All three are personal data: a member's
    blanking or erasure blanks them (apps/members/retention.py), through a queryset update, the
    only write these rows ever take after they are created."""

    site = models.ForeignKey("sites.Site", on_delete=models.PROTECT, related_name="member_address_events")
    member = models.ForeignKey(Member, on_delete=models.PROTECT, related_name="address_events")
    old = models.JSONField(default=dict, blank=True)
    new = models.JSONField(default=dict, blank=True)
    ip_advisory = models.CharField(max_length=45, blank=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        ordering = ["-created_at", "-pk"]

    def save(self, *args, **kwargs):
        if self.pk is not None and not self._state.adding:
            raise ImmutableRecordError("Member address events are append-only.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ImmutableRecordError("Member address events are append-only.")


class MemberSecurityHold(models.Model):
    """A security hold. Stored once, never shortened or deleted; active while now < ends_at. A
    recovery hold names its contact audit; a payout-fallback hold names the payout destination
    (a plain integer: this app never imports the payout app)."""

    site = models.ForeignKey("sites.Site", on_delete=models.PROTECT, related_name="member_security_holds")
    member = models.ForeignKey(Member, on_delete=models.PROTECT, related_name="security_holds")
    kind = models.CharField(max_length=16, choices=HOLD_KINDS)
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    audit = models.ForeignKey(
        MemberContactAudit, null=True, blank=True, on_delete=models.PROTECT, related_name="holds"
    )
    payout_destination_ref = models.PositiveBigIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        indexes = [models.Index(fields=["member", "ends_at"], name="members_hold_active")]
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(kind="recovery") | models.Q(audit__isnull=False),
                name="members_hold_recovery_audit",
            ),
            models.CheckConstraint(
                condition=~models.Q(kind="payout_fallback") | models.Q(payout_destination_ref__isnull=False),
                name="members_hold_payout_ref",
            ),
        ]

    def save(self, *args, **kwargs):
        if self.pk is not None and not self._state.adding:
            raise ImmutableRecordError("A security hold is never changed.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ImmutableRecordError("A security hold is never deleted.")


NOTICE_KINDS = [("announcement", "Announcement"), ("promo", "Promo")]
NOTIFICATION_KINDS = [
    ("notice", "Announcement or promo"), ("training", "Training"), ("live", "Live training"),
    ("referral_order", "Referral order"),
]


def new_notice_id():
    return new_public_id("ntc")


def new_notification_id():
    return new_public_id("ntf")


class MemberNotice(models.Model):
    """An announcement or promo the Subscriber writes for the members of their own site (TWCinc
    has one global announcement list; here each site has its own). Shown on the member dashboard
    while `active` and inside its window (null start or end = open on that side). The picture is
    a key in the public media store (apps/catalog/media.py), the URL worked out on output. Write
    through apps/members/notices.py."""

    public_id = models.CharField(max_length=40, unique=True, default=new_notice_id, editable=False)
    site = models.ForeignKey("sites.Site", on_delete=models.PROTECT, related_name="member_notices")
    kind = models.CharField(max_length=14, choices=NOTICE_KINDS)
    title = models.CharField(max_length=120)
    body = models.TextField(blank=True)  # at most 5000, checked in notices.py
    image_key = models.CharField(max_length=200, blank=True, default="")
    starts_at = models.DateTimeField(null=True, blank=True)
    ends_at = models.DateTimeField(null=True, blank=True)
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [models.Index(fields=["site", "active"], name="members_notice_site_active")]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(starts_at__isnull=True) | models.Q(ends_at__isnull=True)
                | models.Q(ends_at__gt=models.F("starts_at")),
                name="members_notice_window_order",
            ),
        ]

    def __str__(self):
        return self.public_id


class MemberNotification(models.Model):
    """One entry in a member's bell. `url` is a path on the site (never an outside address)."""

    public_id = models.CharField(max_length=40, unique=True, default=new_notification_id, editable=False)
    site = models.ForeignKey("sites.Site", on_delete=models.PROTECT, related_name="member_notifications")
    member = models.ForeignKey(Member, on_delete=models.PROTECT, related_name="notifications")
    kind = models.CharField(max_length=16, choices=NOTIFICATION_KINDS)
    title = models.CharField(max_length=160)
    url = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [models.Index(fields=["member", "-created_at"], name="members_notif_member")]

    def __str__(self):
        return self.public_id


def new_order_log_id():
    # Kept only because the old migration members.0004 names it as a field default; the model is gone.
    return new_public_id("mol")


def new_invite_id():
    return new_public_id("dsi")


DISTRIBUTOR_RANKS = [
    ("director", "Director"),
    ("senior_director", "Senior Director"),
    ("executive_director", "Executive Director"),
    ("gold_ed", "Gold ED"),
    ("platinum_ed", "Platinum ED"),
    ("diamond_ed", "Diamond ED"),
]  # ladder order, display only (ClickUp z8uq9mn6nu); no commission or requirement logic hangs on it


class DistributorInvite(models.Model):
    """One pre-loaded TWC distributor (ClickUp z8uq9mn1qg): the username and mobile the person must
    both give to claim a distributor membership on this site. Unclaimed rows never expire and are
    never deleted (ruling DIST-Q1-Q3). Loaded by `members_import_distributors`; claimed once, by
    apps/members/claim.py. Personal data: never log the username or mobile."""

    public_id = models.CharField(max_length=40, unique=True, default=new_invite_id, editable=False)
    site = models.ForeignKey("sites.Site", on_delete=models.PROTECT, related_name="distributor_invites")
    username = models.CharField(max_length=80)  # as given; matched case-insensitively
    mobile = models.CharField(max_length=16)  # E.164: +639XXXXXXXXX for a Philippine number, +CC... overseas
    full_name = models.CharField(max_length=120, blank=True)
    email = models.EmailField(max_length=254, blank=True)  # optional, lowercase; only prefills the claim's email step
    rank = models.CharField(max_length=20, choices=DISTRIBUTOR_RANKS, null=True, blank=True)  # the single source
    sponsor_username = models.CharField(max_length=80, blank=True, default="")  # tracking only, as given; not checked
    diamond_username = models.CharField(max_length=80, blank=True, default="")  # tracking only, as given; not checked
    membership_type = models.CharField(max_length=12, choices=MEMBERSHIP_TYPES, default=DISTRIBUTOR_TYPE)  # the claim keeps it
    claimed_at = models.DateTimeField(null=True, blank=True)
    claimed_member = models.ForeignKey(
        Member, null=True, blank=True, on_delete=models.PROTECT, related_name="distributor_invites"
    )
    deactivated_at = models.DateTimeField(null=True, blank=True)  # set inactive by the store owner: it cannot be claimed
    deactivated_by = models.ForeignKey(
        "accounts.Account", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["created_at", "pk"]
        constraints = [
            models.UniqueConstraint(Lower("username"), "site", name="members_invite_site_username"),
            models.CheckConstraint(
                condition=models.Q(mobile__regex=r"^\+[1-9][0-9]{7,14}$"), name="members_invite_mobile_normalised"
            ),
            models.UniqueConstraint(fields=["site", "mobile"], name="members_invite_site_mobile_unique"),
        ]

    def __str__(self):
        return self.public_id


class SnsList(models.Model):
    """The people who ordered 15 CV in one calendar month (Manila), as the Subscriber's uploaded file matched them
    (ClickUp z8uq9muqqw, H69-FIX-1; z8uq9mv645). One list per site and month: a new upload replaces it. A person
    matches a member of the site, else an active (not deactivated) legacy invite of the site. The raw file and the
    values that matched neither are never stored; `rows` and `unmatched` are counts only."""

    site = models.ForeignKey("sites.Site", on_delete=models.PROTECT, related_name="sns_lists")
    month = models.DateField()  # the first day of the month the list is for
    uploaded_at = models.DateTimeField(default=timezone.now)
    rows = models.PositiveIntegerField(default=0)
    unmatched = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["site", "month"], name="members_snslist_site_month")]

    def __str__(self):
        return f"{self.site_id} {self.month:%Y-%m}"


class SnsListMember(models.Model):
    """One person on an SNS list: a site member, or (until the invite is claimed) an unclaimed legacy
    DistributorInvite with `member` empty. Claiming the invite moves the row to the member (sns.attach_claimed).
    At most one row per member and per invite on a list."""

    sns_list = models.ForeignKey(SnsList, on_delete=models.CASCADE, related_name="members")
    member = models.ForeignKey(Member, null=True, blank=True, on_delete=models.CASCADE, related_name="sns_entries")
    invite = models.ForeignKey(
        DistributorInvite, null=True, blank=True, on_delete=models.CASCADE, related_name="sns_entries")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["sns_list", "member"], condition=models.Q(member__isnull=False),
                                    name="members_snslistmember_pair"),
            models.UniqueConstraint(fields=["sns_list", "invite"], condition=models.Q(invite__isnull=False),
                                    name="members_snslistmember_invite_pair"),
            models.CheckConstraint(condition=models.Q(member__isnull=False) | models.Q(invite__isnull=False),
                                   name="members_snslistmember_target"),
        ]


class SnsProductTotal(models.Model):
    """One SKU's totals for one month (the full item text, N+M suffix included, e.g. "... with Stevia 3+1"), from the Subscriber's uploaded order report (ClickUp z8uq9mvk4d).
    Aggregate only: no member, order id, username or row data. A new upload replaces the months it covers.
    `amount_centavos` and `cv` are estimates (the order's figure split by units share) and 0 unless
    sns_products.PESO_RULE is "estimate"."""

    site = models.ForeignKey("sites.Site", on_delete=models.PROTECT, related_name="sns_product_totals")
    month = models.DateField()  # the first day of the month
    name = models.CharField(max_length=200)
    units = models.PositiveIntegerField(default=0)  # packages sold of this SKU
    orders = models.PositiveIntegerField(default=0)
    amount_centavos = models.BigIntegerField(default=0)
    cv = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    uploaded_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["site", "month", "name"], name="members_snsproducttotal_key")]

    def __str__(self):
        return f"{self.site_id} {self.month:%Y-%m} {self.name}"
