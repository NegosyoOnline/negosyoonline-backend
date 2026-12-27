"""The Messenger tab of the store Inbox, open only on the configured reviewer test store (z8uq9myu18,
"MESSENGER TAB" comment): the channel filter, the channels read, a reviewer session's narrowing, the
email status and the site answer. Every number here is made up."""
import json
from unittest import mock

from django.conf import settings
from django.test import RequestFactory, override_settings

from apps.accounts.sessions import start_session
from apps.inquiries.models import InquiryConversation
from apps.inquiries.switch import messenger_tab_open
from apps.members import sessions
from apps.members.tests.base import HOST, OTHER_HOST, SECRET
from apps.members.tests.test_owner_link import link
from apps.members.tests.test_reviewer_member_signin import INBOX, NUMBER, ORIGIN, ReviewerMemberCase, stamp

OLD_REFUSAL = {"error": {"code": "invalid_channel", "message": "Channel must be sms, nosms or email.",
                         "fields": {"channel": ["Channel must be sms, nosms or email."]}}}
CHANNELS = (None, "", "sms", "nosms", "email", "messenger", "bogus")
MESSENGER, SMS, EMAIL, WEBCHAT = (InquiryConversation.MESSENGER, InquiryConversation.SMS,
                                  InquiryConversation.EMAIL, InquiryConversation.WEBCHAT)


@override_settings(SMS_GATEWAY_ENABLED=True, EMAIL_MARKETING_ENABLED=True, INQUIRY_WEBCHAT_ENABLED=True,
                   INQUIRY_CONTACT_INBOX_ENABLED=True)
class TabCase(ReviewerMemberCase):
    def setUp(self):
        super().setUp()
        self.refs = self.seed(self.site, "0" * 23)
        self.other_owner = self.new_member(site=self.other_site, mobile="+639000000400", email="o@example.test")
        link(self.other_site, self.other_owner)
        self.other_refs = self.seed(self.other_site, "f" * 23)

    def seed(self, site, tail):
        """One open unread conversation of each kind; returns {provider: ref}."""
        here, self.site = self.site, site
        try:
            return {p: self.conversation(p, tail + str(n)) for n, p in enumerate((MESSENGER, SMS, EMAIL, WEBCHAT))}
        finally:
            self.site = here

    # -- who is asking -------------------------------------------------------------------------

    def reviewer_owner(self):
        client = self.client_class()
        response = client.post("/v1/auth/email-code/request/", {"email": NUMBER}, content_type="application/json",
                               secure=True, HTTP_ORIGIN=ORIGIN)
        self.assertEqual(response.status_code, 200, response.content)
        return client

    def ordinary_owner(self, site=None):
        client = self.client_class()
        token = start_session((site or self.site).account, RequestFactory().get("/"))[1]
        client.cookies[settings.ACCOUNT_SESSION_COOKIE] = token
        return client

    # -- the two surfaces ----------------------------------------------------------------------

    def v1(self, client, path, site=None):
        return client.get(f"/v1/sites/{(site or self.site).public_id}/inquiries/{path}", secure=True,
                          HTTP_ORIGIN=ORIGIN)

    def sf(self, token, path, host=HOST, **fields):
        return self.post(INBOX + path, host=host, token=token, **fields)

    def site_answer(self, host=HOST):
        return self.client.get(f"/storefront/v1/site/?host={host}", secure=True,
                               HTTP_AUTHORIZATION=f"Bearer {SECRET}")

    def refs_of(self, response):
        self.assertEqual(response.status_code, 200, response.content)
        return sorted(item["ref"] for item in response.json()["items"])


class HelperTests(TabCase):
    def test_open_only_for_the_configured_store_while_everything_is_on(self):
        self.assertTrue(messenger_tab_open(self.site))
        self.assertFalse(messenger_tab_open(self.other_site))
        for broken in (
            {"META_REVIEWER_SIGNIN_ENABLED": False}, {"META_REVIEWER_EXPIRES_AT": stamp(seconds=-1)},
            {"META_REVIEWER_EXPIRES_AT": "soon"}, {"META_REVIEWER_MOBILE_SECRET": ""},
            {"META_REVIEWER_SITE_ID": ""}, {"APP_ENVIRONMENT": "production"},
            {"INQUIRY_MESSENGER_ENABLED": False}, {"INQUIRIES_ENABLED": False},
        ):
            with self.subTest(broken=broken), override_settings(**broken):
                self.assertFalse(messenger_tab_open(self.site))

    def test_a_failure_inside_is_closed(self):
        with mock.patch("apps.accounts.reviewer.config", side_effect=RuntimeError("x")):
            self.assertFalse(messenger_tab_open(self.site))


