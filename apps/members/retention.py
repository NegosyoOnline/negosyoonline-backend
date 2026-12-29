"""What account disposal and account export do to the members of an account's sites, and the
rule for old sessions.

Called by apps.accounts.retention. While MEMBERS_ENABLED is off every function here answers
empty and reads no member table.
"""
from django.db.models import Q

from apps.common import private_files, retention
from apps.common.disposal import disposed_address
from apps.members import services
from apps.members.models import (
    Member, MemberAddressEvent, MemberContactAudit, MemberOtpChallenge, MemberSession,
)
from apps.sites.models import Site

MEMBERS, SESSIONS = "members", "member_sessions"
CHALLENGES, AUDITS = "member_otp_challenges", "member_contact_audits"
MEMBER_PERSONAL = ("full_name", "mobile", "email", "delivery_address", "referral_username",
                   "gender", "birth_date", "alt_email", "avatar_key")
ADDRESS_EVENTS = "member_address_events"
ADDRESS_EVENT_PERSONAL = ("old", "new", "ip_advisory")  # the rows stay; these three are blanked


def _iso(moment):
    return moment.isoformat() if moment else None


def _placeholder_mobile(member):
    """A mobile that passes the table's check and that no handset can have."""
    return f"+63900{member.pk % 10_000_000:07d}"


def blanked():
    """The field names a disposal blanks, for its audit entry."""
    if not services.enabled():
        return {}
    return {
        MEMBERS: list(MEMBER_PERSONAL), SESSIONS: ["all rows deleted"], CHALLENGES: ["all rows deleted"],
        ADDRESS_EVENTS: list(ADDRESS_EVENT_PERSONAL),
    }


SMS_CONVERSATIONS = "inquiry_sms_conversations"


def _sms_conversations(member):
    """The store's text conversation with this member (SMS-OWNER), or None while the inquiries text
    tables are not there yet. The member is found by store and mobile."""
    from apps.inquiries.models import InquiryConversation
    from apps.inquiries.switch import sms_tables_exist, stored_tables_exist
    if not (sms_tables_exist() and stored_tables_exist()):
        return None
    return InquiryConversation.objects.filter(
        site=member.site, provider=InquiryConversation.SMS, contact_mobile=member.mobile,
    )


def _delete_sms_conversations(rows):
    """Delete the conversations with their messages and reply audit rows (PROTECT: audit rows first).
    The store's opt-out of the number is kept, so a removed member who said STOP is still not texted."""
    from apps.inquiries.models import InquiryConversation, InquiryReply
    ids = list(rows.values_list("pk", flat=True))
    InquiryReply.objects.filter(conversation_id__in=ids).delete()
    InquiryConversation.objects.filter(pk__in=ids).delete()


def blank_members_of(account, dry_run=False):
    """Delete every session and every sign-in code row of the members of the account's sites and
    blank each member's name, mobile, email and delivery address. The rows stay: an order will
    point at its member, and the contact audit, recovery checks and holds keep only masked values.
    Returns the counts; a dry run only counts. Call it inside a transaction."""
    return blank_members(Site.objects.filter(account=account), dry_run)


def _cut_referrals(member):
    """Nothing keeps pointing at an erased member's referral link (z8uq9mnumq): the visits that came by it,
    the orders that took it and the members it brought, which keep their own rows."""
    from apps.pack.models import PackOrder, PackVisit

    PackVisit.objects.filter(referrer=member).update(referrer=None)
    PackOrder.objects.filter(referred_by=member).update(referred_by=None)
    Member.objects.filter(referred_by=member).update(referred_by=None)


