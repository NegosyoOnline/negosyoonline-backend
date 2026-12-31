"""Inquiry tables: a site's provider connection, the conversations, and one audit row per outgoing
reply attempt.

For a provider channel (none is connected yet) no table holds an inbound message, a reply's text, a
token in the clear or a URL with a query: the provider stays the source of the conversation
history. A stored channel (website chat, the contact form as email) has no provider to hold its
history, so InquiryMessage keeps the text, for MESSAGE_RETENTION (apps/inquiries/retention.py).
The reply audit row never holds text."""
import secrets

from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower
from django.utils import timezone

from apps.common.ids import new_public_id
from apps.inquiries import outcomes


class InquiryConnection(models.Model):
    """One row per site and provider: the page id and the encrypted page token. The ciphertext
    is never serialised, logged or printed."""

    UNSET, ACTIVE, INVALID, DISABLED = "unset", "active", "invalid", "disabled"
    STATUSES = [(UNSET, "Not set"), (ACTIVE, "Active"), (INVALID, "Invalid"), (DISABLED, "Disabled")]

    site = models.ForeignKey("sites.Site", on_delete=models.PROTECT, related_name="inquiry_connections")
    provider = models.CharField(max_length=16)  # "messenger" (the direct Messenger inbox)
    status = models.CharField(max_length=12, choices=STATUSES, default=UNSET)
    token_encrypted = models.TextField(blank=True)  # Fernet ciphertext; empty = not set
    external_page_id = models.CharField(max_length=64, blank=True)
    label = models.CharField(max_length=60, blank=True)  # messenger: the Page's name
    meta_user_id = models.CharField(max_length=64, blank=True, db_default="")  # messenger: the Facebook user who connected it
    last_test_at = models.DateTimeField(null=True, blank=True)
    last_test_outcome = models.CharField(max_length=24, blank=True)  # an outcome code, never provider text
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["site", "provider"], name="inquiry_connection_site_provider_uniq"),
            # D5: a Facebook Page is connected to one site at a time.
            models.UniqueConstraint(
                fields=["external_page_id"], condition=Q(provider="messenger") & ~Q(external_page_id=""),
                name="inquiry_connection_messenger_page_uniq",
            ),
        ]

    def __repr__(self):
        return f"<InquiryConnection site={self.site_id} provider={self.provider}>"

    __str__ = __repr__


class InquiryPastConnector(models.Model):
    """A Facebook user who connected a store's Messenger Page before another person replaced them
    (z8uq9n2hhf), so that Meta's deletion request can still find what was stored in their time: what is
    older than `ended_at` and newer than the row before it. A table of its own so that code released
    before its migration still reads the others."""

    connection = models.ForeignKey(InquiryConnection, on_delete=models.CASCADE, related_name="past_connectors")
    meta_user_id = models.CharField(max_length=64, db_index=True)
    ended_at = models.DateTimeField()

    def __repr__(self):
        return f"<InquiryPastConnector connection={self.connection_id} pk={self.pk}>"

    __str__ = __repr__


def route_token():
    """A random, unguessable token that is not the site id (used by the email channel, PR2)."""
    return secrets.token_urlsafe(14)[:18]


