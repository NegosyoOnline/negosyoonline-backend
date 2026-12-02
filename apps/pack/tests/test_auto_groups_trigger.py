"""AUTO-GROUPS (z8uq9mn888): a verified Membership Pack (bank proof approved, or Xendit paid) puts the buyer in the
store's Members group, after the commit. A pending or rejected order does not."""
from django.test import override_settings

from apps.inbox import auto_groups
from apps.inbox.models import Contact, ContactGroup
from apps.members.models import Member
from apps.pack import constants as C, review
from apps.pack.tests.test_member_pack import MemberPackCase
from apps.pack.tests.xendit_base import XenditPackCase

# The groups are read straight after the event, so the follow-up task must run inline; settings only turn Celery
# eager when REDIS_URL is unset, so force it here.
on = override_settings(SANTE_AUTO_GROUPS_ENABLED=True, MEMBERS_ENABLED=True, PACK_ENABLED=True,
                       CELERY_TASK_ALWAYS_EAGER=True, CELERY_TASK_EAGER_PROPAGATES=True)


def members_group(site):
    return ContactGroup.objects.create(owner_kind="site", site=site, name="Members", auto_fill="member")


@on
class BankProofTests(MemberPackCase):
    def test_approve_puts_the_buyer_in_members_and_placing_or_rejecting_does_not(self):
        group = members_group(self.site)
        self.assertFalse(Contact.objects.exists())
        self.reject()
        self.assertFalse(Contact.objects.exists())
        Member.objects.filter(pk=self.member.pk).update(mobile_state="verified")  # the buyer proved the number
        with self.captureOnCommitCallbacks(execute=True):
            review.approve(self.owner, self.site, self.order.pk, state_version=self.order.state_version)
        self.assertEqual(set(Contact.objects.filter(groups=group).values_list("mobile", flat=True)), {self.member.mobile})
        self.assertTrue(Contact.objects.get(mobile=self.member.mobile).auto_created)

    def test_off_nothing_happens(self):
        members_group(self.site)
        Member.objects.filter(pk=self.member.pk).update(mobile_state="verified")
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
        self.assertFalse(Contact.objects.exists())  # the number is not proven yet: nobody is placed
        Member.objects.filter(pk=order.member_id).update(mobile_state="verified")
        order.member.refresh_from_db()
        with self.captureOnCommitCallbacks(execute=True):
            auto_groups.member_changed(order.member)  # what confirming the number does
        self.assertEqual(
            set(Contact.objects.filter(groups=group).values_list("mobile", flat=True)), {order.member.mobile})
