"""The legacy claim through sign-in (ClickUp z8uq9mrr82, parent z8uq9mrr6p): signin/request/ routes a contact no member
holds to the username step, signin/username/ sends the claim code to the invite's own contact, and the claim's verify,
resend and finish carry on from that proof."""
import re
from unittest import mock

from django.core import mail
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from apps.members import hooks, messaging, signin
from apps.members.models import DistributorInvite, Member, MemberOtpChallenge
from apps.members.tests.base import BINDING, OTHER_BINDING, MembersTestCase

PH = "+639170000001"
PH_TYPED = "09170000001"
OVERSEAS = "+447700900111"
INVITE_EMAIL = "dina@example.test"


@override_settings(DISTRIBUTOR_CLAIM_ENABLED=True)
class SigninClaimCase(MembersTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.sent = []
        hooks._sms_transport.clear()
        hooks.register_sms_transport(available=lambda: True, deliver_code=self._deliver, precheck=None)
        self.addCleanup(hooks._sms_transport.clear)

    def _deliver(self, challenge, code, category):
        self.sent.append((challenge.target, challenge.purpose, code))
        return "queued"

    def invite(self, username="TWC_Dist1", mobile=PH, email=INVITE_EMAIL, site=None, **extra):
        return DistributorInvite.objects.create(site=site or self.site, username=username, mobile=mobile,
                                                full_name="Dina Distributor", email=email, **extra)

    def username(self, username="twc_dist1", **extra):
        extra.setdefault("binding", BINDING)
        return self.post("signin/username/", username=username, **extra)

    def request_ok(self, contact, **extra):
        response = self.request_code(contact, **extra)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def claim(self, path, **fields):
        fields.setdefault("binding", BINDING)
        return self.post("claim/" + path, **fields)

    def mail_code(self):
        return re.search(r"code is (\d{6})", mail.outbox[-1].body).group(1)


class RoutingTests(SigninClaimCase):
    def setUp(self):
        super().setUp()
        self.real_email_rule()

    def test_a_member_with_a_confirmed_ph_mobile_gets_the_normal_code(self):
        Member.objects.filter(pk=self.member.pk).update(mobile_state="verified")
        answer = self.request_ok("09171234567")
        self.assertEqual((answer["next"], answer["step"]), ("code_sent", "code"))
        self.assertEqual([s[1] for s in self.sent], ["signin"])

    def test_a_member_with_an_overseas_mobile_gets_the_code_by_email(self):
        Member.objects.filter(pk=self.member.pk).update(mobile=OVERSEAS, mobile_state="verified", email_state="verified")
        answer = self.request_ok(OVERSEAS)
        self.assertEqual(answer["next"], "code_sent")
        self.assertEqual((self.sent, len(mail.outbox)), ([], 1))

    def test_a_member_who_also_has_an_unclaimed_invite_gets_the_normal_sign_in(self):
        Member.objects.filter(pk=self.member.pk).update(mobile_state="verified")
        self.invite(mobile="+639171234567")
        self.assertEqual(self.request_ok("09171234567")["next"], "code_sent")

    def test_an_unclaimed_ph_invite_goes_to_the_username_step(self):
        self.invite()
        answer = self.request_ok(PH_TYPED)
        self.assertEqual(answer, {"step": "username", "message": messaging.CLAIM_USERNAME_PROMPT,
                                  "offer_email": False, "next": "username", "sent_to": ""})
        self.assertEqual((self.sent, mail.outbox), ([], []))
        decoy = MemberOtpChallenge.objects.get(purpose="signin", requested_contact=PH)
        self.assertTrue(decoy.code_hash.startswith("decoy:"))

    def test_an_email_is_refused_even_when_it_is_on_an_invite(self):
        self.invite()
        for email in (INVITE_EMAIL, "nobody@buyer.test", "ben@buyer.test"):
            with self.subTest(email=email):
                response = self.request_code(email)
                self.assertEqual((response.status_code, response.json()["error"]["code"]), (400, "invalid_request"))
                self.assertEqual(response.json()["error"]["fields"], {"contact": ["Enter your mobile number."]})
        self.assertEqual((self.sent, mail.outbox), ([], []))

    def test_the_store_owner_email_is_refused_like_every_other_email(self):
        self.site.owner_member = self.member
        self.site.save(update_fields=["owner_member"])
        response = self.request_code("maria@buyer.test")
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (400, "invalid_request"))
        self.assertEqual(response.json()["error"]["fields"], {"contact": ["Enter your mobile number."]})
        self.assertEqual((self.sent, mail.outbox), ([], []))

    def test_the_store_owner_signs_in_by_their_own_member_mobile(self):
        self.site.owner_member = self.member
        self.site.save(update_fields=["owner_member"])
        Member.objects.filter(pk=self.member.pk).update(mobile_state="verified")
        answer = self.request_ok("09171234567")
        self.assertEqual((answer["next"], answer["step"]), ("code_sent", "code"))
        self.assertEqual([(s[0], s[1]) for s in self.sent], [("+639171234567", "signin")])
        verified = self.post("signin/verify/", code=self.sent[0][2])
        self.assertEqual((verified.status_code, verified.json()["member"]["id"]), (200, self.member.public_id))
        self.assertTrue(verified.json()["member"]["capabilities"]["store_owner"])

    def test_not_found_has_a_visible_message_for_a_mobile(self):
        mobile = self.request_ok("09175550999")
        overseas = self.request_ok("+442071234567", binding=OTHER_BINDING)
        self.assertEqual((mobile["next"], mobile["step"], mobile["message"]),
                         ("not_found", "contact", "This mobile number is not registered in our system."))
        self.assertEqual((overseas["next"], overseas["message"]), ("not_found", mobile["message"]))
        self.assertEqual((self.sent, mail.outbox), ([], []))

    def claimed_by(self, member, mobile=PH, **extra):
        """An invite on `mobile` that `member` claimed (the member's own mobile has since changed)."""
        return self.invite(mobile=mobile, claimed_at=timezone.now(), claimed_member=member, **extra)

    def test_a_claimed_ph_invite_mobile_signs_in_the_member_who_claimed_it(self):
        member = Member.objects.create(site=self.site, full_name="Dina", mobile="+639175550123", email=INVITE_EMAIL,
                                       mobile_state="verified", email_state="verified", source="distributor_claim")
        self.claimed_by(member)
        answer = self.request_ok(PH_TYPED)
        self.assertEqual((answer["next"], answer["step"], answer["offer_email"], answer["message"]),
                         ("code_sent", "code", True, signin.GENERIC))
        self.assertEqual([(s[0], s[1]) for s in self.sent], [("+639175550123", "signin")])  # the member's own mobile
        self.assertEqual(mail.outbox, [])
        verified = self.post("signin/verify/", code=self.sent[0][2])
        self.assertEqual(verified.status_code, 200, verified.content)
        self.assertEqual(verified.json()["member"]["id"], member.public_id)

    def test_a_claimed_ph_invite_mobile_with_no_email_on_file_gets_no_email_offer(self):
        member = Member.objects.create(site=self.site, full_name="Dina", mobile="+639175550123", email="",
                                       mobile_state="verified", email_state="unverified", source="distributor_claim")
        self.claimed_by(member)
        answer = self.request_ok(PH_TYPED)
        self.assertEqual((answer["next"], answer["offer_email"]), ("code_sent", False))
        self.assertEqual(len(self.sent), 1)

    def test_a_claimed_overseas_invite_mobile_emails_the_claiming_member(self):
        member = Member.objects.create(site=self.site, full_name="Dina", mobile="+447700900222", email="dina.real@buyer.test",
                                       mobile_state="verified", email_state="verified", source="distributor_claim")
        self.claimed_by(member, mobile=OVERSEAS)
        answer = self.request_ok(OVERSEAS)
        self.assertEqual((answer["next"], answer["message"]), ("code_sent", signin.GENERIC))
        self.assertEqual((self.sent, len(mail.outbox), mail.outbox[0].to), ([], 1, ["dina.real@buyer.test"]))
        verified = self.post("signin/verify/", code=self.mail_code())
        self.assertEqual((verified.status_code, verified.json()["member"]["id"]), (200, member.public_id))

    def test_a_claimed_overseas_invite_mobile_with_no_verified_email_gets_no_email_and_nothing_is_sent(self):
        member = Member.objects.create(site=self.site, full_name="Dina", mobile="+447700900222", email="dina.real@buyer.test",
                                       mobile_state="verified", email_state="pending", source="distributor_claim")
        self.claimed_by(member, mobile=OVERSEAS)
        answer = self.request_ok(OVERSEAS)
        self.assertEqual((answer["next"], answer["message"]), ("no_email", messaging.CLAIM_NO_EMAIL))
        self.assertEqual((self.sent, mail.outbox), ([], []))

    def test_a_claimed_overseas_invite_whose_member_has_a_ph_mobile_is_texted_at_that_mobile(self):
        member = Member.objects.create(site=self.site, full_name="Dina", mobile="+639175550123", email="",
                                       mobile_state="verified", email_state="unverified", source="distributor_claim")
        self.claimed_by(member, mobile=OVERSEAS)
        answer = self.request_ok(OVERSEAS)
        self.assertEqual(answer["next"], "code_sent")
        self.assertEqual(([(s[0], s[1]) for s in self.sent], mail.outbox), ([("+639175550123", "signin")], []))

    def test_a_claimed_invite_with_no_member_link_is_not_found(self):
        self.invite(claimed_at=timezone.now())
        answer = self.request_ok(PH_TYPED)
        self.assertEqual((answer["next"], answer["message"]), ("not_found", messaging.NOT_FOUND_MOBILE))
        self.assertEqual((self.sent, mail.outbox), ([], []))

    def test_a_member_on_the_mobile_itself_always_gets_the_normal_sign_in_claimed_or_registered(self):
        Member.objects.filter(pk=self.member.pk).update(mobile_state="verified")
        self.claimed_by(self.member, mobile="+639171234567")  # claimed, and the account still holds that mobile
        self.assertEqual(self.request_ok("09171234567")["next"], "code_sent")
        self.assertEqual([s[1] for s in self.sent], ["signin"])

    def test_a_claimed_invite_on_another_mobile_does_not_hide_an_unclaimed_one(self):
        member = Member.objects.create(site=self.site, full_name="Dina", mobile="+639175550123", email="",
                                       mobile_state="verified", email_state="unverified", source="distributor_claim")
        self.claimed_by(member, username="old", mobile="+639170000002")
        self.invite()
        self.assertEqual(self.request_ok(PH_TYPED)["next"], "username")
        self.assertEqual(self.request_ok("09170000002", binding=OTHER_BINDING)["next"], "code_sent")

    def test_another_sites_invite_is_not_found(self):
        self.invite(site=self.other_site)
        self.assertEqual(self.request_ok(PH_TYPED)["next"], "not_found")

    def test_the_switch_off_never_reaches_the_username_step(self):
        self.invite()
        with override_settings(DISTRIBUTOR_CLAIM_ENABLED=False):
            self.assertEqual(self.request_ok(PH_TYPED)["next"], "not_found")
            response = self.username()
            self.assertEqual((response.status_code, response.json()["error"]["code"]), (404, "not_found"))

    def test_the_decoy_counts_toward_the_send_limits(self):
        for _ in range(3):
            self.request_code("09175550999")
            self.age_challenges()
        self.assertEqual(self.request_code("09175550999").status_code, 429)