class InquiryConversation(models.Model):
    """For a provider channel, a handle created lazily when the owner opens or answers a
    conversation, so a reply has something to point at; the list and the messages are fetched
    from the provider on demand. For a stored channel (`stores_history`), the conversation
    itself: made by the visitor's first message, with its messages in InquiryMessage."""

    WEBCHAT, EMAIL, MESSENGER, SMS = "webchat", "email", "messenger", "sms"
    PROVIDERS = [(WEBCHAT, "Website chat"), (EMAIL, "Email"), (MESSENGER, "Messenger"), (SMS, "Text (SMS)")]
    STORED_PROVIDERS = (WEBCHAT, EMAIL, MESSENGER, SMS)
    REF_PREFIX = {WEBCHAT: "wc_", EMAIL: "em_", MESSENGER: "fm_", SMS: "sm_"}  # a stored channel's refs are recognised by prefix
    OPEN, CLOSED = "open", "closed"
    STATUSES = [(OPEN, "Open"), (CLOSED, "Closed")]
    UNVERIFIED_SENDER = "unverified_sender"
    AUTH_FLAGS = [("", "None"), (UNVERIFIED_SENDER, "Unverified sender")]

    site = models.ForeignKey("sites.Site", on_delete=models.PROTECT, related_name="inquiry_conversations")
    # DISTRIBUTOR-SMS (Q3): the distributor member whose own inbox this text conversation is. Empty for the store
    # owner's conversations; the owner's Inbox lists and counts never include a row with a member.
    member = models.ForeignKey("members.Member", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    connection = models.ForeignKey(
        InquiryConnection, null=True, blank=True, on_delete=models.PROTECT, related_name="conversations",
    )  # null for channels with no external connection (a later slice)
    provider = models.CharField(max_length=16, choices=PROVIDERS)
    external_id = models.CharField(max_length=128)  # a stored channel: a server-made random ref
    stores_history = models.BooleanField(default=False)  # True only for channels with no external history
    display_name = models.CharField(max_length=120, blank=True)  # the customer's name; blanked on disposal
    status = models.CharField(max_length=8, choices=STATUSES, default=OPEN, db_default=OPEN)
    contact_name = models.CharField(max_length=120, blank=True, db_default="")  # stored channels; personal, blanked
    contact_email = models.EmailField(max_length=254, blank=True, db_default="")  # only if the person gave it; blanked
    contact_mobile = models.CharField(max_length=16, blank=True, db_default="")  # +639XXXXXXXXX, only if the visitor gave it; blanked
    visitor_hash = models.CharField(max_length=64, blank=True, db_default="")  # SHA-256 of the chat visitor's secret
    pack_visitor_ref = models.CharField(max_length=32, blank=True, db_default="")  # the Membership Pack visit this chat was started from; "" = none; blanked with the contact
    thread_token = models.CharField(max_length=24, blank=True, db_default="")  # the email reply-thread token (PR2)
    psid = models.CharField(max_length=64, blank=True, db_default="")  # messenger: the customer's page-scoped id; personal, blanked
    page_id = models.CharField(max_length=64, blank=True, db_default="")  # messenger: the Page this conversation arrived on; a reply needs the connection to still be that Page
    last_inbound_at = models.DateTimeField(null=True, blank=True)
    unread = models.BooleanField(default=False, db_default=False)
    auth_flag = models.CharField(max_length=24, blank=True, choices=AUTH_FLAGS, db_default="")
    last_message_at = models.DateTimeField(null=True, blank=True)
    reply_open = models.BooleanField(null=True, blank=True)  # the provider's last answer; a cache only
    reply_checked_at = models.DateTimeField(null=True, blank=True)
    provider_url = models.CharField(max_length=300, blank=True)  # only a verified pattern; no query
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["site", "provider", "external_id"], name="inquiry_conversation_site_ref_uniq",
            ),
            models.UniqueConstraint(
                fields=["site", "visitor_hash"], condition=Q(status="open") & ~Q(visitor_hash=""),
                name="inquiry_conversation_one_open_per_visitor",
            ),
            models.UniqueConstraint(
                fields=["connection", "psid"], condition=~Q(psid=""), name="inquiry_conversation_connection_psid_uniq",
            ),
            models.UniqueConstraint(
                fields=["thread_token"], condition=~Q(thread_token=""), name="inquiry_conversation_thread_token_uniq",
            ),
            # SMS-OWNER: one text conversation per store and number (the owner's)...
            models.UniqueConstraint(
                fields=["site", "contact_mobile"],
                condition=Q(provider="sms", member__isnull=True) & ~Q(contact_mobile=""),
                name="inquiry_conversation_sms_mobile_uniq",
            ),
            # ... and one per distributor and number (DISTRIBUTOR-SMS).
            models.UniqueConstraint(
                fields=["member", "contact_mobile"],
                condition=Q(provider="sms", member__isnull=False) & ~Q(contact_mobile=""),
                name="inquiry_conversation_sms_member_mobile_uniq",
            ),
        ]
        indexes = [
            models.Index(fields=["site", "visitor_hash"], name="inquiry_conv_site_visitor"),
            models.Index(fields=["provider", "contact_mobile"], name="inquiry_conv_provider_mobile"),
        ]

    def __repr__(self):
        return f"<InquiryConversation site={self.site_id} pk={self.pk}>"

    __str__ = __repr__


