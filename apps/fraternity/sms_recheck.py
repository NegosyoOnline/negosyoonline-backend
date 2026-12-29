"""The fraternity's check before each bulk text (apps/inquiries/store_bulk.register_recheck). The
person rule and its reasons are the ones the campaign selection uses (sms_campaigns).

Nothing here creates a batch: live sending is not built (sms_campaigns.CAN_LIVE)."""
from apps.fraternity import sms_campaigns
from apps.fraternity.models import FraternityProfile
from apps.inquiries import sms_inbox, store_bulk
from apps.notifications import sms
from apps.sites import templates

NO_OWN_PHONE = "no_own_phone"


def refusal(batch, recipient):
    """Why this text must not go, or "". It goes only from the fraternity's own phone, so the shared
    platform phone or a Santé phone never carries it, and only to a member who may still get it."""
    phone = sms.bulk_phone(batch.site)
    if phone is None or phone.site_id != batch.site_id:
        return NO_OWN_PHONE
    profile = FraternityProfile.objects.filter(
        site=batch.site, member__site=batch.site, member_id=recipient.member_ref,
    ).select_related("member").first()
    if profile is None:
        return "member_removed"
    if profile.member.mobile != recipient.mobile:
        return "number_changed"
    stopped = {recipient.mobile} if sms_inbox.opted_out(batch.site, recipient.mobile) else set()
    return sms_campaigns._reason(profile, stopped, set())


def register():
    store_bulk.register_recheck(templates.FRATERNITY, refusal)
