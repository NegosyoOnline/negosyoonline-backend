"""The distributor claim: username + mobile, a text code, then finish (ClickUp z8uq9mn1qg, BE-1)."""
from unittest import mock

from django.core.cache import cache
from django.test import override_settings

from apps.members import hooks, signin
from apps.members.models import DistributorInvite, Member, MemberOtpChallenge
from apps.operators.models import OperatorAuditEntry
from apps.members.tests.base import BINDING, NOT_FOUND, OTHER_BINDING, OTHER_HOST, MembersTestCase
from apps.storefront.tests.base import SECRET

MOBILE = "+639170000001"
TYPED = "09170000001"
EMAIL = "dist@example.test"


@override_settings(DISTRIBUTOR_CLAIM_ENABLED=True)
class ClaimCase(MembersTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.sent = []
        hooks._sms_transport.clear()
        hooks.register_sms_transport(available=lambda: True, deliver_code=self._deliver, precheck=None)
        self.addCleanup(hooks._sms_transport.clear)
        self.invite = DistributorInvite.objects.create(
            site=self.site, username="TWC_Dist1", mobile=MOBILE, full_name="Dina Distributor", email="Dina@Example.test".lower())

    def _deliver(self, challenge, code, category):
        self.sent.append((challenge.target, code))
        return "queued"

    def claim(self, path, **fields):
        fields.setdefault("binding", BINDING)
        return self.post("claim/" + path, **fields)

    def ask(self, username="twc_dist1", mobile=TYPED, **extra):
        return self.claim_request(username, mobile, **extra)

    def to_ticket(self):
        self.assertEqual(self.ask().status_code, 200)
        self.assertEqual(len(self.sent), 1)
        response = self.claim("verify/", code=self.sent[-1][1])
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def finish(self, ticket, name="Dina D", email=EMAIL, **extra):
        extra.setdefault("username", "TWC_Dist1")
        return self.claim("finish/", ticket=ticket, full_name=name, email=email, **extra)


class FlowTests(ClaimCase):
    def test_exact_match_then_code_then_finish_creates_a_distributor_and_signs_in(self):
        response = self.ask()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["step"], "code")
        self.assertEqual(self.sent[0][0], MOBILE)
        verified = self.claim("verify/", code=self.sent[0][1])
        self.assertEqual(verified.status_code, 200)
        body = verified.json()
        self.assertEqual((body["full_name"], body["email"]), ("Dina Distributor", "dina@example.test"))
        done = self.finish(body["ticket"])
        self.assertEqual(done.status_code, 200, done.content)
        out = done.json()
        member = Member.objects.get(site=self.site, mobile=MOBILE)
        self.assertEqual((member.membership_type, member.source, member.mobile_state, member.email_state),
                         ("distributor", "distributor_claim", "verified", "pending"))
        self.assertEqual(out["member"]["membership_type"], "distributor")
        self.assertEqual(out["member"]["id"], member.public_id)
        self.invite.refresh_from_db()
        self.assertEqual(self.invite.claimed_member, member)
        self.assertIsNotNone(self.invite.claimed_at)
        me = self.post("me/", token=out["token"])
        self.assertEqual(me.status_code, 200)
        self.assertEqual(me.json()["member"]["membership_type"], "distributor")

    def test_a_claim_of_an_existing_member_sets_the_chosen_username(self):
        member = self.new_member(email="old@buyer.test", mobile=TYPED, name="Old Name")
        self.ask()
        ticket = self.claim("verify/", code=self.sent[-1][1]).json()["ticket"]
        self.assertEqual(self.finish(ticket, email="x@example.test").status_code, 200)
        member.refresh_from_db()
        self.assertEqual(member.referral_username, "TWC_Dist1")

    def test_a_claim_may_keep_the_handle_the_member_already_has(self):
        member = self.new_member(email="old@buyer.test", mobile=TYPED, name="Old Name")
        Member.objects.filter(pk=member.pk).update(referral_username="earlier")
        self.ask()
        ticket = self.claim("verify/", code=self.sent[-1][1]).json()["ticket"]
        self.assertEqual(self.finish(ticket, email="x@example.test", username="earlier").status_code, 200)
        member.refresh_from_db()
        self.assertEqual(member.referral_username, "earlier")
        self.assertIsNotNone(member.username_confirmed_at)

    def test_a_claim_over_a_member_held_handle_is_refused_and_the_prefill_is_blank(self):
        holder = self.new_member(email="h@buyer.test", mobile="09170000099", name="Holder")
        Member.objects.filter(pk=holder.pk).update(referral_username="twc_dist1")
        verified = self.to_ticket()
        self.assertEqual(verified["username"], "")  # taken: no error, just blank
        response = self.finish(verified["ticket"])
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (400, "invalid_request"))
        self.assertEqual(response.json()["error"]["fields"]["username"], ["This username is already taken."])
        self.assertFalse(Member.objects.filter(site=self.site, mobile=MOBILE).exists())  # nothing was created
        self.invite.refresh_from_db()
        self.assertIsNone(self.invite.claimed_member)
        self.assertEqual(self.finish(verified["ticket"], username="Dina2").status_code, 200)  # the ticket still works

    def test_a_new_claimed_distributor_keeps_the_prefilled_invite_username_and_is_confirmed(self):
        verified = self.to_ticket()
        self.assertEqual(verified["username"], "TWC_Dist1")
        done = self.finish(verified["ticket"], username=verified["username"])
        self.assertEqual(done.status_code, 200)
        member = Member.objects.get(site=self.site, mobile=MOBILE)
        self.assertEqual(member.referral_username, "TWC_Dist1")
        self.assertIsNotNone(member.username_confirmed_at)
        self.assertFalse(done.json()["member"]["username_step"])

    def test_a_claim_with_a_new_username_leaves_the_invite_username_alone(self):
        ticket = self.to_ticket()["ticket"]
        self.assertEqual(self.finish(ticket, username="  Dina_New ").status_code, 200)
        self.assertEqual(Member.objects.get(site=self.site, mobile=MOBILE).referral_username, "Dina_New")
        self.invite.refresh_from_db()
        self.assertEqual(self.invite.username, "TWC_Dist1")
        entry = OperatorAuditEntry.objects.get(action="members_referral_username_changed")
        self.assertEqual(entry.detail, {"site": self.site.public_id, "via": "claim"})
        self.assertNotIn("dina_new", str(entry.detail).lower())

    def test_format_and_taken_names_are_refused_at_the_claim(self):
        other = DistributorInvite.objects.create(site=self.site, username="Other1", mobile="+639170000002")
        holder = self.new_member(email="h@buyer.test", mobile="09170000098", name="Holder")
        Member.objects.filter(pk=holder.pk).update(referral_username="Held1")
        ticket = self.to_ticket()["ticket"]  # a refused finish keeps the ticket usable
        for bad in ("", "   ", "x" * 81, "bad\x00name", "other1", "HELD1"):
            response = self.finish(ticket, username=bad)
            self.assertEqual((response.status_code, response.json()["error"]["code"]), (400, "invalid_request"), repr(bad))
            self.assertIn("username", response.json()["error"]["fields"], repr(bad))
        self.assertEqual(other.claimed_member, None)

    def test_the_prefill_is_the_members_existing_handle_when_valid(self):
        member = self.new_member(email="old@buyer.test", mobile=TYPED, name="Old Name")
        Member.objects.filter(pk=member.pk).update(referral_username="earlier")
        self.assertEqual(self.to_ticket()["username"], "earlier")

    def test_the_prefill_is_blank_when_the_invite_username_is_invalid(self):
        from apps.members import referral
        self.invite.username = "x" * 81
        self.assertEqual(referral.prefill(self.site, None, self.invite), "")
        self.invite.username = "bad\x00name"
        self.assertEqual(referral.prefill(self.site, None, self.invite), "")

    def test_finish_without_a_username_is_400(self):
        ticket = self.to_ticket()["ticket"]
        response = self.claim("finish/", ticket=ticket, full_name="Dina D", email=EMAIL)
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (400, "invalid_request"))
        self.assertIn("username", response.json()["error"]["fields"])

    def _claim_with_stored_type(self, stored):
        DistributorInvite.objects.filter(pk=self.invite.pk).update(membership_type=stored)
        self.ask()
        ticket = self.claim("verify/", code=self.sent[-1][1]).json()["ticket"]
        done = self.finish(ticket)
        self.assertEqual(done.status_code, 200, done.content)
        self.assertEqual(done.json()["member"]["membership_type"], Member.objects.get(site=self.site, mobile=MOBILE).membership_type)
        return Member.objects.get(site=self.site, mobile=MOBILE).membership_type

    def test_a_member_type_invite_claims_as_a_member(self):
        self.assertEqual(self._claim_with_stored_type("member"), "member")

    def test_a_distributor_type_invite_claims_as_a_distributor(self):
        self.assertEqual(self._claim_with_stored_type("distributor"), "distributor")

    def test_a_member_type_invite_switches_an_existing_member_without_making_them_a_distributor(self):
        member = self.new_member(email="old@buyer.test", mobile=TYPED, name="Old Name")
        DistributorInvite.objects.filter(pk=self.invite.pk).update(mobile=member.mobile, membership_type="member")
        self.sent.clear()
        self.ask()
        ticket = self.claim("verify/", code=self.sent[-1][1]).json()["ticket"]
        self.assertEqual(self.finish(ticket, email="x@example.test").status_code, 200)
        member.refresh_from_db()
        self.assertEqual(member.membership_type, "member")

    def test_username_is_matched_case_insensitively_and_the_mobile_in_any_typed_form(self):
        self.assertEqual(self.ask(username=" TWC_DIST1 ", mobile="+63 917 000 0001").status_code, 200)
        self.assertEqual(len(self.sent), 1)

    def test_wrong_username_wrong_mobile_unknown_and_claimed_answer_alike_and_send_nothing(self):
        DistributorInvite.objects.create(site=self.site, username="claimed1", mobile="+639170000002",
                                                 claimed_at=self.invite.created_at)
        answers = []
        for n, (user, mobile) in enumerate([
            ("wrong_name", TYPED), ("twc_dist1", "09170000009"), ("nobody", "09170000008"),
            ("claimed1", "09170000002"),
        ]):
            cache.clear()
            r = self.ask(username=user, mobile=mobile, binding=f"binding-for-case-{n}-0123456789")
            answers.append((r.status_code, r.json()))
        self.assertEqual(len(set(map(str, answers))), 1)
        self.assertEqual(answers[0][0], 200)
        self.assertEqual(self.sent, [])
        self.assertEqual(MemberOtpChallenge.objects.filter(purpose="claim").count(), 4)  # a decoy each
        self.assertEqual(MemberOtpChallenge.objects.filter(purpose="claim", member__isnull=False).count(), 0)

    def test_a_decoy_challenge_can_never_be_verified(self):
        self.ask(username="wrong")
        for guess in ("000000", "123456"):
            self.assertEqual(self.claim("verify/", code=guess).status_code, 400)

    def test_a_wrong_username_stays_a_decoy_on_resend(self):
        self.ask(username="wrong")
        self.age_challenges()
        self.assertEqual(self.claim("resend/").status_code, 200)
        self.assertEqual(self.sent, [])

    def test_resend_sends_the_same_code_again_after_the_wait(self):
        self.ask()
        self.assertEqual(self.claim("resend/").status_code, 429)  # inside the 60 seconds
        self.age_challenges()
        self.assertEqual(self.claim("resend/").status_code, 200)
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.sent[0], self.sent[1])

    def test_send_limits_and_the_resend_wait_hold(self):
        self.ask()
        self.assertEqual(self.ask().status_code, 429)
        for _ in range(2):
            self.age_challenges()
            self.assertEqual(self.ask().status_code, 200)
        self.age_challenges()
        self.assertEqual(self.ask().status_code, 429)  # 3 per 10 minutes

    def test_a_wrong_code_is_refused_and_five_burn_it(self):
        self.ask()
        for _ in range(4):
            self.assertEqual(self.claim("verify/", code="000000").json()["error"]["code"], "wrong_code")
        self.assertEqual(self.claim("verify/", code="000000").json()["error"]["code"], "code_burned")

    def test_the_ticket_is_tied_to_the_binding(self):
        ticket = self.to_ticket()["ticket"]
        refused = self.finish(ticket, binding=OTHER_BINDING)
        self.assertEqual(refused.json()["error"]["code"], "code_expired")
        self.assertFalse(Member.objects.filter(mobile=MOBILE).exists())
        self.assertEqual(self.finish("garbage").json()["error"]["code"], "code_expired")

    def test_a_claimed_invite_cannot_be_claimed_again(self):
        ticket = self.to_ticket()["ticket"]
        self.assertEqual(self.finish(ticket).status_code, 200)
        again = self.finish(ticket)
        self.assertEqual(again.status_code, 422)
        self.assertEqual(again.json()["error"]["code"], "claim_refused")
        cache.clear()
        self.sent.clear()
        self.ask(binding="a-fresh-binding-0123456789")
        self.assertEqual(self.sent, [])
        self.assertEqual(Member.objects.filter(site=self.site, mobile=MOBILE).count(), 1)

    def test_an_existing_member_of_this_site_with_that_mobile_is_switched(self):
        member = self.new_member(email="old@buyer.test", mobile=TYPED, name="Old Name")
        MOBILE_ = member.mobile
        DistributorInvite.objects.filter(pk=self.invite.pk).update(mobile=MOBILE_)
        self.sent.clear()
        self.assertEqual(self.ask().status_code, 200)
        ticket = self.claim("verify/", code=self.sent[-1][1]).json()["ticket"]
        done = self.finish(ticket, email="whatever@example.test")
        self.assertEqual(done.status_code, 200, done.content)
        member.refresh_from_db()
        self.assertEqual((member.membership_type, member.email, member.full_name, member.mobile_state),
                         ("distributor", "old@buyer.test", "Old Name", "verified"))
        self.assertEqual(Member.objects.filter(site=self.site, mobile=member.mobile).count(), 1)
        self.assertEqual(Member.objects.filter(site=self.site).count(), 2)  # the setUp member plus this one: no new row

    def test_the_email_taken_on_this_site_or_a_mobile_live_elsewhere_is_refused_alike(self):
        self.new_member(email=EMAIL, mobile="09175550000")
        ticket = self.to_ticket()["ticket"]
        taken = self.finish(ticket)
        self.assertEqual((taken.status_code, taken.json()["error"]["code"]), (422, "claim_refused"))
        self.assertNotIn("fields", taken.json()["error"])
        # the mobile held by a member of another live site
        self.new_member(self.other_site, email="ben@buyer.test", mobile=TYPED, name="Ben")
        taken_phone = self.finish(ticket, email="free@example.test")
        self.assertEqual(taken_phone.json(), taken.json())
        self.assertFalse(Member.objects.filter(site=self.site, mobile=MOBILE).exists())
        self.invite.refresh_from_db()
        self.assertIsNone(self.invite.claimed_at)

    def test_finish_validates_the_name_and_email(self):
        ticket = self.to_ticket()["ticket"]
        self.assertEqual(self.finish(ticket, name="").status_code, 400)
        self.assertEqual(self.finish(ticket, email="not-an-email").status_code, 400)
        self.assertEqual(self.finish(ticket).status_code, 200)

    def test_sms_ceiling_answers_try_again_shortly(self):
        def paused(site, mobile):
            from apps.common.errors import ApiError
            raise ApiError("sms_paused", "Please try again shortly.", status=503)

        hooks._sms_transport["precheck"] = paused
        for user in ("twc_dist1", "nobody"):
            r = self.ask(username=user, binding=f"binding-{user}-0123456789ab")
            self.assertEqual((r.status_code, r.json()["error"]["code"]), (503, "sms_paused"))
        self.assertEqual(MemberOtpChallenge.objects.filter(purpose="claim").count(), 0)