class InquiryReply(models.Model):
    """One outgoing reply attempt. Holds the reply's length, never its text."""

    SENDING, SENT, FAILED = "sending", "sent", "failed"
    BLOCKED_WINDOW, BLOCKED_RATE = "blocked_window", "blocked_rate"
    DELIVERED, BOUNCED = "delivered", "bounced"  # email only, from the provider's events (PR2)
    STATES = [
        (SENDING, "Sending"), (SENT, "Sent"), (FAILED, "Failed"),
        (BLOCKED_WINDOW, "Blocked, reply window closed"), (BLOCKED_RATE, "Blocked, rate limit"),
        (DELIVERED, "Delivered"), (BOUNCED, "Bounced"),
    ]

    site = models.ForeignKey("sites.Site", on_delete=models.PROTECT, related_name="inquiry_replies")
    conversation = models.ForeignKey(InquiryConversation, on_delete=models.PROTECT, related_name="replies")
    author = models.ForeignKey("accounts.Account", null=True, blank=True, on_delete=models.PROTECT, related_name="inquiry_replies")
    member = models.ForeignKey("members.Member", null=True, blank=True, on_delete=models.PROTECT, related_name="+")  # a distributor's reply (DISTRIBUTOR-SMS): no author account
    state = models.CharField(max_length=16, choices=STATES, default=SENDING)
    error_code = models.CharField(max_length=24, blank=True, choices=[(c, c) for c in outcomes.CODES])
    idempotency_key = models.CharField(max_length=64)
    body_length = models.PositiveSmallIntegerField()
    provider_message_ref = models.CharField(max_length=128, blank=True)
    message = models.ForeignKey(  # a stored channel's outgoing message (its text lives there, not here)
        "inquiries.InquiryMessage", null=True, blank=True, on_delete=models.SET_NULL, related_name="replies",
    )
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.UniqueConstraint(fields=["site", "idempotency_key"], name="inquiry_reply_site_key_uniq"),
        ]
        indexes = [models.Index(fields=["site", "-created_at"], name="inquiry_reply_site_recent")]

    def __repr__(self):
        return f"<InquiryReply site={self.site_id} pk={self.pk} state={self.state}>"

    __str__ = __repr__


class InquiryMessage(models.Model):
    """One message of a stored channel. The text is untrusted: it is shown as plain text only.
    Deleted MESSAGE_RETENTION after the conversation's last message, and with the site's data."""

    IN, OUT = "in", "out"
    DIRECTIONS = [(IN, "From the customer"), (OUT, "From the store")]
    CUSTOMER, OWNER = "customer", "owner"
    SENDER_KINDS = [(CUSTOMER, "Customer"), (OWNER, "Store owner")]
    DELIVERY_STATES = [
        ("", "None"), ("sent", "Sent"), ("failed", "Failed"), ("delivered", "Delivered"), ("bounced", "Bounced"),
        ("seen", "Seen"),
    ]

    site = models.ForeignKey("sites.Site", on_delete=models.PROTECT, related_name="inquiry_messages")
    conversation = models.ForeignKey(InquiryConversation, on_delete=models.CASCADE, related_name="messages")
    direction = models.CharField(max_length=3, choices=DIRECTIONS)
    sender_kind = models.CharField(max_length=8, choices=SENDER_KINDS)
    body = models.TextField(max_length=4000)
    external_id = models.CharField(max_length=128, blank=True)  # the provider's message id (email, PR2)
    delivery_state = models.CharField(max_length=12, blank=True, choices=DELIVERY_STATES)  # outgoing only
    error_code = models.CharField(max_length=24, blank=True)
    attachment_types = models.CharField(max_length=60, blank=True, db_default="")  # messenger: types only, comma-separated
    subject = models.CharField(max_length=150, blank=True, db_default="")  # email only (z8uq9mrxeg); the mail's subject, plain text
    attachment_names = models.TextField(max_length=900, blank=True, db_default="")  # email only: inbound filenames, one per line; never a download
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        ordering = ["created_at", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["site", "external_id"], condition=~Q(external_id=""), name="inquiry_message_site_external_uniq",
            ),
        ]
        indexes = [
            models.Index(fields=["conversation", "created_at"], name="inquiry_msg_conv_time"),
            models.Index(fields=["site", "created_at"], name="inquiry_msg_site_time"),
        ]

    def __repr__(self):
        return f"<InquiryMessage site={self.site_id} pk={self.pk} {self.direction}>"

    __str__ = __repr__


