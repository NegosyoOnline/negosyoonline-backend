"""ORDERS-PAGE-REWORK BE (ClickUp z8uq9mq7zv): Member.first_signed_in_at (set once at the first session),
has_signed_in on the members/by-order rows, and "registration" in the owner order detail; members.0015."""
from datetime import timedelta

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from apps.billing.tests.base import make_subscription
from apps.members import sessions
from apps.members.models import Member, MemberSession
from apps.members.tests import test_owner_orders as base
from apps.members.tests.test_owner_routes import new_member
from apps.pack import constants as PC
from apps.pack.models import SanteRegistration
from apps.pack.tests.owner_base import make_order as pack_order


class FirstSignInStampTests(base.OwnerOrdersCase):
    def test_set_on_the_first_session_only_and_never_moved(self):
        m = new_member(self.site)
        self.assertIsNone(m.first_signed_in_at)
        t1 = timezone.now() - timedelta(days=3)
        s1, _ = sessions.create_session(self.site, m, now=t1)
        m.refresh_from_db()
        self.assertEqual(m.first_signed_in_at, t1)
        sessions.create_session(self.site, m, now=timezone.now())
        sessions.issue_session(self.site, m)
        m.refresh_from_db()
        self.assertEqual(m.first_signed_in_at, t1)
        other = new_member(self.site)
        other.refresh_from_db()
        self.assertIsNone(other.first_signed_in_at)

    def test_in_memory_member_is_updated_too(self):
        m = new_member(self.site)
        s, _ = sessions.create_session(self.site, m)
        self.assertEqual(m.first_signed_in_at, s.created_at)


class ByOrderAndDetailTests(base.OwnerOrdersCase):
    def test_has_signed_in_true_false(self):
        o1, _ = pack_order(self.site)
        o2, _ = pack_order(self.site)
        sessions.create_session(self.site, o1.member)
        ids = f"{o1.public_id},{o2.public_id}"
        for call in (lambda: self.o("members/by-order/", ids=ids).json(),
                     lambda: self.dash_get(f"members/by-order/?ids={ids}").json()):
            rows = call()["members"]
            self.assertIs(rows[o1.public_id]["has_signed_in"], True)
            self.assertIs(rows[o2.public_id]["has_signed_in"], False)

    def test_detail_registration_null_ready_registered(self):
        order, _ = pack_order(self.site, status=PC.VERIFIED)
        for get in (lambda: self.o(f"pack/orders/{order.public_id}/").json(),
                    lambda: self.dash_get(f"pack/orders/{order.public_id}/").json()):
            self.assertIn("registration", get())
            self.assertIsNone(get()["registration"])
        reg = SanteRegistration.objects.create(
            site=self.site, member=order.member, pack_order=order, status="ready_to_register",
            desired_username="maria1",
        )
        mine = self.o(f"pack/orders/{order.public_id}/").json()
        theirs = self.dash_get(f"pack/orders/{order.public_id}/").json()
        self.assertEqual(mine, theirs)
        self.assertEqual(mine["registration"]["status"], "ready_to_register")
        self.assertEqual(mine["registration"]["id"], order.member.public_id)
        self.assertEqual(mine["registration"]["details"]["desired_username"], "maria1")
        listed = self.dash_get("pack/registrations/").json()["registrations"]
        self.assertEqual(mine["registration"], listed[0])  # same shape as registration_row
        SanteRegistration.objects.filter(pk=reg.pk).update(
            status="registered", sante_member_id="SA-1234567", registered_at=timezone.now())
        done = self.o(f"pack/orders/{order.public_id}/").json()["registration"]
        self.assertEqual((done["status"], done["sante_member_id"]), ("registered", "SA-1234567"))
        self.assertNotIn("details", done)

    def test_other_site_registration_never_shown(self):
        mine, _ = pack_order(self.site, status=PC.VERIFIED)
        ben_site, ben_order, _, ben_token, _ = self.ben()
        SanteRegistration.objects.create(site=ben_site, member=ben_order.member, pack_order=ben_order,
                                         status="ready_to_register")
        self.assertIsNone(self.o(f"pack/orders/{mine.public_id}/").json()["registration"])
        self.assertEqual(self.o(f"pack/orders/{ben_order.public_id}/").status_code, 404)
        theirs = self.o(f"pack/orders/{ben_order.public_id}/", host=base.BEN_HOST, token=ben_token).json()
        self.assertEqual(theirs["registration"]["status"], "ready_to_register")


@override_settings(BILLING_ENABLED=True)
class Migration0015Tests(TransactionTestCase):
    BEFORE = [("members", "0014_member_username_confirmed_at")]
    AFTER = [("members", "0015_member_first_signed_in_at")]

    def migrate(self, target):
        executor = MigrationExecutor(connection)
        executor.migrate(target)
        return executor.loader.project_state(target).apps

    def tearDown(self):
        self.migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())

    def test_backfill_earliest_session_only_and_reverse(self):
        apps = self.migrate(self.BEFORE)
        site = make_subscription().site
        Member, Session = apps.get_model("members", "Member"), apps.get_model("members", "MemberSession")
        a = Member.objects.create(site_id=site.pk, full_name="A", mobile="+639170000001", email="a@x.test")
        b = Member.objects.create(site_id=site.pk, full_name="B", mobile="+639170000002", email="b@x.test")
        c = Member.objects.create(site_id=site.pk, full_name="C", mobile="+639170000003", email="c@x.test")
        now = timezone.now().replace(microsecond=0)
        early, late = now - timedelta(days=9), now - timedelta(days=2)
        for i, (m, when) in enumerate([(a, late), (a, early), (b, late)]):  # a's earliest is not the first row
            Session.objects.create(site_id=site.pk, member=m, token_hash=f"h{i}", created_at=when, expires_at=now)
        updated = Member.objects.get(pk=a.pk).updated_at
        apps = self.migrate(self.AFTER)
        Member = apps.get_model("members", "Member")
        self.assertEqual(Member.objects.get(pk=a.pk).first_signed_in_at, early)
        self.assertEqual(Member.objects.get(pk=b.pk).first_signed_in_at, late)
        self.assertIsNone(Member.objects.get(pk=c.pk).first_signed_in_at)
        self.assertEqual(Member.objects.get(pk=a.pk).updated_at, updated)  # only the new column written
        self.migrate(self.BEFORE)  # reverse: no-op, the column is dropped
        apps = self.migrate(self.AFTER)
        self.assertEqual(apps.get_model("members", "Member").objects.get(pk=a.pk).first_signed_in_at, early)
