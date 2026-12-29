"""The admin's routes about people: who may call them, what they change and what is recorded."""
import csv
import io

from apps.fraternity import gates, people
from apps.fraternity.models import (
    SUSPENDED, FraternityAudit, FraternityBatchChange, FraternityClaim, FraternityProfile, FraternityRosterEntry,
)
from apps.members.models import Member, MemberSession

from .base import HOST, NOT_FOUND
from .helpers import RouteTestCase

ADMIN_ROUTES = (
    ("summary/", {}), ("members/", {}), ("members/update/", {"id": "x", "city": "y"}),
    ("members/role/", {"id": "x", "role": "admin"}), ("members/suspend/", {"id": "x", "reason": "r"}),
    ("members/restore/", {"id": "x", "reason": "r"}), ("members/export/", {}), ("roster/", {}),
    ("roster/save/", {"first_name": "a"}), ("roster/remove/", {"id": "x"}), ("claims/", {}),
    ("claims/approve/", {"id": "x"}), ("claims/reject/", {"id": "x", "reason": "r"}), ("batches/", {}),
    ("batches/decide/", {"id": "x", "approve": True}), ("audit/", {}),
)


class WhoMayCallTests(RouteTestCase):
    def test_a_member_gets_404_and_a_stranger_401_on_every_admin_route(self):
        member = self.person()
        for path, body in ADMIN_ROUTES:
            response = self.as_(member, f"admin/{path}", **body)
            self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND), path)
            self.assert_error(self.post(f"admin/{path}", **body), 401, "signed_out")
        for path, fields in (("roster/import/preview/", {}), ("roster/import/confirm/", {"digest": "d"})):
            self.assertEqual(self.form(member, f"admin/{path}", b"x", **fields).status_code, 404, path)

    def test_a_suspended_admin_with_an_open_session_is_signed_out(self):
        admin = self.admin()
        self.admin()
        token = self.token(admin)
        FraternityProfile.objects.filter(pk=admin.pk).update(status=SUSPENDED)
        for path, body in ADMIN_ROUTES:
            self.assert_error(self.post(f"admin/{path}", token=token, **body), 401, "signed_out")

    def test_another_sites_ids_are_404(self):
        admin = self.admin()
        rival = self.person(self.other_site)
        entry = FraternityRosterEntry.objects.create(site=self.other_site, first_name="A", last_name="B", batch=1)
        claim = FraternityClaim.objects.create(
            site=self.other_site, first_name="A", last_name="B", batch=1, email="c@example.test",
            mobile="+639000000009", proved_channel="email", proved_at=rival.approved_at)
        change = FraternityBatchChange.objects.create(
            site=self.other_site, profile=rival, from_batch=5, to_batch=6)
        for path, body in (
            ("members/update/", {"id": rival.public_id, "city": "y"}),
            ("members/role/", {"id": rival.public_id, "role": "admin"}),
            ("members/suspend/", {"id": rival.public_id, "reason": "r"}),
            ("members/restore/", {"id": rival.public_id, "reason": "r"}),
            ("roster/save/", {"id": entry.public_id, "city_": None} if False else {"id": entry.public_id}),
            ("roster/remove/", {"id": entry.public_id}), ("claims/approve/", {"id": claim.public_id}),
            ("claims/reject/", {"id": claim.public_id, "reason": "r"}),
            ("batches/decide/", {"id": change.public_id, "approve": True}),
        ):
            response = self.as_(admin, f"admin/{path}", **body)
            self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND), path)
        rival.refresh_from_db()
        self.assertEqual((rival.role, rival.status, rival.batch), ("member", "active", 5))
        for path in ("members/", "roster/", "claims/", "batches/", "audit/"):
            answer = self.ok(self.as_(admin, f"admin/{path}"))
            self.assertNotIn(rival.public_id, str(answer))
            self.assertNotIn(entry.public_id, str(answer))

    def test_an_admin_demoted_after_the_gate_cannot_finish_a_change(self):
        admin, second, member = self.admin(), self.admin(), self.person()
        gate = gates.admin_gate(HOST, self.token(admin))
        for changes, status in (({"role": "member"}, 404), ({"role": "admin", "status": SUSPENDED}, 401)):
            FraternityProfile.objects.filter(pk=admin.pk).update(**changes)
            for call in (
                lambda: people.suspend(gate, member.public_id, "r"),
                lambda: people.set_role(gate, second.public_id, "member"),
                lambda: people.correct(gate, member.public_id, {"city": "x"}),
                lambda: people.restore(gate, member.public_id, "r"),
            ):
                with self.assertRaises(Exception) as refused:
                    call()
                self.assertEqual(refused.exception.status, status)
        member.refresh_from_db()
        self.assertEqual((member.status, member.city), ("active", ""))