class InquiryChannelSettings(models.Model):
    """One row per site: which stored channels it has switched on. Nothing here is a credential."""

    site = models.OneToOneField("sites.Site", on_delete=models.PROTECT, related_name="inquiry_channel_settings")
    webchat_enabled = models.BooleanField(default=False)
    email_enabled = models.BooleanField(default=False)  # PR2
    email_route_token = models.CharField(max_length=24, blank=True, default=route_token)  # PR2; blank = none
    paused_until = models.DateTimeField(null=True, blank=True)
    chat_limit_at = models.DateTimeField(null=True, blank=True)  # when the site's daily chat cap last tripped
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["email_route_token"], condition=~Q(email_route_token=""),
                name="inquiry_channel_route_token_uniq",
            ),
        ]

    def __repr__(self):
        return f"<InquiryChannelSettings site={self.site_id}>"

    __str__ = __repr__


def comment_ref():
    """The server-made id of a comment, the only id the browser sees (Meta's ids stay in the table)."""
    return "cm_" + secrets.token_hex(12)


class InquiryCommentSettings(models.Model):
    """One row per site, written when the owner connects a Page with the comments permissions.
    It is a table of its own (not columns on InquiryConnection) so that code released before its
    migration still reads the connection table. Nothing here is personal or a credential."""

    site = models.OneToOneField("sites.Site", on_delete=models.PROTECT, related_name="inquiry_comment_settings")
    feed_subscribed = models.BooleanField(default=False)  # the Page's `feed` field was subscribed with the permissions
    page_id = models.CharField(max_length=64, blank=True)  # the Page that subscription is for
    subscribed_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __repr__(self):
        return f"<InquiryCommentSettings site={self.site_id}>"

    __str__ = __repr__


class InquiryPost(models.Model):
    """A Page post or ad that has comments: its id, a verified permalink pattern and a short caption."""

    site = models.ForeignKey("sites.Site", on_delete=models.PROTECT, related_name="inquiry_posts")
    connection = models.ForeignKey(InquiryConnection, on_delete=models.CASCADE, related_name="posts")
    external_id = models.CharField(max_length=64)  # Meta's post id
    is_ad = models.BooleanField(default=False)
    permalink = models.CharField(max_length=300, blank=True)  # only a verified pattern; no query
    caption = models.CharField(max_length=140, blank=True)  # a short snippet, never the full post
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["site", "external_id"], name="inquiry_post_site_external_uniq"),
        ]

    def __repr__(self):
        return f"<InquiryPost site={self.site_id} pk={self.pk}>"

    __str__ = __repr__


class InquiryComment(models.Model):
    """One comment on a post or ad. The text and the author are personal and untrusted (plain text
    only). Deleted COMMENT_RETENTION after the comment time. A `remove` event keeps the row as a
    tombstone (no text, no author) so a late retry of the same comment is not stored again."""

    site = models.ForeignKey("sites.Site", on_delete=models.PROTECT, related_name="inquiry_comments")
    connection = models.ForeignKey(InquiryConnection, on_delete=models.CASCADE, related_name="comments")
    post = models.ForeignKey(InquiryPost, on_delete=models.CASCADE, related_name="comments")
    ref = models.CharField(max_length=32, default=comment_ref)
    external_id = models.CharField(max_length=64)  # Meta's comment id; the idempotency key
    parent_external_id = models.CharField(max_length=64, blank=True)  # the post id, or the comment replied to
    author_psid = models.CharField(max_length=64, blank=True)  # page-scoped id; personal, blanked on removal
    author_name = models.CharField(max_length=120, blank=True)  # personal, blanked on removal
    is_page = models.BooleanField(default=False)  # the Page's own comment
    text = models.TextField(max_length=2000, blank=True)  # personal, untrusted; blanked on removal
    unread = models.BooleanField(default=True)
    is_hidden = models.BooleanField(default=False)
    removed = models.BooleanField(default=False)
    public_reply_at = models.DateTimeField(null=True, blank=True)  # our send, or the Page's own reply seen on Facebook
    private_reply_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)  # Meta's time of the comment
    received_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["site", "external_id"], name="inquiry_comment_site_external_uniq"),
            models.UniqueConstraint(fields=["site", "ref"], name="inquiry_comment_site_ref_uniq"),
        ]
        indexes = [
            models.Index(fields=["site", "-created_at", "-id"], name="inquiry_comment_site_time"),
            models.Index(fields=["post", "parent_external_id"], name="inquiry_comment_post_parent"),
        ]

    def __repr__(self):
        return f"<InquiryComment site={self.site_id} pk={self.pk}>"

    __str__ = __repr__


