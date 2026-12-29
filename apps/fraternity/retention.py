"""What leaves the fraternity tables: a rejected or unanswered claim after its time, a site's personal
data (account disposal and site erasure), one test member's rows, and the account export.

Every table of the app is named in PERSONAL_DATA; a test fails when one is missing, so a new table
cannot be added without deciding what happens to it."""
from datetime import timedelta

from django.conf import settings
from django.db.models import Q

from apps.common import private_files, retention
from apps.fraternity.models import (
    PENDING, REJECTED, FraternityAnnouncement, FraternityAudit, FraternityBatchChange, FraternityClaim,
    FraternityEvent, FraternityHeritageItem, FraternityPassword, FraternityProfile, FraternityRosterEntry,
    FraternityRsvp, FraternitySmsCampaign, FraternitySmsRecipient,
)
from apps.sites.models import Site

PROFILE_PERSONAL = ("first_name", "last_name", "city", "profession", "business", "link", "status_reason",
                    "share_contact", "sms_opt_in", "sms_opt_in_at")
FILES = "fraternity_heritage_files"
BLANK, DELETE, KEEP = "blank", "delete", "keep"

# What disposal and erasure do with each table, leaf to root (the order the rows are deleted in).
PERSONAL_DATA = {
    FraternitySmsRecipient: ("fraternity_sms_recipients", DELETE),
    FraternitySmsCampaign: ("fraternity_sms_campaigns", DELETE),
    FraternityRsvp: ("fraternity_rsvps", DELETE),
    FraternityEvent: ("fraternity_events", DELETE),
    FraternityAnnouncement: ("fraternity_announcements", DELETE),
    FraternityHeritageItem: ("fraternity_heritage", DELETE),
    FraternityClaim: ("fraternity_claims", DELETE),
    FraternityRosterEntry: ("fraternity_roster", DELETE),
    FraternityBatchChange: ("fraternity_batch_changes", DELETE),
    FraternityPassword: ("fraternity_passwords", DELETE),
    # The row stays, like its Member; the audit holds only ids, codes and counts.
    FraternityProfile: ("fraternity_profiles", BLANK),
    FraternityAudit: ("fraternity_audit", KEEP),
}


def blank_sites(sites, dry_run=False):
    """Delete or blank the personal data of these sites, as PERSONAL_DATA says, and delete the
    heritage files. Returns counts, only for tables with rows, so another template's site answers
    {}. No feature switch is read. A file that cannot be deleted raises StoreError. Call it inside a
    transaction."""
    counts = {}
    keys = [key for key in FraternityHeritageItem.objects.filter(site__in=sites)
            .exclude(file_key="").values_list("file_key", flat=True)]
    if keys:
        counts[FILES] = len(keys)
    for model, (name, action) in PERSONAL_DATA.items():
        if action == KEEP:
            continue
        rows = model.objects.filter(site__in=sites)
        count = rows.count()
        if not count:
            continue
        counts[name] = count
        if dry_run:
            continue
        if action == BLANK:
            rows.update(first_name="", last_name="", city="", profession="", business="", link="",
                        status_reason="", share_contact=False, sms_opt_in=False, sms_opt_in_at=None)
        else:
            if model is FraternityHeritageItem:
                for key in keys:
                    private_files.delete(key)
            rows.delete()
    return counts


def blank_fraternity_of(account, dry_run=False):
    return blank_sites(Site.objects.filter(account=account), dry_run)


def blanked(sites):
    """The field names a disposal or an erasure blanks, for its audit entry; {} without fraternity rows."""
    found = {}
    for model, (name, action) in PERSONAL_DATA.items():
        if action != KEEP and model.objects.filter(site__in=sites).exists():
            found[name] = list(PROFILE_PERSONAL) if action == BLANK else ["all rows deleted"]
    return found


