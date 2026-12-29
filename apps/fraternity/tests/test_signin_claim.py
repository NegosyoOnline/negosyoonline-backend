"""Claim and approval, through the storefront address: every answer alike, and nothing approved
alone. The password travels with the claim as a hash and only becomes a way in at approval."""
from unittest import mock

from django.contrib.auth.hashers import MD5PasswordHasher, check_password
from django.core import mail
from django.core.cache import cache

from apps.fraternity import audit
from apps.fraternity import claim as claim_module
from apps.fraternity.models import (
    FraternityClaim, FraternityPassword, FraternityProfile, FraternityRosterEntry,
)
from apps.members import otp
from apps.members.models import Member, MemberContactAudit

from .base import BINDING, NOT_FOUND, OTHER_HOST, PASSWORD
from .helpers import RouteTestCase

CLAIM = dict(first_name="Sample", last_name="Claimant", batch=7, email="claimant@example.test",
             mobile="09175550001", note="I was initiated in batch 7.", password=PASSWORD)


class ClaimTests(RouteTestCase):
    def start(self, **changes):
        return self.post("claim/start/", binding=BINDING, **{**CLAIM, **changes})

    def finish(self, code, **extra):
        return self.post("claim/finish/", binding=BINDING, code=code, **extra)

    def test_nothing_exists_until_the_code_is_right(self):
        answer = self.ok(self.start())
        self.assertEqual((answer["step"], answer["channel"]), ("code", "email"))
        self.assertNotIn(CLAIM["email"], str(answer))
        self.assertFalse(FraternityClaim.objects.exists())
        self.assert_error(self.finish("000000" if self.mailed_code() != "000000" else "111111"), 400, "wrong_code")
        self.assertFalse(FraternityClaim.objects.exists())
        self.assertEqual(self.ok(self.finish(self.mailed_code())), {"received": True})
        claim = FraternityClaim.objects.get()
        self.assertEqual((claim.site_id, claim.state, claim.proved_channel, claim.mobile),
                         (self.site.pk, "pending", "email", "+639175550001"))
        self.assertFalse(Member.objects.exists())

    def test_a_known_contact_answers_the_same_and_makes_a_claim_an_admin_decides(self):
        member = self.person(email=CLAIM["email"])
        self.ok(self.start())
        self.assertEqual(self.ok(self.finish(self.mailed_code())), {"received": True})
        self.assertEqual(FraternityClaim.objects.get().state, "pending")
        self.assertEqual(FraternityProfile.objects.count(), 1)
        self.assertEqual(member.status, "active")

    def test_a_claim_is_always_proved_by_email_and_prove_is_an_unknown_field(self):
        answer = self.start(prove="mobile")
        self.assert_error(answer, 400, "invalid_request")
        self.assertIn("prove", answer.json()["error"]["fields"])
        self.assertEqual(self.ok(self.start(mobile="+14155550100"))["channel"], "email")
        self.assertEqual(self.texts, [])

    def test_the_cache_and_the_claim_only_ever_hold_the_hash(self):
        self.ok(self.start())
        waiting = cache.get(claim_module._key(self.site, BINDING))
        self.assertNotIn(PASSWORD, str(waiting))
        self.assertTrue(check_password(PASSWORD, waiting["password"]))
        self.age_codes()
        self.ok(self.post("claim/resend/", binding=BINDING))
        self.assertEqual(cache.get(claim_module._key(self.site, BINDING)), waiting)
        self.ok(self.finish(self.mailed_code()))
        claim = FraternityClaim.objects.get()
        self.assertEqual(claim.password, waiting["password"])
        self.assertTrue(check_password(PASSWORD, claim.password))
        self.assertFalse(FraternityPassword.objects.exists())

    def test_a_weak_password_is_refused_with_reasons_and_sends_nothing(self):
        for weak in ("", "short1", "password", "123456789012", "claimant@example.test", "x" * 129):
            response = self.start(password=weak)
            self.assert_error(response, 400, "invalid_request")
            self.assertIn("password", response.json()["error"]["fields"], weak)
            if weak not in ("", "password"):  # "password" is the field's own name
                self.assertNotIn(f'"{weak}"', response.content.decode())
        self.assertEqual(mail.outbox, [])
        self.ok(self.start(password="  spaced  "))  # never trimmed
        self.ok(self.finish(self.mailed_code()))
        self.assertTrue(check_password("  spaced  ", FraternityClaim.objects.get().password))

    def test_a_rate_limited_start_spends_no_hash(self):
        limit = otp.IP_SEND_LIMIT[1]
        real = MD5PasswordHasher.encode
        with mock.patch.object(MD5PasswordHasher, "encode", autospec=True, side_effect=real) as hashed:
            codes = [self.post("claim/start/", binding=f"{BINDING}{n}", **{**CLAIM, "email": f"c{n}@example.test"})
                     .status_code for n in range(limit + 5)]
        self.assertEqual(codes, [200] * limit + [429] * 5)  # counted once a call, not twice
        self.assertEqual(hashed.call_count, limit)

    def test_start_and_resend_each_count_once(self):
        with mock.patch.object(otp, "throttle_signed_out", wraps=otp.throttle_signed_out) as counted:
            self.ok(self.start())
            self.assertEqual(counted.call_count, 1)
            self.age_codes()
            self.ok(self.post("claim/resend/", binding=BINDING))
            self.assertEqual(counted.call_count, 2)

    def test_a_replacing_claim_replaces_the_password(self):
        self.ok(self.start())
        self.ok(self.finish(self.mailed_code()))
        self.age_codes()
        cache.clear()
        self.ok(self.start(password=f"{PASSWORD}-second"))
        self.ok(self.finish(self.mailed_code()))
        self.assertTrue(check_password(f"{PASSWORD}-second", FraternityClaim.objects.get().password))

    def test_claim_approve_sign_in(self):
        admin = self.admin()
        self.ok(self.start())
        self.ok(self.finish(self.mailed_code()))
        claim = FraternityClaim.objects.get()
        self.assert_error(self.sign_in(CLAIM["email"]), 400, "wrong_credentials")  # not approved yet
        member = self.ok(self.as_(admin, "admin/claims/approve/", id=claim.public_id))["member"]
        claim.refresh_from_db()
        self.assertEqual(claim.password, "")
        row = FraternityPassword.objects.get()
        self.assertEqual((row.site_id, row.profile.public_id), (self.site.pk, member["id"]))
        answer = self.ok(self.sign_in(CLAIM["email"]))
        self.assertEqual(answer["me"]["id"], member["id"])
        self.assertEqual(self.post("me/", token=answer["token"]).status_code, 200)

    def test_approving_a_second_claim_never_replaces_an_existing_password(self):
        admin, member = self.admin(), self.give_password(self.person(email=CLAIM["email"]))
        before = FraternityPassword.objects.get().password
        self.ok(self.start(password=f"{PASSWORD}-claimed"))
        self.ok(self.finish(self.mailed_code()))
        claim = FraternityClaim.objects.get()
        self.assert_error(self.as_(admin, "admin/claims/approve/", id=claim.public_id), 409, "contact_in_use")
        self.assertEqual(FraternityPassword.objects.get().password, before)
        self.assertEqual(self.ok(self.sign_in(CLAIM["email"]))["me"]["id"], member.public_id)
        self.assert_error(self.sign_in(CLAIM["email"], f"{PASSWORD}-claimed"), 400, "wrong_credentials")

    def test_a_failure_after_the_hash_moved_undoes_the_whole_approval(self):
        admin = self.admin()
        self.ok(self.start())
        self.ok(self.finish(self.mailed_code()))
        claim = FraternityClaim.objects.get()
        real = audit.note

        def fail_at_the_end(site, actor, action, *args, **kwargs):
            if action == "claim_approved":  # after the password row and the claim are written
                self.assertTrue(FraternityPassword.objects.exists())
                raise RuntimeError("forced")
            return real(site, actor, action, *args, **kwargs)

        with mock.patch.object(audit, "note", fail_at_the_end):
            response = self.as_(admin, "admin/claims/approve/", id=claim.public_id)
        self.assertEqual(response.status_code, 500)
        self.assertFalse(FraternityPassword.objects.exists())
        self.assertFalse(Member.objects.filter(email=CLAIM["email"]).exists())
        after = FraternityClaim.objects.get()
        self.assertEqual((after.state, after.password), ("pending", claim.password))
        self.assertTrue(after.password)

    def test_rejecting_removes_the_hash(self):
        admin = self.admin()
        self.ok(self.start())
        self.ok(self.finish(self.mailed_code()))
        claim = FraternityClaim.objects.get()
        self.assertTrue(claim.password)
        self.ok(self.as_(admin, "admin/claims/reject/", id=claim.public_id, reason="Not ours"))
        claim.refresh_from_db()
        self.assertEqual((claim.state, claim.password), ("rejected", ""))
        self.assertFalse(FraternityPassword.objects.exists())

    def test_a_claim_without_a_hash_still_approves_and_a_rejected_one_is_blanked(self):
        admin = self.admin()
        for n, decision in enumerate(("approve", "reject")):
            claim = FraternityClaim.objects.create(
                site=self.site, first_name="A", last_name="B", batch=1, email=f"n{n}@example.test",
                mobile=f"+63917555010{n}", proved_channel="email", proved_at=self.site.created_at,
                password="" if decision == "approve" else "md5$a$b")
            self.ok(self.as_(admin, f"admin/claims/{decision}/", id=claim.public_id, reason="Not ours")
                    if decision == "reject" else self.as_(admin, "admin/claims/approve/", id=claim.public_id))
            claim.refresh_from_db()
            self.assertEqual(claim.password, "")
        self.assertFalse(FraternityPassword.objects.exists())

    def test_resend(self):
        self.ok(self.start())
        self.age_codes()
        self.assertEqual(self.ok(self.post("claim/resend/", binding=BINDING))["channel"], "email")
        self.assertEqual(len(mail.outbox), 2)
        self.ok(self.finish(self.mailed_code()))

    def test_batch_0_and_36_and_a_missing_name_are_refused(self):
        for changes in ({"batch": 0}, {"batch": 36}, {"batch": "7"}, {"first_name": " "}, {"prove": "x"}):
            self.assert_error(self.start(**changes), 400, "invalid_request")
        self.assertEqual(len(mail.outbox), 0)

    def test_a_code_of_one_site_is_nothing_on_another(self):
        self.ok(self.start())
        response = self.finish(self.mailed_code(), host=OTHER_HOST)
        self.assertEqual(response.status_code, 400, response.content)
        self.assertFalse(FraternityClaim.objects.exists())

    def test_the_roster_match_is_shown_and_approval_makes_the_member(self):
        admin = self.admin()
        entry = FraternityRosterEntry.objects.create(
            site=self.site, first_name="Sample", last_name="Claimant", batch=7, email=CLAIM["email"])
        self.ok(self.start())
        self.ok(self.finish(self.mailed_code()))
        (row,) = self.ok(self.as_(admin, "admin/claims/"))["items"]
        self.assertEqual(row["match"]["id"], entry.public_id)
        self.assertEqual(row["match"]["same"], ["email", "name", "batch"])
        member = self.ok(self.as_(admin, "admin/claims/approve/", id=row["id"], roster_id=entry.public_id))["member"]
        self.assertEqual((member["email_verified"], member["mobile_verified"], member["batch"]), (True, False, 7))
        entry.refresh_from_db()
        self.assertEqual(entry.profile.public_id, member["id"])
        audit = MemberContactAudit.objects.get()
        self.assertEqual((audit.kind, audit.field), ("first_verification", "email"))
        self.assertEqual(self.ok(self.as_(admin, "admin/claims/", state="approved"))["total"], 1)
        self.assert_error(self.as_(admin, "admin/claims/approve/", id=row["id"]), 409, "already_decided")

    def test_a_contact_held_elsewhere_answers_409_and_the_claim_stays_pending(self):
        admin = self.admin()
        self.person(self.other_site, email=CLAIM["email"])
        self.ok(self.start())
        self.ok(self.finish(self.mailed_code()))
        claim = FraternityClaim.objects.get()
        self.assert_error(self.as_(admin, "admin/claims/approve/", id=claim.public_id), 409, "contact_in_use")
        claim.refresh_from_db()
        self.assertEqual(claim.state, "pending")
        self.assertEqual(FraternityProfile.objects.filter(site=self.site).count(), 1)

    def test_reject_needs_a_reason(self):
        admin = self.admin()
        self.ok(self.start())
        self.ok(self.finish(self.mailed_code()))
        claim = FraternityClaim.objects.get()
        self.assert_error(self.as_(admin, "admin/claims/reject/", id=claim.public_id), 400, "invalid_request")
        out = self.ok(self.as_(admin, "admin/claims/reject/", id=claim.public_id, reason="Not ours"))["claim"]
        self.assertEqual(out["state"], "rejected")
        self.assertFalse(Member.objects.filter(email=CLAIM["email"]).exists())


