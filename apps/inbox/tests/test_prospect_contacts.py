"""PROSPECT-CONTACT-OWNER-AND-DELETE (z8uq9mtbwh, option B): a funnel visitor's mobile becomes ONE auto-created Contact, in the
referrer member's own list, or the store's when there is no referrer (or the referrer is the store owner). Never both, never an error
in the visitor flow, and the backfill command is a dry run unless --apply."""
from io import StringIO
from unittest import mock

from django.core.management import call_command

from apps.inbox import contact_main_group, prospect_contacts
from apps.inbox.models import Contact
from apps.pack.models import PackOrder, PackVisit
from apps.pack.tests.test_referral import ReferralMixin
from apps.pack.tests.test_visits import VisitBase
from apps.sites.models import Site

NUMBER = "09171230001"
E164 = "+639171230001"


class ProspectBase(ReferralMixin, VisitBase):
    def save(self, ref, name="Maria Santos", mobile=NUMBER):
        response = self.call("contact/", ref=ref, full_name=name, mobile=mobile)
        self.assertEqual(response.status_code, 200, response.content)

    def mine(self, member):
        return Contact.objects.filter(owner_kind="member", member=member, mobile=E164)

    def store(self):
        return Contact.objects.filter(owner_kind="site", site=self.site, mobile=E164)


class VisitorFlowTests(ProspectBase):
    def test_a_referred_visitor_becomes_the_members_own_contact_and_not_the_stores(self):
        ana = self.make_referrer()
        self.save(self.begin(referrer="AnaRef"))
        contact = self.mine(ana).get()
        self.assertEqual((contact.first_name, contact.last_name, contact.auto_created), ("Maria", "Santos", True))
        self.assertFalse(self.store().exists())
        self.assertEqual(contact.groups.count(), 0)

    def test_a_visitor_with_no_referrer_becomes_the_stores_contact(self):
        self.save(self.begin())
        contact = self.store().get()
        self.assertEqual((contact.created_by_account_id, contact.auto_created), (self.site.account_id, True))
        self.assertFalse(Contact.objects.filter(owner_kind="member").exists())

    def test_the_store_owners_own_link_is_the_stores_list(self):
        owner = self.make_referrer(username="OwnerRef", mobile="09179990009", email="owner.ref@buyer.test")
        Site.objects.filter(pk=self.site.pk).update(owner_member=owner)
        self.site.refresh_from_db()
        self.save(self.begin(referrer="OwnerRef"))
        self.assertTrue(self.store().exists())
        self.assertFalse(self.mine(owner).exists())

    def test_a_number_already_in_that_list_is_left_unchanged(self):
        ana = self.make_referrer()
        ref = self.begin(referrer="AnaRef")
        self.save(ref, name="First One")
        Contact.objects.filter(member=ana, mobile=E164).update(first_name="Edited", last_name="Name")
        self.save(ref, name="Someone Else")
        self.assertEqual(self.mine(ana).count(), 1)
        self.assertEqual(self.mine(ana).get().first_name, "Edited")

    def test_a_second_visitor_with_the_same_number_does_not_add_a_second_contact(self):
        ana = self.make_referrer()
        self.save(self.begin(referrer="AnaRef", ip="203.0.113.61"))
        self.save(self.begin(referrer="AnaRef", ip="203.0.113.62"), name="Again")
        self.assertEqual(self.mine(ana).count(), 1)

    def test_no_name_uses_the_mobile_and_a_single_name_has_no_last_name(self):
        self.save(self.begin(), name="")
        self.assertEqual(self.store().get().first_name, E164)
        Contact.objects.all().delete()
        self.save(self.begin(ip="203.0.113.63"), name="Maria")
        contact = self.store().get()
        self.assertEqual((contact.first_name, contact.last_name), ("Maria", ""))

    def test_a_visit_with_a_name_only_makes_no_contact(self):
        response = self.call("contact/", ref=self.begin(), full_name="Maria")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Contact.objects.exists())

    def test_a_failure_is_logged_and_never_reaches_the_visitor(self):
        ref = self.begin()
        with mock.patch.object(prospect_contacts, "upsert", side_effect=RuntimeError("boom")), \
                self.assertLogs("apps.inbox.prospect_contacts", level="WARNING"):
            self.save(ref)
        self.assertEqual(self.row(ref).contact_mobile, NUMBER)
        self.assertFalse(Contact.objects.exists())

    def test_the_chat_mobile_makes_the_contact_too(self):
        from apps.pack import visits
        ana = self.make_referrer()
        ref = self.begin(referrer="AnaRef")
        self.assertTrue(visits.note_chat_contact(self.site, ref, mobile=NUMBER))
        self.assertTrue(self.mine(ana).exists())

    def test_a_buyers_mobile_on_an_order_makes_the_contact(self):
        from apps.pack import visits
        ana = self.make_referrer()
        ref = self.begin(referrer="AnaRef")
        self.placed()
        order = PackOrder.objects.get()
        PackOrder.objects.filter(pk=order.pk).update(
            member=None, payment_method="xendit", xendit_external_id="ext-prospect-1", buyer_mobile="09171230077", buyer_name="Buyer One")
        order.refresh_from_db()
        self.assertTrue(visits.link_order(self.site, ref, order))
        self.assertTrue(Contact.objects.filter(owner_kind="member", member=ana, mobile="+639171230077", first_name="Buyer").exists())
        self.assertFalse(Contact.objects.filter(owner_kind="site", mobile="+639171230077").exists())

    def test_an_overseas_visitor_number_is_kept_as_e164(self):
        self.save(self.begin(), mobile="+14155550132")
        self.assertTrue(Contact.objects.filter(owner_kind="site", mobile="+14155550132").exists())


class BackfillTests(ProspectBase):
    def run_command(self, *args):
        out = StringIO()
        call_command("inbox_prospect_contacts", *args, stdout=out)
        return out.getvalue()

    def seed(self):
        ana = self.make_referrer()
        mine = self.begin(referrer="AnaRef", ip="203.0.113.71")
        plain = self.begin(ip="203.0.113.72")
        PackVisit.objects.filter(visitor_ref=mine).update(contact_name="Mia Lopez", contact_mobile="09171230011")
        PackVisit.objects.filter(visitor_ref=plain).update(contact_name="", contact_mobile="09171230012")
        return ana

    def test_a_dry_run_counts_and_writes_nothing(self):
        self.seed()
        text = self.run_command()
        self.assertIn("DRY RUN", text)
        self.assertIn("would-create 2", text)
        self.assertFalse(Contact.objects.filter(auto_created=True, mobile__in=["+639171230011", "+639171230012"]).exists())
        self.assertNotIn("09171230011", text)

    def test_apply_writes_to_the_right_lists_and_a_second_run_changes_nothing(self):
        ana = self.seed()
        self.assertIn("created 2", self.run_command("--apply"))
        self.assertTrue(Contact.objects.filter(owner_kind="member", member=ana, mobile="+639171230011", first_name="Mia", last_name="Lopez").exists())
        self.assertTrue(Contact.objects.filter(owner_kind="site", site=self.site, mobile="+639171230012", first_name="+639171230012").exists())
        self.assertFalse(Contact.objects.filter(owner_kind="site", mobile="+639171230011").exists())
        before = Contact.objects.count()
        again = self.run_command("--apply")
        self.assertNotIn("created", again)
        self.assertEqual(Contact.objects.count(), before)

    def test_an_invalid_number_is_skipped_and_counted(self):
        PackVisit.objects.create(site=self.site, visitor_ref="B" * 22, contact_mobile="+631234")
        self.assertIn("skipped-invalid 1", self.run_command())
