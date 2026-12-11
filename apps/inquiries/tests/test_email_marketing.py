"""Email Marketing inbox (z8uq9mrxeg): inbound threading, the webhook, replies and compose through the
fake transport, the switch, and tenant isolation. Nothing is sent anywhere: the transport is `fake`."""
import base64
import hashlib
import hmac
import io
import json
import time

from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings

from apps.inquiries import email_inbound
from django.utils import timezone

from apps.domains.models import DomainRegistration
from apps.inquiries.models import InquiryConversation, InquiryMessage, InquiryReply, StoreEmailSettings
from apps.inquiries.tests.base import switched_on
from apps.inquiries.tests.test_email_out import EM_A, EM_B, make_email
from apps.members.models import Member
from apps.notifications import email_transport
from apps.sites.models import Site, SiteCustomHost
from apps.sites.tests.api_base import SitesApiTestCase

INBOUND = "inbox.anas-store.test"
FROM = "support@inbox.anas-store.test"
SECRET_RAW = b"unit-test-secret-bytes"
SECRET = "whsec_" + base64.b64encode(SECRET_RAW).decode()

mkt = override_settings(
    EMAIL_MARKETING_ENABLED=True,
    EMAIL_MARKETING_WEBHOOK_SECRET=SECRET, EMAIL_MARKETING_RESEND_API_KEY="re_test_key",
)


def sign(body, msg_id="msg_1", stamp=None):
    stamp = str(int(time.time()) if stamp is None else stamp)
    mac = hmac.new(SECRET_RAW, f"{msg_id}.{stamp}.".encode() + body, hashlib.sha256).digest()
    return {"HTTP_SVIX_ID": msg_id, "HTTP_SVIX_TIMESTAMP": stamp, "HTTP_SVIX_SIGNATURE": "v1," + base64.b64encode(mac).decode()}