class InquiryCommentAction(models.Model):
    """One outgoing action on a comment (public reply, private reply, hide). Holds the outcome code
    and Meta's id of the result, never Meta's body, a token or a URL. `text` is the private message
    the owner sent (only when it ended SENT; a public reply is stored as a comment instead); it is
    personal, blanked when the comment is removed and deleted with the comment."""

    PUBLIC, PRIVATE, HIDE = "public", "private", "hide"
    KINDS = [(PUBLIC, "Public reply"), (PRIVATE, "Private reply"), (HIDE, "Hide")]
    MANUAL, RULE = "manual", "rule"  # rule: the automatic reply of a comment rule (comment_automation.py)
    SOURCES = [(MANUAL, "Manual"), (RULE, "Rule")]
    QUEUED, SENDING, SENT, FAILED, BLOCKED_RATE, CANCELLED, LIMIT = (
        "queued", "sending", "sent", "failed", "blocked_rate", "cancelled", "limit")
    STATES = [
        (QUEUED, "Queued"), (SENDING, "Sending"), (SENT, "Sent"), (FAILED, "Failed"),
        (BLOCKED_RATE, "Blocked, rate limit"), (CANCELLED, "Cancelled"),
        (LIMIT, "Not auto-answered (limit)"),
    ]

    site = models.ForeignKey("sites.Site", on_delete=models.PROTECT, related_name="inquiry_comment_actions")
    comment = models.ForeignKey(InquiryComment, on_delete=models.CASCADE, related_name="actions")
    kind = models.CharField(max_length=8, choices=KINDS)
    source = models.CharField(max_length=8, choices=SOURCES, default=MANUAL)
    author = models.ForeignKey(
        "accounts.Account", null=True, blank=True, on_delete=models.SET_NULL, related_name="inquiry_comment_actions",
    )
    state = models.CharField(max_length=14, choices=STATES, default=SENDING)
    error_code = models.CharField(max_length=24, blank=True, choices=[(c, c) for c in outcomes.CODES])
    meta_id = models.CharField(max_length=128, blank=True)  # Meta's id of the reply comment or message
    idempotency_key = models.CharField(max_length=64, blank=True)
    body_length = models.PositiveSmallIntegerField(default=0)
    text = models.TextField(max_length=1000, blank=True)  # the sent private message; personal, blanked on removal
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["site", "idempotency_key"], condition=~Q(idempotency_key=""),
                name="inquiry_comment_action_site_key_uniq",
            ),
            # Meta: one private reply per comment. A failed attempt does not use it up.
            models.UniqueConstraint(
                fields=["comment"], condition=Q(kind="private") & Q(state__in=["queued", "sending", "sent"]),
                name="inquiry_comment_action_one_private",
            ),
            # An automatic public or private reply happens once per comment, ever (C2).
            models.UniqueConstraint(
                fields=["comment", "kind"], condition=Q(source="rule") & Q(kind__in=["public", "private"]),
                name="inquiry_comment_action_auto_once",
            ),
        ]

    def __repr__(self):
        return f"<InquiryCommentAction site={self.site_id} pk={self.pk} {self.kind} {self.state}>"

    __str__ = __repr__


def rule_ref():
    """The server-made id of an auto-reply rule, the only id the browser sees."""
    return "cr_" + secrets.token_hex(12)


