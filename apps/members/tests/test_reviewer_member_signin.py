"""The designated-number sign-in on the ONE configured test store's member sign-in page (z8uq9myu18,
scope extension, points A to H of the task comment).

Every number here is made up. Each test names the point it proves.
"""
import re
import secrets
from datetime import timedelta
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.core import mail
from django.core.cache import cache
from django.db import transaction
from django.test import override_settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.accounts.models import Account, AccountAuditEvent
from apps.common.errors import ApiError
from apps.inquiries.models import InquiryConversation, InquiryMessage
from apps.members import hooks, route_context, sessions, signin
from apps.members.models import DistributorInvite, Member, MemberOtpChallenge, MemberSession
from apps.members.tests.base import BASE, BINDING, OTHER_HOST, MembersTestCase
from apps.members.tests.test_owner_link import link
from apps.sites.models import Site
from apps.storefront import api as storefront
from apps.storefront.tests.base import HOST, SECRET

NUMBER = "09000000123"
FORMS = ("09000000123", "639000000123", "+639000000123", "0900 000 0123")
LOOKALIKE = "09000000124"
SIGNIN = "signin/request/"
OWNER_REQUEST = "/v1/auth/email-code/request/"
ORIGIN = "https://dash.example.test"
INBOX = "owner/inquiries/"
ALLOWED = {
    "member/me/", "member/signout/", "member/owner/ping/", "member/owner/inquiries/conversations/",
    "member/owner/inquiries/unread/", "member/owner/inquiries/channels/", "member/owner/inquiries/email/status/",
    "member/owner/inquiries/conversations/<ref>/", "member/owner/inquiries/conversations/<ref>/reply/",
    "member/owner/inquiries/conversations/<ref>/read/", "member/owner/inquiries/conversations/<ref>/close/",
    "member/owner/inquiries/conversations/<ref>/reopen/",
}


def stamp(**delta):
    return (timezone.now() + timedelta(**delta)).isoformat()


@override_settings(
    APP_ENVIRONMENT="staging", API_ALLOWED_ORIGINS=[ORIGIN], INQUIRIES_ENABLED=True, INQUIRY_MESSENGER_ENABLED=True,
    INQUIRY_SMS_ENABLED=True, PACK_ENABLED=True, MEMBERS_ENABLED=True,
    META_MESSENGER_APP_ID="123", META_MESSENGER_APP_SECRET="test-app-secret",
)
class ReviewerMemberCase(MembersTestCase):
    def setUp(self):
        super().setUp()
        # A text transport of this test's own: nothing is sent. patch.dict puts the real one back.
        transport = mock.patch.dict(hooks._sms_transport, clear=True)
        transport.start()
        self.addCleanup(transport.stop)
        hooks.register_sms_transport(available=lambda: True, deliver_code=lambda *a, **k: "sent")
        self.account = self.site.account
        Account.objects.filter(pk=self.account.pk).update(email_verified_at=timezone.now())
        self.reviewer_member = Member.objects.create(
            site=self.site, full_name="Review Member", mobile="+639000000200", mobile_state="verified",
            email="review.member@example.test", email_state="verified",
        )
        link(self.site, self.reviewer_member)
        self.configure()

    def configure(self, **changes):
        values = {
            "META_REVIEWER_SIGNIN_ENABLED": True,
            "META_REVIEWER_MOBILE_SECRET": NUMBER,
            "META_REVIEWER_ACCOUNT_ID": self.account.public_id,
            "META_REVIEWER_SITE_ID": self.site.public_id,
            "META_REVIEWER_MEMBER_ID": self.reviewer_member.public_id,
            "META_REVIEWER_EXPIRES_AT": stamp(days=7),
            **changes,
        }
        patch = override_settings(**values)
        patch.enable()
        self.addCleanup(patch.disable)

    def number(self, value=NUMBER, host=HOST, **extra):
        return self.post(SIGNIN, host=host, contact=value, **extra)

    def token(self):
        response = self.number()
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["token"]

    def as_member(self, path, token, **fields):
        return self.post(path, token=token, **fields)

    def assert_normal(self, response):
        self.assertEqual(response.status_code, 200, response.content)
        self.assertNotIn("token", response.json())
        self.assertIn("step", response.json())

    def owner_request(self, value=NUMBER, ip="203.0.113.50"):
        return self.client_class().post(
            OWNER_REQUEST, {"email": value}, content_type="application/json", secure=True,
            HTTP_ORIGIN=ORIGIN, HTTP_X_REAL_IP=ip,
        )

    def events(self, event):
        return [e.detail for e in AccountAuditEvent.objects.filter(account=self.account, event=event).order_by("pk")]

    def conversation(self, provider=InquiryConversation.MESSENGER, tail="0123456789abcdef01234567"):
        ref = InquiryConversation.REF_PREFIX[provider] + tail
        now = timezone.now()
        row = InquiryConversation.objects.create(
            site=self.site, provider=provider, external_id=ref, stores_history=True, display_name="Sample",
            status="open", unread=True, last_message_at=now, last_inbound_at=now,
        )
        InquiryMessage.objects.create(site=self.site, conversation=row, direction="in", sender_kind="customer",
                                      body="Hello", created_at=now)
        return ref


