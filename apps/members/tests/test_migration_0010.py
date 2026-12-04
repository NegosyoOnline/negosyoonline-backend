"""members.0010 (Account settings, z8uq9mpgyw): forward, back, forward again on SQLite, and old-code
inserts (no new column named) still work because every new NOT NULL column has a db_default."""
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase, override_settings

from apps.billing.tests.base import make_subscription

BEFORE = [("members", "0009_referral")]
AFTER = [("members", "0010_account_settings")]
NEW_COLUMNS = {"gender", "birth_date", "alt_email", "alt_email_verified_at", "avatar_key"}


def columns(table):
    with connection.cursor() as cursor:
        return {c.name for c in connection.introspection.get_table_description(cursor, table)}


@override_settings(BILLING_ENABLED=True)
class Migration0010Tests(TransactionTestCase):
    def migrate(self, target):
        executor = MigrationExecutor(connection)
        executor.migrate(target)
        return executor.loader.project_state(target).apps

    def tearDown(self):
        self.migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())

    def test_forward_back_and_forward_again(self):
        self.migrate(BEFORE)
        self.assertFalse(NEW_COLUMNS & columns("members_member"))
        self.assertNotIn("members_memberlegalacceptance", connection.introspection.table_names())
        apps = self.migrate(AFTER)
        self.assertTrue(NEW_COLUMNS <= columns("members_member"))
        self.assertIn("members_memberlegalacceptance", connection.introspection.table_names())
        self.migrate(BEFORE)  # the rerun: back, then forward again
        self.assertFalse(NEW_COLUMNS & columns("members_member"))
        apps = self.migrate(AFTER)
        self.assertTrue(NEW_COLUMNS <= columns("members_member"))
        self.assertEqual(apps.get_model("members", "MemberLegalAcceptance").objects.count(), 0)

    def test_a_row_written_by_old_code_gets_the_database_defaults(self):
        apps = self.migrate(AFTER)
        site = make_subscription().site
        with connection.cursor() as cursor:  # the pre-0010 column list, as old code inserts it
            cursor.execute(
                "INSERT INTO members_member (public_id, site_id, full_name, mobile, mobile_state, email, "
                "email_state, delivery_address, source, membership_type, promo_sms_ok, promo_sms_version, referral_username, "
                "created_at, updated_at) VALUES ('mem_old', %s, 'Old Code', '+639171234567', 'pending', "
                "'old@buyer.test', 'pending', '{}', 'onboarding', 'member', %s, '', '', "
                "'2026-12-03 00:00:00', '2026-12-03 00:00:00')", [site.pk, False])
        Member = apps.get_model("members", "Member")  # the 0010 state: later columns do not exist yet

        member = Member.objects.get(public_id="mem_old")
        self.assertEqual((member.gender, member.alt_email, member.avatar_key), ("", "", ""))
        self.assertIsNone(member.birth_date)
        self.assertIsNone(member.alt_email_verified_at)