def delete_member_rows(member):
    """One test member's fraternity rows, before the Member itself is deleted
    (apps/common/test_data_deletion.py). Returns counts, only for tables that had rows; a member of
    any other site has none.

    Their own claims go (by the approval the audit records, and by their email or mobile). A roster
    line is the organisation's list: it stays and is only unlinked."""
    profile = FraternityProfile.objects.filter(member=member).first()
    theirs = Q(email=member.email) | Q(mobile=member.mobile)
    if profile is not None:
        approved = FraternityAudit.objects.filter(
            site=profile.site_id, action="claim_approved", detail__member=profile.public_id)
        theirs |= Q(public_id__in=list(approved.values_list("target", flat=True)))
    claims = FraternityClaim.objects.filter(theirs, site=member.site_id)
    counts = {}

    def remove(name, rows):
        count = rows.count()
        if count:
            counts[name] = count
            rows.delete()

    remove("fraternity_claims", claims)
    if profile is None:
        return counts
    remove("fraternity_rsvps", FraternityRsvp.objects.filter(profile=profile))
    remove("fraternity_sms_recipients", FraternitySmsRecipient.objects.filter(profile=profile))
    remove("fraternity_batch_changes", FraternityBatchChange.objects.filter(profile=profile))
    remove("fraternity_audit", FraternityAudit.objects.filter(actor=profile))
    remove("fraternity_passwords", FraternityPassword.objects.filter(profile=profile))
    profile.delete()  # the roster link and "decided by" / "author" columns are cleared by the database rule
    counts["fraternity_profiles"] = 1
    return counts


def _value(value):
    return value.isoformat() if hasattr(value, "isoformat") else value


# The fields of each table in an account's export. Never a file key or a row number. The password
# table is deliberately absent, and so is a claim's waiting hash.
EXPORTED = {
    FraternityProfile: ("public_id", "first_name", "last_name", "batch", "role", "status", "status_reason",
                        "city", "profession", "business", "link", "share_contact", "sms_opt_in",
                        "sms_opt_in_at", "approved_at", "member__public_id"),
    FraternityRosterEntry: ("public_id", "first_name", "last_name", "batch", "email", "mobile",
                            "profile__public_id", "created_at"),
    FraternityClaim: ("public_id", "first_name", "last_name", "batch", "email", "mobile", "note",
                      "proved_channel", "proved_at", "state", "reason", "created_at", "decided_at"),
    FraternityBatchChange: ("public_id", "profile__public_id", "from_batch", "to_batch", "state",
                            "created_at", "decided_at"),
    FraternityAnnouncement: ("public_id", "title", "body", "state", "published_at", "created_at"),
    FraternityEvent: ("public_id", "title", "description", "starts_at", "ends_at", "location", "state"),
    FraternityRsvp: ("event__public_id", "profile__public_id", "answer", "updated_at"),
    FraternityHeritageItem: ("public_id", "kind", "title", "body", "content_type", "size", "position", "state"),
    FraternitySmsCampaign: ("public_id", "text", "audience", "batches", "mode", "state", "counts", "created_at"),
    FraternitySmsRecipient: ("campaign__public_id", "profile__public_id", "masked_number", "state", "reason"),
    FraternityAudit: ("public_id", "actor__public_id", "action", "target", "detail", "created_at"),
}


def export_fraternity_of(account):
    """The fraternity rows of the account's sites as plain values; only tables with rows. Reads only."""
    data = {}
    for model, fields in EXPORTED.items():
        rows = model.objects.filter(site__account=account).order_by("pk").values("site__public_id", *fields)
        found = [{key.replace("site__public_id", "site").replace("__public_id", ""): _value(value)
                  for key, value in row.items()} for row in rows]
        if found:
            data[PERSONAL_DATA[model][0]] = found
    return data


@retention.behind_switch
def old_fraternity_claims(now, dry_run):
    """Rejected claims, and claims nobody answered, FRATERNITY_CLAIM_RETENTION_DAYS after the answer
    or after they were last sent."""
    cutoff = now - timedelta(days=settings.FRATERNITY_CLAIM_RETENTION_DAYS)
    rows = FraternityClaim.objects.filter(
        Q(state=REJECTED, decided_at__lte=cutoff) | Q(state=PENDING, updated_at__lte=cutoff))
    return retention.remove(rows, dry_run)


retention.register("fraternity_claims", old_fraternity_claims)