class MemberSignInTests(ReviewerMemberCase):
    def test_a_every_form_of_the_number_returns_a_session_and_sends_nothing(self):
        for form in FORMS:
            cache.clear()
            response = self.number(form)
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(sorted(response.json()), ["token"], form)
            token = response.json()["token"]
            me = self.as_member("me/", token)
            self.assertEqual(me.json()["member"]["id"], self.reviewer_member.public_id, form)
        self.assertEqual(mail.outbox, [])
        self.assertEqual(MemberOtpChallenge.objects.count(), 0)

    def test_a_the_answer_is_padded_like_every_sign_in_step(self):
        with mock.patch.object(signin, "pad") as pad:
            self.token()
        pad.assert_called_once()

    def test_a_the_member_needs_no_third_step(self):
        member = self.as_member("me/", self.token()).json()["member"]
        self.assertEqual(
            (member["email_verified"], member["username_step"], member["registration_required"],
             member["sante_app_prompt"], member["twc_home_prompt"], member["capabilities"]["store_owner"]),
            (True, False, False, False, False, True),
        )

    def test_d_the_session_is_capped_at_the_expiry_and_signs_out_nobody(self):
        ordinary = sessions.create_session(self.site, self.reviewer_member)[1]
        expires = stamp(hours=2)
        with override_settings(META_REVIEWER_EXPIRES_AT=expires):
            first = self.token()
        self.assertEqual(MemberSession.objects.latest("pk").expires_at, parse_datetime(expires))
        second = self.token()
        self.assertLessEqual(MemberSession.objects.latest("pk").expires_at, timezone.now() + sessions.SESSION_LIFETIME)
        for token in (ordinary, first, second):
            self.assertEqual(self.as_member("me/", token).status_code, 200)

    def test_d_success_and_refusal_are_recorded_with_the_sign_in_named_and_never_the_number(self):
        self.token()
        with override_settings(META_REVIEWER_SIGNIN_ENABLED=False):
            self.assert_normal(self.number())
        self.assertEqual(self.events("reviewer_signin")[-1]["where"], "store")
        self.assertEqual(self.events("reviewer_refused")[-1], {"reason": "off", "where": "store"})
        self.owner_request()
        self.assertEqual(self.events("reviewer_signin")[-1]["where"], "owner")
        for event in AccountAuditEvent.objects.all():
            self.assertNotIn("9000000123", str(event.detail))

    def test_d_the_number_is_in_no_log_line(self):
        with self.assertLogs(level="DEBUG") as logs:
            self.token()
            with mock.patch("apps.members.reviewer._start", side_effect=RuntimeError(NUMBER)):
                cache.clear()
                self.number()
        self.assertNotIn("9000000123", "\n".join(logs.output))

    def test_d_the_limits_are_shared_between_the_two_sign_ins(self):
        for _ in range(5):
            self.owner_request(LOOKALIKE)
            self.number(LOOKALIKE, ip="203.0.113.50")
        self.assert_normal(self.number())
        self.assertEqual(self.events("reviewer_refused")[-1]["reason"], "rate_limited")
        self.assertEqual(self.owner_request().status_code, 400)

    def test_d_the_success_limit_is_shared(self):
        with mock.patch("apps.accounts.reviewer.SUCCESS_LIMIT", 2):
            self.assertEqual(self.owner_request().status_code, 200)
            self.token()
            self.assert_normal(self.number())
            self.assertEqual(self.owner_request().status_code, 400)

    def test_d_each_missing_broken_or_past_setting_follows_the_normal_path(self):
        for broken in (
            {"META_REVIEWER_SIGNIN_ENABLED": False}, {"META_REVIEWER_MOBILE_SECRET": ""},
            {"META_REVIEWER_ACCOUNT_ID": ""}, {"META_REVIEWER_ACCOUNT_ID": "acc_nothing"},
            {"META_REVIEWER_SITE_ID": ""}, {"META_REVIEWER_SITE_ID": "site_nothing"},
            {"META_REVIEWER_MEMBER_ID": ""}, {"META_REVIEWER_MEMBER_ID": "mem_nothing"},
            {"META_REVIEWER_EXPIRES_AT": ""}, {"META_REVIEWER_EXPIRES_AT": stamp(seconds=-1)},
            {"APP_ENVIRONMENT": "production"}, {"APP_ENVIRONMENT": "", "DEBUG": False},
        ):
            with self.subTest(broken=broken), override_settings(**broken):
                cache.clear()
                MemberOtpChallenge.objects.all().delete()
                self.assert_normal(self.number())
                self.assertEqual(self.owner_request().status_code, 400)
        self.assertFalse(MemberSession.objects.exists())

    def test_d_a_failure_inside_falls_back_to_the_normal_path(self):
        with mock.patch("apps.members.reviewer._start", side_effect=RuntimeError("x")):
            self.assert_normal(self.number())

    def test_e_other_numbers_answer_byte_for_byte_the_same_on_and_off(self):
        for value in (LOOKALIKE, self.member.mobile, "09171230000", "12345", "abc", "", "a@b.test"):
            for host in (HOST, OTHER_HOST):
                seen = []
                for on in (True, False):
                    cache.clear()
                    MemberOtpChallenge.objects.all().delete()
                    with override_settings(META_REVIEWER_SIGNIN_ENABLED=on):
                        r = self.number(value, host=host)
                    seen.append((r.status_code, r.content, sorted(r.headers.items())))
                self.assertEqual(seen[0], seen[1], (value, host))

    def test_g_the_same_number_on_another_store_sends_the_normal_code(self):
        real = self.new_member(site=self.other_site, mobile="+639000000123", email="other@example.test")
        for on in (True, False):
            cache.clear()
            MemberOtpChallenge.objects.all().delete()
            with override_settings(META_REVIEWER_SIGNIN_ENABLED=on):
                response = self.number(host=OTHER_HOST)
            self.assert_normal(response)
            self.assertEqual(MemberOtpChallenge.objects.get().member_id, real.pk)
        self.assertFalse(MemberSession.objects.exists())
        self.assertEqual(self.events("reviewer_signin") + self.events("reviewer_refused"), [])
        # and it does not stop the configured store's sign-in
        self.token()


