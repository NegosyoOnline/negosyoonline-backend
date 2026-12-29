"""Shared pieces of the staging test-order deletion commands (`pack_delete_test_order`, ClickUp
z8uq9mfztm, and `shop_delete_test_order`, z8uq9mfzzn): the environment gate, the one sanctioned
bypass of the append-only guards, and the member-side cleanup. Used by management commands only."""
from django.conf import settings
from django.db.models import Q

from apps.common import private_files
from apps.fraternity import retention as fraternity_retention
from apps.members.models import (
    DistributorInvite, Member, MemberAddressEvent, MemberContactAudit, MemberLegalAcceptance, MemberNotification,
    MemberOtpChallenge, MemberRecoveryCheck, MemberSecurityHold, MemberSession,
)
from apps.pack.models import PackBuyerNotice, PackOrder, SanteRegistration
from apps.shop.models import ShopOrder, ShopRecipient
from apps.training.models import LessonProgress


def environment_allows():
    """True on a local run (DEBUG) or on the environment named "staging" (settings.APP_ENVIRONMENT).
    Unknown or "production" refuses."""
    name = (getattr(settings, "APP_ENVIRONMENT", "") or "").strip().lower()
    if name == "production":
        return False
    return bool(settings.DEBUG) or name == "staging"


def gone(queryset):
    """Delete the rows of a queryset through the plain base manager and report how many. The
    append-only models refuse this through `objects`; the deletion commands are the only callers
    allowed (the one named bypass)."""
    model = queryset.model
    scoped = model._base_manager.filter(pk__in=queryset.values("pk"))
    count = scoped.count()
    scoped.delete()
    return count


def member_in_use(member):
    """True when a Pack order, a registration or a shop order (buyer or credited) still uses the
    member. Call it after the named orders are gone."""
    return (
        PackOrder.objects.filter(member=member).exists()
        or SanteRegistration.objects.filter(member=member).exists()
        or ShopOrder.objects.filter(Q(member=member) | Q(credited_member=member)).exists()
    )


def _distributor_sms_rows(member):
    """A distributor's own SMS Marketing rows (DISTRIBUTOR-SMS), leaf to root: replies, conversations (their
    messages go with them), batches (their recipients go with them), contacts and groups. A site-wide STOP
    stays: it only loses its link to the message. Then their own send records and their own phone (DIST-OWN-PHONE)."""
    from apps.inbox.models import Contact, ContactGroup
    from apps.inquiries.models import InquiryConversation, InquiryReply, SmsQuickReply
    from apps.notifications.models import SmsDevice, SmsMessage, StoreBulkBatch

    by_member = {"member": member}
    return {
        "distributor_inquiry_replies": gone(InquiryReply.objects.filter(**by_member)),
        "distributor_conversations": gone(InquiryConversation.objects.filter(**by_member)),
        "distributor_quick_replies": gone(SmsQuickReply.objects.filter(**by_member)),  # z8uq9mtbu8
        "distributor_bulk_batches": gone(StoreBulkBatch.objects.filter(**by_member)),
        "distributor_contacts": gone(Contact.objects.filter(**by_member)),
        "distributor_contact_groups": gone(ContactGroup.objects.filter(**by_member)),
        # DIST-OWN-PHONE: the distributor's own send records (their texts' rows hold the phone, PROTECT), then
        # their own phone(s). Only rows of this member: never the store's, the platform's or another's.
        "distributor_sms_records": gone(SmsMessage.objects.filter(member_ref=member.pk)),
        "distributor_phones": gone(SmsDevice.objects.filter(**by_member)),
    }


def delete_member(member):
    """The member's own rows, leaf to root, then the member. Returns the counts per table."""
    by_member = {"member": member}
    audits = MemberContactAudit.objects.filter(**by_member)
    counts = {}
    from apps.inbox import auto_groups  # AUTO-GROUPS (z8uq9mn888): the store contact leaves the linked groups, and stays

    auto_groups.member_left(member)
    counts.update(fraternity_retention.delete_member_rows(member))
    # A claimed distributor invite points at the member (PROTECT). Release it back to unclaimed, so the
    # pre-loaded row survives (unclaimed rows are never deleted) and the member can go.
    counts["distributor_invites_released"] = DistributorInvite.objects.filter(claimed_member=member).update(
        claimed_member=None, claimed_at=None,
    )
    counts.update(_distributor_sms_rows(member))
    private_files.discard(member.avatar_key)  # the member's picture (Account settings, z8uq9mpgyw)
    for name, queryset in [
        ("member_security_holds", MemberSecurityHold.objects.filter(Q(member=member) | Q(audit__in=audits))),
        ("member_contact_audits", audits),
        ("member_recovery_checks", MemberRecoveryCheck.objects.filter(**by_member)),
        ("member_sessions", MemberSession.objects.filter(**by_member)),
        ("member_otp_challenges", MemberOtpChallenge.objects.filter(**by_member)),
        ("member_notifications", MemberNotification.objects.filter(**by_member)),
        ("member_address_events", MemberAddressEvent.objects.filter(**by_member)),
        ("member_legal_acceptances", MemberLegalAcceptance.objects.filter(**by_member)),
        ("pack_buyer_notices", PackBuyerNotice.objects.filter(**by_member)),
        ("lesson_progress", LessonProgress.objects.filter(**by_member)),
        ("shop_recipients", ShopRecipient.objects.filter(**by_member)),
    ]:
        counts[name] = gone(queryset)
    gone(Member.objects.filter(pk=member.pk))
    return counts
