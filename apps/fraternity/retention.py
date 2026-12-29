"""What leaves the fraternity tables when a person's or a site's data goes."""
from apps.fraternity.models import (
    FraternityAudit, FraternityBatchChange, FraternityProfile, FraternityRsvp, FraternitySmsRecipient,
)


def delete_member_rows(member):
    """One test member's fraternity rows, before the Member itself is deleted
    (apps/common/test_data_deletion.py). Returns counts, only for tables that had rows; a member of
    any other site has none."""
    profile = FraternityProfile.objects.filter(member=member).first()
    if profile is None:
        return {}
    counts = {}
    for name, rows in (
        ("fraternity_rsvps", FraternityRsvp.objects.filter(profile=profile)),
        ("fraternity_sms_recipients", FraternitySmsRecipient.objects.filter(profile=profile)),
        ("fraternity_batch_changes", FraternityBatchChange.objects.filter(profile=profile)),
        ("fraternity_audit", FraternityAudit.objects.filter(actor=profile)),
    ):
        count = rows.count()
        if count:
            counts[name] = count
            rows.delete()
    profile.delete()  # the roster link and "decided by" / "author" columns are cleared by the database rule
    counts["fraternity_profiles"] = 1
    return counts
