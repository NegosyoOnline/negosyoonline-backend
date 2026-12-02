"""AUTO-GROUPS (z8uq9mn888): each place that changes a member's status or mobile tells the store's auto-fill groups,
after the commit, and a failure there never breaks the caller. Every name and number is made up."""
from types import SimpleNamespace
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import override_settings
from django.utils import timezone

from apps.common import test_data_deletion
from apps.inbox import auto_groups
from apps.inbox.models import Contact, ContactGroup
from apps.members import claim as claim_module, contact_change, services
from apps.members.models import DistributorInvite, Member
from apps.members.tests import test_claim
from apps.members.tests.base import MembersTestCase

# The groups are read straight after the event, so the follow-up task must run inline; settings only turn Celery
# eager when REDIS_URL is unset, so force it here.
on = override_settings(SANTE_AUTO_GROUPS_ENABLED=True, CELERY_TASK_ALWAYS_EAGER=True, CELERY_TASK_EAGER_PROPAGATES=True)


def link_all(site):
    return {status: ContactGroup.objects.create(owner_kind="site", site=site, name=label, auto_fill=status)
            for status, label in (("member", "Members"), ("distributor", "Distributors"),
                                  ("executive_director", "Executive Directors"), ("diamond_ed", "Diamond ED"))}


def mobiles(group):
    return set(Contact.objects.filter(groups=group).values_list("mobile", flat=True))


@on
class ServiceTriggerTests(MembersTestCase):
    def setUp(self):
        super().setUp()
        self.groups = link_all(self.site)
        self.staff = get_user_model().objects.create_user("boss", password="pw", is_staff=True)

    def distributor(self, rank=None):
        Member.objects.filter(pk=self.member.pk).update(membership_type="distributor", mobile_state="verified")
        self.member.refresh_from_db()
        return DistributorInvite.objects.create(
            site=self.site, username="twc_r1", mobile=self.member.mobile, rank=rank, claimed_member=self.member,
            claimed_at=timezone.now())

    def test_set_distributor_rank_moves_the_person(self):
        invite = self.distributor()
        with self.captureOnCommitCallbacks(execute=True):
            auto_groups.member_changed(self.member)
        self.assertEqual(mobiles(self.groups["distributor"]), {self.member.mobile})
        with self.captureOnCommitCallbacks(execute=True):
            services.set_distributor_rank(self.site, invite.public_id, "platinum_ed", self.staff)
        self.assertEqual(mobiles(self.groups["distributor"]), set())
        self.assertEqual(mobiles(self.groups["executive_director"]), {self.member.mobile})
        with self.captureOnCommitCallbacks(execute=True):
            services.set_distributor_rank(self.site, invite.public_id, "diamond_ed", self.staff)
        self.assertEqual(mobiles(self.groups["diamond_ed"]), {self.member.mobile})

    def test_an_unclaimed_rank_change_touches_no_member(self):
        invite = DistributorInvite.objects.create(site=self.site, username="twc_free", mobile="+639175550001")
        with self.captureOnCommitCallbacks(execute=True):
            services.set_distributor_rank(self.site, invite.public_id, "gold_ed", self.staff)
        self.assertFalse(Contact.objects.exists())

    def test_confirm_pending_mobile_adds_the_new_number_and_drops_the_old_one(self):
        old = self.member.mobile
        self.distributor()
        Member.objects.filter(pk=self.member.pk).update(mobile_state="pending")
        with self.captureOnCommitCallbacks(execute=True):
            auto_groups.member_changed(self.member)
        self.assertEqual(mobiles(self.groups["distributor"]), set())  # an unproven number is not placed
        Member.objects.filter(pk=self.member.pk).update(mobile_state="verified")
        self.member.refresh_from_db()
        with self.captureOnCommitCallbacks(execute=True):
            auto_groups.member_changed(self.member)
        self.assertEqual(mobiles(self.groups["distributor"]), {old})
        Member.objects.filter(pk=self.member.pk).update(mobile_state="pending")
        self.member.refresh_from_db()
        challenge = SimpleNamespace(target="+639179990002", used_at=timezone.now())
        with self.captureOnCommitCallbacks(execute=True):
            services.confirm_pending_mobile(self.site, self.member, challenge)
        self.assertEqual(mobiles(self.groups["distributor"]), {"+639179990002"})

    def test_a_pending_mobile_is_placed_by_neither_the_sync_nor_the_fill(self):
        Member.objects.filter(pk=self.member.pk).update(membership_type="distributor", mobile_state="pending")
        self.member.refresh_from_db()
        DistributorInvite.objects.create(site=self.site, username="twc_p1", mobile=self.member.mobile,
                                         claimed_member=self.member, claimed_at=timezone.now())
        with self.captureOnCommitCallbacks(execute=True):
            auto_groups.member_changed(self.member)
        auto_groups.reconcile_site(self.site)
        self.assertFalse(Contact.objects.exists())

    def test_a_self_service_mobile_change_moves_the_number(self):
        old = self.member.mobile
        self.distributor()
        with self.captureOnCommitCallbacks(execute=True):
            auto_groups.member_changed(self.member)
        challenge = SimpleNamespace(replacement_for="mobile", target="+639179990003")
        session = SimpleNamespace(pk=1)
        with mock.patch.object(contact_change.otp, "verify_challenge", return_value=challenge), \
                mock.patch.object(contact_change, "_recent_current_proof", return_value=object()), \
                mock.patch.object(contact_change.sessions, "recheck", return_value=True), \
                mock.patch.object(contact_change.sessions, "revoke_sessions"), \
                mock.patch.object(contact_change.messaging, "send_contact_notice"), \
                self.captureOnCommitCallbacks(execute=True):
            contact_change.replacement_confirm(
                self.site, self.member, session=session, session_raw="raw", field="mobile", code="123456")
        self.assertEqual(mobiles(self.groups["distributor"]), {"+639179990003"})
        self.assertTrue(Contact.objects.filter(mobile=old).exists())

    def test_deleting_the_member_removes_the_contact_from_the_groups_and_keeps_it(self):
        self.distributor()
        with self.captureOnCommitCallbacks(execute=True):
            auto_groups.member_changed(self.member)
        self.assertEqual(mobiles(self.groups["distributor"]), {self.member.mobile})
        mobile = self.member.mobile
        test_data_deletion.delete_member(self.member)
        self.assertEqual(mobiles(self.groups["distributor"]), set())
        self.assertTrue(Contact.objects.filter(mobile=mobile).exists())

    def test_a_failing_sync_never_breaks_the_caller_and_logs_no_personal_data(self):
        invite = self.distributor()
        with mock.patch("apps.inbox.tasks.sync_member_groups.delay", side_effect=RuntimeError(self.member.mobile)), \
                self.assertLogs("apps.inbox.auto_groups", level="WARNING") as logs, \
                self.captureOnCommitCallbacks(execute=True):
            services.set_distributor_rank(self.site, invite.public_id, "gold_ed", self.staff)
        invite.refresh_from_db()
        self.assertEqual(invite.rank, "gold_ed")
        self.assertNotIn(self.member.mobile, " ".join(logs.output))
        with mock.patch.object(auto_groups, "enabled", side_effect=RuntimeError("boom")):
            auto_groups.member_changed(self.member)  # does not raise