class IsolationAndSwitchTests(ClaimCase):
    def test_a_row_on_site_a_cannot_be_claimed_on_site_b(self):
        self.assertEqual(self.ask(host=OTHER_HOST).status_code, 200)
        self.assertEqual(self.sent, [])
        # Even with site A's own challenge's code, site B's host never verifies it
        self.ask()
        code = self.sent[-1][1]
        self.assertEqual(self.claim("verify/", code=code, host=OTHER_HOST).status_code, 400)
        ticket = self.claim("verify/", code=code).json()["ticket"]
        self.assertEqual(self.finish(ticket, host=OTHER_HOST).status_code, 400)
        self.assertEqual(Member.objects.filter(site=self.other_site).count(), 0)

    def test_switch_off_answers_404_on_every_route(self):
        with override_settings(DISTRIBUTOR_CLAIM_ENABLED=False):
            for path, fields in (("resend/", {}),
                                 ("verify/", {"code": "123456"}), ("finish/", {"ticket": "x"})):
                response = self.claim(path, **fields)
                self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND), path)
        self.assertEqual(MemberOtpChallenge.objects.count(), 0)

    def test_status_is_enabled_sends_nothing_and_404s_when_off(self):
        response = self.claim("status/")
        self.assertEqual((response.status_code, response.json()), (200, {"enabled": True}))
        self.assertEqual((self.sent, MemberOtpChallenge.objects.count()), ([], 0))
        self.assertEqual(self.claim("status/", host=OTHER_HOST).status_code, 200)
        self.assertEqual(self.claim("status/", host="unknown.negosyotest.com").status_code, 404)
        with override_settings(DISTRIBUTOR_CLAIM_ENABLED=False):
            self.assertEqual(self.claim("status/").json(), NOT_FOUND)

    def test_the_old_claim_request_route_is_gone(self):
        for secret, allowed in ((SECRET, (404, 405)), (None, (401, 404, 405))):
            response = self.post("claim/request/", secret=secret, username="twc_dist1", mobile=TYPED, binding=BINDING)
            self.assertIn(response.status_code, allowed, secret)
        self.assertEqual((self.sent, MemberOtpChallenge.objects.count()), ([], 0))

    def test_members_off_also_404s(self):
        with override_settings(MEMBERS_ENABLED=False):
            self.assertEqual(self.claim("resend/").status_code, 404)

    def test_unauthenticated_call_is_refused(self):
        self.assertEqual(self.post("claim/resend/", secret=None, binding=BINDING).status_code, 401)


