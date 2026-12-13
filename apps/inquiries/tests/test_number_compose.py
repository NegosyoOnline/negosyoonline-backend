"""SMS-NEW-ANY-NUMBER (z8uq9mtbqy): the owner texts any valid Philippine mobile number, through the same compose route."""
from django.test import override_settings

from apps.inbox.models import Contact
from apps.inquiries.models import InquiryConversation, InquiryReply, InquirySmsOptOut
from apps.inquiries.tests.test_sms_inbox import MOBILE, SmsOwnerCase, make_member
from apps.notifications.models import SmsMessage

NEW = "+639641896268"
on = override_settings(STORE_CONTACTS_ENABLED=True)


class NumberComposeTests(SmsOwnerCase):
    def to(self, mobile, key="key-number-01", text="Hello from the store.", client=None, base=None, **extra):
        return self.send("post", f"{base or self.base}sms/compose/",
                         {"mobile": mobile, "text": text, "idempotency_key": key, **extra}, client=client)

    def test_a_never_seen_number_typed_with_spaces_opens_a_conversation_and_makes_no_contact(self):
        body = self.to("0964 189 6268").json()
        self.assertEqual((body["state"], body["new_conversation"]), ("sending", True))
        record = SmsMessage.objects.get()
        self.assertEqual((record.purpose, record.recipient, record.site_id), ("store_compose", NEW, self.site.pk))
        conversation = InquiryConversation.objects.get(site=self.site, provider="sms")
        self.assertEqual((conversation.contact_mobile, conversation.external_id), (NEW, body["ref"]))
        self.assertIsNone(conversation.member_id)
        self.assertFalse(Contact.objects.exists())
        again = self.to("+63 964-189-6268", key="key-number-02").json()
        self.assertEqual((again["ref"], again["new_conversation"]), (body["ref"], False))

    @on
    def test_a_number_that_is_a_store_contact_uses_the_contacts_name(self):
        Contact.objects.create(owner_kind="site", site=self.site, first_name="Lia", last_name="Sample", mobile=NEW,
                               created_by_account=self.site.account)
        self.assertEqual(self.to("09641896268").json()["state"], "sending")
        conversation = InquiryConversation.objects.get(site=self.site, provider="sms")
        self.assertEqual((conversation.contact_mobile, conversation.contact_name), (NEW, "Lia Sample"))
        self.assertEqual(Contact.objects.count(), 1)

    @on
    def test_another_stores_contact_is_not_used(self):
        Contact.objects.create(owner_kind="site", site=self.ben_site, first_name="Ben", last_name="Only", mobile=NEW,
                               created_by_account=self.ben_site.account)
        self.assertEqual(self.to("09641896268").json()["state"], "sending")
        conversation = InquiryConversation.objects.get(site=self.site, provider="sms")
        self.assertNotIn("Ben", conversation.contact_name or "")
        self.assertFalse(InquiryConversation.objects.filter(site=self.ben_site, contact_mobile=NEW).exists())

    def test_a_verified_member_number_links_the_member(self):
        make_member(self.site, "+639171234999", name="Member Nine")
        ref = self.to("0917 123 4999").json()["ref"]
        self.assertEqual(InquiryConversation.objects.get(external_id=ref).contact_name, "Member Nine")
        member_ref = self.compose().json()["ref"]
        self.assertNotEqual(member_ref, ref)
        self.assertEqual(self.to("09171234999", key="key-number-03").json()["ref"], ref)

    def test_an_unverified_member_number_is_not_linked(self):
        make_member(self.site, "+639171234888", state="unverified", name="Unverified One")
        ref = self.to("09171234888").json()["ref"]
        self.assertIsNone(InquiryConversation.objects.get(external_id=ref).member_id)

    def test_an_invalid_number_is_a_422_on_mobile(self):
        for bad in ("12345", "0964 189 626", "+14155550123", "abc", "", "+639001234567", "0900 123 4567"):
            response = self.to(bad, key="key-bad-0001")
            self.assertEqual(response.status_code, 422, (bad, response.content))
            self.assertEqual(response.json()["error"]["fields"]["mobile"], ["Enter a valid Philippine mobile number."], bad)
        self.assertFalse(SmsMessage.objects.exists())

    def test_two_ids_is_a_422(self):
        for extra in ({"member_id": self.member.public_id}, {"contact_id": "cont_x"}, {"prospect_mobile": NEW}):
            response = self.to("09641896268", **extra)
            self.assertEqual(response.status_code, 422, response.content)
        self.assertFalse(SmsMessage.objects.exists())

    def test_a_stopped_number_is_refused(self):
        InquirySmsOptOut.objects.create(site=self.site, mobile=NEW)
        self.error(self.to("09641896268"), 409, "opted_out")
        self.assertFalse(SmsMessage.objects.exists())

    def test_the_same_key_twice_sends_once_and_a_key_for_another_number_conflicts(self):
        first = self.to("09641896268").json()
        self.assertEqual(self.to("0964 189 6268").json()["ref"], first["ref"])
        self.assertEqual(SmsMessage.objects.count(), 1)
        self.assertEqual(InquiryReply.objects.filter(site=self.site).count(), 1)
        self.error(self.to("09171112233"), 409, "conflict")

    def test_with_the_sms_switch_off_it_is_not_found(self):
        with override_settings(INQUIRY_SMS_ENABLED=False):
            self.error(self.to("09641896268"), 404, "not_found")
        self.assertFalse(SmsMessage.objects.exists())
