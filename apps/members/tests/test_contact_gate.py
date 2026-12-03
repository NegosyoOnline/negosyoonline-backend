"""Contact & Security (z8uq9mpqx9): the Security check gate and the new-value send/verify for mobile, email and
alternative email: gate order and fallbacks, codes to the new contact only, the 3-minute cooldown, the attempt
limit, other sessions signed out, the notices, no Remove, and site isolation."""
from datetime import timedelta

from django.core import mail
from django.core.cache import cache
from django.utils import timezone

from apps.members import hooks, sessions
from apps.members.models import Member, MemberContactAudit, MemberOtpChallenge, MemberSession
from apps.members.tests.base import NOT_FOUND, NOT_SIGNED_IN, OTHER_HOST, MembersTestCase

ALT = "maria.alt@buyer.test"
NEW_EMAIL, NEW_MOBILE = "maria.new@buyer.test", "09181234567"


class GateBase(MembersTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.sms, self.notices = [], []
        hooks.register_sms_transport(
            available=lambda: True,
            deliver_code=lambda ch, code, category: self.sms.append((ch.target, ch.purpose, code)) or "queued",
            send_notice=lambda site, mobile, body, key: self.notices.append((mobile, body)))
        self.addCleanup(hooks._sms_transport.clear)
        self.set_member(email_state="verified", mobile_state="verified")
        self.session, self.raw = sessions.create_session(self.site, self.member)
        self.other_device, self.other_raw = sessions.create_session(self.site, self.member)

    def set_member(self, **fields):
        Member.objects.filter(pk=self.member.pk).update(**fields)
        self.member.refresh_from_db()

    def call(self, kind, step, token=None, host=None, **fields):
        extra = {"host": host} if host else {}
        return self.post(f"account/contact/{kind}/{step}/", token=self.raw if token is None else token, **extra, **fields)

    def err(self, response):
        return response.json()["error"]["code"]

    def age(self, seconds=181):
        for row in MemberOtpChallenge.objects.all():
            MemberOtpChallenge.objects.filter(pk=row.pk).update(created_at=row.created_at - timedelta(seconds=seconds))

    def pass_gate(self, kind, token=None):
        """Run the Security check; the cooldown is aged out afterwards."""
        sent = self.call(kind, "gate/send", token=token)
        self.assertEqual(sent.status_code, 200, sent.content)
        code = self.sms[-1][2] if sent.json()["channel"] == "sms" else self.last_code()
        done = self.call(kind, "gate/verify", token=token, code=code)
        self.assertEqual((done.status_code, done.json()["step"]), (200, "new_value"), done.content)
        self.age()
        return sent.json()


class GateOrderTests(GateBase):
    def test_mobile_change_sends_the_gate_code_to_the_verified_email(self):
        sent = self.call("mobile", "gate/send")
        self.assertEqual(sent.json(), {
            "kind": "mobile", "step": "gate_code", "channel": "email", "masked_destination": "m***@buyer.test",
            "resend_after_seconds": 180, "no_code_needed": False, "sent": True})
        self.assertEqual((mail.outbox[-1].to, self.sms), (["maria@buyer.test"], []))

    def test_email_change_prefers_the_verified_alt_email_then_the_mobile(self):
        self.set_member(alt_email=ALT, alt_email_verified_at=timezone.now())
        sent = self.call("email", "gate/send").json()
        self.assertEqual((sent["channel"], mail.outbox[-1].to), ("email", [ALT]))
        self.set_member(alt_email="", alt_email_verified_at=None)
        MemberOtpChallenge.objects.all().delete()
        sent = self.call("email", "gate/send").json()
        self.assertEqual((sent["channel"], self.sms[-1][:2]), ("sms", ("+639171234567", "current_proof")))

    def test_an_unverified_alt_email_is_not_a_gate_channel(self):
        self.set_member(alt_email=ALT, alt_email_verified_at=None)
        self.assertEqual(self.call("email", "gate/send").json()["channel"], "sms")

    def test_alt_email_gate_prefers_the_verified_email_then_the_mobile(self):
        sent = self.call("alt_email", "gate/send").json()
        self.assertEqual((sent["channel"], mail.outbox[-1].to), ("email", ["maria@buyer.test"]))
        self.assertEqual(MemberOtpChallenge.objects.get().purpose, "alt_email_security")
        MemberOtpChallenge.objects.all().delete()
        self.set_member(email_state="pending")
        sent = self.call("alt_email", "gate/send").json()
        self.assertEqual((sent["channel"], self.sms[-1][1]), ("sms", "alt_email_security"))

    def test_the_same_contact_is_the_fallback_when_it_is_verified(self):
        self.set_member(email_state="pending")  # mobile change: no verified email
        sent = self.call("mobile", "gate/send").json()
        self.assertEqual((sent["channel"], self.sms[-1][0]), ("sms", "+639171234567"))
        MemberOtpChallenge.objects.all().delete()
        self.set_member(email_state="verified", mobile_state="pending")  # email change: no alt, no verified mobile
        sent = self.call("email", "gate/send").json()
        self.assertEqual((sent["channel"], mail.outbox[-1].to), ("email", ["maria@buyer.test"]))
        MemberOtpChallenge.objects.all().delete()
        self.set_member(email_state="pending", alt_email=ALT, alt_email_verified_at=timezone.now())
        sent = self.call("alt_email", "gate/send").json()  # alt change: only the alt itself is verified
        self.assertEqual((sent["channel"], mail.outbox[-1].to), ("email", [ALT]))

    def test_no_verified_channel_and_no_recent_sign_in_code_is_reauth_required(self):
        self.set_member(email_state="pending", mobile_state="pending")
        for kind in ("mobile", "email", "alt_email"):
            r = self.call(kind, "gate/send")
            self.assertEqual((r.status_code, self.err(r)), (403, "reauth_required"), kind)
        self.assertEqual(r.json()["error"]["message"], "Sign out and sign back in to continue.")

    def signed_in_by_code(self, session, age=timedelta(0)):
        MemberSession.objects.filter(pk=session.pk).update(created_at=timezone.now() - age)
        session.refresh_from_db()
        MemberOtpChallenge.objects.create(
            site=self.site, member=self.member, purpose="signin", channel="email", target="maria@buyer.test",
            requested_contact="maria@buyer.test", code_hash="x" * 64, binding_hash="b" * 64, used_at=session.created_at,
            expires_at=session.created_at + timedelta(minutes=10))

    def test_a_recent_sign_in_by_code_counts_as_the_proof(self):
        self.set_member(email_state="pending", mobile_state="pending")
        self.signed_in_by_code(self.session, timedelta(minutes=2))
        sent = self.call("mobile", "gate/send").json()
        self.assertEqual((sent["step"], sent["no_code_needed"], sent["channel"], sent["sent"]),
                         ("new_value", True, "", False))
        r = self.call("mobile", "new/send", value=NEW_MOBILE)
        self.assertEqual((r.status_code, r.json()["step"]), (200, "new_code"), r.content)
        self.assertEqual(self.sms[-1][0], "+639181234567")

    def test_an_old_sign_in_does_not_count(self):
        self.set_member(email_state="pending", mobile_state="pending")
        self.signed_in_by_code(self.session, timedelta(minutes=11))
        self.assertEqual(self.err(self.call("mobile", "gate/send")), "reauth_required")
        self.assertEqual(self.err(self.call("mobile", "new/send", value=NEW_MOBILE)), "current_proof_required")

    def test_a_recent_sign_in_does_not_skip_the_check_when_a_channel_exists(self):
        self.signed_in_by_code(self.session)
        self.assertEqual(self.call("mobile", "gate/send").json()["step"], "gate_code")
        self.assertEqual(self.err(self.call("mobile", "new/send", value=NEW_MOBILE)), "current_proof_required")


class ChangeFlowTests(GateBase):
    def test_mobile_change_the_code_goes_to_the_new_number_only(self):
        self.pass_gate("mobile")
        mail.outbox.clear()
        sent = self.call("mobile", "new/send", value=NEW_MOBILE).json()
        self.assertEqual((sent["step"], sent["channel"], sent["sent"], sent["resend_after_seconds"]),
                         ("new_code", "sms", True, 180))
        self.assertEqual(self.sms[-1][:2], ("+639181234567", "replacement_proof"))
        self.assertEqual(mail.outbox, [])
        self.assertEqual([s for s in self.sms if s[0] == "+639171234567"], [])
        done = self.call("mobile", "new/verify", code=self.sms[-1][2]).json()
        self.assertEqual((done["changed"], done["verified"], done["other_sessions_signed_out"]), (True, True, 1))
        m = Member.objects.get(pk=self.member.pk)
        self.assertEqual((m.mobile, m.mobile_state), ("+639181234567", "verified"))
        self.assertEqual(MemberContactAudit.objects.get().kind, "self_service")

    def test_other_sessions_are_signed_out_and_the_current_one_stays(self):
        self.pass_gate("mobile")
        self.call("mobile", "new/send", value=NEW_MOBILE)
        self.call("mobile", "new/verify", code=self.sms[-1][2])
        self.assertEqual(self.post("account/", token=self.raw).status_code, 200)
        self.assertEqual(self.post("account/", token=self.other_raw).json(), NOT_SIGNED_IN)
        self.assertIsNone(MemberSession.objects.get(pk=self.session.pk).revoked_at)
        self.assertEqual(MemberSession.objects.get(pk=self.other_device.pk).revoke_reason, "contact_change")

    def test_email_change_the_notices_go_to_the_old_contacts_and_the_code_to_the_new_one(self):
        self.pass_gate("email")
        mail.outbox.clear()
        sent = self.call("email", "new/send", value=NEW_EMAIL).json()
        self.assertEqual((sent["channel"], mail.outbox[-1].to), ("email", [NEW_EMAIL]))
        code = self.last_code()
        mail.outbox.clear()
        done = self.call("email", "new/verify", code=code).json()
        self.assertEqual((done["changed"], done["other_sessions_signed_out"]), (True, 1))
        self.assertEqual(Member.objects.get(pk=self.member.pk).email, NEW_EMAIL)
        self.assertTrue(any(m.to == ["maria@buyer.test"] and "was changed" in m.body for m in mail.outbox))
        self.assertEqual(len(self.notices), 1)  # the old mobile is texted too
        self.assertEqual(self.notices[0][0], "+639171234567")
        self.assertFalse(any(m.to == [NEW_EMAIL] for m in mail.outbox))

    def test_alt_email_add_gate_new_value_notice_and_both_sessions_stay(self):
        self.pass_gate("alt_email")
        mail.outbox.clear()
        sent = self.call("alt_email", "new/send", value=ALT).json()
        self.assertEqual((sent["channel"], mail.outbox[-1].to), ("email", [ALT]))
        done = self.call("alt_email", "new/verify", code=self.last_code()).json()
        self.assertEqual((done["changed"], done["other_sessions_signed_out"]), (True, 0))
        m = Member.objects.get(pk=self.member.pk)
        self.assertEqual((m.alt_email, m.alt_email_verified_at is not None), (ALT, True))
        self.assertTrue(any(x.to == ["maria@buyer.test"] and "alternative email was added" in x.body
                            for x in mail.outbox))
        self.assertEqual(self.post("account/", token=self.other_raw).status_code, 200)

    def test_verifying_the_same_unverified_email_is_not_a_change(self):
        self.set_member(email_state="pending", alt_email=ALT, alt_email_verified_at=timezone.now())
        self.pass_gate("email")
        self.call("email", "new/send", value="maria@buyer.test")
        done = self.call("email", "new/verify", code=self.last_code()).json()
        self.assertEqual(done["other_sessions_signed_out"], 0)
        self.assertEqual(Member.objects.get(pk=self.member.pk).email_state, "verified")
        self.assertEqual(MemberContactAudit.objects.get().kind, "first_verification")
        self.assertEqual(self.post("account/", token=self.other_raw).status_code, 200)

    def test_the_proof_is_used_once(self):
        self.pass_gate("alt_email")
        self.call("alt_email", "new/send", value=ALT)
        self.call("alt_email", "new/verify", code=self.last_code())
        self.age()
        self.assertEqual(self.err(self.call("alt_email", "new/send", value="other.alt@buyer.test")),
                         "current_proof_required")

    def test_a_new_value_needs_the_security_check_first(self):
        for kind, value in (("mobile", NEW_MOBILE), ("email", NEW_EMAIL), ("alt_email", ALT)):
            r = self.call(kind, "new/send", value=value)
            self.assertEqual((r.status_code, self.err(r)), (403, "current_proof_required"), kind)
        self.assertEqual((self.sms, mail.outbox), ([], []))

    def test_the_proof_ends_after_ten_minutes(self):
        self.pass_gate("email")
        MemberOtpChallenge.objects.filter(purpose="current_proof").update(used_at=timezone.now() - timedelta(minutes=11))
        self.assertEqual(self.err(self.call("email", "new/send", value=NEW_EMAIL)), "current_proof_required")

    def test_a_mobile_proof_does_not_open_the_email_change(self):
        self.pass_gate("mobile")
        self.assertEqual(self.err(self.call("email", "new/send", value=NEW_EMAIL)), "current_proof_required")

    def test_same_contact_in_use_and_bad_values(self):
        self.pass_gate("mobile")
        r = self.call("mobile", "new/send", value="09171234567")
        self.assertEqual((r.status_code, self.err(r), r.json()["error"]["fields"]["value"]),
                         (400, "same_contact", ["This is already your mobile number."]))
        self.new_member(email="carla@buyer.test", mobile="09175555555", name="Carla")
        r = self.call("mobile", "new/send", value="09175555555")
        self.assertEqual((r.status_code, self.err(r)), (409, "contact_in_use"))
        self.assertEqual(self.err(self.call("mobile", "new/send", value="+14155550123")), "invalid_request")
        self.assertEqual(self.err(self.call("mobile", "new/send", value="abc")), "invalid_request")
        self.assertEqual([s for s in self.sms if s[1] == "replacement_proof"], [])

    def test_alt_same_as_email_and_in_use_checks(self):
        self.pass_gate("alt_email")
        self.assertEqual(self.err(self.call("alt_email", "new/send", value="maria@buyer.test")), "same_contact")
        self.new_member(email="carla@buyer.test", mobile="09175555555", name="Carla")
        r = self.call("alt_email", "new/send", value="carla@buyer.test")
        self.assertEqual((r.status_code, self.err(r)), (409, "contact_in_use"))


class LimitTests(GateBase):
    def test_gate_send_inside_the_cooldown_does_not_send_again(self):
        self.call("mobile", "gate/send")
        again = self.call("mobile", "gate/send").json()
        self.assertEqual((again["sent"], again["step"], again["channel"]), (False, "gate_code", "email"))
        self.assertTrue(0 < again["resend_after_seconds"] <= 180)
        self.assertEqual(len(mail.outbox), 1)

    def test_resend_inside_three_minutes_is_429_with_retry_after_then_works(self):
        self.call("mobile", "gate/send")
        r = self.call("mobile", "gate/resend")
        self.assertEqual((r.status_code, self.err(r)), (429, "rate_limited"))
        self.assertTrue(0 < r.json()["error"]["retry_after"] <= 180)
        self.age(120)  # the old 60-second wait is long over; three minutes are not
        self.assertEqual(self.call("mobile", "gate/resend").status_code, 429)
        self.age(61)
        r = self.call("mobile", "gate/resend")
        self.assertEqual((r.status_code, r.json()["sent"]), (200, True))
        self.assertEqual(len(mail.outbox), 2)

    def test_new_value_resend_waits_three_minutes_for_the_same_value(self):
        self.pass_gate("alt_email")
        self.assertEqual(self.call("alt_email", "new/send", value=ALT).status_code, 200)
        r = self.call("alt_email", "new/send", value=ALT)
        self.assertEqual((r.status_code, self.err(r)), (429, "rate_limited"))
        self.assertGreater(r.json()["error"]["retry_after"], 120)
        self.age(120)
        self.assertEqual(self.call("alt_email", "new/send", value=ALT).status_code, 429)
        self.age(61)
        self.assertEqual(self.call("alt_email", "new/send", value=ALT).status_code, 200)

    def test_five_wrong_codes_burn_the_gate_code(self):
        self.call("mobile", "gate/send")
        code = self.last_code()
        for _ in range(4):
            self.assertEqual(self.err(self.call("mobile", "gate/verify", code="000000")), "wrong_code")
        self.assertEqual(self.err(self.call("mobile", "gate/verify", code="000000")), "code_burned")
        self.assertEqual(self.err(self.call("mobile", "gate/verify", code=code)), "code_burned")
        self.assertEqual(self.err(self.call("mobile", "new/send", value=NEW_MOBILE)), "current_proof_required")

    def test_five_wrong_codes_burn_the_new_value_code(self):
        self.pass_gate("alt_email")
        self.call("alt_email", "new/send", value=ALT)
        code = self.last_code()
        for _ in range(5):
            self.call("alt_email", "new/verify", code="000000")
        self.assertEqual(self.err(self.call("alt_email", "new/verify", code=code)), "code_burned")
        self.assertEqual(Member.objects.get(pk=self.member.pk).alt_email, "")

    def test_the_per_member_cap_still_applies(self):
        self.pass_gate("alt_email")  # one send spent
        for n in range(9):
            r = self.call("alt_email", "new/send", value=f"a{n}@buyer.test")
            self.assertEqual(r.status_code, 200, n)
            self.age()
        r = self.call("alt_email", "new/send", value="a99@buyer.test")
        self.assertEqual((r.status_code, self.err(r)), (429, "rate_limited"))

    def test_a_code_does_not_work_from_another_session(self):
        self.call("mobile", "gate/send")
        r = self.call("mobile", "gate/verify", token=self.other_raw, code=self.last_code())
        self.assertEqual(self.err(r), "code_expired")


class RoutesAndIsolationTests(GateBase):
    def test_remove_alt_email_is_gone(self):
        self.assertEqual(self.post("account/alt-email/remove/", token=self.raw).status_code, 404)

    def test_an_unknown_kind_is_404(self):
        for step in ("gate/send", "gate/resend", "gate/verify", "new/send", "new/verify"):
            self.assertEqual(self.call("name", step).json(), NOT_FOUND, step)

    def test_no_session_a_bad_token_and_another_sites_host(self):
        for step in ("gate/send", "gate/resend", "gate/verify", "new/send", "new/verify"):
            self.assertEqual(self.call("mobile", step, token="").json(), NOT_SIGNED_IN, step)
            self.assertEqual(self.call("mobile", step, host=OTHER_HOST).json(), NOT_SIGNED_IN, step)
            self.assertEqual(self.call("mobile", step, host="nowhere.example.test").json(), NOT_FOUND, step)

    def test_another_sites_member_is_isolated(self):
        ben = self.new_member(site=self.other_site, email="ben@buyer.test", mobile="09179999999", name="Ben")
        Member.objects.filter(pk=ben.pk).update(email_state="verified", mobile_state="verified")
        _, ben_raw = sessions.create_session(self.other_site, ben)
        self.pass_gate("mobile")
        r = self.call("mobile", "new/send", token=ben_raw, host=OTHER_HOST, value=NEW_MOBILE)
        self.assertEqual(self.err(r), "current_proof_required")
        sent = self.call("mobile", "gate/send", token=ben_raw, host=OTHER_HOST)
        self.assertEqual(sent.status_code, 200, sent.content)
        self.assertEqual(mail.outbox[-1].to, ["ben@buyer.test"])
        self.assertEqual(MemberOtpChallenge.objects.filter(site=self.other_site, member=self.member).count(), 0)


class CooldownScopeTests(GateBase):
    """Fix round 1, bug 2: the gate cooldown belongs to the kind and the destination, not the purpose alone."""

    def test_a_gate_for_another_kind_and_destination_sends_a_fresh_code(self):
        self.set_member(alt_email=ALT, alt_email_verified_at=timezone.now())
        first = self.call("mobile", "gate/send").json()  # code to the main email
        self.assertEqual((first["sent"], mail.outbox[-1].to), (True, ["maria@buyer.test"]))
        second = self.call("email", "gate/send").json()  # code to the alt email, inside 3 minutes
        self.assertEqual((second["sent"], second["step"]), (True, "gate_code"))
        self.assertEqual((len(mail.outbox), mail.outbox[-1].to), (2, [ALT]))
        done = self.call("email", "gate/verify", code=self.last_code())
        self.assertEqual((done.status_code, done.json()["step"]), (200, "new_value"))

    def test_the_same_kind_inside_three_minutes_is_still_held_back(self):
        self.call("mobile", "gate/send")
        again = self.call("mobile", "gate/send").json()
        self.assertEqual((again["sent"], again["resend_after_seconds"] > 0), (False, True))
        r = self.call("mobile", "gate/resend")
        self.assertEqual((r.status_code, r.json()["error"]["retry_after"] > 0), (429, True))
        self.assertEqual(len(mail.outbox), 1)

    def test_the_same_kind_to_a_different_destination_sends_again(self):
        self.call("email", "gate/send")  # no alt: code by SMS to the mobile
        self.set_member(alt_email=ALT, alt_email_verified_at=timezone.now())  # the order now picks the alt email
        sent = self.call("email", "gate/send").json()
        self.assertEqual((sent["sent"], sent["channel"], mail.outbox[-1].to), (True, "email", [ALT]))