class CapabilityTests(ClaimCase):
    def me(self, member):
        from apps.members import sessions
        _, raw = sessions.create_session(member.site, member)
        return self.post("me/", token=raw).json()["member"]

    def test_a_distributor_has_sms_marketing_only_while_the_switch_is_on(self):
        member = self.new_member(email="d@example.test", mobile="09175551111")
        Member.objects.filter(pk=member.pk).update(membership_type="distributor")
        member.refresh_from_db()
        with override_settings(DISTRIBUTOR_SMS_ENABLED=False):
            self.assertEqual(self.me(member)["capabilities"], {"sms_marketing": False, "affiliate": False, "store_owner": False, "legacy_distributor": False})
        with override_settings(DISTRIBUTOR_SMS_ENABLED=True):
            out = self.me(member)
            self.assertEqual((out["membership_type"], out["capabilities"]), ("distributor", {"sms_marketing": True, "affiliate": False, "store_owner": False, "legacy_distributor": False}))

    def test_a_member_type_never_has_sms_marketing(self):
        with override_settings(DISTRIBUTOR_SMS_ENABLED=True):
            out = self.me(self.member)
        self.assertEqual((out["membership_type"], out["capabilities"]), ("member", {"sms_marketing": False, "affiliate": False, "store_owner": False, "legacy_distributor": False}))

    def test_is_distributor_helper(self):
        from apps.members.types import is_distributor
        self.assertFalse(is_distributor(self.member))
        self.assertFalse(is_distributor(None))
        Member.objects.filter(pk=self.member.pk).update(membership_type="distributor")
        self.member.refresh_from_db()
        self.assertTrue(is_distributor(self.member))


