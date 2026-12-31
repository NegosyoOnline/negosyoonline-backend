"""(Messenger conversations are stored conversations: the same rules cover them, and the customer's
page-scoped id is one of the personal fields.) Reply audit rows are deleted 12 months after they were written. Stored-channel messages (website
chat) and the conversation's personal fields are deleted or blanked MESSAGE_RETENTION after the
conversation's last message. The reply rule waits for INQUIRIES_ENABLED; the message rule only
deletes, so it runs whatever that switch says (stored text must not outlive its period), and
both wait for RETENTION_ENABLED and for the tables to exist. Account and site disposal and site erasure blank the connection token, the customer names
and everything personal a stored channel holds. A disconnected Messenger row keeps the connecting person's id
(for Meta's deletion request) only until nothing of that row is left, and a person another has since replaced
(InquiryPastConnector) is remembered only until nothing of their time is left."""
from datetime import timedelta

from django.db.models import Exists, OuterRef, Q
from django.db.models.functions import Coalesce

from apps.common import retention
from apps.inquiries import comment_media, pictures, profile
from apps.inquiries.models import (
    InquiryBroadcast, InquiryChannelSettings, InquiryComment, InquiryCommentSettings, InquiryConnection,
    InquiryConversation, InquiryMessage, InquiryMessageImage, InquiryPastConnector, InquiryPost, InquiryReply,
    InquirySmsOptOut, InquirySmsSettings,
)
from apps.notifications.models import EmailMessage, StoreBulkBatch
from apps.inquiries.switch import (
    broadcast_schema_exists, comment_tables_exist, inquiries_on, past_connector_table_exists, picture_schema_exists,
    sms_tables_exist, store_bulk_tables_exist, stored_tables_exist, tables_exist,
)
from apps.sites.models import Site

REPLY_RETENTION = timedelta(days=365)
# Code only: the Privacy wording for it (D1) is still open. Counted from the last message.
MESSAGE_RETENTION = timedelta(days=180)
COMMENT_RETENTION = timedelta(days=180)  # counted from the comment's time (Meta's created_time)
STORE_BULK_RETENTION = timedelta(days=180)  # a store's bulk batch (its text and recipients), from when it was confirmed
# A Messenger broadcast (its text, picture and recipients), from its last successful send (old_broadcasts).
BROADCAST_RETENTION = timedelta(days=180)

# The personal fields of a stored conversation, blanked together.
PERSONAL = ("display_name", "contact_name", "contact_email", "contact_mobile", "visitor_hash", "pack_visitor_ref", "thread_token", "psid")


@retention.behind_switch
def old_replies(now, dry_run):
    if not inquiries_on() or not tables_exist():
        return 0
    return retention.remove(InquiryReply.objects.filter(created_at__lte=now - REPLY_RETENTION), dry_run)


def _personal_left():
    left = Q()
    for field in PERSONAL:
        left |= ~Q(**{field: ""})
    return left


def _expired_stored(now):
    """Stored conversations whose last message is older than MESSAGE_RETENTION and that still
    have something to clear: messages, personal fields, or no audit row to keep them for."""
    cutoff = now - MESSAGE_RETENTION
    old = Q(last_message_at__lte=cutoff) | Q(last_message_at__isnull=True, created_at__lte=cutoff)
    return InquiryConversation.objects.filter(old, stores_history=True).filter(
        Q(messages__isnull=False) | _personal_left() | Q(replies__isnull=True)
    ).distinct()


@retention.behind_switch
def old_messages(now, dry_run):
    """Delete the messages of every stored conversation 180 days after its last message, blank its
    personal fields, and delete the conversation unless a reply audit row still points at it (that
    row has its own, longer rule). The count is the messages plus the conversations dealt with."""
    # No INQUIRIES_ENABLED gate: this rule only deletes. Deleting a message needs the picture table and column
    # (inquiries.0015), so it waits for them.
    if not (stored_tables_exist() and picture_schema_exists()):
        return 0
    conversations = list(_expired_stored(now).values_list("pk", flat=True))
    messages = InquiryMessage.objects.filter(conversation_id__in=conversations)
    count = messages.count() + len(conversations)
    if dry_run or not conversations:
        return count
    messages.delete()
    profile.forget(conversations)  # a Messenger customer's cached photo goes with their messages
    InquiryConversation.objects.filter(pk__in=conversations, replies__isnull=True).delete()
    InquiryConversation.objects.filter(pk__in=conversations).update(
        status=InquiryConversation.CLOSED, unread=False, **{field: "" for field in PERSONAL},
    )
    return count