class InquiryCommentRule(models.Model):
    """One auto-reply rule of a site (task z8uq9mg9pj). Texts are the owner's own spintax templates
    (validated in comment_rules.py). `post_ids` are Meta post ids of this site's InquiryPost rows."""

    ANY, KEYWORDS = "any", "keywords"
    TRIGGERS = [(ANY, "Any comment"), (KEYWORDS, "Keywords")]
    ALL, SELECTED = "all", "selected"
    SCOPES = [(ALL, "All posts"), (SELECTED, "Selected posts")]

    site = models.ForeignKey("sites.Site", on_delete=models.PROTECT, related_name="inquiry_comment_rules")
    ref = models.CharField(max_length=32, default=rule_ref)
    enabled = models.BooleanField(default=True)
    trigger = models.CharField(max_length=8, choices=TRIGGERS, default=ANY)
    keywords = models.JSONField(default=list, blank=True)
    scope = models.CharField(max_length=8, choices=SCOPES, default=ALL)
    post_ids = models.JSONField(default=list, blank=True)
    public_text = models.TextField(max_length=2000)
    private_text = models.TextField(max_length=4000, blank=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["pk"]
        constraints = [
            models.UniqueConstraint(fields=["site", "ref"], name="inquiry_comment_rule_site_ref_uniq"),
        ]

    def __repr__(self):
        return f"<InquiryCommentRule site={self.site_id} pk={self.pk}>"

    __str__ = __repr__


class InquiryCommentAutomation(models.Model):
    """The site's auto-reply master switch and back-off state. A table of its own (like
    InquiryCommentSettings) so that code released before its migration still reads the others."""

    NONE, RATE_LIMIT, REPEATED = "", "rate_limit", "repeated_limits"

    site = models.OneToOneField("sites.Site", on_delete=models.PROTECT, related_name="inquiry_comment_automation")
    enabled = models.BooleanField(default=False)  # the owner's choice; never turned on by the system
    paused_until = models.DateTimeField(null=True, blank=True)
    pause_reason = models.CharField(max_length=16, blank=True)  # "" | rate_limit | repeated_limits
    strikes_date = models.DateField(null=True, blank=True)  # the Manila day the strikes are counted in
    strikes = models.PositiveSmallIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    def __repr__(self):
        return f"<InquiryCommentAutomation site={self.site_id}>"

    __str__ = __repr__


class InquiryAutoReply(models.Model):
    """What an automatic action adds to its InquiryCommentAction row (a table of its own, so the
    comment tables keep their columns): the rule, the spintax variant used, when it may be sent and
    why a cap refused it. Holds no text and nothing personal."""

    action = models.OneToOneField(InquiryCommentAction, on_delete=models.CASCADE, related_name="auto")
    site = models.ForeignKey("sites.Site", on_delete=models.PROTECT, related_name="inquiry_auto_replies")
    rule = models.ForeignKey(InquiryCommentRule, null=True, blank=True, on_delete=models.SET_NULL, related_name="auto_replies")
    variant_hash = models.CharField(max_length=16, blank=True)  # which variant (before {name}) was sent
    send_after = models.DateTimeField(null=True, blank=True)
    chosen_at = models.DateTimeField(null=True, blank=True)  # when the variant was picked (order for "not twice in a row")
    skip_reason = models.CharField(max_length=16, blank=True)  # "" | hour_cap | day_cap

    def __repr__(self):
        return f"<InquiryAutoReply site={self.site_id} action={self.action_id}>"

    __str__ = __repr__


class InquirySmsSettings(models.Model):
    """One row per site: whether the owner has switched on text conversations with the store's
    members (SMS-OWNER, z8uq9mhbf4). A table of its own, not a column on InquiryChannelSettings, so
    that code released before its migration still reads the others. Nothing here is personal."""

    site = models.OneToOneField("sites.Site", on_delete=models.PROTECT, related_name="inquiry_sms_settings")
    enabled = models.BooleanField(default=False)  # the owner's choice; never turned on by the system
    updated_at = models.DateTimeField(auto_now=True)

    def __repr__(self):
        return f"<InquirySmsSettings site={self.site_id}>"

    __str__ = __repr__


class InquirySmsOptOut(models.Model):
    """A member's STOP to one store: that store sends the number no more texts. Per store: another
    store's texts and the one-time codes are not affected. The number is personal: deleted with the
    site's data and by the person's own deletion request."""

    site = models.ForeignKey("sites.Site", on_delete=models.PROTECT, related_name="inquiry_sms_optouts")
    mobile = models.CharField(max_length=16)  # +639XXXXXXXXX
    message = models.ForeignKey(
        "inquiries.InquiryMessage", null=True, blank=True, on_delete=models.SET_NULL, related_name="sms_optouts",
    )  # the STOP text that did it
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["site", "mobile"], name="inquiry_sms_optout_site_mobile_uniq"),
        ]

    def __repr__(self):
        return f"<InquirySmsOptOut site={self.site_id} pk={self.pk}>"

    __str__ = __repr__


