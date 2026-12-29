"""What happens to the fraternity tables: claim retention, site erasure, account disposal and export,
and the removal of a test member. A new table has to be named in all of them."""
import json
from datetime import timedelta
from unittest import mock

from django.apps import apps
from django.db import transaction
from django.test import override_settings
from django.utils import timezone

from apps.accounts import retention as account_retention
from apps.common import private_files, retention, test_data_deletion
from apps.fraternity import retention as fraternity_retention
from apps.fraternity.models import (
    FraternityAnnouncement, FraternityAudit, FraternityBatchChange, FraternityClaim, FraternityEvent,
    FraternityHeritageItem, FraternityPassword, FraternityProfile, FraternityRosterEntry, FraternityRsvp,
    FraternitySmsCampaign, FraternitySmsRecipient,
)
from apps.lifecycle import dry_run
from apps.lifecycle.tests.run_base import NOW, RunTestCase
from apps.members.models import Member
from apps.operators.models import OperatorAuditEntry
from apps.payments.tests.base import PNG, stored_files

from .helpers import RouteTestCase

PLANTED = "Zuleika-Planted"
HASH = "md5$planted$0123456789abcdef"


class DataCase(RouteTestCase):
    def claim(self, site, **values):
        values = {"first_name": PLANTED, "last_name": PLANTED, "batch": 1, "email": "planted@example.test",
                  "mobile": "+639000000077", "note": PLANTED, "proved_channel": "email",
                  "proved_at": timezone.now(), **values}
        return FraternityClaim.objects.create(site=site, **values)

    def fill(self, site):
        """A row with a personal value on every table of the app."""
        member = self.person(site, first=PLANTED, last=PLANTED, city=PLANTED, profession=PLANTED,
                             business=PLANTED, link=f"https://{PLANTED}.test", status_reason=PLANTED,
                             share_contact=True, sms_opt_in=True)
        self.give_password(member)
        FraternityRosterEntry.objects.create(site=site, first_name=PLANTED, last_name=PLANTED, batch=1)
        self.claim(site, password=HASH)
        FraternityBatchChange.objects.create(site=site, profile=member, from_batch=5, to_batch=6)
        FraternityAnnouncement.objects.create(site=site, title=PLANTED, body=PLANTED, author=member)
        event = FraternityEvent.objects.create(site=site, title=PLANTED, starts_at=timezone.now())
        FraternityRsvp.objects.create(site=site, event=event, profile=member, answer="going")
        key = private_files.save("fraternity-heritage", PNG, "image/png")
        FraternityHeritageItem.objects.create(site=site, kind="photo", title=PLANTED, file_key=key)
        campaign = FraternitySmsCampaign.objects.create(
            site=site, author=member, text=PLANTED, audience="all", state="done", request_id=f"r{member.pk}")
        FraternitySmsRecipient.objects.create(
            site=site, campaign=campaign, profile=member, masked_number="0900***77", state="test_not_sent")
        FraternityAudit.objects.create(site=site, actor=member, action="x", target=member.public_id)
        return member, key

    def rows(self, site):
        return {model: list(model.objects.filter(site=site).values()) for model in fraternity_retention.PERSONAL_DATA}


class EveryTableTests(DataCase):
    def test_every_table_of_the_app_is_wired(self):
        models = set(apps.get_app_config("fraternity").get_models())
        self.assertEqual(set(fraternity_retention.PERSONAL_DATA), models)
        # The password table is the one exception: a hash is a secret, not the account's data to take away.
        self.assertEqual(set(fraternity_retention.EXPORTED), models - {FraternityPassword})
        for fields in fraternity_retention.EXPORTED.values():
            self.assertFalse([field for field in fields if "password" in field], fields)

    def test_the_fill_reaches_every_table(self):
        self.fill(self.site)
        for model, rows in self.rows(self.site).items():
            self.assertTrue(rows, model.__name__)