def blank_members(sites, dry_run=False, *, ignore_switch=False, only_member=None):
    """The same for the members of the sites in `sites`. `ignore_switch` reads the tables
    whatever MEMBERS_ENABLED says (the site erasure, plan D13); the default is unchanged.
    `only_member` limits it to that one Member (the test-member removal, ClickUp z8uq9mewx1)."""
    if not ignore_switch and not services.enabled():
        return {}
    members = Member.objects.filter(site__in=sites)
    sessions = MemberSession.objects.filter(member__site__in=sites)
    challenges = MemberOtpChallenge.objects.filter(site__in=sites)
    events = MemberAddressEvent.objects.filter(site__in=sites)
    if only_member is not None:
        members = members.filter(pk=only_member.pk)
        sessions = sessions.filter(member=only_member)
        challenges = challenges.filter(member=only_member)
        events = events.filter(member=only_member)
    counts = {MEMBERS: members.count(), SESSIONS: sessions.count(), CHALLENGES: challenges.count(),
              ADDRESS_EVENTS: events.count()}
    texts = _sms_conversations(only_member) if only_member is not None else None
    if texts is not None and texts.exists():  # a key only when there is something (the report keeps its shape)
        counts[SMS_CONVERSATIONS] = texts.count()
    if not dry_run:
        # Members first (lock order: member, challenges, sessions, holds): a code check holds its member and then
        # the code row. NO KEY, so a resend that holds a code row can still insert its new one for this member.
        list(members.select_for_update(no_key=True).order_by("pk").values_list("pk", flat=True))
        # Locked in their own statement: it waits out a resend, and the delete below, a new statement, then sees the
        # row that resend inserted. One DELETE would keep the view from before its wait and leave that row.
        list(challenges.select_for_update().order_by("pk").values_list("pk", flat=True))
        if texts is not None:
            _delete_sms_conversations(texts)  # before the mobile is blanked: it is how they are found
        for member in list(members.exclude(avatar_key="")):  # the member's picture is personal data
            private_files.discard(member.avatar_key)
        challenges.delete()
        sessions.delete()
        # The edit history holds the old and new address and the IP: blanked in the same
        # transaction as the member. A queryset update is the one write these append-only rows take.
        events.update(old={}, new={}, ip_advisory="")
        # The full lock the new mobile and email need. Safe to raise here: these code rows are deleted, so a resend
        # that meets one waits before it asks for the member, and a resend that meets none never waits for us.
        for member in list(members.select_for_update()):
            Member.objects.filter(pk=member.pk).update(
                full_name="", delivery_address={}, email=disposed_address(f"member-{member.pk}"),
                mobile=_placeholder_mobile(member), mobile_state="pending", mobile_verified_at=None,
                email_state="pending", email_verified_at=None, referral_username="", referred_by=None,
                gender="", birth_date=None, alt_email="", alt_email_verified_at=None, avatar_key="",
            )
            _cut_referrals(member)
    return counts


def export_members_of(account):
    """The members of the account's sites as plain values: their contacts and dates, never a
    token hash, an address of a session or a row number. Reads only."""
    if not services.enabled():
        return {}
    public_ids = dict(Site.objects.filter(account=account).values_list("pk", "public_id"))
    rows = Member.objects.filter(site__account=account).order_by("pk")
    sessions = MemberSession.objects.filter(member__site__account=account).select_related("member")
    audits = MemberContactAudit.objects.filter(site__account=account).select_related("member")
    events = MemberAddressEvent.objects.filter(site__account=account).select_related("member")
    return {
        MEMBERS: [
            {
                "site": public_ids[row.site_id],
                "id": row.public_id,
                "full_name": row.full_name,
                "mobile": row.mobile,
                "mobile_verified_at": _iso(row.mobile_verified_at),
                "email": row.email,
                "email_verified_at": _iso(row.email_verified_at),
                "delivery_address": row.delivery_address,
                "referral_username": row.referral_username,
                "gender": row.gender,
                "birth_date": row.birth_date.isoformat() if row.birth_date else None,
                "alt_email": row.alt_email,
                "source": row.source,
                "created_at": _iso(row.created_at),
            }
            for row in rows
        ],
        AUDITS: [
            {
                "member": row.member.public_id,
                "kind": row.kind,
                "field": row.field,
                "old": row.old_masked,
                "new": row.new_masked,
                "created_at": _iso(row.created_at),
            }
            for row in audits.order_by("pk")
        ],
        ADDRESS_EVENTS: [
            {
                "member": row.member.public_id,
                "old": row.old,
                "new": row.new,
                "created_at": _iso(row.created_at),
            }
            for row in events.order_by("pk")
        ],
        SESSIONS: [
            {
                "member": row.member.public_id,
                "created_at": _iso(row.created_at),
                "expires_at": _iso(row.expires_at),
                "revoked_at": _iso(row.revoked_at),
                "revoke_reason": row.revoke_reason,
            }
            for row in sessions.order_by("pk")
        ],
    }


@retention.behind_switch
def expired_member_sessions(now, dry_run):
    """Member sessions, 30 days after they expired or were revoked."""
    if not services.enabled():
        return 0
    cutoff = now - retention.CREDENTIAL_GRACE
    rows = MemberSession.objects.filter(Q(expires_at__lte=cutoff) | Q(revoked_at__lte=cutoff))
    return retention.remove(rows, dry_run)


@retention.behind_switch
def expired_member_challenges(now, dry_run):
    """Sign-in code rows (they hold the contact a code was sent to), 30 days after they expired."""
    if not services.enabled():
        return 0
    rows = MemberOtpChallenge.objects.filter(expires_at__lte=now - retention.CREDENTIAL_GRACE)
    return retention.remove(rows, dry_run)


retention.register("expired_member_sessions", expired_member_sessions)
retention.register("expired_member_challenges", expired_member_challenges)