class UsernameStepTests(SigninClaimCase):
    def test_a_ph_invite_gets_an_sms_to_its_mobile_and_the_claim_finishes(self):
        invite = self.invite()
        self.request_ok(PH_TYPED)
        response = self.username("TWC_DIST1")  # case-insensitive
        self.assertEqual((response.status_code, response.json()), (200, {
            "next": "code_sent", "message": messaging.CLAIM_SENT_SMS, "channel": "sms", "sent_to": ""}))
        self.assertEqual([(s[0], s[1]) for s in self.sent], [(PH, "claim")])
        verified = self.claim("verify/", code=self.sent[0][2]).json()
        self.assertEqual((verified["email_verified"], verified["email_proof_required"]), (False, False))
        done = self.claim("finish/", ticket=verified["ticket"], full_name="Dina D", email="new@example.test", username="TWC_Dist1")
        self.assertEqual(done.status_code, 200, done.content)
        member = Member.objects.get(site=self.site, mobile=PH)
        self.assertEqual((member.mobile_state, member.email_state), ("verified", "pending"))
        invite.refresh_from_db()
        self.assertEqual(invite.claimed_member, member)

    def test_an_overseas_invite_with_an_email_gets_the_code_by_email_and_it_counts_as_the_verified_email(self):
        self.invite(mobile=OVERSEAS)
        self.assertEqual(self.request_ok(OVERSEAS)["next"], "username")
        response = self.username()
        body = response.json()
        self.assertEqual((response.status_code, body["next"], body["channel"]), (200, "code_sent", "email"))
        self.assertEqual(body["sent_to"], "d***@example.test")
        self.assertIn(body["sent_to"], body["message"])
        self.assertEqual((self.sent, [m.to for m in mail.outbox]), ([], [[INVITE_EMAIL]]))
        self.assertIn("activation code", mail.outbox[0].subject)
        verified = self.claim("verify/", code=self.mail_code()).json()
        self.assertEqual((verified["email_verified"], verified["email_proof_required"]), (True, False))
        done = self.claim("finish/", ticket=verified["ticket"], full_name="Dina D", email=INVITE_EMAIL.upper(), username="TWC_Dist1")
        self.assertEqual(done.status_code, 200, done.content)
        member = Member.objects.get(site=self.site, mobile=OVERSEAS)
        self.assertEqual((member.email_state, member.mobile_state), ("verified", "pending"))
        self.assertFalse(MemberOtpChallenge.objects.filter(purpose="email_verify").exists())

    def test_another_email_after_an_email_proof_falls_back_to_the_email_code_rule(self):
        self.invite(mobile=OVERSEAS)
        self.request_ok(OVERSEAS)
        self.username()
        verified = self.claim("verify/", code=self.mail_code()).json()
        done = self.claim("finish/", ticket=verified["ticket"], full_name="Dina D", email="other@example.test", username="TWC_Dist1")
        self.assertEqual((done.status_code, done.json()["error"]["code"]), (422, "claim_refused"))

    def test_an_overseas_invite_without_an_email_sends_nothing(self):
        self.invite(mobile=OVERSEAS, email="")
        self.request_ok(OVERSEAS)
        response = self.username()
        self.assertEqual((response.status_code, response.json()), (200, {
            "next": "no_email", "message": messaging.CLAIM_NO_EMAIL, "channel": "", "sent_to": ""}))
        self.assertIn("message our page Cyra", response.json()["message"])
        self.assertNotIn("http", response.json()["message"])
        self.assertEqual((self.sent, mail.outbox), ([], []))
        self.assertFalse(MemberOtpChallenge.objects.filter(purpose="claim").exists())

    def test_two_invites_with_one_email_are_each_found_by_their_own_mobile(self):
        self.invite(username="first", mobile="+639170000003")
        self.invite(username="second", mobile="+639170000004")
        self.request_ok("09170000004")
        self.assertEqual(self.username("first").json()["next"], "username_mismatch")  # the other row's username
        self.assertEqual(self.username("second").json()["next"], "code_sent")
        self.assertEqual(self.sent[0][0], "+639170000004")

    def test_a_wrong_username_is_a_mismatch_and_guesses_are_limited(self):
        self.invite()
        self.request_ok(PH_TYPED)
        for _ in range(5):
            response = self.username("guess")
            self.assertEqual((response.status_code, response.json()["next"], response.json()["message"]),
                             (200, "username_mismatch", messaging.CLAIM_MISMATCH))
        self.assertEqual(self.username("guess").status_code, 429)
        self.assertEqual(self.username("twc_dist1").status_code, 429)  # even the right one, inside the window
        self.assertEqual(self.sent, [])

    def test_the_guess_limit_is_per_site_and_contact(self):
        self.invite()
        self.request_ok(PH_TYPED)
        for _ in range(5):
            self.username("guess")
        self.request_ok("09175550999", binding=OTHER_BINDING)
        self.assertEqual(self.username("guess", binding=OTHER_BINDING).status_code, 200)

    def test_an_invite_claimed_after_the_request_answers_mismatch_and_sends_nothing(self):
        self.invite()
        self.request_ok(PH_TYPED)
        DistributorInvite.objects.update(claimed_at=timezone.now())
        response = self.username()
        self.assertEqual((response.status_code, response.json()["next"], response.json()["message"]),
                         (200, "username_mismatch", messaging.CLAIM_MISMATCH))
        self.assertEqual(self.sent, [])

    def test_another_sites_invite_is_never_used(self):
        self.invite(site=self.other_site)
        self.request_ok(PH_TYPED)
        self.assertEqual(self.username().json()["next"], "username_mismatch")
        self.assertEqual(self.sent, [])

    def test_without_a_sign_in_request_the_answer_is_code_expired(self):
        self.invite()
        response = self.username()
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (400, "code_expired"))

    def test_the_contact_comes_from_the_server_never_the_client(self):
        self.invite()
        self.invite(username="other", mobile="+639170000009", email="other@example.test")
        self.request_ok(PH_TYPED)
        response = self.username("other", contact="09170000009", mobile="09170000009", email="other@example.test")
        self.assertEqual(response.json()["next"], "username_mismatch")
        self.assertEqual(self.sent, [])

    def test_a_blank_or_long_username_is_a_validation_error(self):
        self.invite()
        self.request_ok(PH_TYPED)
        for value in ("", "   ", "x" * 81):
            response = self.username(value)
            self.assertEqual((response.status_code, response.json()["error"]["code"]), (400, "invalid_request"))
            self.assertIn("username", response.json()["error"]["fields"])

    def test_the_send_limits_still_apply(self):
        self.invite()
        self.request_ok(PH_TYPED)
        self.assertEqual(self.username().status_code, 200)
        self.assertEqual(self.username().status_code, 429)  # the one-minute wait between claim sends
        self.assertEqual(len(self.sent), 1)

    def test_sms_paused_stops_only_an_sms_send(self):
        self.invite()
        self.invite(username="abroad", mobile=OVERSEAS)
        self.request_ok(PH_TYPED)
        self.request_ok(OVERSEAS, binding=OTHER_BINDING)
        hooks._sms_transport.clear()  # no SMS transport at all
        response = self.username()
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (503, "sms_unavailable"))
        sent = self.username("abroad", binding=OTHER_BINDING)
        self.assertEqual((sent.status_code, sent.json()["next"], len(mail.outbox)), (200, "code_sent", 1))

    def test_every_answer_is_padded_even_an_error(self):
        self.invite()
        with mock.patch.object(signin, "pad") as pad:
            self.username()  # code_expired
            self.request_ok(PH_TYPED)
            self.username("guess")
            self.assertEqual(pad.call_count, 3)

    def test_nothing_logs_a_username_or_a_mobile(self):
        self.invite(mobile=OVERSEAS)
        with self.assertNoLogs("apps", level="DEBUG"):
            self.request_ok(OVERSEAS)
            self.username("guess")
            self.username("twc_dist1")

    def test_a_site_isolated_host_answers_the_unknown_site_404(self):
        self.invite()
        self.request_ok(PH_TYPED)
        response = self.username(host="nobody.negosyotest.com")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.sent, [])