@on
class ClaimTriggerTests(test_claim.ClaimCase):
    def test_a_finished_claim_puts_the_new_distributor_in_their_group(self):
        groups = link_all(self.site)
        ticket = self.to_ticket()["ticket"]
        with self.captureOnCommitCallbacks(execute=True):
            done = self.finish(ticket)
        self.assertEqual(done.status_code, 200, done.content)
        member = Member.objects.get(site=self.site, mobile=self.invite.mobile)
        self.assertEqual(mobiles(groups["distributor"]), {member.mobile})
        self.assertTrue(Contact.objects.get(mobile=member.mobile).auto_created)

    def test_a_member_type_invite_claim_adds_a_verified_pack_member_to_members_only(self):
        from apps.pack import constants as C
        from apps.pack.models import PackOrder

        groups = link_all(self.site)
        member = self.new_member(email="old@buyer.test", mobile=self.invite.mobile, name="Old Name")
        PackOrder.objects.create(
            site=self.site, member=member, order_number="SMP7777", price_centavos=C.PRICE_CENTAVOS, buyer_name="Old Name",
            payment_status=C.VERIFIED, idempotency_key="claim-pack", benefits_active_at=timezone.now())
        DistributorInvite.objects.filter(pk=self.invite.pk).update(membership_type="member")
        ticket = self.to_ticket()["ticket"]
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.finish(ticket, email="x@example.test").status_code, 200)
        self.assertEqual(mobiles(groups["member"]), {member.mobile})
        self.assertEqual(mobiles(groups["distributor"]), set())


@override_settings(SANTE_AUTO_GROUPS_ENABLED=False)
class SwitchOffTests(MembersTestCase):
    def test_off_no_hook_queues_anything(self):
        link_all(self.site)
        with mock.patch("apps.inbox.tasks.sync_member_groups.delay") as queued, self.captureOnCommitCallbacks(execute=True):
            auto_groups.member_changed(self.member)
            claim_module  # imported to make sure the module loads with the hook in place
        queued.assert_not_called()
