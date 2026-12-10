"""Helpers shared by the member tests."""
import re
from datetime import timedelta
from unittest import mock

from django.core import mail
from django.test import override_settings

from apps.billing.tests.base import make_subscription
from apps.members import services, signin
from apps.members.models import MemberOtpChallenge
from apps.storefront.tests.base import HOST, SECRET, SurfaceTestCase

OTHER_HOST = "bens-store.negosyotest.com"
BASE = "/storefront/v1/member/"
VISITOR = "203.0.113.50"
EMAIL, MOBILE = "maria@buyer.test", "09171234567"
NOT_FOUND = {"error": {"code": "not_found", "message": "Not found."}}
BINDING = "browser-binding-0123456789abcdef"
OTHER_BINDING = "another-browser-binding-fedcba9876"
NOT_SIGNED_IN = {"error": {"code": "member_session_invalid", "message": "Not signed in."}}


@override_settings(MEMBERS_ENABLED=True)
class MembersTestCase(SurfaceTestCase):
    def setUp(self):
        super().setUp()
        sleeper = mock.patch.object(signin, "_sleep")  # the response-time floor is tested alone
        sleeper.start()
        self.addCleanup(sleeper.stop)
        self.site = make_subscription().site
        self.other_site = make_subscription(email="ben@example.test", name="bens-store").site
        self.member = self.new_member()
        # The member sign-in takes a mobile number only, for everyone (SIGNIN-MOBILE-ONLY-EMAIL-FALLBACK, F4). The suite
        # signs in by email everywhere, so by default the refusal is switched off; the tests of the refusal itself
        # call self.real_email_rule().
        self._owner_patch = mock.patch.object(signin, "email_refused", return_value=False)
        self._owner_patch.start()
        self.addCleanup(self._owner_patch.stop)

    def real_email_rule(self):
        self._owner_patch.stop()

    def new_member(self, site=None, email=EMAIL, mobile=MOBILE, name="Maria Santos"):
        return services.create_member(
            site or self.site, full_name=name, mobile=mobile, email=email, email_state="pending"
        )

    def post(self, path, host=HOST, secret=SECRET, ip=VISITOR, **fields):
        """A call from the storefronts server. Sign-in calls carry the browser binding unless one
        is given."""
        if path.startswith("signin/"):
            fields.setdefault("binding", BINDING)
        body = {"host": host, **fields}
        if ip is not None:
            body["visitor_ip"] = ip
        headers = {"HTTP_X_REAL_IP": "198.51.100.200"}
        if secret is not None:
            headers["HTTP_AUTHORIZATION"] = f"Bearer {secret}"
        return self.client.post(
            BASE + path, body, content_type="application/json", secure=True, **headers
        )

    def claim_request(self, username, mobile, binding=BINDING, host=HOST, **_ignored):
        """The claim code send the sign-in username step makes (the old claim/request/ route is gone): the invite's
        claim code to its own contact, or a decoy when the username or mobile match no unclaimed invite. A stand-in
        for the response of the old route, so the tests of verify, resend and finish keep their starting point."""
        from types import SimpleNamespace

        from apps.common.errors import ApiError
        from apps.members import claim, contacts, otp

        site = self.other_site if host == OTHER_HOST else self.site
        mobile = contacts.clean_mobile(mobile, international=True)
        try:
            otp.check_send_allowed(site, purpose="claim", requested=claim._requested(mobile), binding_raw=binding)
            invite = claim._invite(site, mobile, (username or "").strip())
            sent = invite is not None and claim._send_invite(site, invite, binding_raw=binding) != ""
            if not sent:
                claim._send_decoy(site, mobile, "sms", binding_raw=binding)
        except ApiError as error:
            code, status = error.code, error.status
            return SimpleNamespace(status_code=status, json=lambda: {"error": {"code": code}}, content=code.encode())
        return SimpleNamespace(status_code=200, json=lambda: {"step": "code", "message": claim.GENERIC}, content=b"")

    def request_code(self, contact=EMAIL, host=HOST, **extra):
        return self.post("signin/request/", host=host, contact=contact, **extra)

    def age_challenges(self, seconds=61):
        """Make every code row older, so the one-minute wait between sends has passed."""
        for row in MemberOtpChallenge.objects.all():
            MemberOtpChallenge.objects.filter(pk=row.pk).update(
                created_at=row.created_at - timedelta(seconds=seconds)
            )

    def last_code(self):
        found = re.search(r"code is (\d{6})", mail.outbox[-1].body)
        return found.group(1)

    def sign_in(self, email=EMAIL, host=HOST, binding=BINDING):
        """Request and verify a code. Returns the raw session token."""
        self.assertEqual(self.request_code(email, host, binding=binding).status_code, 200)
        response = self.post("signin/verify/", host=host, binding=binding, code=self.last_code())
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["token"]