class ClaimContinuationTests(SigninClaimCase):
    def test_resend_goes_to_the_same_channel_as_the_first_code(self):
        self.invite(mobile=OVERSEAS)
        self.request_ok(OVERSEAS)
        self.username()
        self.age_challenges()
        self.assertEqual(self.claim("resend/").status_code, 200)
        self.assertEqual((len(mail.outbox), self.sent), (2, []))
        verified = self.claim("verify/", code=self.mail_code())
        self.assertEqual(verified.status_code, 200, verified.content)

    def test_an_overseas_email_proof_can_still_request_a_different_email_code(self):
        self.invite(mobile=OVERSEAS)
        self.request_ok(OVERSEAS)
        self.username()
        verified = self.claim("verify/", code=self.mail_code()).json()
        response = self.claim("email/send/", ticket=verified["ticket"], email="other@example.test")
        self.assertEqual(response.status_code, 200)

    def test_an_existing_member_claiming_by_email_proof_keeps_an_unverified_mobile(self):
        # The email is verified: for a number a member holds, an emailed code counts only at a verified or staff-set
        # email (z8uq9n2hy9); a bare pending one can be set by a referring member.
        existing = Member.objects.create(site=self.site, full_name="Ex", mobile=OVERSEAS, email=INVITE_EMAIL,
                                         mobile_state="pending", email_state="verified", source="onboarding")
        self.invite(mobile=OVERSEAS)
        self.assertEqual(self.sent, [])
        self.client.cookies.clear()
        cache.clear()
        # The claim itself (the member reaches it by the old route): an email code proves the email, not the number.
        self.claim_request("twc_dist1", OVERSEAS)
        verified = self.claim("verify/", code=self.mail_code()).json()
        done = self.claim("finish/", ticket=verified["ticket"], full_name="Ex", email=INVITE_EMAIL, username="TWC_Dist1")
        self.assertEqual(done.status_code, 200, done.content)
        existing.refresh_from_db()
        self.assertEqual((existing.membership_type, existing.mobile_state, existing.email_state),
                         ("distributor", "pending", "verified"))