class MemberLinkTests(ReviewerMemberCase):
    def cases(self):
        def other_member_email():
            self.new_member(site=self.other_site, mobile="+639000000300", email=self.account.email)

        def other_member_alt_email():
            Member.objects.filter(pk=self.member.pk).update(alt_email=self.account.email)

        def invite():
            DistributorInvite.objects.create(site=self.other_site, username="u", mobile="+639000000301",
                                             email=self.account.email)

        def second_owner_link():
            site = Site.objects.create(account=self.account, template=self.site.template, display_name="Two",
                                       deleted_at=timezone.now())
            link(site, self.new_member(site=self.other_site, mobile="+639000000302", email="o@example.test"))

        def unlinked():
            Site.objects.filter(pk=self.site.pk).update(owner_member=None)

        def another_owner():
            link(self.site, self.member)

        def inactive():
            Member.objects.filter(pk=self.reviewer_member.pk).update(deactivated_at=timezone.now())

        return {
            "other_member_email": other_member_email, "other_member_alt_email": other_member_alt_email,
            "invite": invite, "second_owner_link": second_owner_link, "unlinked": unlinked,
            "another_owner": another_owner, "inactive": inactive,
        }

    def test_b_any_other_member_link_refuses_both_sides_and_ends_both_sessions(self):
        for name in self.cases():
            with self.subTest(name), transaction.atomic():
                cache.clear()
                token = self.token()
                owner = self.client_class()
                response = owner.post(OWNER_REQUEST, {"email": NUMBER}, content_type="application/json",
                                      secure=True, HTTP_ORIGIN=ORIGIN)
                self.assertEqual(response.status_code, 200)
                self.cases()[name]()
                self.assertEqual(self.as_member("me/", token).status_code, 401)
                self.assertEqual(owner.get("/v1/me/", secure=True).status_code, 401)
                self.assert_normal(self.number())
                self.assertEqual(self.owner_request().status_code, 400)
                transaction.set_rollback(True)

    def test_b_the_configured_member_on_another_store_is_refused(self):
        stranger = self.new_member(site=self.other_site, mobile="+639000000303", email="s@example.test")
        with override_settings(META_REVIEWER_MEMBER_ID=stranger.public_id):
            self.assert_normal(self.number())
            self.assertEqual(self.owner_request().status_code, 400)


