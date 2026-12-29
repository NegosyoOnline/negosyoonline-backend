"""Helpers shared by the fraternity tests: two fraternity sites, so a test can always try the other one."""
import itertools

from django.contrib.auth.hashers import make_password
from django.test import override_settings
from django.utils import timezone

from apps.billing.tests.base import make_subscription
from apps.fraternity.models import FraternityPassword, FraternityProfile
from apps.members import services, sessions
from apps.members.models import FRATERNITY_CLAIM, PENDING, VERIFIED, Member
from apps.sites.models import Site
from apps.storefront.tests.base import SECRET, SurfaceTestCase

HOST = "broadsword.negosyotest.com"
OTHER_HOST = "rival-clan.negosyotest.com"
BASE = "/storefront/v1/fraternity/"
NOT_FOUND = {"error": {"code": "not_found", "message": "Not found."}}
BINDING = "browser-binding-0123456789abcdef"

_numbers = itertools.count(1)


def make_fraternity(email, name, display_name):
    site = make_subscription(email=email, name=name).site
    Site.objects.filter(pk=site.pk).update(template="fraternity", display_name=display_name)
    site.refresh_from_db()
    return site


FAST_HASHER = "django.contrib.auth.hashers.MD5PasswordHasher"  # tests only: hashing is not what they time
PASSWORD = "Sample-Passphrase-4471"  # made up for the tests


@override_settings(MEMBERS_ENABLED=True, FRATERNITY_ENABLED=True, PASSWORD_HASHERS=[FAST_HASHER])
class FraternityTestCase(SurfaceTestCase):
    def setUp(self):
        super().setUp()
        self.site = make_fraternity("frat@example.test", "broadsword", "Broadsword Clan")
        self.other_site = make_fraternity("rival@example.test", "rival-clan", "Rival Clan")

    def person(self, site=None, *, first="Sample", last="Person", batch=5, role="member", verified=True,
               email=None, mobile=None, **profile_fields):
        """An approved member of a fraternity site."""
        n = next(_numbers)
        site = site or self.site
        member = services.create_member(
            site, full_name=f"{first} {last}", email=email or f"person{n}@example.test",
            mobile=mobile or f"0917{n:07d}", source=FRATERNITY_CLAIM, email_state=PENDING)
        if verified:
            Member.objects.filter(pk=member.pk).update(email_state=VERIFIED, mobile_state=VERIFIED)
            member.refresh_from_db()
        return FraternityProfile.objects.create(
            site=site, member=member, first_name=first, last_name=last, batch=batch, role=role, **profile_fields)

    def admin(self, site=None, **kwargs):
        return self.person(site, role="admin", **{"first": "Sample", "last": "Admin", **kwargs})

    def give_password(self, profile, password=PASSWORD):
        FraternityPassword.objects.create(
            site=profile.site, profile=profile, password=make_password(password), set_at=timezone.now())
        return profile

    def token(self, profile):
        return sessions.create_session(profile.site, profile.member)[1]

    def post(self, path, host=HOST, secret=SECRET, **body):
        headers = {"HTTP_X_REAL_IP": "198.51.100.200"}
        if secret is not None:
            headers["HTTP_AUTHORIZATION"] = f"Bearer {secret}"
        return self.client.post(
            BASE + path, {"host": host, "visitor_ip": "203.0.113.50", **body},
            content_type="application/json", secure=True, **headers)

    def as_(self, profile, path, host=None, **body):
        host = host or (HOST if profile.site_id == self.site.pk else OTHER_HOST)
        return self.post(path, host=host, token=self.token(profile), **body)

    def assert_error(self, response, status, code):
        self.assertEqual(response.status_code, status, response.content)
        self.assertEqual(response.json()["error"]["code"], code, response.content)