class StoreEmailSettings(models.Model):
    """One row per site (z8uq9mrxeg): the store's own email sender for Email Marketing. `from_address` is on one
    of the store's own domains (the owner sets it with `from_name` and `bcc_sender`); `inbound_domain` is the domain of
    from_address (derived, read-only to the owner): the store's sender address is also its receiving address, one
    Resend domain for both. A table of its own so that code released before its migration still reads the others."""

    site = models.OneToOneField("sites.Site", on_delete=models.PROTECT, related_name="email_settings")
    from_address = models.EmailField(max_length=254, blank=True, db_default="")
    from_name = models.CharField(max_length=120, blank=True, db_default="")
    inbound_domain = models.CharField(max_length=253, blank=True, db_default="")  # lower-case; "" = none
    bcc_sender = models.BooleanField(default=False, db_default=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["inbound_domain"], condition=~Q(inbound_domain=""), name="inquiry_store_email_inbound_uniq",
            ),
        ]

    def __repr__(self):
        return f"<StoreEmailSettings site={self.site_id}>"

    __str__ = __repr__


def new_quick_reply_id():
    return new_public_id("sqr")


class SmsQuickReply(models.Model):
    """A user's quick reply template for texts (z8uq9mtbu8): a short `shortcut` and the `message` it inserts. Private
    to its owner (Coach Ed, 2026-12-13): exactly one of `account` (the store owner; the dash and the Santé Dashboard
    both act as the site's Account) or `member` (a distributor with SMS access), within one `site`. `message` is kept
    as typed, #{FIRST_NAME} included literally; the browser fills the name in. A table of its own so that code
    released before its migration still reads the others. Nothing here is personal."""

    MAX_PER_OWNER = 100

    site = models.ForeignKey("sites.Site", on_delete=models.PROTECT, related_name="sms_quick_replies")
    account = models.ForeignKey(
        "accounts.Account", null=True, blank=True, on_delete=models.CASCADE, related_name="sms_quick_replies",
    )
    member = models.ForeignKey(
        "members.Member", null=True, blank=True, on_delete=models.CASCADE, related_name="sms_quick_replies",
    )
    public_id = models.CharField(max_length=40, unique=True, default=new_quick_reply_id, editable=False)
    shortcut = models.CharField(max_length=30)  # letters, digits, - and _; unique per site and owner ignoring case
    message = models.CharField(max_length=160)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(Q(account__isnull=False, member__isnull=True) | Q(account__isnull=True, member__isnull=False)),
                name="inquiry_sms_quick_reply_one_owner",
            ),
            models.UniqueConstraint(
                Lower("shortcut"), "site", "account", condition=Q(account__isnull=False),
                name="inquiry_sms_quick_reply_account_shortcut_uniq",
            ),
            models.UniqueConstraint(
                Lower("shortcut"), "site", "member", condition=Q(member__isnull=False),
                name="inquiry_sms_quick_reply_member_shortcut_uniq",
            ),
        ]

    def __repr__(self):
        return f"<SmsQuickReply site={self.site_id} pk={self.pk}>"

    __str__ = __repr__


class InquiryBroadcast(models.Model):
    """One text a store owner sends to everyone whose Messenger 24-hour window is open (z8uq9n1e3m).
    Deleted 180 days after it was made (apps/inquiries/retention.py), and with the site's data."""

    WAITING, SENDING, FINISHED, STOPPED, ENDED = "waiting", "sending", "finished", "stopped", "ended"
    STATES = [(WAITING, "Waiting"), (SENDING, "Sending"), (FINISHED, "Finished"), (STOPPED, "Stopped"), (ENDED, "Ended"),
              ("scheduled", "Scheduled"), ("cancelled", "Cancelled")]
    SCHEDULED, CANCELLED = "scheduled", "cancelled"  # a scheduled one holds no recipients until it starts
    ACTIVE = (WAITING, SENDING)

    public_id = models.CharField(max_length=40, unique=True, editable=False)
    site = models.ForeignKey("sites.Site", on_delete=models.PROTECT, related_name="inquiry_broadcasts")
    created_by = models.ForeignKey("accounts.Account", on_delete=models.PROTECT, related_name="+")
    connection = models.ForeignKey(InquiryConnection, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    page_id = models.CharField(max_length=64)  # the Page it was confirmed for: nothing goes out from another
    request_id = models.CharField(max_length=64)
    text = models.TextField()  # at most messenger.MAX_TEXT, checked in apps/inquiries/broadcast.py
    state = models.CharField(max_length=10, choices=STATES, default=WAITING)
    end_reason = models.CharField(max_length=30, blank=True)
    size = models.PositiveIntegerField(default=0)
    sent = models.PositiveIntegerField(default=0)
    skipped = models.PositiveIntegerField(default=0)
    failed = models.PositiveIntegerField(default=0)
    slow_downs = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(default=timezone.now, editable=False, db_index=True)
    retry_at = models.DateTimeField(null=True, blank=True)
    progress_at = models.DateTimeField(null=True, blank=True)  # the latest send that went out
    stopped_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    scheduled_at = models.DateTimeField(null=True, blank=True, db_index=True)  # set only for a scheduled one
    # PROTECT: a picture can never vanish from a broadcast and leave it text only.
    image = models.OneToOneField(
        "InquiryMessageImage", null=True, blank=True, on_delete=models.PROTECT, related_name="broadcast")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["site", "request_id"], name="inquiry_broadcast_site_request_uniq"),
            models.UniqueConstraint(
                fields=["site"], condition=Q(state__in=("waiting", "sending")), name="inquiry_broadcast_one_active",
            ),
        ]

    def save(self, *args, **kwargs):
        if not self.public_id:
            self.public_id = new_public_id("ibc")
        super().save(*args, **kwargs)

    def __repr__(self):
        return f"<InquiryBroadcast site={self.site_id} pk={self.pk} state={self.state}>"

    __str__ = __repr__