@retention.behind_switch
def old_comments(now, dry_run):
    """Delete Facebook comments 180 days after they were made (with their action rows), then the
    posts that no longer have a comment. No INQUIRIES_ENABLED gate: this rule only deletes."""
    if not comment_tables_exist():
        return 0
    cutoff = now - COMMENT_RETENTION
    comments = InquiryComment.objects.filter(created_at__lte=cutoff)
    # posts left with no comment once the old ones are gone (and old enough themselves)
    posts = InquiryPost.objects.filter(created_at__lte=cutoff).exclude(comments__created_at__gt=cutoff)
    count = comments.count() + posts.count()
    if dry_run:
        return count
    # The posts are locked before their comments go, the order a new comment and a deletion request take them in.
    list(InquiryPost.objects.select_for_update().filter(
        Q(pk__in=comments.values("post_id")) | Q(pk__in=posts.values("pk")),
    ).order_by("pk").values_list("pk", flat=True))
    comment_media.forget(list(comments.values_list("pk", flat=True)))  # the cached photos go with the rows
    comments.delete()
    posts.delete()
    return count


@retention.behind_switch
def old_connection_ids(now, dry_run):
    """Blank the Facebook user id kept on a Messenger row without a token (a disconnect or deauthorize keeps it
    so that Meta's deletion request still works) once the row has no message, customer detail, comment, post or
    broadcast left. The rules above empty those on their own clocks. The row of a person another has replaced goes
    too, once nothing from before it was ended is left on the connection (old_past_connectors)."""
    if not stored_tables_exist():
        return 0
    customers = InquiryConversation.objects.filter(connection=OuterRef("pk")).filter(
        Q(messages__isnull=False) | _personal_left())
    # one UPDATE with the no-token condition in its own WHERE: a row connected at the same moment is left alone
    rows = InquiryConnection.objects.filter(~Exists(customers), provider="messenger", token_encrypted="").exclude(
        meta_user_id="")
    if comment_tables_exist():
        rows = rows.filter(
            ~Exists(InquiryComment.objects.filter(connection=OuterRef("pk"))),
            ~Exists(InquiryPost.objects.filter(connection=OuterRef("pk"))),
        )
    if broadcast_schema_exists():
        rows = rows.filter(~Exists(InquiryBroadcast.objects.filter(connection=OuterRef("pk"))))
    past = old_past_connectors(dry_run)
    return past + (rows.count() if dry_run else rows.update(meta_user_id=""))


def old_past_connectors(dry_run):
    """Delete the InquiryPastConnector rows with no message, customer detail, comment, post without a comment or
    finished broadcast from before their `ended_at` left on the connection. An unfinished broadcast is the current person's."""
    if not past_connector_table_exists():
        return 0
    there, before = OuterRef("connection_id"), OuterRef("ended_at")
    rows = InquiryPastConnector.objects.filter(
        ~Exists(InquiryMessage.objects.filter(conversation__connection=there, created_at__lt=before)),
        ~Exists(InquiryConversation.objects.filter(
            _personal_left(), connection=there, messages__isnull=True, created_at__lt=before)),
    )
    if comment_tables_exist():
        rows = rows.filter(
            ~Exists(InquiryComment.objects.filter(connection=there, received_at__lt=before)),
            # a post still under comments is held by those of that time, if any (above)
            ~Exists(InquiryPost.objects.filter(connection=there, created_at__lt=before, comments__isnull=True)),
        )
    if broadcast_schema_exists():
        rows = rows.filter(~Exists(InquiryBroadcast.objects.annotate(
            clock=Coalesce("progress_at", "created_at"),
        ).filter(connection=there, clock__lt=before).exclude(
            state__in=(*InquiryBroadcast.ACTIVE, InquiryBroadcast.SCHEDULED))))
    return retention.remove(rows, dry_run)


EMAIL_CATEGORY = "inquiry_reply"  # the category of an email reply (stored.EMAIL_CATEGORY)


@retention.behind_switch
def old_email_records(now, dry_run):
    """The send records of inquiry email replies (they hold the customer's address) go on the
    message clock, MESSAGE_RETENTION, instead of the generic 2-year rule of the notifications
    app; whichever deletes a row first wins, so the shorter period holds."""
    # no INQUIRIES_ENABLED gate: this rule only deletes, and the EmailMessage table always exists
    rows = EmailMessage.objects.filter(category=EMAIL_CATEGORY, created_at__lte=now - MESSAGE_RETENTION)
    return retention.remove(rows, dry_run)


def store_bulk_batches(now, dry_run):
    """A store's bulk batches that are over, 180 days after they were confirmed: the text, the counts
    and the recipients (their masked numbers and names) go together. A batch still waiting or sending
    is never deleted. Runs wherever the table exists, whatever the bulk switch says: it only deletes."""
    if not store_bulk_tables_exist():
        return 0
    rows = StoreBulkBatch.objects.filter(created_at__lte=now - STORE_BULK_RETENTION).exclude(state__in=StoreBulkBatch.ACTIVE)
    return retention.remove(rows, dry_run)