class MemberTokenTests(ReviewerMemberCase):
    def test_token_urlsafe_cannot_make_the_prefix(self):
        self.assertFalse(re.search(r"[^A-Za-z0-9_-]", "".join(secrets.token_urlsafe(32) for _ in range(500))))
        self.assertIn(".", sessions.REVIEW_PREFIX)

    def test_the_prefix_cannot_be_stripped_or_added(self):
        token = self.token()
        self.assertTrue(token.startswith(sessions.REVIEW_PREFIX))
        self.assertLessEqual(len(token), 200)
        stripped = token.removeprefix(sessions.REVIEW_PREFIX)
        self.assertEqual(self.as_member("me/", stripped).status_code, 401)
        ordinary = sessions.create_session(self.site, self.reviewer_member)[1]
        self.assertEqual(self.as_member("me/", sessions.REVIEW_PREFIX + ordinary).status_code, 401)

    def test_the_marker_survives_the_data_purge_of_ip_addresses(self):
        token = self.token()
        MemberSession.objects.update(ip_advisory="")
        self.assertEqual(self.as_member("account/", token).status_code, 403)

    def test_without_a_known_route_a_marked_token_is_refused(self):
        token = self.token()
        with self.assertRaises(ApiError) as caught:
            sessions.find_session(self.site, token)
        self.assertEqual(caught.exception.status, 403)

    def test_the_route_is_forgotten_after_each_request(self):
        self.as_member("me/", self.token())
        self.assertIsNone(route_context.current())

    def test_c_an_ended_session_reads_as_signed_out_not_forbidden(self):
        token = self.token()
        for broken in (
            {"META_REVIEWER_SIGNIN_ENABLED": False}, {"META_REVIEWER_EXPIRES_AT": stamp(seconds=-1)},
            {"META_REVIEWER_ACCOUNT_ID": "acc_nothing"}, {"META_REVIEWER_SITE_ID": "site_nothing"},
            {"META_REVIEWER_MEMBER_ID": "mem_nothing"}, {"META_REVIEWER_MOBILE_SECRET": ""},
            {"APP_ENVIRONMENT": "production"},
        ):
            with self.subTest(broken=broken), override_settings(**broken):
                self.assertEqual(self.as_member("me/", token).status_code, 401)
                self.assertEqual(self.as_member("account/", token).status_code, 401)
                self.assertEqual(self.as_member("owner/ping/", token).status_code, 404)
        self.assertEqual(self.as_member("me/", token).status_code, 200)


