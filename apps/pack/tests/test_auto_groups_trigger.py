"""AUTO-GROUPS (z8uq9mn888): a verified Membership Pack (bank proof approved, or Xendit paid) puts the buyer in the
store's Members group, after the commit. A pending or rejected order does not."""
from django.test import override_settings

from apps.inbox.models import Contact, ContactGroup
from apps.pack import constants as C, review
from apps.pack.tests.test_member_pack import MemberPackCase
from apps.pack.tests.xendit_base import XenditPackCase

on = override_settings(SANTE_AUTO_GROUPS_ENABLED=True, MEMBERS_ENABLED=True, PACK_ENABLED=True)


def members_group(site):
    return ContactGroup.objects.create(owner_kind="site", site=site, name="Members", auto_fill="member")


@on
class BankProofTests(MemberPackCase):
    def test_approve_puts_the_buyer_in_members_and_placing_or_rejecting_does_not(self):
        group = members_group(self.site)
        self.assertFalse(Contact.objects.exists())
        self.reject()
        self.assertFalse(Contact.objects.exists())
        with self.captureOnCommitCallbacks(execute=True):
            review.approve(self.owner, self.site, self.order.pk, state_version=self.order.state_version)
        self.assertEqual(set(Contact.objects.filter(groups=group).values_list("mobile", flat=True)), {self.member.mobile})
        self.assertTrue(Contact.objects.get(mobile=self.member.mobile).auto_created)

    def test_off_nothing_happens(self):
        members_group(self.site)
        with override_settings(SANTE_AUTO_GROUPS_ENABLED=False), self.captureOnCommitCallbacks(execute=True):
            review.approve(self.owner, self.site, self.order.pk, state_version=self.order.state_version)
        self.assertFalse(Contact.objects.exists())


@on
@override_settings(XENDIT_ENABLED=True, XENDIT_FAKE=True)
class XenditPaidTests(XenditPackCase):
    def test_a_paid_event_puts_the_buyer_in_members(self):
        group = members_group(self.site)
        _, _, order = self.placed_xendit()
        self.assertFalse(Contact.objects.exists())
        with self.captureOnCommitCallbacks(execute=True):
            response = self.webhook(order)
        self.assertEqual(response.status_code, 200, response.content)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, C.VERIFIED)
        self.assertEqual(
            set(Contact.objects.filter(groups=group).values_list("mobile", flat=True)), {order.member.mobile})
