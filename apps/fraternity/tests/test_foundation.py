"""The hidden template, the database rules and the two operator commands."""
import os
from io import StringIO
from unittest import mock

from django.contrib.auth.hashers import check_password
from django.core.management import CommandError, call_command
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.common.errors import ApiError
from apps.fraternity.models import (
    FraternityBatchChange, FraternityClaim, FraternityPassword, FraternityProfile, FraternityRosterEntry,
)
from apps.members.models import Member
from apps.sites import services as sites
from apps.sites import templates
from apps.sites.models import Site
from apps.sites.tests.base import make_account

from .base import PASSWORD, FraternityTestCase


class TemplateTests(TestCase):
    def test_the_fraternity_template_is_known_and_not_offered(self):
        self.assertIn("fraternity", templates.TEMPLATES)
        self.assertEqual([t["id"] for t in templates.offered()], ["sante"])

    def test_self_service_cannot_create_a_fraternity_site(self):
        with self.assertRaises(ApiError) as refused:
            sites.create_first_site(
                make_account(), template="fraternity", subdomain="broadsword", display_name="Broadsword Clan")
        self.assertEqual(refused.exception.code, "invalid_template")
        self.assertFalse(Site.objects.exists())


class ConstraintTests(FraternityTestCase):
    def refused(self, create):
        with self.assertRaises(IntegrityError), transaction.atomic():
            create()

    def test_batch_is_1_to_35_in_the_database(self):
        profile = self.person(batch=1)
        for batch in (0, 36):
            self.refused(lambda: FraternityProfile.objects.filter(pk=profile.pk).update(batch=batch))
            self.refused(lambda: FraternityRosterEntry.objects.create(
                site=self.site, first_name="A", last_name="B", batch=batch))
            self.refused(lambda: FraternityClaim.objects.create(
                site=self.site, first_name="A", last_name="B", batch=batch, email="a@example.test",
                mobile="+639000000001", proved_channel="email", proved_at=timezone.now()))
            self.refused(lambda: FraternityBatchChange.objects.create(
                site=self.site, profile=profile, from_batch=1, to_batch=batch))
        FraternityProfile.objects.filter(pk=profile.pk).update(batch=35)

    def test_one_pending_claim_per_email_and_one_pending_batch_change(self):
        values = dict(site=self.site, first_name="A", last_name="B", batch=2, email="a@example.test",
                      mobile="+639000000001", proved_channel="email", proved_at=timezone.now())
        FraternityClaim.objects.create(**values)
        self.refused(lambda: FraternityClaim.objects.create(**values))
        FraternityClaim.objects.create(**{**values, "site": self.other_site})
        profile = self.person()
        FraternityBatchChange.objects.create(site=self.site, profile=profile, from_batch=1, to_batch=2)
        self.refused(lambda: FraternityBatchChange.objects.create(
            site=self.site, profile=profile, from_batch=1, to_batch=3))

    def test_only_a_pending_claim_may_hold_a_password_hash(self):
        values = dict(site=self.site, first_name="A", last_name="B", batch=1, mobile="+639000000001",
                      proved_channel="email", proved_at=timezone.now(), password="md5$x$y")
        FraternityClaim.objects.create(email="a@example.test", state="pending", **values)
        for state in ("approved", "rejected"):
            with self.assertRaises(IntegrityError), transaction.atomic():
                FraternityClaim.objects.create(email=f"{state}@example.test", state=state, **values)

    def test_roster_contacts_are_unique_per_site_when_given(self):
        def entry(site, **contact):
            return FraternityRosterEntry.objects.create(
                site=site, first_name="A", last_name="B", batch=2, **contact)

        entry(self.site)
        entry(self.site)  # blank contacts never clash
        entry(self.site, email="a@example.test")
        entry(self.other_site, email="a@example.test")
        self.refused(lambda: entry(self.site, email="a@example.test"))


ARGS = ("--owner", "owner@example.test", "--name", "Broadsword Clan", "--subdomain", "broadsword",
        "--admin-first", "Sample", "--admin-last", "Admin", "--admin-batch", "3",
        "--admin-email", "admin@example.test", "--admin-mobile", "09171112222")