class ErasureTests(DataCase):
    def test_a_site_is_erased_and_the_other_site_is_untouched(self):
        _, key = self.fill(self.site)
        self.fill(self.other_site)
        other = self.rows(self.other_site)
        sites = type(self.site).objects.filter(pk=self.site.pk)
        dry = fraternity_retention.blank_sites(sites, dry_run=True)
        self.assertEqual(len(stored_files(self.store)), 2)
        self.assertEqual(set(dry), {name for name, action in fraternity_retention.PERSONAL_DATA.values()
                                    if action != "keep"} | {fraternity_retention.FILES})
        with transaction.atomic():
            self.assertEqual(fraternity_retention.blank_sites(sites), dry)
        self.assertNotIn(key, stored_files(self.store))
        self.assertEqual(len(stored_files(self.store)), 1)
        for model, rows in self.rows(self.site).items():
            self.assertNotIn(PLANTED, json.dumps(rows, default=str), model.__name__)
        self.assertFalse(FraternityPassword.objects.filter(site=self.site).exists())
        self.assertFalse(FraternityClaim.objects.filter(site=self.site).exclude(password="").exists())
        self.assertTrue(FraternityPassword.objects.filter(site=self.other_site).exists())
        profile = FraternityProfile.objects.get(site=self.site)
        self.assertEqual((profile.share_contact, profile.sms_opt_in, profile.sms_opt_in_at), (False, False, None))
        self.assertEqual(self.rows(self.other_site), other)

    def test_a_file_that_cannot_be_deleted_undoes_the_erasure(self):
        _, key = self.fill(self.site)
        before = self.rows(self.site)
        sites = type(self.site).objects.filter(pk=self.site.pk)
        with mock.patch.object(private_files, "delete", side_effect=private_files.StoreError("down")):
            with self.assertRaises(private_files.StoreError), transaction.atomic():
                fraternity_retention.blank_sites(sites)
        self.assertEqual(self.rows(self.site), before)
        self.assertIn(key, stored_files(self.store))

    def test_the_erasure_plan_and_audit_names_include_the_fraternity(self):
        self.fill(self.site)
        counts, files = dry_run.planned_counts(self.site)
        self.assertEqual((counts["fraternity_claims"], counts[fraternity_retention.FILES]), (1, 1))
        self.assertGreaterEqual(files, 1)
        self.assertIn("first_name", fraternity_retention.blanked([self.site])["fraternity_profiles"])

    def test_a_site_with_no_fraternity_rows_adds_nothing(self):
        self.assertEqual(fraternity_retention.blank_sites([self.site], dry_run=True), {})
        self.assertEqual(fraternity_retention.blanked([self.site]), {})


@override_settings(RETENTION_ENABLED=True, FRATERNITY_ENABLED=False)
class DisposalAndExportTests(DataCase):
    def test_export_then_disposal(self):
        _, key = self.fill(self.site)
        self.fill(self.other_site)
        other = self.rows(self.other_site)
        data = account_retention.export_account_data(self.site.account, actor=None, request_ref="DSR-1")
        for model, (name, _) in fraternity_retention.PERSONAL_DATA.items():
            if model is FraternityPassword:
                self.assertNotIn(name, data)
            else:
                self.assertTrue(data[name], name)
        text = json.dumps(data, default=str)
        self.assertNotIn(key, text)
        for secret in (HASH, *FraternityPassword.objects.values_list("password", flat=True)):
            self.assertNotIn(secret, text)
        self.assertNotIn(self.other_site.public_id, text)
        counts = account_retention.dispose_account(self.site.account, now=timezone.now(), rule="request")
        self.assertEqual(counts["fraternity_claims"], 1)
        for model, rows in self.rows(self.site).items():
            self.assertNotIn(PLANTED, json.dumps(rows, default=str), model.__name__)
        self.assertNotIn(key, stored_files(self.store))
        self.assertFalse(FraternityPassword.objects.filter(site=self.site).exists())
        self.assertFalse(FraternityClaim.objects.filter(site=self.site).exclude(password="").exists())
        self.assertEqual(self.rows(self.other_site), other)