class SwappedClaimTests(RouteTestCase):
    def swapped(self):
        """(admin, the claim as the admin saw it) after the waiting claim was replaced from the same email."""
        boss = self.admin()
        self.ok(self.post("claim/start/", binding=BINDING, **CLAIM))
        self.ok(self.post("claim/finish/", binding=BINDING, code=self.mailed_code()))
        (seen,) = self.ok(self.as_(boss, "admin/claims/"))["items"]
        self.age_codes()
        cache.clear()
        swap = {**CLAIM, "first_name": "Founder", "last_name": "Impostor", "batch": 1, "mobile": "09175559999"}
        self.ok(self.post("claim/start/", binding=BINDING, **swap))
        self.ok(self.post("claim/finish/", binding=BINDING, code=self.mailed_code()))
        return boss, seen

    def unchanged(self, boss, seen):
        claim = FraternityClaim.objects.get()
        self.assertEqual((claim.state, claim.first_name, claim.decided_by_id), ("pending", "Founder", None))
        self.assertNotEqual(claim.public_id, seen["id"])
        self.assertEqual(Member.objects.count(), 1)
        (row,) = self.ok(self.as_(boss, "admin/claims/"))["items"]
        self.assertEqual((row["id"], row["first_name"]), (claim.public_id, "Founder"))

    def test_approve_from_the_old_screen_changes_nothing(self):
        boss, seen = self.swapped()
        response = self.as_(boss, "admin/claims/approve/", id=seen["id"])
        self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND))
        self.unchanged(boss, seen)

    def test_reject_from_the_old_screen_changes_nothing(self):
        boss, seen = self.swapped()
        response = self.as_(boss, "admin/claims/reject/", id=seen["id"], reason="Not ours")
        self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND))
        self.unchanged(boss, seen)
