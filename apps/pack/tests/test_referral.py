"""Partner HQ referral tracking on the pack side (ClickUp z8uq9mnumq): the first touch on a visit, the order
and the member taking the referrer at placement (bank) or at payment (Xendit), self-referral, other sites,
the username set at Mark registered, and the retention of the new fields."""
from apps.members import referral
from apps.members.models import Member
from apps.pack import constants as C
from apps.pack.models import PackOrder, PackVisit
from apps.pack.tests.base import EMAIL, OTHER_HOST
from apps.pack.tests.test_registered_notice import RegistrationBase
from apps.pack.tests.test_visits import VisitBase
from apps.pack.tests.xendit_base import XenditPackCase
from apps.members import services as members


def give_username(member, username):
    Member.objects.filter(pk=member.pk).update(referral_username=username)
    member.refresh_from_db()
    return member


class ReferralMixin:
    def make_referrer(self, site=None, username="AnaRef", mobile="09179990001", email="ana.ref@buyer.test"):
        member = members.create_member(site or self.site, full_name="Ana Referrer", mobile=mobile, email=email)
        return give_username(member, username)


class FirstTouchTests(ReferralMixin, VisitBase):
    def test_a_new_visit_keeps_the_referrer_in_any_case(self):
        ana = self.make_referrer()
        ref = self.begin(referrer="anaREF")
        self.assertEqual(self.row(ref).referrer, ana)

    def test_the_first_referrer_stays_and_a_later_one_does_not_replace_it(self):
        ana = self.make_referrer()
        self.make_referrer(username="BenRef", mobile="09179990002", email="ben.ref@buyer.test")
        ref = self.begin(referrer="AnaRef")
        self.assertEqual(self.begin(ref=ref, referrer="BenRef"), ref)
        self.assertEqual(self.row(ref).referrer, ana)

    def test_a_visit_with_none_takes_the_first_referrer_it_sees_later(self):
        ana = self.make_referrer()
        ref = self.begin()
        self.assertIsNone(self.row(ref).referrer)
        self.begin(ref=ref, referrer="AnaRef")
        self.assertEqual(self.row(ref).referrer, ana)

    def test_unknown_blank_other_site_and_erased_are_ignored_silently(self):
        self.make_referrer(site=self.other_site, username="BenOnly", mobile="09179990003", email="b@buyer.test")
        gone = self.make_referrer(username="Gone1", mobile="09179990004", email="g@buyer.test")
        Member.objects.filter(pk=gone.pk).update(full_name="")
        for typed in ("nobody", "", "BenOnly", "Gone1"):
            with self.subTest(typed=typed):
                ref = self.begin(referrer=typed)
                self.assertIsNone(self.row(ref).referrer)
        self.assertEqual(PackVisit.objects.filter(referrer__isnull=False).count(), 0)

    def test_the_other_stores_visit_never_takes_this_stores_referrer(self):
        self.make_referrer()
        ref = self.begin(host=OTHER_HOST, referrer="AnaRef")
        self.assertIsNone(self.row(ref, self.other_site).referrer)


class PlaceTests(ReferralMixin, VisitBase, XenditPackCase):
    def visit_by(self, username="AnaRef"):
        return self.begin(referrer=username)

    def test_a_bank_order_takes_the_visits_referrer_and_so_does_its_new_member(self):
        ana = self.make_referrer()
        ref = self.visit_by()
        token = self.start()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.place(token, visitor_ref=ref)
        self.assertEqual(response.status_code, 200, response.content)
        order = PackOrder.objects.get()
        self.assertEqual(order.referred_by, ana)
        self.assertEqual(order.member.referred_by, ana)
        # a replay changes nothing and does not fail
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.place(token, visitor_ref=ref).status_code, 200)
        self.assertEqual(PackOrder.objects.get().referred_by, ana)

    def test_an_order_with_no_referred_visit_has_no_referrer(self):
        self.make_referrer()
        ref = self.begin()
        token = self.start()
        with self.captureOnCommitCallbacks(execute=True):
            self.place(token, visitor_ref=ref)
        order = PackOrder.objects.get()
        self.assertEqual((order.referred_by, order.member.referred_by), (None, None))

    def test_a_member_keeps_the_first_referrer_when_a_second_order_names_another(self):
        ana = self.make_referrer()
        first = PackOrder.objects.create(
            site=self.site, member=members.create_member(self.site, full_name="Bo Buyer", mobile="09170001111",
                                                         email="bo@buyer.test"),
            order_number="SMP00001", price_centavos=C.PRICE_CENTAVOS, buyer_name="Bo", payment_status=C.REJECTED, idempotency_key="f", referred_by=ana)
        other = self.make_referrer(username="BenRef", mobile="09179990002", email="ben.ref@buyer.test")
        first.referred_by = ana
        self.assertTrue(referral.apply_to_member(first, first.member))
        first.referred_by = other
        self.assertFalse(referral.apply_to_member(first, first.member))
        first.member.refresh_from_db()
        self.assertEqual(first.member.referred_by, ana)

    def test_a_xendit_order_carries_the_referrer_and_the_member_made_at_payment_takes_it(self):
        ana = self.make_referrer()
        ref = self.visit_by()
        token = self.start()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.place_xendit(token, visitor_ref=ref)
        self.assertEqual(response.status_code, 200, response.content)
        order = PackOrder.objects.get()
        self.assertEqual((order.referred_by, order.member_id), (ana, None))
        with self.captureOnCommitCallbacks(execute=True):
            self.webhook(order)
        order.refresh_from_db()
        self.assertEqual(order.member.referred_by, ana)
        self.assertEqual(Member.objects.get(pk=order.member_id).referred_by_id, ana.pk)

    def test_the_referral_does_not_cross_sites(self):
        self.make_referrer(site=self.other_site, username="BenOnly", mobile="09179990003", email="b@buyer.test")
        ref = self.begin(referrer="BenOnly")
        self.assertIsNone(self.row(ref).referrer)
        token = self.start()
        with self.captureOnCommitCallbacks(execute=True):
            self.place(token, visitor_ref=ref)
        self.assertIsNone(PackOrder.objects.get().referred_by)