class TestDataDeletionReleasesInviteTests(MembersTestCase):
    def test_deleting_a_claiming_member_releases_the_invite_and_keeps_the_row(self):
        from django.utils import timezone

        from apps.common.test_data_deletion import delete_member
        invite = DistributorInvite.objects.create(
            site=self.site, username="gone1", mobile="+639170000009",
            claimed_member=self.member, claimed_at=timezone.now(),
        )
        counts = delete_member(self.member)
        self.assertEqual(counts["distributor_invites_released"], 1)
        invite.refresh_from_db()
        self.assertIsNone(invite.claimed_member)
        self.assertIsNone(invite.claimed_at)
        self.assertFalse(Member.objects.filter(pk=self.member.pk).exists())


class RankPayloadTests(ClaimCase):
    me = CapabilityTests.me
    def test_rank_is_the_claimed_invites_rank_and_null_for_pack_and_unclaimed(self):
        member = self.new_member(email="r@example.test", mobile="09175552222")
        Member.objects.filter(pk=member.pk).update(membership_type="distributor")
        DistributorInvite.objects.filter(pk=self.invite.pk).update(rank="gold_ed")  # unclaimed: not on any member
        self.assertIsNone(self.me(member)["rank"])
        self.assertIsNone(self.me(self.member)["rank"])  # a pack member
        DistributorInvite.objects.filter(pk=self.invite.pk).update(claimed_member=member, claimed_at=self.invite.created_at)
        self.assertEqual(self.me(member)["rank"], "gold_ed")
        self.assertIsNone(self.me(self.member)["rank"])