class ProvisionTests(TestCase):
    def setUp(self):
        make_account("owner@example.test")

    def run_command(self, *extra, args=ARGS):
        out = StringIO()
        call_command("fraternity_provision", *args, *extra, stdout=out)
        return out.getvalue()

    def test_dry_run_writes_nothing(self):
        self.assertIn("DRY RUN", self.run_command())
        self.assertFalse(Site.objects.exists())
        self.assertFalse(Member.objects.exists())

    def test_the_dry_run_asks_for_the_admin_email_to_be_read_back(self):
        out = self.run_command()
        self.assertIn("Read the admin's email back", out)
        self.assertNotIn("admin@example.test", out)
        self.assertNotIn("9171112222", out)

    def test_apply_makes_the_site_and_its_first_admin(self):
        out = self.run_command("--apply")
        site = Site.objects.get()
        profile = FraternityProfile.objects.get()
        self.assertEqual((site.template, profile.role, profile.batch, profile.site_id),
                         ("fraternity", "admin", 3, site.pk))
        self.assertEqual((profile.member.email_state, profile.member.mobile_state), ("pending", "pending"))
        self.assertNotIn("admin@example.test", out)
        with self.assertRaises(CommandError):  # one account, one site
            self.run_command("--apply")

    def test_refusals_leave_nothing(self):
        bad_batch = tuple("36" if value == "3" else value for value in ARGS)
        for args in (bad_batch, tuple("x@example.test" if v == "owner@example.test" else v for v in ARGS),
                     tuple("12" if v == "09171112222" else v for v in ARGS)):
            with self.assertRaises(CommandError):
                self.run_command("--apply", args=args)
        self.assertFalse(Site.objects.exists())


class SampleDataTests(FraternityTestCase):
    def test_refused_outside_debug(self):
        with self.assertRaises(CommandError):
            call_command("fraternity_sample_data", "--site", self.site.public_id, stdout=StringIO())
        self.assertFalse(FraternityProfile.objects.exists())

    @override_settings(DEBUG=True, APP_ENVIRONMENT="staging")
    def test_refused_on_a_named_environment(self):
        with self.assertRaises(CommandError):
            call_command("fraternity_sample_data", "--site", self.site.public_id, stdout=StringIO())

    @override_settings(DEBUG=True, APP_ENVIRONMENT="")
    def test_adds_only_clearly_fictional_people_once(self):
        for _ in range(2):
            call_command("fraternity_sample_data", "--site", self.site.public_id, stdout=StringIO())
        self.assertEqual(FraternityProfile.objects.filter(site=self.site).count(), 4)
        for member in Member.objects.filter(site=self.site):
            self.assertTrue(member.email.endswith("@example.test"))
            self.assertTrue(member.mobile.startswith("+63900"))
        self.assertFalse(FraternityProfile.objects.filter(site=self.other_site).exists())
        self.assertFalse(FraternityPassword.objects.exists())

    @override_settings(DEBUG=True, APP_ENVIRONMENT="")
    def test_a_password_from_the_environment_lets_the_sample_people_and_the_admin_in(self):
        boss = self.admin(email="boss@example.test", verified=False)
        other = self.admin(self.other_site)
        out = StringIO()
        with mock.patch.dict(os.environ, {"FRATERNITY_SAMPLE_PASSWORD": PASSWORD}):
            for _ in range(2):
                call_command("fraternity_sample_data", "--site", self.site.public_id, stdout=out, stderr=out)
        self.assertNotIn(PASSWORD, out.getvalue())
        self.assertNotIn("$", out.getvalue())
        self.assertEqual(FraternityPassword.objects.filter(site=self.site).count(), 5)
        self.assertFalse(FraternityPassword.objects.filter(profile=other).exists())
        claim = FraternityClaim.objects.get(site=self.site)
        self.assertTrue(check_password(PASSWORD, claim.password))
        for email in ("boss@example.test", "sample.member1@example.test"):
            member = Member.objects.get(email=email)
            self.assertEqual(member.email_state, "verified", email)
            self.assertTrue(check_password(PASSWORD, member.fraternity_profile.password.password))
        self.assertEqual(boss.member.pk, Member.objects.get(email="boss@example.test").pk)

    @override_settings(DEBUG=True, APP_ENVIRONMENT="")
    def test_a_weak_sample_password_is_refused_before_anything_is_written(self):
        with mock.patch.dict(os.environ, {"FRATERNITY_SAMPLE_PASSWORD": "short1"}):
            with self.assertRaises(CommandError) as refused:
                call_command("fraternity_sample_data", "--site", self.site.public_id, stdout=StringIO())
        self.assertNotIn("short1", str(refused.exception))
        self.assertFalse(FraternityProfile.objects.exists())