class MemberAdminTests(RouteTestCase):
    def test_list_filters_and_shows_contacts(self):
        admin = self.admin()
        member = self.person(first="Carla", batch=12)
        answer = self.ok(self.as_(admin, "admin/members/", q="carla", batch=12, status="active", role="member"))
        (row,) = answer["items"]
        self.assertEqual((row["id"], row["email"]), (member.public_id, member.member.email))
        self.assert_error(self.as_(admin, "admin/members/", status="x"), 400, "invalid_request")
        self.assert_error(self.as_(admin, "admin/members/", batch=36), 400, "invalid_request")

    def test_correction_is_audited_and_closes_a_pending_batch_request(self):
        admin, member = self.admin(), self.person(batch=5)
        self.ok(self.as_(member, "me/batch/", batch=9))
        row = self.ok(self.as_(admin, "admin/members/update/", id=member.public_id, batch=8, city="Cebu"))["member"]
        self.assertEqual((row["batch"], row["city"], row["pending_batch"]), (8, "Cebu", None))
        self.assert_error(self.as_(admin, "admin/members/update/", id=member.public_id, batch=36),
                          400, "invalid_request")
        entry = FraternityAudit.objects.get(action="member_corrected")
        self.assertEqual((entry.actor_id, entry.detail), (admin.pk, {"fields": ["batch", "city"]}))

    def test_the_last_admin_cannot_be_demoted_or_suspended(self):
        admin, member = self.admin(), self.person()
        self.assert_error(self.as_(admin, "admin/members/role/", id=admin.public_id, role="member"),
                          409, "last_admin")
        self.assert_error(self.as_(admin, "admin/members/suspend/", id=admin.public_id, reason="r"),
                          409, "last_admin")
        self.assert_error(self.as_(admin, "admin/members/role/", id=member.public_id, role="boss"),
                          400, "invalid_request")
        self.ok(self.as_(admin, "admin/members/role/", id=member.public_id, role="admin"))
        self.ok(self.as_(admin, "admin/members/role/", id=admin.public_id, role="member"))

    def test_suspend_ends_sessions_and_restore_lets_back_in(self):
        admin, member = self.admin(), self.person()
        token = self.token(member)
        self.assert_error(self.as_(admin, "admin/members/suspend/", id=member.public_id), 400, "invalid_request")
        row = self.ok(self.as_(admin, "admin/members/suspend/", id=member.public_id, reason="Dues"))["member"]
        self.assertEqual(row["status"], "suspended")
        self.assertIsNotNone(Member.objects.get(pk=member.member_id).deactivated_at)
        self.assertFalse(MemberSession.objects.filter(member=member.member, revoked_at__isnull=True).exists())
        self.assert_error(self.post("me/", token=token), 401, "signed_out")
        self.ok(self.as_(admin, "admin/members/restore/", id=member.public_id, reason="Paid"))
        self.assertIsNone(Member.objects.get(pk=member.member_id).deactivated_at)
        self.assert_error(self.post("me/", token=token), 401, "signed_out")  # the old session stays ended
        self.assertEqual(self.post("me/", token=self.token(member)).status_code, 200)

    def test_batch_requests_are_listed_and_decided_once(self):
        admin, member, other = self.admin(), self.person(batch=5), self.person(batch=6)
        self.ok(self.as_(member, "me/batch/", batch=9))
        self.ok(self.as_(other, "me/batch/", batch=10))
        first, second = self.ok(self.as_(admin, "admin/batches/"))["items"]
        self.assertEqual((first["from"], first["to"], first["member"]["batch"]), (5, 9, 5))
        self.assertEqual(self.ok(self.as_(admin, "admin/batches/decide/", id=first["id"], approve=True)), {"ok": True})
        self.ok(self.as_(admin, "admin/batches/decide/", id=second["id"], approve=False))
        member.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual((member.batch, other.batch), (9, 6))
        self.assert_error(self.as_(admin, "admin/batches/decide/", id=first["id"], approve=True),
                          409, "already_decided")

    def test_export_is_formula_safe_and_audited(self):
        admin = self.admin()
        self.person(first="=cmd()", last="@sum", city="+1", business="-2")
        self.person(self.other_site, first="Rivalry")
        response = self.as_(admin, "admin/members/export/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/csv; charset=utf-8")
        rows = list(csv.reader(io.StringIO(response.content.decode("utf-8-sig"))))
        self.assertEqual(len(rows), 3)
        text = response.content.decode("utf-8-sig")
        self.assertNotIn("Rivalry", text)
        for row in rows[1:]:
            for value in row:
                self.assertFalse(value.startswith(("=", "+", "-", "@")), value)
        self.assertTrue(FraternityAudit.objects.filter(action="members_exported").exists())

    def test_the_audit_lists_names_and_hides_nothing_of_another_site(self):
        admin, member = self.admin(), self.person()
        self.ok(self.as_(admin, "admin/members/role/", id=member.public_id, role="admin"))
        FraternityAudit.objects.create(site=self.site, actor=None, action="site_provisioned",
                                       target=member.public_id)
        rows = self.ok(self.as_(admin, "admin/audit/"))["items"]
        self.assertEqual(set(rows[0]), {"at", "actor", "action", "target"})
        self.assertEqual((rows[0]["actor"], rows[0]["target"]), ("NegosyoOnline", member.full_name))
        self.assertEqual((rows[1]["actor"], rows[1]["action"]), (admin.full_name, "role_changed"))
