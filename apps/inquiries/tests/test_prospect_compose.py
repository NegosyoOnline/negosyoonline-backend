"""PROSPECT-SMS-IN-APP (z8uq9mq80f): the Prospects drawer texts a number this store already holds as a
prospect, through the same compose route and path as a member or a contact."""
from apps.inquiries.models import InquiryConversation, InquirySmsOptOut
from apps.inquiries.tests.test_sms_inbox import MOBILE, OTHER_MOBILE, SmsOwnerCase, make_member
from apps.notifications.models import SmsMessage
from apps.pack import constants as C
from apps.pack.models import PackOrder, PackVisit

BUYER = "+639175550101"
VISITOR = "+639175550102"
CHATTER = "+639175550103"


class ProspectComposeTests(SmsOwnerCase):
    def to(self, mobile, key="key-prospect-01", text="Hello from the store.", client=None, base=None):
        return self.send(
            "post", f"{base or self.base}sms/compose/",
            {"prospect_mobile": mobile, "text": text, "idempotency_key": key}, client=client)

    def order(self, site, mobile):
        """A Xendit guest order (buyer mobile on the order, no member yet)."""
        return PackOrder.objects.create(
            site=site, order_number=f"SMP{mobile[-6:]}", price_centavos=C.PRICE_CENTAVOS, buyer_name="Buyer",
            buyer_mobile=mobile, idempotency_key=f"k-{site.pk}-{mobile}",
            payment_method="xendit", xendit_external_id=f"x-{site.pk}-{mobile}")

    def test_a_member_buyer_number_on_an_order_is_texted(self):
        member = make_member(self.site, VISITOR, state="unverified", name="Member Buyer")
        PackOrder.objects.create(
            site=self.site, member=member, order_number="SMP000001", price_centavos=C.PRICE_CENTAVOS, buyer_name="B",
            idempotency_key="k-member-order")
        self.assertEqual(self.to(VISITOR).json()["state"], "sending")

    def test_a_pack_order_buyer_number_is_texted_then_the_second_send_reuses_the_conversation(self):
        self.order(self.site, BUYER)
        first = self.to(BUYER).json()
        self.assertEqual((first["state"], first["new_conversation"]), ("sending", True))
        record = SmsMessage.objects.get()
        self.assertEqual((record.purpose, record.recipient, record.site_id), ("store_compose", BUYER, self.site.pk))
        again = self.to(BUYER, key="key-prospect-02", text="Second.").json()
        self.assertEqual((again["ref"], again["new_conversation"]), (first["ref"], False))
        self.assertEqual(InquiryConversation.objects.filter(site=self.site, provider="sms").count(), 1)

    def test_a_visit_contact_number_is_texted(self):
        PackVisit.objects.create(site=self.site, visitor_ref="v" * 16, contact_mobile=VISITOR)
        self.assertEqual(self.to(VISITOR).json()["state"], "sending")

    def test_a_stored_inquiry_conversation_number_is_texted(self):
        InquiryConversation.objects.create(
            site=self.site, provider="email", external_id="em_prospect_1", contact_mobile=CHATTER)
        self.assertEqual(self.to(CHATTER).json()["state"], "sending")

    def test_a_member_number_joins_the_members_conversation(self):
        member = make_member(self.site, OTHER_MOBILE, name="Other Member")
        PackVisit.objects.create(site=self.site, visitor_ref="w" * 16, contact_mobile=OTHER_MOBILE)
        ref = self.compose(member=member, key="key-member-01").json()["ref"]
        body = self.to(OTHER_MOBILE).json()
        self.assertEqual((body["ref"], body["new_conversation"]), (ref, False))

    def test_an_unknown_number_is_not_found(self):
        self.error(self.to("+639175559999"), 404, "not_found")
        self.assertFalse(SmsMessage.objects.exists())

    def test_another_stores_prospect_number_is_not_found(self):
        self.order(self.ben_site, BUYER)
        self.error(self.to(BUYER), 404, "not_found")
        self.assertFalse(SmsMessage.objects.exists())

    def test_a_number_that_is_not_a_mobile_is_not_found(self):
        PackVisit.objects.create(site=self.site, visitor_ref="x" * 16, contact_mobile="0917")
        self.error(self.to("0917"), 404, "not_found")

    def test_a_non_owner_is_refused(self):
        self.order(self.site, BUYER)
        response = self.to(BUYER, client=self.ben)
        self.assertIn(response.status_code, (403, 404))
        self.assertFalse(SmsMessage.objects.exists())

    def test_a_stopped_number_is_refused(self):
        self.order(self.site, BUYER)
        InquirySmsOptOut.objects.create(site=self.site, mobile=BUYER)
        self.error(self.to(BUYER), 409, "opted_out")
        self.assertFalse(SmsMessage.objects.exists())

    def test_the_same_key_twice_sends_once(self):
        self.order(self.site, BUYER)
        first = self.to(BUYER).json()
        self.assertEqual(self.to(BUYER).json()["ref"], first["ref"])
        self.assertEqual(SmsMessage.objects.count(), 1)

    def test_two_targets_or_none_is_a_422(self):
        self.order(self.site, BUYER)
        for extra in ({"prospect_mobile": BUYER, "member_id": self.member.public_id}, {}):
            response = self.send("post", self.base + "sms/compose/", {"text": "Hi", "idempotency_key": "key-both-001", **extra})
            self.assertEqual(response.status_code, 422, response.content)
        self.assertFalse(SmsMessage.objects.exists())
