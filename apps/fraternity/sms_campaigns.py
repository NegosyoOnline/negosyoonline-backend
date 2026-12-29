"""Fraternity SMS campaigns, in TEST MODE ONLY.

Nothing here calls the sending code or creates an SmsMessage or a StoreBulkBatch, whatever
FRATERNITY_SMS_LIVE_ENABLED says: the live hand-off is not built. The text rule, the STOP list and
the phone rule are the ones bulk SMS uses."""
from django.db import IntegrityError, transaction

from apps.common.errors import ApiError
from apps.common.masking import mask_mobile
from apps.common.phones import is_ph_mobile
from apps.fraternity import audit
from apps.fraternity.models import (
    ACTIVE, AUDIENCE_BATCHES, FIRST_BATCH, LAST_BATCH, MODE_TEST, FraternityProfile, FraternitySmsCampaign,
    FraternitySmsRecipient,
)
from apps.inquiries.models import InquirySmsOptOut
from apps.members.models import VERIFIED
from apps.notifications.sms import text_problem

TEST_NOT_SENT = "test_not_sent"
# The order matters: a person is counted once, under the first reason that applies.
LEFT_OUT = ("suspended", "not_opted_in", "no_confirmed_mobile", "not_philippine", "opted_out", "duplicate")
CAN_LIVE = False
CANNOT_LIVE_REASON = "Live sending is not available yet. Messages are recorded as a test and nothing is sent."


def _invalid(field, message):
    return ApiError("invalid_request", "Some values are missing or invalid.", fields={field: [message]})


def clean_text(text):
    text = (text or "").strip()
    if not text:
        raise _invalid("text", "Write a text first.")
    problem = text_problem(text)
    if problem:
        raise _invalid("text", problem)
    return text


def clean_batches(audience, batches):
    """The sorted batch numbers for "batches"; an empty list for "all"."""
    if audience != AUDIENCE_BATCHES:
        if batches:
            raise _invalid("batches", "Leave the batches out when sending to all.")
        return []
    if not batches:
        raise _invalid("batches", "Choose at least one batch.")
    if not all(FIRST_BATCH <= batch <= LAST_BATCH for batch in batches):
        raise _invalid("batches", f"A batch is a number from {FIRST_BATCH} to {LAST_BATCH}.")
    return sorted(set(batches))


def _reason(profile, stopped, numbers):
    member = profile.member
    if profile.status != ACTIVE or member.deactivated_at is not None:
        return "suspended"
    if not profile.sms_opt_in:
        return "not_opted_in"
    if not member.mobile or member.mobile_state != VERIFIED:
        return "no_confirmed_mobile"
    if not is_ph_mobile(member.mobile):
        return "not_philippine"
    if member.mobile in stopped:
        return "opted_out"
    if member.mobile in numbers:
        return "duplicate"
    return ""


def split(profiles, stopped):
    """(the profiles that would get the text, {reason: how many are left out})."""
    chosen, numbers, left_out = [], set(), dict.fromkeys(LEFT_OUT, 0)
    for profile in profiles:
        reason = _reason(profile, stopped, numbers)
        if reason:
            left_out[reason] += 1
        else:
            chosen.append(profile)
            numbers.add(profile.member.mobile)
    return chosen, left_out


def select(site, audience, batches):
    profiles = FraternityProfile.objects.filter(site=site).select_related("member").order_by("pk")
    if audience == AUDIENCE_BATCHES:
        profiles = profiles.filter(batch__in=batches)
    stopped = set(InquirySmsOptOut.objects.filter(site=site).values_list("mobile", flat=True))
    return split(profiles, stopped)


def campaign_out(campaign):
    return {
        "id": campaign.public_id,
        "text": campaign.text,
        "audience": campaign.audience,
        "batches": campaign.batches,
        "mode": campaign.mode,
        "state": campaign.state,
        "counts": campaign.counts,
        "author_name": campaign.author.full_name if campaign.author_id else "",
        "created_at": campaign.created_at.isoformat(),
    }


def recipient_out(recipient):
    return {
        "name": recipient.profile.full_name,
        "number": recipient.masked_number,
        "state": recipient.state,
        "reason": recipient.reason,
    }


def _first(site, request_id):
    return FraternitySmsCampaign.objects.filter(site=site, request_id=request_id).select_related("author").first()


def send_test(site, actor, *, request_id, text, audience, batches, expected_count):
    """Record a test campaign. The same request_id answers the campaign it made the first time."""
    existing = _first(site, request_id)
    if existing is not None:
        return existing
    try:
        with transaction.atomic():
            chosen, left_out = select(site, audience, batches)
            if len(chosen) != expected_count:
                raise ApiError(
                    "count_changed", "The number of recipients changed. Check the preview again.", status=409)
            if not chosen:
                raise ApiError("no_recipients", "There is nobody to send this to.", status=409)
            campaign = FraternitySmsCampaign.objects.create(
                site=site, author=actor, text=text, audience=audience, batches=batches, mode=MODE_TEST,
                state=TEST_NOT_SENT, counts={TEST_NOT_SENT: len(chosen), **left_out}, request_id=request_id)
            FraternitySmsRecipient.objects.bulk_create([
                FraternitySmsRecipient(
                    site=site, campaign=campaign, profile=profile, masked_number=mask_mobile(profile.member.mobile),
                    state=TEST_NOT_SENT)
                for profile in chosen])
            audit.note(site, actor, "sms_test_recorded", campaign.public_id, recipients=len(chosen))
    except IntegrityError:
        # The same request arrived twice at once and the other one was first.
        existing = _first(site, request_id)
        if existing is None:
            raise
        return existing
    return campaign
