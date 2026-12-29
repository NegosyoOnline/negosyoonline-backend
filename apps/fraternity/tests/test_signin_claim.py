"""Sign-in and claim, through the storefront address: every answer alike, and nothing approved alone."""
from django.core import mail
from django.core.cache import cache

from apps.billing.tests.base import make_account
from apps.common.errors import ApiError
from apps.fraternity import provision
from apps.fraternity.models import FraternityClaim, FraternityProfile, FraternityRosterEntry
from apps.members import hooks, otp
from apps.members.models import Member, MemberContactAudit, MemberOtpChallenge, MemberSession

from .base import BINDING, HOST, NOT_FOUND, OTHER_HOST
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


STRANGER = "stranger-browser-0123456789abcdef"
NOBODY = "09170000099"


class UnprovedMobileTests(RouteTestCase):
    """A mobile nobody has proved is never texted a sign-in code: to the caller it is an unknown number."""

    def approved(self, **changes):
        """(admin, member) of a claim that proved its email (or `prove`), approved."""
        boss = self.admin()
        body = {**CLAIM, **changes}
        self.ok(self.post("claim/start/", binding=BINDING, **body))
        code = self.mailed_code() if body["prove"] == "email" else self.texts[-1][1]
        self.ok(self.post("claim/finish/", binding=BINDING, code=code))
        self.ok(self.as_(boss, "admin/claims/approve/", id=FraternityClaim.objects.get().public_id))
        self.quiet()
        return boss, Member.objects.get(email=body["email"])

    def quiet(self):
        cache.clear()
        MemberOtpChallenge.objects.all().delete()
        mail.outbox.clear()
        self.texts.clear()

    def ask(self, contact, binding, path="signin/request/", host=HOST):
        body = {"contact": contact} if path == "signin/request/" else {}
        response = self.post(path, host=host, binding=binding, **body)
        return response.status_code, response.json()

    def rows(self, contact):
        return [(r.purpose, r.channel, r.member_id, r.delivery, r.attempts, r.superseded_at is None,
                 r.target == r.requested_contact)
                for r in MemberOtpChallenge.objects.filter(requested_contact=contact).order_by("pk")]

    def same_as_unknown(self, mobile):
        typed = "+63" + mobile[1:]
        unknown = "+63" + NOBODY[1:]
        self.assertEqual(self.ask(mobile, STRANGER), self.ask(NOBODY, BINDING))
        for _ in range(2):
            self.age_codes(61)
            self.assertEqual(self.ask(mobile, STRANGER, "signin/resend/"), self.ask(NOBODY, BINDING, "signin/resend/"))
        self.age_codes(61)
        self.assertEqual(self.rows(typed), self.rows(unknown))
        self.assertEqual(len(self.rows(typed)), 3)
        # The fourth send of 10 minutes is refused for both.
        refused = self.ask(mobile, STRANGER)
        self.assertEqual((refused, refused[0]), (self.ask(NOBODY, BINDING), 429))
        self.assertEqual(self.texts, [])
        self.assertEqual(mail.outbox, [])
        for binding in (STRANGER, BINDING):
            self.assert_error(self.post("signin/verify/", binding=binding, code="000000"), 400, "wrong_code")

    def test_the_holder_of_an_unproved_number_gets_no_text_on_request_or_resend(self):
        _, member = self.approved()
        self.assertEqual(member.mobile_state, "pending")
        before = MemberSession.objects.count()
        self.same_as_unknown(CLAIM["mobile"])
        member.refresh_from_db()
        self.assertEqual((member.mobile_state, MemberSession.objects.count()), ("pending", before))

    def test_a_phone_offline_answers_both_alike(self):
        self.approved()
        hooks._sms_transport["would_refuse"] = lambda site: True
        self.assertEqual(self.ask(CLAIM["mobile"], STRANGER), self.ask(NOBODY, BINDING))
        self.assertEqual(self.rows("+63" + CLAIM["mobile"][1:]), self.rows("+63" + NOBODY[1:]))

        def down(site, mobile):
            raise ApiError("sms_unavailable", "No texts.", status=503)

        self.age_codes(61)
        hooks._sms_transport["precheck"] = down
        answer = self.ask(CLAIM["mobile"], STRANGER)
        self.assertEqual((answer, answer[0]), (self.ask(NOBODY, BINDING), 503))
        self.assertEqual(self.texts, [])

    def test_a_code_texted_to_an_unproved_mobile_is_never_accepted(self):
        """The second lock: a row that exists anyway (written here as the platform would) signs nobody in."""
        _, member = self.approved()
        _, code = otp.open_challenge(
            member.site, purpose="signin", channel="sms", target=member.mobile, binding_raw=STRANGER, member=member)
        before = MemberSession.objects.count()
        self.assert_error(self.post("signin/verify/", binding=STRANGER, code=code), 400, "code_expired")
        member.refresh_from_db()
        self.assertEqual((member.mobile_state, MemberSession.objects.count()), ("pending", before))
        self.assertFalse(MemberContactAudit.objects.filter(member=member, field="mobile").exists())

    def confirm_mobile(self, token, mobile):
        self.ok(self.post("me/contact/gate-send/", token=token, kind="mobile"))
        self.ok(self.post("me/contact/gate-verify/", token=token, kind="mobile", code=self.mailed_code()))
        self.ok(self.post("me/contact/new-send/", token=token, kind="mobile", value=mobile))
        self.ok(self.post("me/contact/new-verify/", token=token, kind="mobile", code=self.texts[-1][1]))

    def by_email_then_mobile(self, email, mobile, host=HOST):
        """Signs in by email, confirms the SAME mobile in Account Settings, then signs in by mobile."""
        self.ok(self.post("signin/request/", host=host, binding=BINDING, contact=email))
        token = self.ok(self.post("signin/verify/", host=host, binding=BINDING, code=self.mailed_code()))["token"]
        member = Member.objects.get(email=email)
        self.assertEqual((member.email_state, member.mobile_state), ("verified", "pending"))
        self.ok(self.post("me/contact/gate-send/", host=host, token=token, kind="mobile"))
        self.ok(self.post("me/contact/gate-verify/", host=host, token=token, kind="mobile", code=self.mailed_code()))
        self.ok(self.post("me/contact/new-send/", host=host, token=token, kind="mobile", value=mobile))
        self.ok(self.post("me/contact/new-verify/", host=host, token=token, kind="mobile", code=self.texts[-1][1]))
        member.refresh_from_db()
        self.assertEqual((member.mobile_state, member.mobile), ("verified", "+63" + mobile[1:]))
        self.age_codes()
        self.texts.clear()
        self.ok(self.post("signin/request/", host=host, binding=STRANGER, contact=mobile))
        self.assertEqual([target for target, _ in self.texts], [member.mobile])
        self.ok(self.post("signin/verify/", host=host, binding=STRANGER, code=self.texts[-1][1]))

    def test_the_member_signs_in_by_email_then_confirms_the_same_mobile(self):
        self.approved()
        self.by_email_then_mobile(CLAIM["email"], CLAIM["mobile"])

    def test_the_first_admin_signs_in_by_email_then_confirms_the_mobile(self):
        owner = make_account("owner9@example.test")
        provision.provision(
            owner_email=owner.email, display_name="New Clan", subdomain="new-clan", apply=True,
            admin={"first_name": "First", "last_name": "Admin", "batch": 1, "email": "first@example.test",
                   "mobile": "09175550077"})
        member = Member.objects.get(email="first@example.test")
        self.assertEqual((member.email_state, member.mobile_state), ("pending", "pending"))
        host = "new-clan.negosyotest.com"
        self.ok(self.post("signin/request/", host=host, binding=STRANGER, contact="09175550077"))
        self.assertEqual(self.texts, [])
        self.age_codes()
        self.by_email_then_mobile("first@example.test", "09175550077", host=host)

    def test_a_claimant_who_proved_the_mobile_signs_in_by_it(self):
        _, member = self.approved(prove="mobile", email="wrong@example.test")
        self.ok(self.post("signin/request/", binding=STRANGER, contact="wrong@example.test"))
        self.assertEqual((mail.outbox, self.texts), ([], []))
        self.age_codes()
        self.ok(self.post("signin/request/", binding=BINDING, contact=CLAIM["mobile"]))
        self.assertEqual([target for target, _ in self.texts], [member.mobile])
        self.ok(self.post("signin/verify/", binding=BINDING, code=self.texts[-1][1]))

    def test_an_overseas_mobile_with_a_confirmed_email_gets_the_code_there(self):
        _, member = self.approved(mobile="+14155550100")
        self.ok(self.post("signin/request/", binding=BINDING, contact="+14155550100"))
        self.assertEqual((self.texts, [m.to for m in mail.outbox]), ([], [[CLAIM["email"]]]))
        self.ok(self.post("signin/verify/", binding=BINDING, code=self.mailed_code()))
        member.refresh_from_db()
        self.assertEqual(member.mobile_state, "pending")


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