class InquiryBroadcastRecipient(models.Model):
    """One person of a broadcast. No name and no customer id is copied: both live on the conversation."""

    WAITING, SENDING, SENT, SKIPPED, FAILED = "waiting", "sending", "sent", "skipped", "failed"
    STATES = [(WAITING, "Waiting"), (SENDING, "Sending"), (SENT, "Sent"), (SKIPPED, "Skipped"), (FAILED, "Failed")]

    broadcast = models.ForeignKey(InquiryBroadcast, on_delete=models.CASCADE, related_name="recipients")
    position = models.PositiveIntegerField()
    conversation = models.ForeignKey(InquiryConversation, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    message = models.ForeignKey(InquiryMessage, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    state = models.CharField(max_length=10, choices=STATES, default=WAITING)
    reason = models.CharField(max_length=40, blank=True)
    claimed_at = models.DateTimeField(null=True, blank=True)
    done_at = models.DateTimeField(null=True, blank=True)
    # The picture of a broadcast made with one: "" (none), waiting, sending, sent or failed. `message` is the text.
    picture_state = models.CharField(max_length=10, blank=True, default="", db_default="")
    picture_message = models.ForeignKey(
        InquiryMessage, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["broadcast", "position"], name="inquiry_broadcast_position_uniq"),
            models.UniqueConstraint(fields=["broadcast", "conversation"], name="inquiry_broadcast_person_uniq"),
        ]
        indexes = [models.Index(fields=["broadcast", "state", "position"], name="inquiry_broadcast_next")]

    def __repr__(self):
        return f"<InquiryBroadcastRecipient broadcast={self.broadcast_id} pk={self.pk} state={self.state}>"

    __str__ = __repr__


def new_message_image_id():
    return new_public_id("imi")


class InquiryMessageImage(models.Model):
    """A picture the store sends on Messenger (z8uq9n1e3m). The file is private (apps/common/private_files.py);
    only its key is here. It belongs to a reply's message, or to a broadcast (InquiryBroadcast.image); with neither
    it is an orphan, to be removed with its file."""

    public_id = models.CharField(max_length=40, unique=True, default=new_message_image_id, editable=False)
    site = models.ForeignKey("sites.Site", on_delete=models.PROTECT, related_name="inquiry_message_images")
    message = models.OneToOneField(
        InquiryMessage, null=True, blank=True, on_delete=models.SET_NULL, related_name="picture")
    storage_key = models.CharField(max_length=200, unique=True)
    content_type = models.CharField(max_length=20)
    size = models.PositiveIntegerField()
    width = models.PositiveIntegerField()
    height = models.PositiveIntegerField()
    meta_attachment_id = models.CharField(max_length=64, blank=True, default="", db_default="")  # Meta's upload id
    created_at = models.DateTimeField(default=timezone.now, editable=False, db_index=True)

    def __repr__(self):
        return f"<InquiryMessageImage site={self.site_id} pk={self.pk}>"

    __str__ = __repr__