@retention.behind_switch
def old_broadcasts(now, dry_run):
    """Messenger broadcasts that are over, 180 days after their last successful send (`progress_at`: a scheduled
    one's start when nothing was sent), or after they were made when they never started or never sent: the text,
    the picture, the counts and the recipients go together. An active or scheduled one is never deleted. Like the
    message rule it waits for RETENTION_ENABLED only (not for the broadcast switch): it only deletes. It must stay
    behind the same switch as that rule: a broadcast's messages are told apart by its recipients, so deleting it
    while they remain would make an old broadcast start counting as an answer."""
    if not broadcast_schema_exists():
        return 0
    rows = InquiryBroadcast.objects.annotate(clock=Coalesce("progress_at", "created_at")).filter(
        clock__lte=now - BROADCAST_RETENTION,
    ).exclude(state__in=(*InquiryBroadcast.ACTIVE, InquiryBroadcast.SCHEDULED))
    return retention.remove(rows, dry_run)


@retention.behind_switch
def old_pictures(now, dry_run):
    """Pictures no message and no broadcast holds, older than an hour: an abandoned upload, or a file that could
    not be deleted when its message or broadcast went. The files go after this rule's commit; a file that still
    cannot be deleted keeps its row for the next run. Counts the pictures it tries."""
    if not picture_schema_exists():
        return 0
    rows = InquiryMessageImage.objects.filter(
        message__isnull=True, broadcast__isnull=True, created_at__lte=now - pictures.ORPHAN_AGE)
    if dry_run:
        return rows.count()
    # in no fixed order: discard stops at a failure, and one file that never goes must not hold back the rest
    ids = list(rows.order_by("?").values_list("pk", flat=True))
    pictures.discard_after_commit(ids)
    return len(ids)


retention.register("inquiry_pictures", old_pictures)
retention.register("inquiry_broadcasts", old_broadcasts)
retention.register("store_bulk_batches", store_bulk_batches)
retention.register("inquiry_replies", old_replies)
retention.register("inquiry_messages", old_messages)
retention.register("inquiry_email_records", old_email_records)
retention.register("inquiry_comments", old_comments)
retention.register("inquiry_connection_ids", old_connection_ids)  # after the rules that empty a row


# -- account disposal (called by apps.accounts.retention) ---------------------------------------

CONNECTIONS, CONVERSATIONS = "inquiry_connections", "inquiry_conversations"
MESSAGES, CHANNELS = "inquiry_messages", "inquiry_channel_settings"
EMAIL_RECORDS = "inquiry_email_records"
COMMENTS = "inquiry_comments"
SMS_OPTOUTS = "inquiry_sms_optouts"
STORE_BULK = "store_bulk_batches"
BROADCASTS = "inquiry_broadcasts"
PAST_CONNECTORS = "inquiry_past_connectors"


def blanked():
    """The field names a disposal blanks, for its audit entry. Reply rows hold a length and a
    code, no personal data, and stay until their own retention rule removes them."""
    return {
        CONNECTIONS: ["token_encrypted", "external_page_id", "label", "meta_user_id"],
        CONVERSATIONS: list(PERSONAL),
        MESSAGES: ["all rows deleted"],
        EMAIL_RECORDS: ["inquiry_reply rows to the sites' customers deleted"],
        COMMENTS: ["all comment, post and comment-action rows deleted"],
        CHANNELS: ["email_route_token", "webchat_enabled", "email_enabled", "paused_until"],
        SMS_OPTOUTS: ["all rows deleted; the store's text switch turned off"],
        STORE_BULK: ["all batches and their recipients deleted"],
        BROADCASTS: ["all broadcasts and their recipients deleted"],
        PAST_CONNECTORS: ["all rows deleted"],
    }


def blank_inquiries_of(account, dry_run=False):
    """Blank the connection token of the account's sites, the customer names on their conversations and everything personal their stored channels hold. Runs whatever the switch says,
    because the rows may predate it being turned off; answers empty when the tables are not there
    yet or the account has none. Call it inside a transaction."""
    return blank_inquiries(Site.objects.filter(account=account), dry_run)