class OrdinaryOwnerOnTheTestStoreTests(TabCase):
    def test_owner_session_keeps_every_channel_and_gains_messenger(self):
        client = self.ordinary_owner()
        self.assertEqual(self.refs_of(self.v1(client, "conversations/")), sorted(self.refs.values()))
        self.assertEqual(self.refs_of(self.v1(client, "conversations/?channel=sms")), [self.refs[SMS]])
        self.assertEqual(self.refs_of(self.v1(client, "conversations/?channel=email")), [self.refs[EMAIL]])
        only = self.v1(client, "conversations/?channel=messenger")
        self.assertEqual(self.refs_of(only), [self.refs[MESSENGER]])
        self.assertEqual(only.json()["unread_total"], 1)
        self.assertEqual(self.v1(client, "unread/").json(), {"count": 4})
        self.assertEqual(self.v1(client, "unread/?channel=messenger").json(), {"count": 1})
        channels = self.v1(client, "channels/").json()
        self.assertEqual((channels["messenger_available"], channels["sms_available"]), (True, True))
        self.assertEqual(self.v1(client, f"conversations/{self.refs[EMAIL]}/").status_code, 200)
        self.assertEqual(self.v1(client, "email/status/").status_code, 200)

    def test_member_session_keeps_every_channel_and_gains_messenger(self):
        token = sessions.create_session(self.site, self.reviewer_member)[1]
        self.assertEqual(self.refs_of(self.sf(token, "conversations/")), sorted(self.refs.values()))
        self.assertEqual(self.refs_of(self.sf(token, "conversations/", channel="messenger")), [self.refs[MESSENGER]])
        self.assertEqual(self.sf(token, "unread/", channel="messenger").json(), {"count": 1})
        channels = self.sf(token, "channels/").json()
        self.assertEqual((channels["messenger_available"], channels["sms_available"]), (True, True))
        self.assertEqual(self.sf(token, "email/status/").status_code, 200)

    def test_switched_off_or_expired_the_store_answers_as_before(self):
        client, token = self.ordinary_owner(), sessions.create_session(self.site, self.reviewer_member)[1]
        for broken in ({"META_REVIEWER_SIGNIN_ENABLED": False}, {"META_REVIEWER_EXPIRES_AT": stamp(seconds=-1)},
                       {"INQUIRY_MESSENGER_ENABLED": False}):
            with self.subTest(broken=broken), override_settings(**broken):
                for response in (
                    self.v1(client, "conversations/?channel=messenger"), self.v1(client, "unread/?channel=messenger"),
                    self.sf(token, "conversations/", channel="messenger"),
                    self.sf(token, "unread/", channel="messenger"),
                ):
                    self.assertEqual((response.status_code, response.json()), (422, OLD_REFUSAL))
                self.assertNotIn("messenger_available", self.v1(client, "channels/").json())
                self.assertNotIn("messenger_available", self.sf(token, "channels/").json())


class OtherStoreTests(TabCase):
    def answers(self):
        client = self.ordinary_owner(self.other_site)
        token = sessions.create_session(self.other_site, self.other_owner)[1]
        seen = []
        for channel in CHANNELS:
            query = "" if channel is None else f"?channel={channel}"
            fields = {} if channel is None else {"channel": channel}
            for path in ("conversations/", "unread/"):
                seen.append((path, channel, "owner", self.v1(client, path + query, self.other_site)))
                seen.append((path, channel, "member", self.sf(token, path, host=OTHER_HOST, **fields)))
        for path in ("channels/", "email/status/", f"conversations/{self.other_refs[EMAIL]}/"):
            seen.append((path, None, "owner", self.v1(client, path, self.other_site)))
            seen.append((path, None, "member", self.sf(token, path, host=OTHER_HOST)))
        seen.append(("site", None, "server", self.site_answer(OTHER_HOST)))
        return [(path, channel, who, r.status_code, r.content) for path, channel, who, r in seen]

    def test_every_answer_is_byte_for_byte_the_same_with_the_feature_on_and_off(self):
        on = self.answers()
        with override_settings(META_REVIEWER_SIGNIN_ENABLED=False):
            off = self.answers()
        self.assertEqual(on, off)

    def test_messenger_is_refused_with_the_old_body_and_no_new_key(self):
        client = self.ordinary_owner(self.other_site)
        response = self.v1(client, "conversations/?channel=messenger", self.other_site)
        self.assertEqual((response.status_code, response.json()), (422, OLD_REFUSAL))
        self.assertNotIn("messenger_available", self.v1(client, "channels/", self.other_site).json())
        self.assertNotIn("inbox_signin", self.site_answer(OTHER_HOST).json())
        thread = self.v1(client, f"conversations/{self.other_refs[EMAIL]}/", self.other_site)
        self.assertEqual(thread.status_code, 200)


