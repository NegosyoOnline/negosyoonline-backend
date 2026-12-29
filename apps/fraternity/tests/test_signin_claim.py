"""Sign-in and claim, through the storefront address: every answer alike, and nothing approved alone."""
from django.core import mail

from apps.fraternity.models import FraternityClaim, FraternityProfile, FraternityRosterEntry
from apps.members.models import Member, MemberContactAudit, MemberSession

from .base import BINDING, NOT_FOUND, OTHER_HOST
from .helpers import RouteTestCase

CLAIM = dict(first_name="Sample", last_name="Claimant", batch=7, email="claimant@example.test",
             mobile="09175550001", note="I was initiated in batch 7.", prove="email")


class SigninTests(RouteTestCase):
    def request(self, contact, **extra):
        return self.post("signin/request/", binding=BINDING, contact=contact, **extra)

    def test_known_and_unknown_contacts_answer_alike_and_only_the_member_gets_a_code(self):
        member = self.person()
        known = self.ok(self.request(member.member.email))
        self.assertEqual(len(mail.outbox), 1)
        self.age_codes()
        unknown = self.ok(self.request("nobody@example.test"))
        self.assertEqual(known, unknown)
        self.assertEqual(len(mail.outbox), 1)

    def test_a_code_signs_in_by_email_and_by_mobile(self):
        member = self.person()
        self.ok(self.request(member.member.email))
        answer = self.ok(self.post("signin/verify/", binding=BINDING, code=self.mailed_code()))
        self.assertEqual(answer["me"]["id"], member.public_id)
        self.assertEqual(self.post("me/", token=answer["token"]).status_code, 200)
        self.age_codes()
        self.ok(self.request(member.member.mobile))
        target, code = self.texts[-1]
        self.assertEqual(target, member.member.mobile)
        self.ok(self.post("signin/verify/", binding=BINDING, code=code))

    def test_resend_sends_again(self):
        member = self.person()
        self.ok(self.request(member.member.email))
        self.age_codes()
        self.ok(self.post("signin/resend/", binding=BINDING))
        self.assertEqual(len(mail.outbox), 2)

    def test_a_suspended_person_is_told_after_proving_the_code(self):
        admin, member = self.admin(), self.person()
        self.ok(self.request(member.member.email))
        code = self.mailed_code()
        self.ok(self.as_(admin, "admin/members/suspend/", id=member.public_id, reason="Test"))
        self.assert_error(self.post("signin/verify/", binding=BINDING, code=code), 403, "account_suspended")
        self.assertFalse(MemberSession.objects.filter(member=member.member, revoked_at__isnull=True).exists())

    def test_a_member_of_another_site_gets_no_code(self):
        rival = self.person(self.other_site)
        self.ok(self.request(rival.member.email))
        self.assertEqual(len(mail.outbox), 0)

    def test_bad_binding_and_not_a_fraternity_host(self):
        self.assert_error(self.post("signin/request/", binding="short", contact="a@example.test"),
                          400, "invalid_request")
        response = self.post("signin/request/", host="nobody.negosyotest.com", binding=BINDING,
                             contact="a@example.test")
        self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND))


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

    def test_the_mobile_can_be_proved_and_an_overseas_one_cannot(self):
        self.assert_error(self.start(prove="mobile", mobile="+14155550100"), 400, "invalid_request")
        answer = self.ok(self.start(prove="mobile"))
        self.assertEqual(answer["channel"], "sms")
        self.ok(self.finish(self.texts[-1][1]))
        self.assertEqual(FraternityClaim.objects.get().proved_channel, "mobile")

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

    def test_a_person_who_has_not_proved_the_email_never_replaces_the_waiting_claim(self):
        self.ok(self.start())
        self.ok(self.finish(self.mailed_code()))
        self.age_codes()
        self.ok(self.start(prove="mobile", mobile="09175550002", first_name="Other"))
        self.ok(self.finish(self.texts[-1][1]))
        claim = FraternityClaim.objects.get()
        self.assertEqual((claim.first_name, claim.mobile), ("Sample", "+639175550001"))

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