class TestMemberRemovalTests(DataCase):
    def test_their_rows_and_claims_go_and_the_roster_line_stays_unlinked(self):
        admin = self.admin()
        member = self.give_password(self.person(email="gone@example.test"))
        entry = FraternityRosterEntry.objects.create(
            site=self.site, first_name="A", last_name="B", batch=1, email="gone@example.test", profile=member)
        # An old claim under another address, known to be theirs from the approval in the audit.
        old = self.claim(self.site, email="before@example.test", state="approved")
        FraternityAudit.objects.create(site=self.site, actor=admin, action="claim_approved", target=old.public_id,
                                       detail={"member": member.public_id, "roster": entry.public_id})
        self.claim(self.site, email="gone@example.test", mobile="+639000000078", password=HASH)
        keep = self.claim(self.site, email="someone@example.test", mobile="+639000000079")
        rival = self.claim(self.other_site, email="gone@example.test")
        FraternityAnnouncement.objects.create(site=self.site, title="t", body="b", author=member)
        row = Member.objects.get(pk=member.member_id)
        with transaction.atomic():
            counts = test_data_deletion.delete_member(row)
        self.assertEqual((counts["fraternity_claims"], counts["fraternity_profiles"], counts["fraternity_passwords"]),
                         (2, 1, 1))
        self.assertFalse(FraternityPassword.objects.exists())
        self.assertFalse(FraternityClaim.objects.exclude(password="").exists())
        self.assertEqual(set(FraternityClaim.objects.values_list("pk", flat=True)), {keep.pk, rival.pk})
        entry.refresh_from_db()
        self.assertIsNone(entry.profile_id)
        self.assertFalse(Member.objects.filter(pk=row.pk).exists())

    def test_every_table_pointing_at_a_profile_is_handled(self):
        member, _ = self.fill(self.site)
        with transaction.atomic():
            test_data_deletion.delete_member(Member.objects.get(pk=member.member_id))
        self.assertFalse(FraternityProfile.objects.exists())


class ClaimRetentionTests(DataCase):
    def test_only_rejected_and_unanswered_claims_past_their_time_go(self):
        now = timezone.now()
        old, recent = now - timedelta(days=181), now - timedelta(days=179)

        def claim(n, state, when, decided=None):
            row = self.claim(self.site, email=f"c{n}@example.test", state=state, decided_at=decided)
            FraternityClaim.objects.filter(pk=row.pk).update(updated_at=when)
            return row.pk

        claim(1, "rejected", old, old)
        claim(2, "pending", old)
        kept = {claim(3, "rejected", old, recent), claim(4, "pending", recent), claim(5, "approved", old, old)}
        with override_settings(RETENTION_ENABLED=False):
            retention.run_all(now=now, only=["fraternity_claims"])
        self.assertEqual(FraternityClaim.objects.count(), 5)
        with override_settings(RETENTION_ENABLED=True):
            report = retention.run_all(now=now, only=["fraternity_claims"])
        self.assertEqual(report.counts, {"fraternity_claims": 2})
        self.assertEqual(set(FraternityClaim.objects.values_list("pk", flat=True)), kept)


class ErasureRunTests(RunTestCase):
    """The approved run itself (apps/lifecycle) on an ended site that holds fraternity rows."""

    def test_the_run_erases_the_fraternity_rows_and_names_them_in_the_audit(self):
        claim = FraternityClaim.objects.create(
            site=self.site, first_name=PLANTED, last_name="B", batch=1, email="p@example.test",
            mobile="+639000000077", proved_channel="email", proved_at=NOW)
        result = self.run_batch(self.approved())
        self.assertEqual(result["erased"], 1)
        self.assertFalse(FraternityClaim.objects.filter(pk=claim.pk).exists())
        entry = OperatorAuditEntry.objects.get(action="site_data_erased")
        self.assertEqual(entry.detail["counts"]["fraternity_claims"], 1)
        self.assertEqual(entry.detail["blanked"]["fraternity_claims"], ["all rows deleted"])