class SelfReferralTests(ReferralMixin, XenditPackCase):
    """A referrer who is the buyer: the same member, or the same mobile on a Xendit order that has no member yet.
    (A buyer cannot normally reuse a member's contact at the checkout; these call the hook as placement does.)"""

    def order(self, n, **fields):
        return PackOrder.objects.create(
            site=self.site, order_number=f"SMP{n:05d}", price_centavos=C.PRICE_CENTAVOS, buyer_name="Buyer",
            payment_method=C.XENDIT, xendit_external_id=f"ext-{n}", payment_status=C.AWAITING_XENDIT,
            idempotency_key=f"k{n}", **fields)

    def test_the_same_member_is_ignored(self):
        ana = self.make_referrer()
        order = PackOrder.objects.create(
            site=self.site, member=ana, order_number="SMP00001", price_centavos=C.PRICE_CENTAVOS, buyer_name="Ana",
            payment_status=C.PENDING_REVIEW, idempotency_key="k1")
        PackVisit.objects.create(site=self.site, visitor_ref="a" * 16, referrer=ana, order=order)
        self.assertIsNone(referral.attach_referrer(order))
        order.refresh_from_db(), ana.refresh_from_db()
        self.assertEqual((order.referred_by, ana.referred_by), (None, None))

    def test_the_same_mobile_is_ignored_before_the_member_exists(self):
        ana = self.make_referrer(mobile="+639171234567")
        order = self.order(1, buyer_mobile="+639171234567", buyer_email="x@buyer.test")
        PackVisit.objects.create(site=self.site, visitor_ref="a" * 16, referrer=ana, order=order)
        self.assertIsNone(referral.attach_referrer(order))
        order.refresh_from_db()
        self.assertIsNone(order.referred_by)

    def test_a_different_mobile_is_attached_and_then_the_new_member_takes_it(self):
        ana = self.make_referrer(mobile="+639171234567")
        order = self.order(1, buyer_mobile="+639170000077", buyer_email="x@buyer.test")
        PackVisit.objects.create(site=self.site, visitor_ref="a" * 16, referrer=ana, order=order)
        self.assertEqual(referral.attach_referrer(order), ana)
        order.refresh_from_db()
        self.assertEqual(order.referred_by, ana)
        buyer = members.create_member(self.site, full_name="Bo Buyer", mobile="09170000077", email="x@buyer.test")
        self.assertTrue(referral.apply_to_member(order, buyer))
        buyer.refresh_from_db()
        self.assertEqual(buyer.referred_by, ana)
        self.assertFalse(referral.apply_to_member(order, ana))  # never oneself

    def test_an_erased_referrer_is_ignored(self):
        ana = self.make_referrer(mobile="+639171234567")
        order = self.order(1, buyer_mobile="+639170000077", buyer_email="x@buyer.test")
        PackVisit.objects.create(site=self.site, visitor_ref="a" * 16, referrer=ana, order=order)
        Member.objects.filter(pk=ana.pk).update(full_name="")
        self.assertIsNone(referral.attach_referrer(order))


class MarkRegisteredUsernameTests(RegistrationBase):
    def test_marking_registered_sets_the_desired_username(self):
        reg = self.in_registration()
        self.assertEqual(self.mark(reg).status_code, 200)
        reg.member.refresh_from_db()
        self.assertEqual(reg.member.referral_username, "mariasantos90")

    def test_a_held_desired_name_is_not_swapped_for_the_alternate(self):  # z8uq9mph5q: exact name or blank
        reg = self.in_registration()
        holder = Member.objects.create(
            site=self.site, full_name="Holder", mobile="+639170009999", email="h@buyer.test",
            referral_username="MariaSantos90")
        self.assertEqual(self.mark(reg).status_code, 200)
        reg.member.refresh_from_db()
        self.assertEqual(reg.member.referral_username, "")
        holder.refresh_from_db()
        self.assertEqual(holder.referral_username, "MariaSantos90")

    def test_no_username_when_both_are_held_and_the_mark_still_succeeds(self):
        reg = self.in_registration()
        for n, name in enumerate(("mariasantos90", "MSANTOS1990")):
            Member.objects.create(site=self.site, full_name="H", mobile=f"+63917000900{n}", email=f"h{n}@buyer.test",
                                  referral_username=name)
        self.assertEqual(self.mark(reg).status_code, 200)
        reg.member.refresh_from_db()
        self.assertEqual(reg.member.referral_username, "")

    def test_the_same_username_held_in_another_site_is_no_clash(self):
        reg = self.in_registration()
        _, bens_site, *_ = self.other_site()
        Member.objects.create(site=bens_site, full_name="B", mobile="+639170009998", email="b@buyer.test",
                              referral_username="mariasantos90")
        self.assertEqual(self.mark(reg).status_code, 200)
        reg.member.refresh_from_db()
        self.assertEqual(reg.member.referral_username, "mariasantos90")