def blank_inquiries(sites, dry_run=False):
    """The same for the sites in `sites` (a Site queryset)."""
    if not tables_exist():
        return {}
    stored = stored_tables_exist()  # inquiries.0002 may not be applied where this code already runs
    connections = InquiryConnection.objects.filter(site__in=sites)
    # a disconnected row has no token and may still hold the user id (a column of 0004)
    connections = connections.exclude(token_encrypted="", meta_user_id="") if stored else connections.exclude(
        token_encrypted="")
    conversations = InquiryConversation.objects.filter(site__in=sites)
    conversations = conversations.filter(_personal_left()) if stored else conversations.exclude(display_name="")
    counts = {CONNECTIONS: connections.count(), CONVERSATIONS: conversations.count()}
    messages = channels = None
    if stored:
        messages = InquiryMessage.objects.filter(site__in=sites)
        channels = InquiryChannelSettings.objects.filter(site__in=sites).filter(
            ~Q(email_route_token="") | Q(webchat_enabled=True) | Q(email_enabled=True) | Q(paused_until__isnull=False)
        )
        # EmailMessage has no site column: find the records by the customers' addresses, before
        # the conversations are blanked. A recipient that is also a customer of another site loses
        # its inquiry_reply records too (errs on the side of deleting).
        addresses = list(
            conversations.exclude(contact_email="").values_list("contact_email", flat=True).distinct()
        )
        email_records = EmailMessage.objects.filter(category=EMAIL_CATEGORY, recipient__in=addresses)
        counts.update({MESSAGES: messages.count(), CHANNELS: channels.count(), EMAIL_RECORDS: email_records.count()})
    comment_rows = None
    if comment_tables_exist():
        comment_rows = InquiryComment.objects.filter(site__in=sites)
        found = comment_rows.count()
        if found:  # a site with no comments keeps the report's shape as it was
            counts[COMMENTS] = found
    optouts = InquirySmsOptOut.objects.filter(site__in=sites) if sms_tables_exist() else None
    if optouts is not None:
        found = optouts.count()
        if found:  # a site with no opt-outs keeps the report's shape as it was
            counts[SMS_OPTOUTS] = found
    bulk = StoreBulkBatch.objects.filter(site__in=sites) if store_bulk_tables_exist() else None
    if bulk is not None:
        found = bulk.count()
        if found:  # a site with no bulk batches keeps the report's shape as it was
            counts[STORE_BULK] = found
    broadcasts = InquiryBroadcast.objects.filter(site__in=sites) if broadcast_schema_exists() else None
    if broadcasts is not None:
        found = broadcasts.count()
        if found:  # a site with no broadcasts keeps the report's shape as it was
            counts[BROADCASTS] = found
    past = InquiryPastConnector.objects.filter(connection__site__in=sites) if past_connector_table_exists() else None
    if past is not None:
        found = past.count()
        if found:  # a site whose Page never changed hands keeps the report's shape as it was
            counts[PAST_CONNECTORS] = found
    if not any(counts.values()):
        return {}
    if not dry_run:
        if bulk is not None:
            bulk.delete()  # the recipients go with them
        if broadcasts is not None:
            broadcasts.delete()  # the recipients go with them
        # The rows of the sites' Pages, held from here: a deletion request (it takes a broadcast, then the
        # connection) and a takeover wait, so neither deadlocks with us nor leaves a past row behind.
        list(InquiryConnection.objects.select_for_update(no_key=True).filter(site__in=sites).order_by("pk")
             .values_list("pk", flat=True))
        if optouts is not None:
            optouts.delete()
            InquirySmsSettings.objects.filter(site__in=sites).update(enabled=False)
        if comment_rows is not None:
            # Posts before comments, as a new comment takes them (comments._store).
            list(InquiryPost.objects.select_for_update().filter(site__in=sites).order_by("pk")
                 .values_list("pk", flat=True))
            comment_media.forget(list(comment_rows.values_list("pk", flat=True)))
            comment_rows.delete()
            InquiryPost.objects.filter(site__in=sites).delete()
            InquiryCommentSettings.objects.filter(site__in=sites).update(feed_subscribed=False, page_id="")
        if past is not None:
            past.delete()
        connections.update(token_encrypted="", status=InquiryConnection.UNSET)
        if stored:
            # A Messenger Page leaves the site with its token (D5 frees it for another site).
            InquiryConnection.objects.filter(site__in=sites, provider="messenger").update(
                external_page_id="", label="", meta_user_id="",
            )
            profile.forget(conversations.filter(provider="messenger").values_list("pk", flat=True))
            messages.delete()
            email_records.delete()
            # The visitor's secret hash and the thread token go too, so nothing can continue a
            # conversation after the site's data is gone.
            conversations.update(
                status=InquiryConversation.CLOSED, unread=False, **{field: "" for field in PERSONAL},
            )
            channels.update(
                email_route_token="", webchat_enabled=False, email_enabled=False, paused_until=None,
            )
        else:
            conversations.update(display_name="")
    return counts
