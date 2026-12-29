"""Fictional people and content for a developer's own machine. Refuses to run unless DEBUG is on and
the environment is not named. Every name says "Sample", every email ends @example.test and every
number is in the unused +63900000 range, so nothing can reach a real person.

    manage.py fraternity_sample_data --site SITE_PUBLIC_ID

With FRATERNITY_SAMPLE_PASSWORD set in the environment, the sample members and the site's admins
get that password and a confirmed email, and the sample claim waits with it. It is validated, never
printed, and the code holds no default.
"""
import os
from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.common.errors import ApiError
from apps.fraternity import passwords, provision
from apps.fraternity.models import (
    ADMIN, PENDING, PROVED_EMAIL, PUBLISHED, FraternityAnnouncement, FraternityClaim, FraternityEvent,
    FraternityPassword, FraternityProfile, FraternityRosterEntry,
)
from apps.members.models import VERIFIED, Member
from apps.sites import templates
from apps.sites.models import Site

PASSWORD_ENV = "FRATERNITY_SAMPLE_PASSWORD"
CLAIMANT = "sample.claimant@example.test"

PEOPLE = [  # (last name, batch, city, profession, shares contacts)
    ("Member One", 1, "Sample City", "Sample Engineer", True),
    ("Member Two", 7, "Sample Town", "Sample Teacher", False),
    ("Member Three", 18, "Sample City", "Sample Nurse", True),
    ("Member Four", 35, "", "", False),
]


class Command(BaseCommand):
    help = "Fill a local fraternity site with clearly fictional sample data (DEBUG only)."

    def add_arguments(self, parser):
        parser.add_argument("--site", required=True, help="the fraternity site's public id")

    def handle(self, *args, **options):
        if not settings.DEBUG or getattr(settings, "APP_ENVIRONMENT", ""):
            raise CommandError("Sample data is for local development only (DEBUG, no APP_ENVIRONMENT).")
        site = Site.objects.filter(
            public_id=options["site"], template=templates.FRATERNITY, deleted_at__isnull=True).first()
        if site is None:
            raise CommandError("No such fraternity site.")
        password = self._password()
        if FraternityRosterEntry.objects.filter(site=site, last_name__startswith="Roster Person").exists():
            self.stdout.write("Sample data is already there.")
            self._give(site, password)
            return
        now = timezone.now()
        with transaction.atomic():
            for n, (last, batch, city, profession, share) in enumerate(PEOPLE, start=1):
                profile = provision.add_profile(
                    site, first_name="Sample", last_name=last, batch=batch,
                    email=f"sample.member{n}@example.test", mobile=f"+63900000000{n}")
                FraternityProfile.objects.filter(pk=profile.pk).update(
                    city=city, profession=profession, share_contact=share)
            for n in (1, 2, 3):
                FraternityRosterEntry.objects.create(
                    site=site, first_name="Sample", last_name=f"Roster Person {n}", batch=n * 5,
                    email=f"sample.roster{n}@example.test", mobile=f"+63900000010{n}")
            FraternityClaim.objects.create(
                site=site, first_name="Sample", last_name="Claimant", batch=12,
                email=CLAIMANT, mobile="+639000000201",
                proved_channel=PROVED_EMAIL, proved_at=now)
            FraternityAnnouncement.objects.create(
                site=site, title="[Sample] Announcement", body="Sample text for local testing only.",
                state=PUBLISHED, published_at=now)
            FraternityEvent.objects.create(
                site=site, title="[Sample] Event", description="Sample event for local testing only.",
                starts_at=now + timedelta(days=14), location="Sample venue", state=PUBLISHED)
        self.stdout.write("Sample data added.")
        self._give(site, password)

    def _password(self):
        """The password from the environment, or "" when none is set. Refused before anything is
        written; neither the value nor anything made from it is printed."""
        password = os.environ.get(PASSWORD_ENV, "")
        if password:
            try:
                passwords.validate("password", password)
            except ApiError as refused:
                raise CommandError(f"{PASSWORD_ENV}: {' '.join(refused.fields['password'])}") from None
        return password

    def _give(self, site, password):
        if not password:
            self.stdout.write(f"No passwords set ({PASSWORD_ENV} is empty).")
            return
        now = timezone.now()
        with transaction.atomic():
            people = FraternityProfile.objects.filter(
                Q(role=ADMIN) | Q(member__email__startswith="sample.member", member__email__endswith="@example.test"),
                site=site)
            for profile in people:
                FraternityPassword.objects.update_or_create(
                    profile=profile,
                    defaults={"site": site, "password": passwords.hashed(password), "set_at": now})
                Member.objects.filter(pk=profile.member_id, site=site).exclude(email_state=VERIFIED).update(
                    email_state=VERIFIED, email_verified_at=now, updated_at=now)
            FraternityClaim.objects.filter(site=site, email=CLAIMANT, state=PENDING).update(
                password=passwords.hashed(password), updated_at=now)
        self.stdout.write("Sample passwords set.")