class MemberFallbackTests(SigninClaimCase):
    def setUp(self):
        super().setUp()
        self.real_email_rule()

    """SIGNIN-MOBILE-ONLY-EMAIL-FALLBACK: a PH member is texted and may then ask for the email; an overseas member
    is emailed, or told to message the page when there is no email on file."""

    def member_with(self, *, email_state, mobile="+639175550123", email="pam@buyer.test"):
        member = Member.objects.create(site=self.site, full_name="Pam", mobile=mobile, email=email,
                                       mobile_state="verified", email_state=email_state, source="onboarding")
        return member

    def test_a_ph_member_with_an_email_gets_sms_then_the_email_choice(self):
        self.member_with(email_state="verified")
        answer = self.request_ok("09175550123")
        self.assertEqual((answer["next"], answer["offer_email"]), ("code_sent", True))
        self.assertEqual([(s[0], s[1]) for s in self.sent], [("+639175550123", "signin")])
        self.age_challenges()  # the 60 second countdown ends
        accepted = self.post("signin/accept-email/")
        self.assertEqual(accepted.status_code, 200)
        self.assertEqual(mail.outbox[-1].to, ["pam@buyer.test"])
        verified = self.post("signin/verify/", code=self.mail_code())
        self.assertEqual(verified.status_code, 200, verified.content)

    def test_an_email_code_proves_a_pending_email(self):
        member = self.member_with(email_state="verified")
        self.request_ok("09175550123")
        self.age_challenges()
        self.post("signin/accept-email/")
        self.assertEqual(self.post("signin/verify/", code=self.mail_code()).status_code, 200)
        member.refresh_from_db()
        self.assertEqual(member.email_state, "verified")

    def test_a_ph_member_without_an_email_gets_sms_only(self):
        self.member_with(email_state="unverified")
        answer = self.request_ok("09175550123")
        self.assertEqual((answer["next"], answer["offer_email"]), ("code_sent", False))
        self.assertEqual(len(self.sent), 1)
        self.age_challenges()
        self.post("signin/accept-email/")
        self.assertEqual(mail.outbox, [])  # nothing to send the email to

    def test_an_overseas_member_with_an_email_is_emailed(self):
        self.member_with(email_state="verified", mobile=OVERSEAS)
        answer = self.request_ok(OVERSEAS)
        self.assertEqual((answer["next"], self.sent, len(mail.outbox)), ("code_sent", [], 1))

    def test_an_overseas_member_without_an_email_gets_the_cyra_message(self):
        self.member_with(email_state="unverified", mobile=OVERSEAS)
        answer = self.request_ok(OVERSEAS)
        self.assertEqual((answer["next"], answer["step"], answer["message"]), ("no_email", "contact", messaging.CLAIM_NO_EMAIL))
        self.assertNotIn("invitation", answer["message"])
        self.assertEqual((self.sent, mail.outbox), ([], []))

    def test_the_sms_outage_answers_sms_down_and_offers_the_email_only_when_one_is_on_file(self):
        from apps.members.models import Member as M  # noqa: F401

        self.member_with(email_state="verified")
        self.member_with(email_state="unverified", mobile="+639175550124", email="lee@buyer.test")
        hooks._sms_transport.clear()
        hooks.register_sms_transport(available=lambda: True, deliver_code=self._deliver, precheck=None,
                                     would_refuse=lambda site: True)
        with_email = self.request_ok("09175550123")
        without = self.request_ok("09175550124", binding=OTHER_BINDING)
        self.assertEqual((with_email["next"], with_email["offer_email"]), ("sms_down", True))
        self.assertEqual((without["next"], without["offer_email"]), ("sms_down", False))
        self.assertEqual((self.sent, mail.outbox), ([], []))

    def test_sent_to_is_the_masked_email_on_every_email_path_and_empty_for_sms(self):
        self.member_with(email_state="verified")  # pam@buyer.test, PH
        self.member_with(email_state="verified", mobile=OVERSEAS, email="olga@buyer.test")
        full = ("pam@buyer.test", "olga@buyer.test")

        def clean(response):
            self.assertFalse(any(address in response.content.decode() for address in full))
            return response.json()["sent_to"]

        # 1 and 4: an overseas request and its resend email the same live code
        self.assertEqual(clean(self.request_code(OVERSEAS)), "o***@buyer.test")
        self.age_challenges()
        self.assertEqual(clean(self.post("signin/resend/")), "o***@buyer.test")
        # a PH request is texted: no address
        self.assertEqual(clean(self.request_code("09175550123", binding=OTHER_BINDING)), "")
        self.age_challenges()
        # 2: the PH accept-email path
        self.assertEqual(clean(self.post("signin/accept-email/", binding=OTHER_BINDING)), "p***@buyer.test")

    def test_sent_to_on_the_sms_outage_email_path_and_every_no_send_answer(self):
        self.member_with(email_state="verified")
        self.member_with(email_state="unverified", mobile=OVERSEAS, email="lee@buyer.test")
        hooks._sms_transport.clear()
        hooks.register_sms_transport(available=lambda: True, deliver_code=self._deliver, precheck=None,
                                     would_refuse=lambda site: True)
        down = self.request_ok("09175550123")
        self.assertEqual((down["next"], down["sent_to"]), ("sms_down", ""))
        self.age_challenges()
        accepted = self.post("signin/accept-email/")  # 3: "Email me a code"
        self.assertEqual(accepted.json()["sent_to"], "p***@buyer.test")
        self.assertNotIn("pam@buyer.test", accepted.content.decode())
        for contact, binding in (("+447700900111", OTHER_BINDING), ("09175559999", "third-browser-binding-0123456789")):
            self.assertEqual(self.request_ok(contact, binding=binding)["sent_to"], "")
        self.assertEqual(self.request_ok(OVERSEAS, binding="fourth-browser-binding-012345678")["sent_to"], "")  # no_email

    def test_every_member_answer_names_next(self):
        self.member_with(email_state="verified")
        for contact, binding in (("09175550123", BINDING), ("09175550999", OTHER_BINDING)):
            self.assertIn("next", self.request_ok(contact, binding=binding))
        self.age_challenges()
        self.assertIn("next", self.post("signin/resend/").json())

    def test_an_sms_outage_never_blocks_an_overseas_member_with_an_email(self):
        self.member_with(email_state="verified", mobile=OVERSEAS)
        self.member_with(email_state="unverified", mobile="+447700900222", email="lee@buyer.test")
        hooks._sms_transport.clear()  # no SMS transport at all: every text is refused with a 503
        self.assertEqual(self.request_code("09175550123").status_code, 503)  # a PH number needs SMS
        answer = self.request_ok(OVERSEAS)
        self.assertEqual((answer["next"], len(mail.outbox)), ("code_sent", 1))
        self.age_challenges()
        self.assertEqual(self.post("signin/resend/").json()["next"], "code_sent")
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(self.request_ok("+447700900222", binding=OTHER_BINDING)["next"], "no_email")
        self.assertEqual(self.request_ok("+442071234567", binding="third-browser-binding-0123456789")["next"], "not_found")

    def test_an_sms_outage_never_blocks_an_overseas_invite_at_the_username_step(self):
        self.invite(mobile=OVERSEAS)
        self.request_ok(OVERSEAS)
        hooks._sms_transport.clear()
        response = self.username()
        self.assertEqual((response.status_code, response.json()["next"], len(mail.outbox)), (200, "code_sent", 1))