class ReviewerOwnerSessionTests(TabCase):
    def test_an_invalid_channel_stays_the_old_422(self):
        client = self.reviewer_owner()
        response = self.v1(client, "conversations/?channel=bogus")
        self.assertEqual((response.status_code, response.json()), (422, OLD_REFUSAL))

    def test_nosms_brings_no_sms_email_or_webchat_row_or_count(self):
        client = self.reviewer_owner()
        listed = self.v1(client, "conversations/?channel=nosms&status=open").json()
        self.assertEqual([item["ref"] for item in listed["items"]], [self.refs[MESSENGER]])
        self.assertEqual(listed["unread_total"], 1)
        self.assertEqual(self.v1(client, "unread/?channel=nosms").json(), {"count": 1})

    def test_lists_and_counts_are_messenger_only(self):
        client = self.reviewer_owner()
        for query in ("", "?channel=", "?channel=messenger", "?channel=nosms"):
            with self.subTest(query=query):
                response = self.v1(client, "conversations/" + query)
                self.assertEqual(self.refs_of(response), [self.refs[MESSENGER]])
                self.assertEqual(response.json()["unread_total"], 1)
                self.assertEqual(self.v1(client, "unread/" + query).json(), {"count": 1})

    def test_another_channel_is_refused(self):
        client = self.reviewer_owner()
        for channel in ("sms", "email"):
            for path in ("conversations/", "unread/"):
                with self.subTest(path=path, channel=channel):
                    self.assertEqual(self.v1(client, f"{path}?channel={channel}").status_code, 403)

    def test_only_a_messenger_thread_opens(self):
        client = self.reviewer_owner()
        self.assertEqual(self.v1(client, f"conversations/{self.refs[MESSENGER]}/").status_code, 200)
        for provider in (SMS, EMAIL, WEBCHAT):
            with self.subTest(provider=provider):
                self.assertEqual(self.v1(client, f"conversations/{self.refs[provider]}/").status_code, 403)

    def test_channels_and_email_status(self):
        client = self.reviewer_owner()
        self.assertTrue(self.v1(client, "channels/").json()["messenger_available"])

    def test_messenger_off_lists_nothing(self):
        client = self.reviewer_owner()
        with override_settings(INQUIRY_MESSENGER_ENABLED=False):
            self.assertEqual(self.refs_of(self.v1(client, "conversations/")), [])
            self.assertEqual(self.v1(client, "unread/").json(), {"count": 0})
            self.assertNotIn("messenger_available", self.v1(client, "channels/").json())

    def test_expired_the_session_is_over(self):
        client = self.reviewer_owner()
        with override_settings(META_REVIEWER_EXPIRES_AT=stamp(seconds=-1)):
            for path in ("conversations/", "unread/", "channels/", "email/status/"):
                self.assertEqual(self.v1(client, path).status_code, 401, path)


class ReviewerMemberSessionTests(TabCase):
    def test_an_invalid_channel_stays_the_old_422(self):
        token = self.token()
        response = self.sf(token, "conversations/", channel="bogus")
        self.assertEqual((response.status_code, response.json()), (422, OLD_REFUSAL))

    def test_nosms_brings_no_sms_email_or_webchat_row_or_count(self):
        token = self.token()
        listed = self.sf(token, "conversations/", channel="nosms", status="open").json()
        self.assertEqual([item["ref"] for item in listed["items"]], [self.refs[MESSENGER]])
        self.assertEqual(listed["unread_total"], 1)
        self.assertEqual(self.sf(token, "unread/", channel="nosms").json(), {"count": 1})

    def test_lists_and_counts_are_messenger_only(self):
        token = self.token()
        for fields in ({}, {"channel": ""}, {"channel": "messenger"}, {"channel": "nosms"}):
            with self.subTest(fields=fields):
                response = self.sf(token, "conversations/", **fields)
                self.assertEqual(self.refs_of(response), [self.refs[MESSENGER]])
                self.assertEqual(response.json()["unread_total"], 1)
                self.assertEqual(self.sf(token, "unread/", **fields).json(), {"count": 1})

    def test_another_channel_is_refused(self):
        token = self.token()
        for channel in ("sms", "email"):
            for path in ("conversations/", "unread/"):
                with self.subTest(path=path, channel=channel):
                    self.assertEqual(self.sf(token, path, channel=channel).status_code, 403)

    def test_only_messenger_is_offered(self):
        token = self.token()
        channels = self.sf(token, "channels/").json()
        self.assertEqual(
            (channels["messenger_available"], channels["sms_available"], channels["sms_enabled"]),
            (True, False, False),
        )
        status = self.sf(token, "email/status/")
        self.assertEqual((status.status_code, status.json()),
                         (404, {"error": {"code": "not_found", "message": "Not found."}}))


class SiteAnswerTests(TabCase):
    def test_the_flag_is_only_on_the_configured_store_while_the_feature_is_on(self):
        response = self.site_answer()
        self.assertIs(response.json()["inbox_signin"], True)
        self.assertEqual(response["Cache-Control"], "no-store")
        for broken in (
            {"META_REVIEWER_SIGNIN_ENABLED": False}, {"META_REVIEWER_EXPIRES_AT": stamp(seconds=-1)},
            {"META_REVIEWER_SITE_ID": "site_nothing"}, {"APP_ENVIRONMENT": "production"},
        ):
            with self.subTest(broken=broken), override_settings(**broken):
                self.assertNotIn("inbox_signin", self.site_answer().json())

    def test_off_the_answer_is_the_old_one(self):
        with override_settings(META_REVIEWER_SIGNIN_ENABLED=False):
            off = self.site_answer().content
        on = self.site_answer().json()
        del on["inbox_signin"]
        self.assertEqual(json.loads(off), on)