@switched_on
@mkt
class MarketingCase(SitesApiTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        email_transport.clear_outbox()
        self.addCleanup(email_transport.clear_outbox)
        self.site_id = self.create_site(display_name="Ana Barley")["id"]
        self.site = Site.objects.get(public_id=self.site_id)
        self.ben = self.other_client()
        self.ben_site_id = self.create_site(client=self.ben, subdomain="bens-store", display_name="Ben Herbs")["id"]
        self.ben_site = Site.objects.get(public_id=self.ben_site_id)
        self.base = f"/v1/sites/{self.site_id}/inquiries/"
        self.ben_base = f"/v1/sites/{self.ben_site_id}/inquiries/"
        self.maria = Member.objects.create(site=self.site, full_name="Maria Santos", mobile="+639170000001",
                                           email="maria@visitor.test")
        DomainRegistration.objects.create(site=self.site, name="anas-store.test", state="succeeded",
                                          register_sent_at=timezone.now(), send_count=1)
        self.settings_row = StoreEmailSettings.objects.create(
            site=self.site, from_address=FROM, from_name="Ana's Store", inbound_domain=INBOUND)
        self.ben_row = StoreEmailSettings.objects.create(
            site=self.ben_site, from_address="hello@in.ben.test", inbound_domain="in.ben.test")

    def mail(self, **kw):
        values = dict(to=[f"support@{INBOUND}"], sender="maria@visitor.test", sender_name="Maria", subject="Sizes",
                      text="Do you have medium?", message_id="<m1@x>")
        values.update(kw)
        return email_inbound.receive(**values)


class ReceiveTests(MarketingCase):
    def test_new_mail_opens_a_conversation_unread(self):
        self.assertEqual(self.mail(), "stored")
        conv = InquiryConversation.objects.get(site=self.site, provider="email")
        self.assertTrue(conv.external_id.startswith("em_"))
        self.assertTrue(conv.unread and conv.thread_token and conv.status == "open")
        self.assertEqual(conv.contact_email, "maria@visitor.test")
        (msg,) = conv.messages.all()
        self.assertEqual((msg.body, msg.subject), ("Do you have medium?", "Sizes"))
        self.assertEqual((msg.direction, msg.sender_kind), ("in", "customer"))

    def test_the_store_is_the_one_whose_inbound_domain_matches_and_nothing_crosses(self):
        self.assertEqual(self.mail(to=["x@in.ben.test"]), "stored")
        self.assertEqual(InquiryConversation.objects.get().site, self.ben_site)
        self.assertEqual(self.mail(to=["Support <SUPPORT@INBOX.ANAS-STORE.TEST>"], message_id="<m9>"), "stored")
        self.assertEqual(InquiryConversation.objects.filter(site=self.site).count(), 1)

    def test_references_with_a_known_token_thread_into_that_conversation_and_reopen_it(self):
        conv = make_email(self.site, ref=EM_A, email="maria@visitor.test")
        conv.thread_token, conv.status, conv.unread = "abcdef0123456789abcd", "closed", False
        conv.save()
        self.assertEqual(self.mail(sender="other@alias.test", subject="Re: Sizes",
                                   references="<zzz@x> <ABCDEF0123456789ABCD.0011223344556677@anas-store.test>"), "stored")
        conv.refresh_from_db()
        self.assertEqual((conv.status, conv.unread), ("open", True))
        self.assertEqual(conv.messages.filter(direction="in").count(), 2)
        self.assertEqual(InquiryConversation.objects.count(), 1)
        self.assertEqual(self.mail(sender="o2@alias.test", message_id="<m3>",
                                   in_reply_to="<abcdef0123456789abcd.aa@anas-store.test>"), "stored")
        self.assertEqual(conv.messages.filter(direction="in").count(), 3)

    def test_a_token_of_another_store_is_ignored(self):
        ben_conv = make_email(self.ben_site, ref=EM_B, email="x@y.test")
        ben_conv.thread_token = "0123456789abcdef0123"
        ben_conv.save()
        self.assertEqual(self.mail(references="<0123456789abcdef0123.aa@ben.test>"), "stored")
        self.assertEqual(ben_conv.messages.count(), 1)
        self.assertEqual(InquiryConversation.objects.filter(site=self.site).count(), 1)

    def test_the_senders_address_threads_into_its_open_conversation(self):
        conv = make_email(self.site, ref=EM_A, email="maria@visitor.test")
        self.assertEqual(self.mail(message_id="<m2>"), "stored")
        self.assertEqual(InquiryConversation.objects.count(), 1)
        self.assertEqual(conv.messages.count(), 2)

    def test_a_closed_conversation_is_not_matched_by_sender_a_new_one_opens(self):
        conv = make_email(self.site, ref=EM_A, email="maria@visitor.test")
        conv.status = "closed"
        conv.save()
        self.assertEqual(self.mail(), "stored")
        self.assertEqual(InquiryConversation.objects.filter(site=self.site).count(), 2)

    def test_mail_for_no_known_inbound_domain_is_dropped_and_counted(self):
        self.assertEqual(email_inbound.dropped_count(), 0)
        self.assertEqual(self.mail(to=["x@nowhere.test"]), "dropped")
        self.assertEqual(self.mail(sender="not an address"), "dropped")
        self.assertEqual(email_inbound.dropped_count(), 2)
        self.assertFalse(InquiryConversation.objects.exists())

    def test_the_same_message_id_is_stored_once(self):
        self.assertEqual(self.mail(), "stored")
        self.assertEqual(self.mail(), "duplicate")
        self.assertEqual(InquiryMessage.objects.count(), 1)

    def test_body_is_capped_attachments_are_names_only(self):
        self.mail(text="x" * 9000, attachments=["invoice.pdf", "pic.png"])
        msg = InquiryMessage.objects.get()
        self.assertEqual(len(msg.body), 4000)
        self.assertEqual(msg.attachment_names, "invoice.pdf\npic.png")
        ref = msg.conversation.external_id
        thread = self.get(f"{self.base}conversations/{ref}/").json()["messages"][0]
        self.assertEqual(thread["attachments"], [{"filename": "invoice.pdf"}, {"filename": "pic.png"}])
        self.assertEqual(thread["subject"], "Sizes")

    def test_loop_guard_the_stores_own_address_and_our_own_message_ids_are_dropped(self):
        self.assertEqual(self.mail(sender=f"Support <{FROM.upper()}>"), "dropped")
        self.assertEqual(self.mail(automated=True), "dropped")
        conv = make_email(self.site, ref=EM_A, email="maria@visitor.test")
        InquiryMessage.objects.create(site=self.site, conversation=conv, direction="out", sender_kind="owner",
                                      body="hi", external_id="out:<tok.abc@anas-store.test>")
        before = InquiryMessage.objects.count()
        self.assertEqual(self.mail(message_id="<tok.abc@anas-store.test>", sender="someone@else.test"), "dropped")
        self.assertEqual(InquiryMessage.objects.count(), before)

    @override_settings(EMAIL_MARKETING_ENABLED=False)
    def test_switch_off_stores_nothing(self):
        self.assertEqual(self.mail(), "dropped")
        self.assertFalse(InquiryMessage.objects.filter(direction="in").exists())

    def test_another_stores_conversation_is_never_listed_or_opened(self):
        make_email(self.ben_site, ref=EM_B, email="x@y.test")
        self.assertEqual(self.get(f"{self.base}conversations/{EM_B}/").status_code, 404)
        self.assertEqual(self.get(f"{self.base}conversations/?channel=email").json()["items"], [])


class WebhookTests(MarketingCase):
    url = "/v1/webhooks/email/inbound/"

    def event(self, **data):
        base = {"email_id": "em_abc123", "from": "Maria <maria@visitor.test>", "to": [f"support@{INBOUND}"],
                "subject": "Sizes", "message_id": "<w1@x>", "attachments": [{"filename": "a.pdf"}]}
        base.update(data)
        return json.dumps({"type": "email.received", "data": base}).encode()

    def hook(self, body, headers=None):
        return self.client.post(self.url, body, content_type="application/json", secure=True, **(headers or {}))

    def fetch(self, text="Do you have medium?", status=200, headers=None):
        mail_headers = headers or {}
        from unittest import mock
        calls = []

        def http(method, url, headers, body):
            calls.append((method, url))
            return status, {"text": text, "html": "", "headers": mail_headers}

        patch = mock.patch("apps.inquiries.email_inbound.default_transport", http)
        patch.start()
        self.addCleanup(patch.stop)
        return calls

    def test_bad_or_missing_signature_is_refused_and_nothing_stored(self):
        calls = self.fetch()
        body = self.event()
        self.assertEqual(self.hook(body).status_code, 401)
        bad = sign(body)
        bad["HTTP_SVIX_SIGNATURE"] = "v1,AAAA"
        self.assertEqual(self.hook(body, bad).status_code, 401)
        self.assertEqual(self.hook(body, sign(body, stamp=int(time.time()) - 4000)).status_code, 401)
        self.assertEqual(self.hook(body + b" ", sign(body)).status_code, 401)  # signed body differs
        self.assertEqual((calls, InquiryMessage.objects.count()), ([], 0))

    def test_good_signature_fetches_the_body_and_stores_it(self):
        calls = self.fetch()
        body = self.event()
        self.assertEqual(self.hook(body, sign(body)).status_code, 200)
        self.assertEqual(calls, [("GET", "https://api.resend.com/emails/receiving/em_abc123")])
        msg = InquiryMessage.objects.get()
        self.assertIn("Do you have medium?", msg.body)
        self.assertEqual(msg.attachment_names, "a.pdf")
        self.assertTrue(msg.conversation.unread)

    def test_references_header_from_the_fetched_mail_threads(self):
        conv = make_email(self.site, ref=EM_A, email="maria@visitor.test")
        conv.thread_token = "abcdef0123456789abcd"
        conv.save()
        self.fetch(headers={"References": "<abcdef0123456789abcd.1122334455667788@anas-store.test>"})
        body = self.event(**{"from": "alias@else.test"})
        self.hook(body, sign(body))
        self.assertEqual(conv.messages.filter(direction="in").count(), 2)

    def test_html_only_mail_is_stored_as_text(self):
        from unittest import mock
        http = lambda *a: (200, {"text": "", "html": "<p>Hi <b>there</b></p><script>x()</script>", "headers": {}})  # noqa: E731
        with mock.patch("apps.inquiries.email_inbound.default_transport", http):
            body = self.event()
            self.hook(body, sign(body))
        text = InquiryMessage.objects.get().body
        self.assertIn("Hi there", text)
        self.assertNotIn("<", text)
        self.assertNotIn("x()", text)

    def test_unreadable_body_asks_for_a_retry(self):
        self.fetch(status=404)
        body = self.event()
        self.assertEqual(self.hook(body, sign(body)).status_code, 503)

    def test_other_event_types_are_ignored(self):
        body = json.dumps({"type": "email.delivered", "data": {}}).encode()
        self.assertEqual(self.hook(body, sign(body)).status_code, 200)

    def test_a_bad_email_id_never_builds_a_url(self):
        calls = self.fetch()
        body = self.event(email_id="../domains")
        self.assertEqual(self.hook(body, sign(body)).status_code, 503)
        self.assertEqual(calls, [])

    @override_settings(EMAIL_MARKETING_ENABLED=False)
    def test_switch_off_is_404(self):
        body = self.event()
        self.assertEqual(self.hook(body, sign(body)).status_code, 404)

    @override_settings(EMAIL_MARKETING_WEBHOOK_SECRET="")
    def test_no_secret_fails_closed(self):
        body = self.event()
        self.assertEqual(self.hook(body, sign(body)).status_code, 401)


class FakeCommandTests(MarketingCase):
    def run_cmd(self, **kw):
        out = io.StringIO()
        call_command("email_fake_inbound", "--to", f"support@{INBOUND}", "--from", "maria@visitor.test",
                     "--subject", "Hi", "--text", "Hello there", stdout=out, **kw)
        return out.getvalue().strip()

    def test_delivers_a_fake_inbound_mail(self):
        self.assertEqual(self.run_cmd(), "stored")
        self.assertIn("Hello there", InquiryMessage.objects.get().body)

    @override_settings(EMAIL_MARKETING_TRANSPORT="resend")
    def test_refused_with_a_real_transport(self):
        with self.assertRaises(CommandError):
            self.run_cmd()


class ReplyComposeTests(MarketingCase):
    def reply(self, ref, key="key-12345678", text="Yes, medium is in stock.", base=None, client=None):
        return self.send("post", f"{base or self.base}conversations/{ref}/reply/",
                         {"text": text, "idempotency_key": key}, client=client)

    def compose(self, key="key-abcdefgh", base=None, client=None, **kw):
        data = {"email": "maria@visitor.test", "subject": "Your order", "text": "It shipped today.", "idempotency_key": key}
        data.update(kw)
        return self.send("post", f"{base or self.base}email/compose/", data, client=client)

    def test_reply_goes_out_from_the_store_identity_with_a_threading_message_id(self):
        conv = make_email(self.site, ref=EM_A, email="maria@visitor.test")
        body = self.reply(EM_A).json()
        self.assertEqual(body["state"], "sent")
        conv.refresh_from_db()
        self.assertTrue(conv.thread_token)  # generated when missing
        (out,) = email_transport.outbox
        self.assertEqual((out.to, out.from_addr, out.from_name), ("maria@visitor.test", FROM, "Ana's Store"))
        self.assertEqual(out.reply_to, FROM)
        self.assertEqual(out.bcc, "")  # off by default
        mid = out.headers["Message-ID"]
        self.assertRegex(mid, rf"^<{conv.thread_token}\.[0-9a-f]{{16}}@inbox\.anas-store\.test>$")
        self.assertEqual((out.subject, out.text), ("Re: Sizes", "Yes, medium is in stock."))
        msg = conv.messages.get(direction="out")
        self.assertEqual((msg.delivery_state, msg.body, msg.external_id), ("sent", "Yes, medium is in stock.", f"out:{mid}"))

    def test_bcc_only_when_the_owner_turned_it_on(self):
        make_email(self.site, ref=EM_A)
        StoreEmailSettings.objects.filter(site=self.site).update(bcc_sender=True)
        self.reply(EM_A)
        self.assertEqual(email_transport.outbox[0].bcc, FROM)

    def test_the_customers_answer_threads_back_by_references(self):
        conv = make_email(self.site, ref=EM_A, email="maria@visitor.test")
        self.reply(EM_A)
        mid = email_transport.outbox[0].headers["Message-ID"]
        self.assertEqual(email_inbound.receive(
            to=[f"support@{INBOUND}"], sender="maria.alias@visitor.test", subject="Re: Sizes", text="Thanks",
            message_id="<back1>", in_reply_to=mid, references=mid), "stored")
        self.assertEqual(conv.messages.filter(direction="in").count(), 2)
        # the BCC copy of our own message coming back through forwarding is dropped
        self.assertEqual(email_inbound.receive(
            to=[f"support@{INBOUND}"], sender="someone@x.test", message_id=mid, text="copy"), "dropped")

    def test_a_failed_send_is_a_failed_message_with_fixed_text(self):
        from unittest import mock
        make_email(self.site, ref=EM_A)
        with mock.patch("apps.notifications.email_transport.send", return_value=email_transport.SendResult(False, "", "rejected")):
            body = self.reply(EM_A).json()
        self.assertEqual(body["state"], "failed")
        self.assertEqual(InquiryMessage.objects.get(direction="out").delivery_state, "failed")

    def test_a_store_with_no_sender_is_sender_not_ready(self):
        StoreEmailSettings.objects.filter(site=self.site).update(from_address="")
        make_email(self.site, ref=EM_A)
        self.assertEqual(self.reply(EM_A).json()["error_code"], "sender_not_ready")
        self.assertEqual(email_transport.outbox, [])

    def test_a_retry_with_the_same_key_sends_once(self):
        make_email(self.site, ref=EM_A)
        self.reply(EM_A)
        self.assertEqual(self.reply(EM_A).json()["state"], "sent")
        self.assertEqual(len(email_transport.outbox), 1)

    def test_compose_to_a_member_opens_a_conversation_and_sends(self):
        body = self.compose().json()
        self.assertEqual(body["state"], "sent")
        conv = InquiryConversation.objects.get(external_id=body["ref"])
        (out,) = email_transport.outbox
        self.assertEqual((out.to, out.subject), ("maria@visitor.test", "Your order"))
        self.assertEqual((out.reply_to, out.from_addr), (FROM, FROM))
        msg = conv.messages.get()
        self.assertEqual((msg.body, msg.subject), ("It shipped today.", "Your order"))
        self.assertTrue(body["new_conversation"])
        self.assertFalse(conv.unread)

    def test_thread_carries_auth_flag_unverified_for_inbound_and_empty_for_composed(self):
        make_email(self.site, ref=EM_A, email="stranger@visitor.test")
        inbound = self.get(f"{self.base}conversations/{EM_A}/").json()
        self.assertEqual(inbound["auth_flag"], "unverified_sender")
        ref = self.compose().json()["ref"]
        composed = self.get(f"{self.base}conversations/{ref}/").json()
        self.assertEqual(composed["auth_flag"], "")

    def test_compose_reuses_the_members_conversation_and_is_idempotent(self):
        first = self.compose().json()["ref"]
        self.assertEqual(self.compose().json()["ref"], first)
        self.assertEqual(self.compose(key="key-second-1").json()["ref"], first)
        self.assertEqual(len(email_transport.outbox), 2)
        self.assertEqual(InquiryConversation.objects.count(), 1)

    def test_compose_key_reused_for_another_address_conflicts(self):
        Member.objects.create(site=self.site, full_name="Ana", mobile="+639170000003", email="ana@visitor.test")
        self.compose()
        self.assertEqual(self.compose(email="ana@visitor.test").status_code, 409)

    def test_compose_to_a_non_member_or_another_stores_member_is_404(self):
        Member.objects.create(site=self.ben_site, full_name="Ben's", mobile="+639170000004", email="bens@visitor.test")
        self.assertEqual(self.compose(email="bens@visitor.test").status_code, 404)
        self.assertEqual(self.compose(email="nobody@visitor.test").status_code, 404)
        self.assertEqual(email_transport.outbox, [])

    def test_compose_validation(self):
        self.assertEqual(self.compose(subject=" ").status_code, 422)
        self.assertEqual(self.compose(text="").status_code, 422)
        self.assertEqual(self.compose(email="nope").status_code, 422)
        self.assertEqual(self.compose(subject="a\nb" * 80).status_code, 422)
        self.assertEqual(self.compose(key="x").status_code, 422)

    def test_status(self):
        self.assertEqual(self.get(f"{self.base}email/status/").json(), {"available": True, "reply_ready": True, "max_length": 2000})

    @override_settings(EMAIL_MARKETING_ENABLED=False)
    def test_routes_are_404_while_the_switch_is_off(self):
        self.assertEqual(self.get(f"{self.base}email/status/").status_code, 404)
        self.assertEqual(self.compose().status_code, 404)

    def test_signed_out_is_refused(self):
        self.client.logout()
        from django.test import Client
        anon = Client()
        self.assertIn(anon.get(f"{self.base}email/status/", secure=True).status_code, (401, 403))

    def test_another_store_cannot_reach_or_reply_to_this_stores_email_conversation(self):
        make_email(self.site, ref=EM_A)
        self.assertEqual(self.reply(EM_A, base=self.ben_base, client=self.ben).status_code, 404)
        self.assertEqual(self.get(f"{self.ben_base}email/status/", client=self.ben).status_code, 200)
        self.assertEqual(self.compose(base=self.base, client=self.ben).status_code, 404)
        self.assertEqual(email_transport.outbox, [])


class InboxFlowTests(MarketingCase):
    def test_list_channel_email_thread_read_close_reopen_bulk_close(self):
        make_email(self.site, ref=EM_A, email="maria@visitor.test")
        self.assertEqual(len(self.get(f"{self.base}conversations/?channel=email").json()["items"]), 1)
        self.assertEqual(self.get(f"{self.base}conversations/?channel=nosms").json()["items"][0]["ref"], EM_A)
        self.assertEqual(self.get(f"{self.base}unread/?channel=email").json()["count"], 1)
        self.assertEqual(self.get(f"{self.base}conversations/{EM_A}/").status_code, 200)
        self.assertEqual(self.send("post", f"{self.base}conversations/{EM_A}/read/").json()["unread"], False)
        self.assertEqual(self.send("post", f"{self.base}conversations/{EM_A}/close/").json()["status"], "closed")
        self.assertEqual(self.get(f"{self.base}conversations/?channel=email&status=closed").json()["items"][0]["ref"], EM_A)
        self.assertEqual(self.send("post", f"{self.base}conversations/{EM_A}/reopen/").json()["status"], "open")
        self.assertEqual(self.send("post", f"{self.base}bulk-close/", {"refs": [EM_A]}).json()["closed"], 1)
        self.assertEqual(self.get(f"{self.base}conversations/?channel=email&q=medium").json()["items"][0]["ref"], EM_A)
        self.assertEqual(self.get(f"{self.base}conversations/?channel=bogus").status_code, 422)


class SettingsTests(MarketingCase):
    def put(self, client=None, base=None, **kw):
        data = {"from_address": "billing@anas-store.test", "from_name": "Ana Billing", "bcc_sender": True}
        data.update(kw)
        return self.send("put", f"{base or self.base}email/settings/", data, client=client)

    def test_read(self):
        body = self.get(f"{self.base}email/settings/").json()
        self.assertEqual((body["from_address"], body["inbound_domain"], body["bcc_sender"], body["ready"]),
                         (FROM, INBOUND, False, True))
        self.assertEqual(body["own_domains"], ["anas-store.test"])

    def test_update_saves_the_senders_but_never_the_inbound_domain(self):
        body = self.put(inbound_domain="evil.test").status_code
        self.assertEqual(body, 400)  # unknown field refused
        body = self.put().json()
        self.assertEqual((body["from_address"], body["from_name"], body["bcc_sender"]),
                         ("billing@anas-store.test", "Ana Billing", True))
        self.assertEqual(body["inbound_domain"], "anas-store.test")  # derived from the sender address

    def test_a_domain_another_store_receives_on_is_refused(self):
        StoreEmailSettings.objects.filter(site=self.ben_site).update(inbound_domain="anas-store.test")
        self.assertEqual(self.put().status_code, 422)

    def test_a_subdomain_of_an_own_domain_is_allowed_and_a_foreign_domain_is_not(self):
        self.assertEqual(self.put(from_address="a@mail.anas-store.test").status_code, 200)
        self.assertEqual(self.put(from_address="a@gmail.com").status_code, 422)
        self.assertEqual(self.put(from_address="a@evilanas-store.test").status_code, 422)
        self.assertEqual(self.put(from_address="nope").status_code, 422)
        self.assertEqual(self.put(from_name='A "B" <c>').status_code, 422)

    def test_an_active_custom_host_counts_as_an_own_domain_including_a_www_host(self):
        for host in ("santebarleyph.com", "www.santebarleyph.com"):
            with self.subTest(host=host):
                SiteCustomHost.objects.all().delete()
                SiteCustomHost.objects.create(host=host, site=self.ben_site)
                for address in ("support@inbox.santebarleyph.com", "hello@santebarleyph.com"):
                    resp = self.put(base=self.ben_base, client=self.ben, from_address=address)
                    self.assertEqual(resp.status_code, 200, address)
                    self.assertEqual(resp.json()["from_address"], address)
                self.assertEqual(self.put(base=self.ben_base, client=self.ben, from_address="a@other.test").status_code, 422)
                body = self.get(f"{self.ben_base}email/settings/", client=self.ben).json()
                self.assertEqual(body["own_domains"], ["santebarleyph.com"])

    def test_a_retired_custom_host_is_not_an_own_domain(self):
        SiteCustomHost.objects.create(host="santebarleyph.com", site=self.ben_site, state=SiteCustomHost.State.RETIRED)
        self.assertEqual(self.put(base=self.ben_base, client=self.ben, from_address="a@santebarleyph.com").status_code, 422)
        self.assertEqual(self.get(f"{self.ben_base}email/settings/", client=self.ben).json()["own_domains"], [])

    def test_blank_clears_the_sender(self):
        self.assertEqual(self.put(from_address="").json()["ready"], False)

    def test_the_other_store_cannot_use_this_stores_domain_and_settings_are_separate(self):
        self.assertEqual(self.put(base=self.ben_base, client=self.ben).status_code, 422)  # ben owns no domain
        self.assertEqual(self.get(f"{self.ben_base}email/settings/", client=self.ben).json()["from_address"], "hello@in.ben.test")
        self.assertEqual(self.get(f"{self.base}email/settings/").json()["from_address"], FROM)

    @override_settings(EMAIL_MARKETING_ENABLED=False)
    def test_switch_off_is_404(self):
        self.assertEqual(self.get(f"{self.base}email/settings/").status_code, 404)
        self.assertEqual(self.put().status_code, 404)


class IdentityHelperTests(MarketingCase):
    def test_store_identity_and_reply_to(self):
        self.assertEqual(email_transport.store_identity(self.site), (FROM, "Ana's Store"))
        self.assertEqual(email_transport.store_reply_to(self.site), FROM)

    @override_settings(EMAIL_PROMO_FROM_ADDRESS="promo@fallback.test", EMAIL_PROMO_FROM_NAME="Fallback")
    def test_a_store_with_no_row_falls_back_to_the_promo_identity(self):
        StoreEmailSettings.objects.filter(site=self.site).delete()
        self.assertEqual(email_transport.store_identity(self.site), ("promo@fallback.test", "Fallback"))
        self.assertEqual(email_transport.store_reply_to(self.site), "")
