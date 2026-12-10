"""z8uq9mrxeg: the owner's Santé Dashboard Email Marketing routes (inquiries/email/status|compose) and the
member search's unmasked `email`, behind the S0 owner gate, for the store's own members only."""
from django.core.cache import cache
from django.test import override_settings

from apps.inbox.tests.base import inbox_on
from apps.domains.models import DomainRegistration
from apps.inquiries.models import InquiryConversation, StoreEmailSettings
from apps.inquiries.tests.test_comments import CommentsTestCase
from apps.members import sessions
from apps.members.tests.test_owner_link import link
from apps.members.tests.test_owner_routes import new_member
from apps.notifications import email_transport
from apps.storefront.tests.base import SECRET

HOST = "anas-store.negosyotest.com"
BASE = "/storefront/v1/member/owner/"


@inbox_on
@override_settings(
    BILLING_ENABLED=True, MEMBERS_ENABLED=True, STOREFRONT_ENABLED=True, STOREFRONT_SERVER_SECRET=SECRET,
    EMAIL_MARKETING_ENABLED=True,
)
class OwnerEmailCase(CommentsTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        email_transport.clear_outbox()
        self.addCleanup(email_transport.clear_outbox)
        from django.utils import timezone
        DomainRegistration.objects.create(site=self.site, name="anas-store.test", state="succeeded",
                                          register_sent_at=timezone.now(), send_count=1)
        StoreEmailSettings.objects.create(site=self.site, from_address="support@anas-store.test")
        self.owner = new_member(self.site, name="Olive Owner", email="olive@buyer.test")
        self.buyer = new_member(self.site, name="Bea Buyer", email="bea@buyer.test")
        link(self.site, self.owner)
        self.token = sessions.create_session(self.site, self.owner)[1]
        self.buyer_token = sessions.create_session(self.site, self.buyer)[1]

    def o(self, tail, token=None, **fields):
        body = {"host": HOST, "token": self.token if token is None else token, **fields}
        return self.client.post(BASE + tail, body, content_type="application/json", secure=True,
                                HTTP_AUTHORIZATION=f"Bearer {SECRET}", HTTP_X_REAL_IP="198.51.100.200")

    def compose(self, **kw):
        data = {"email": "bea@buyer.test", "subject": "Hello", "text": "Hi Bea", "idempotency_key": "key-12345678"}
        data.update(kw)
        return self.o("inquiries/email/compose/", **data)

    def test_status_and_compose_for_the_owner(self):
        self.assertEqual(self.o("inquiries/email/status/").json()["available"], True)
        body = self.compose().json()
        self.assertEqual((body["state"], body["new_conversation"]), ("sent", True))
        self.assertTrue(body["ref"].startswith("em_"))
        (out,) = email_transport.outbox
        self.assertEqual((out.to, out.subject), ("bea@buyer.test", "Hello"))
        self.assertEqual(InquiryConversation.objects.get(external_id=body["ref"]).site, self.site)

    def test_a_member_who_is_not_the_owner_gets_404(self):
        self.assertEqual(self.o("inquiries/email/status/", token=self.buyer_token).status_code, 404)
        self.assertEqual(self.compose().status_code, 200)
        self.assertEqual(self.o("inquiries/email/compose/", token=self.buyer_token, email="bea@buyer.test",
                                subject="x", text="y", idempotency_key="key-87654321").status_code, 404)
        self.assertEqual(len(email_transport.outbox), 1)

    def test_settings_read_and_update_for_the_owner_only(self):
        self.assertEqual(self.o("inquiries/email/settings/").json()["from_address"], "support@anas-store.test")
        body = self.o("inquiries/email/settings/update/", from_address="hello@anas-store.test", from_name="Ana",
                      bcc_sender=True).json()
        self.assertEqual((body["from_address"], body["bcc_sender"]), ("hello@anas-store.test", True))
        self.assertEqual(self.o("inquiries/email/settings/update/", from_address="x@gmail.com").status_code, 422)
        self.assertEqual(self.o("inquiries/email/settings/update/", from_name="x").status_code, 400)
        self.assertEqual(self.o("inquiries/email/settings/", token=self.buyer_token).status_code, 404)
        self.assertEqual(self.o("inquiries/email/settings/update/", token=self.buyer_token,
                                from_address="hello@anas-store.test").status_code, 404)

    def test_missing_fields_are_400(self):
        self.assertEqual(self.o("inquiries/email/compose/", email="bea@buyer.test").status_code, 400)

    @override_settings(EMAIL_MARKETING_ENABLED=False)
    def test_switch_off_is_404(self):
        self.assertEqual(self.o("inquiries/email/status/").status_code, 404)
        self.assertEqual(self.compose().status_code, 404)

    def test_member_search_returns_email_only_while_the_switch_is_on_and_only_this_stores(self):
        other = self.other_site()
        new_member(other, name="Bea Elsewhere", email="bea.elsewhere@ben.test")
        found = self.o("members/", q="Bea").json()["members"]
        self.assertEqual([m["email"] for m in found], ["bea@buyer.test"])
        with override_settings(EMAIL_MARKETING_ENABLED=False):
            self.assertNotIn("email", self.o("members/", q="Bea").json()["members"][0])