class MemberAllowlistTests(ReviewerMemberCase):
    def test_c_the_inbox_walk_works(self):
        ref = self.conversation()
        token = self.token()
        for path, fields in (
            ("me/", {}), ("owner/ping/", {}), (INBOX + "channels/", {}), (INBOX + "unread/", {}),
            (INBOX + "email/status/", {}), (INBOX + "conversations/", {"channel": "messenger"}),
            (INBOX + f"conversations/{ref}/", {}), (INBOX + f"conversations/{ref}/read/", {}),
            (INBOX + f"conversations/{ref}/close/", {}), (INBOX + f"conversations/{ref}/reopen/", {}),
        ):
            response = self.as_member(path, token, **fields)
            self.assertNotIn(response.status_code, (401, 403), (path, response.content))
        reply = self.as_member(INBOX + f"conversations/{ref}/reply/", token, text="Hi", idempotency_key="abcdefgh1234")
        self.assertNotIn(reply.status_code, (401, 403), reply.content)
        self.assertEqual(self.as_member("signout/", token).status_code, 200)
        self.assertEqual(self.as_member("me/", token).status_code, 401)

    def test_c_only_messenger_conversations_can_be_opened_or_written(self):
        token = self.token()
        for provider in (InquiryConversation.SMS, InquiryConversation.EMAIL, InquiryConversation.WEBCHAT):
            ref = self.conversation(provider)
            for tail in ("", "reply/", "read/", "close/", "reopen/"):
                fields = {"text": "Hi", "idempotency_key": "abcdefgh1234"} if tail == "reply/" else {}
                response = self.as_member(INBOX + f"conversations/{ref}/{tail}", token, **fields)
                self.assertEqual(response.status_code, 403, (provider, tail))
        self.assertEqual(mail.outbox, [])
        self.assertFalse(InquiryMessage.objects.filter(direction="out").exists())

    def test_c_every_storefront_route_gives_the_reviewer_token_nothing_unless_allowlisted(self):
        """Walks every route of the storefront surface. A route off the list must answer the reviewer token
        with 403, or exactly as it answers a token that means nothing. A new route is refused by default."""
        ref = self.conversation()
        token = self.token()
        ordinary = sessions.create_session(self.site, self.reviewer_member)[1]
        routes, forbidden, used_by_owner = [], set(), set()
        for pattern in storefront.urlpatterns[0]:
            route = str(pattern.pattern)
            if route == "":
                continue  # the surface's own 404
            routes.append(route)
            if route.removeprefix("") in ALLOWED:
                continue
            path = "/storefront/v1/" + re.sub(r"<(?:\w+:)?ref>", ref, route)
            path = re.sub(r"<[^>]+>", "x1234567", path)

            def ask(value, keys):
                cache.clear()
                full = {"host": HOST, "token": value, "member_token": value, "visitor_ip": "203.0.113.9",
                        "binding": BINDING}
                with transaction.atomic():
                    r = self.client.post(path, {k: full[k] for k in keys}, content_type="application/json",
                                         secure=True, HTTP_AUTHORIZATION=f"Bearer {SECRET}")
                    transaction.set_rollback(True)
                return r.status_code, r.content

            # several body shapes: many schemas refuse a field they do not know before the token is read
            for keys in (("host", "token"), ("host", "member_token"), ("host", "token", "visitor_ip"),
                         ("host", "token", "member_token", "visitor_ip", "binding")):
                reviewers, nothing = ask(token, keys), ask("x" * 43, keys)
                if reviewers[0] == 403 and b'"forbidden"' in reviewers[1]:
                    forbidden.add(route)
                elif route != "visit/":  # answers a new random ref each time and reads no token
                    self.assertEqual(reviewers, nothing, (route, keys))
                if route != "visit/" and ask(ordinary, keys) != nothing:
                    used_by_owner.add(route)
        self.assertGreater(len(routes), 150)
        self.assertTrue(ALLOWED <= set(routes), ALLOWED - set(routes))
        self.assertGreater(len(forbidden), 40, sorted(forbidden))
        self.assertGreater(len(used_by_owner), 40)  # the walk does reach routes that read the token

    def test_c_the_allowlist_is_exactly_this(self):
        from apps.members import reviewer
        self.assertEqual({r.removeprefix("storefront/v1/") for r in reviewer.ALLOWED_ROUTES}, ALLOWED)

    def test_c_member_tokens_are_looked_up_in_one_place_only(self):
        """The refusal lives in sessions.find_session; no other code may turn a token into a session."""
        root = Path(settings.BASE_DIR) / "apps"
        found = [
            str(path.relative_to(root)) for path in root.rglob("*.py")
            if "tests" not in path.parts and "migrations" not in path.parts
            and re.search(r"MemberSession\.objects[^\n]*(\n[^\n]*){0,4}token_hash=", path.read_text())
        ]
        self.assertEqual(found, ["members/sessions.py"])