class UsernameConfirmTests(ClaimCase):
    CONFIRM = "me/username/confirm/"

    def claimed_session(self):
        ticket = self.to_ticket()["ticket"]
        return self.finish(ticket).json()["token"]

    def test_a_claimed_member_with_an_unconfirmed_username_confirms_once(self):
        token = self.claimed_session()
        member = Member.objects.get(site=self.site, mobile=MOBILE)
        Member.objects.filter(pk=member.pk).update(username_confirmed_at=None)  # claimed before the step existed
        self.assertTrue(self.post("me/", token=token).json()["member"]["username_step"])
        response = self.post(self.CONFIRM, token=token, username=" Dina_Final ")
        self.assertEqual((response.status_code, response.json()), (200, {"username": "Dina_Final"}))
        member.refresh_from_db()
        self.assertEqual(member.referral_username, "Dina_Final")
        self.assertIsNotNone(member.username_confirmed_at)
        self.assertFalse(self.post("me/", token=token).json()["member"]["username_step"])
        again = self.post(self.CONFIRM, token=token, username="Another1")
        self.assertEqual((again.status_code, again.json()["error"]["code"]), (403, "username_locked"))
        self.assertEqual(again.json()["error"]["message"], "To change your username, contact your store owner.")
        entry = OperatorAuditEntry.objects.filter(action="members_referral_username_changed").latest("pk")
        self.assertEqual(entry.detail["via"], "confirm")

    def test_confirm_checks_format_and_taken(self):
        token = self.claimed_session()
        member = Member.objects.get(site=self.site, mobile=MOBILE)
        Member.objects.filter(pk=member.pk).update(username_confirmed_at=None)
        DistributorInvite.objects.create(site=self.site, username="Waiting1", mobile="+639170000031")
        for bad in ("", "x" * 81, "waiting1"):
            response = self.post(self.CONFIRM, token=token, username=bad)
            self.assertEqual((response.status_code, response.json()["error"]["code"]), (400, "invalid_request"), repr(bad))
            self.assertIn("username", response.json()["error"]["fields"])
        self.assertEqual(self.post(self.CONFIRM, token=token, username="TWC_Dist1").status_code, 200)  # own handle

    def test_a_non_legacy_member_has_no_step_and_cannot_confirm(self):
        from apps.members import sessions
        member = self.new_member(email="plain@buyer.test", mobile="09170000055", name="Plain Pat")
        _, raw = sessions.create_session(self.site, member)
        self.assertFalse(self.post("me/", token=raw).json()["member"]["username_step"])
        response = self.post(self.CONFIRM, token=raw, username="Plain1")
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (403, "username_locked"))
        self.assertEqual(Member.objects.get(pk=member.pk).referral_username, "")

    def test_the_owner_edit_leaves_the_stamp_alone(self):
        from apps.members import referral
        self.claimed_session()
        member = Member.objects.get(site=self.site, mobile=MOBILE)
        Member.objects.filter(pk=member.pk).update(username_confirmed_at=None)
        referral.owner_set_username(self.site, member.public_id, "OwnerSet1")
        member.refresh_from_db()
        self.assertEqual(member.referral_username, "OwnerSet1")
        self.assertIsNone(member.username_confirmed_at)
        self.assertEqual(OperatorAuditEntry.objects.filter(action="members_referral_username_changed").latest("pk").detail["via"], "owner")

    def test_needs_a_session(self):
        self.assertEqual(self.post(self.CONFIRM, token="nope", username="x1").status_code, 401)
