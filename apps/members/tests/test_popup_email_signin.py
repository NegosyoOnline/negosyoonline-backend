"""OVERSEAS-POPUP-EMAIL-CODE (ClickUp z8uq9n2e0a, Coach Ed 2026-12-31): a member with an overseas mobile whose current
email was set through store staff's order "Update contact" popup, and is still pending, gets the member sign-in code at
that email (OVERSEAS-POPUP-EMAIL-STAFF-ONLY: never the referring member's popup). Every other pending or unverified email is answered as before. Made-up contacts only."""
import re
from datetime import timedelta
from unittest import mock

from django.core import mail
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from apps.accounts.tests.base import ORIGIN
from apps.common.errors import ApiError
from apps.members import holds, hooks, recovery, services, sessions, signin
from apps.members.models import (
    DistributorInvite, Member, MemberContactAudit, MemberOtpChallenge, MemberSecurityHold, MemberSession,
)
from apps.members.tests import test_order_contact_update as popup
from apps.members.tests.test_order_contact_update import OVERSEAS, OVERSEAS_2
from apps.members.tests.test_owner_orders import HOST, SECRET, OwnerOrdersCase
from apps.operators import audit as operator_audit
from apps.operators.models import OperatorAuditEntry
from apps.pack import constants as PC
from apps.pack.tests.owner_base import make_order

SIGNIN = "/storefront/v1/member/signin/"
ACTION = "members_popup_email_set"
STAFF_ROUTES = ("dash_contact", "app")  # "sales" is the referring member's
EMAIL = "abroad@buyer.test"
PH = "+639181112222"
BINDING = "browser-binding-0123456789abcdef"


@override_settings(PACK_ENABLED=True, PACK_SHIPPING_ENABLED=True, MEMBERS_ENABLED=True, STOREFRONT_ENABLED=True,
                   STOREFRONT_SERVER_SECRET=SECRET)
class PopupSigninCase(OwnerOrdersCase):
    dash_contact, app, sales, credit, err = (
        popup.OrderContactUpdateTests.dash_contact, popup.OrderContactUpdateTests.app,
        popup.OrderContactUpdateTests.sales, popup.OrderContactUpdateTests.credit, popup.OrderContactUpdateTests.err)

    def setUp(self):
        super().setUp()
        cache.clear()
        sleeper = mock.patch.object(signin, "_sleep")
        sleeper.start()
        self.addCleanup(sleeper.stop)
        self.order, _ = make_order(self.site, status=PC.VERIFIED)
        self.member = self.order.member
        self.old_email = self.member.email
        self.texts, self.phone_offline = [], False
        hooks._sms_transport.clear()
        hooks.register_sms_transport(
            available=lambda: True, precheck=None, would_refuse=lambda site: self.phone_offline,
            deliver_code=lambda ch, code, category: self.texts.append(ch.target) or "queued")
        self.addCleanup(hooks._sms_transport.clear)
        mail.outbox.clear()

    # --- the store side ---
    def save(self, route="dash_contact", order=None, **body):
        response = getattr(self, route)(order, **body)
        self.assertEqual(response.status_code, 200, response.content)
        mail.outbox.clear()  # the change notice
        return response

    def marks(self):
        return OperatorAuditEntry.objects.filter(action=ACTION)

    # --- the member side: the real member sign-in routes ---
    def signin_post(self, path, binding=BINDING, **body):
        data = {"host": HOST, "binding": binding, "visitor_ip": "203.0.113.50", **body}
        return self.client.post(SIGNIN + path, data, content_type="application/json", secure=True,
                                HTTP_AUTHORIZATION=f"Bearer {SECRET}", HTTP_X_REAL_IP="198.51.100.200")

    def ask(self, contact=OVERSEAS, **kw):
        response = self.signin_post("request/", contact=contact, **kw)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def code(self):
        return re.search(r"code is (\d{6})", mail.outbox[-1].body).group(1)

    def age(self):
        for row in MemberOtpChallenge.objects.all():
            MemberOtpChallenge.objects.filter(pk=row.pk).update(created_at=row.created_at - timedelta(seconds=61))

    def assert_code_emailed(self, answer, email=EMAIL):
        self.assertEqual((answer["next"], answer["sent_to"]), ("code_sent", f"{email[0]}***@{email.split('@')[1]}"))
        self.assertEqual((self.texts, [m.to for m in mail.outbox]), ([], [[email]]))

    def assert_signs_in(self, member=None, binding=BINDING):
        member = member or self.member
        response = self.signin_post("verify/", binding=binding, code=self.code())
        self.assertEqual(response.status_code, 200, response.content)
        member.refresh_from_db()
        self.assertEqual((member.email_state, member.mobile_state, member.mobile_verified_at),
                         ("verified", "pending", None))
        self.assertIsNotNone(member.email_verified_at)

    def assert_no_email(self, contact=OVERSEAS, **kw):
        mail.outbox.clear()
        answer = self.ask(contact, **kw)
        self.assertEqual((answer["next"], answer["sent_to"], self.texts, mail.outbox), ("no_email", "", [], []))


class PopupEmailSigninTests(PopupSigninCase):
    def test_each_staff_route_new_email_and_overseas_mobile_signs_in_by_email(self):
        for i, route in enumerate(STAFF_ROUTES):
            with self.subTest(route=route):
                order, _ = make_order(self.site, status=PC.VERIFIED)
                self.credit(self.buyer, order)
                mobile, email, binding = f"+1415555013{i}", f"r{i}@buyer.test", f"route-{i}-binding-0123456789abcdef"
                self.save(route, order, new_mobile=mobile, new_email=email)
                self.assert_code_emailed(self.ask(mobile, binding=binding), email)
                self.assert_signs_in(order.member, binding=binding)
                mail.outbox.clear()

    def test_the_mark_is_one_row_of_ids_with_no_contact(self):
        self.save(new_mobile=OVERSEAS, new_email=EMAIL)
        mark = self.marks().get()
        audit = MemberContactAudit.objects.get(member=self.member, field="email")
        self.assertEqual((mark.operator, mark.target_type, mark.target_id, mark.reason, mark.personal),
                         (None, "member", self.member.public_id, "", {}))
        self.assertEqual(mark.detail, {"site": self.site.public_id, "member": self.member.public_id,
                                       "order": self.order.public_id, "audit": audit.pk})
        self.assertEqual(operator_audit.ACTIONS[ACTION], operator_audit.KEPT)

    def test_a_save_without_an_email_writes_no_mark(self):
        self.save(new_mobile=OVERSEAS)
        self.assertFalse(self.marks().exists())

    def test_email_first_and_the_mobile_later(self):
        self.save(new_email=EMAIL)
        self.save(new_mobile=OVERSEAS)
        self.assert_code_emailed(self.ask())
        self.assert_signs_in()

    def test_mobile_first_and_the_email_later(self):
        self.save(new_mobile=OVERSEAS)
        self.save(new_email=EMAIL)
        self.assert_code_emailed(self.ask())
        self.assert_signs_in()

    def test_a_member_who_signed_in_before_also_gets_it(self):
        Member.objects.filter(pk=self.member.pk).update(first_signed_in_at=timezone.now())
        self.save(new_mobile=OVERSEAS, new_email=EMAIL)
        self.assert_code_emailed(self.ask())
        self.assert_signs_in()

    def test_the_phone_being_offline_changes_nothing(self):
        self.phone_offline = True
        self.save(new_mobile=OVERSEAS, new_email=EMAIL)
        self.assert_code_emailed(self.ask())
        self.assert_signs_in()

    def test_resend(self):
        self.save(new_mobile=OVERSEAS, new_email=EMAIL)
        self.ask()
        self.age()
        mail.outbox.clear()
        response = self.signin_post("resend/")
        self.assertEqual(response.status_code, 200, response.content)
        self.assert_code_emailed(response.json())
        self.assert_signs_in()

    def test_accept_email(self):
        self.save(new_mobile=OVERSEAS, new_email=EMAIL)
        self.ask()
        self.age()
        mail.outbox.clear()
        response = self.signin_post("accept-email/")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["sent_to"], "a***@buyer.test")
        self.assertEqual((self.texts, [m.to for m in mail.outbox]), ([], [[EMAIL]]))
        self.assert_signs_in()

    def test_text_instead_emails_and_never_texts(self):
        """No route calls text_instead; the service is called."""
        for offline in (False, True):
            with self.subTest(offline=offline):
                self.phone_offline = offline
                email, binding = f"t{int(offline)}@buyer.test", f"text-{int(offline)}-binding-0123456789abcdef"
                self.save(new_mobile=OVERSEAS if not offline else OVERSEAS_2, new_email=email)
                self.ask(OVERSEAS if not offline else OVERSEAS_2, binding=binding)
                self.age()
                mail.outbox.clear()
                signin.text_instead(self.site, binding_raw=binding)
                self.assertEqual((self.texts, [m.to for m in mail.outbox]), ([], [[email]]))
                self.member.refresh_from_db()
                self.assert_signs_in(binding=binding)

    def test_a_typed_mobile_only_a_claimed_invite_holds_follows_the_account(self):
        DistributorInvite.objects.create(site=self.site, username="dina", mobile=OVERSEAS_2, full_name="Dina",
                                         claimed_at=timezone.now(), claimed_member=self.member)
        self.save(new_mobile=OVERSEAS, new_email=EMAIL)
        self.assert_code_emailed(self.ask(OVERSEAS_2))
        self.assert_signs_in()


class PopupEmailSigninRefusedTests(PopupSigninCase):
    def legacy_edit(self, **body):
        invite = DistributorInvite.objects.filter(site=self.site, claimed_member=self.member).first()
        if invite is None:
            self.member.refresh_from_db()
            invite = DistributorInvite.objects.create(
                site=self.site, username="mia", mobile=self.member.mobile, full_name="Mia", membership_type="distributor",
                claimed_at=timezone.now(), claimed_member=self.member)
        with override_settings(LEGACY_DISTRIBUTOR_SITE_PUBLIC_ID=self.site_id), self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(f"/v1/sites/{self.site_id}/members/distributors/{invite.public_id}/", body,
                                         content_type="application/json", secure=True, HTTP_ORIGIN=ORIGIN)
        self.assertEqual(response.status_code, 200, response.content)
        mail.outbox.clear()

    def test_a_pending_email_from_a_legacy_edit(self):
        Member.objects.filter(pk=self.member.pk).update(mobile=OVERSEAS, mobile_state="pending")
        self.legacy_edit(email=EMAIL)
        self.member.refresh_from_db()
        self.assertEqual((self.member.email, self.member.email_state), (EMAIL, "pending"))
        audit = MemberContactAudit.objects.get(member=self.member, field="email")
        self.assertEqual(audit.kind, "subscriber_recovery")  # the same kind as the popup's: only the mark differs
        self.assert_no_email()

    def test_a_pending_or_unverified_email_from_a_claim_or_checkout(self):
        for n, state in enumerate(("pending", "unverified")):  # what a claim and a checkout write
            with self.subTest(email_state=state):
                mobile = f"+1415555017{n}"
                m = services.create_member(self.site, full_name="Cal Claim", mobile=f"0917555001{n}",
                                           email=f"c{n}@buyer.test", email_state=state)
                Member.objects.filter(pk=m.pk).update(mobile=mobile)
                self.assert_no_email(mobile, binding=f"claim-{n}-binding-0123456789abcdef")

    def test_a_contact_fixed_from_payment_problems(self):
        from apps.pack import resolution

        self.save(new_email="popup@buyer.test")
        resolution._fix_released_member(self.site, self.member, OVERSEAS, EMAIL, ("subscriber", 1, "Ana"))
        self.assert_no_email()
        # even if something left it pending, the newer audit row ends the popup's mark
        Member.objects.filter(pk=self.member.pk).update(email_state="pending")
        self.assert_no_email(binding="other-binding-0123456789abcdef")

    def test_a_later_email_change_by_the_fraternity_correction_shape(self):
        """Any other writer adds an email audit row of its own (fraternity.correct_email writes this one)."""
        self.save(new_mobile=OVERSEAS, new_email=EMAIL)
        Member.objects.filter(pk=self.member.pk).update(email="fixed@buyer.test")
        MemberContactAudit.objects.create(
            site=self.site, member=self.member, kind="subscriber_recovery", field="email", old_masked="a***@buyer.test",
            new_masked="f***@buyer.test", actor_type="operator")
        self.assert_no_email()

    def test_the_latest_audit_row_is_the_last_written_even_on_an_equal_time(self):
        self.save(new_mobile=OVERSEAS, new_email=EMAIL)
        popup = MemberContactAudit.objects.get(member=self.member, field="email")
        MemberContactAudit.objects.create(
            site=self.site, member=self.member, kind="self_service", field="email", old_masked=popup.old_masked,
            new_masked=popup.new_masked, actor_type="member", created_at=popup.created_at)
        self.assert_no_email()

    def test_an_email_changed_with_no_audit_row_is_refused(self):
        self.save(new_mobile=OVERSEAS, new_email=EMAIL)
        Member.objects.filter(pk=self.member.pk).update(email="silent@buyer.test")
        self.assert_no_email()

    def test_a_legacy_edit_after_the_popup_save(self):
        self.save(new_mobile=OVERSEAS, new_email=EMAIL)
        self.legacy_edit(email="legacy@buyer.test")
        self.assert_no_email()

    def test_a_legacy_edit_after_the_code_was_sent(self):
        self.save(new_mobile=OVERSEAS, new_email=EMAIL)
        self.assert_code_emailed(self.ask())
        code = self.code()
        self.legacy_edit(email="legacy@buyer.test")
        self.err(self.signin_post("verify/", code=code), 400, "code_expired")
        self.member.refresh_from_db()
        self.assertEqual(self.member.email_state, "pending")

    def test_the_email_changed_after_the_code_was_sent(self):
        self.save(new_mobile=OVERSEAS, new_email=EMAIL)
        self.ask()
        code = self.code()
        self.save(new_email="second@buyer.test")
        self.err(self.signin_post("verify/", code=code), 400, "code_expired")

    def test_the_mark_ended_after_the_code_was_sent_to_the_same_address(self):
        self.save(new_mobile=OVERSEAS, new_email=EMAIL)
        self.ask()
        MemberContactAudit.objects.create(
            site=self.site, member=self.member, kind="self_service", field="email", old_masked="a***@buyer.test",
            new_masked="a***@buyer.test", actor_type="member")
        self.err(self.signin_post("verify/", code=self.code()), 400, "code_expired")

    def test_a_philippine_mobile_is_texted_as_before(self):
        self.save(new_mobile=PH, new_email=EMAIL)
        answer = self.ask(PH)
        self.assertEqual((answer["next"], answer["sent_to"], self.texts, mail.outbox), ("code_sent", "", [PH], []))

    def test_a_mobile_changed_back_to_philippine_after_the_code_was_sent(self):
        self.save(new_mobile=OVERSEAS, new_email=EMAIL)
        self.ask()
        code = self.code()
        self.save(new_mobile=PH)
        self.err(self.signin_post("verify/", code=code), 400, "code_expired")
        self.member.refresh_from_db()
        self.assertEqual((self.member.email_state, self.member.mobile_state), ("pending", "pending"))

    def test_a_wrong_or_odd_mark(self):
        self.save(new_mobile=OVERSEAS, new_email=EMAIL)
        good = self.marks().get().detail
        ben_site = self.ben()[0]
        odd = ({}, [good], {**good, "site": ben_site.public_id}, {**good, "member": self.buyer.public_id},
               {**good, "audit": good["audit"] + 1}, {**good, "audit": str(good["audit"])}, {**good, "extra": "x"},
               {**good, "order": ""}, {k: v for k, v in good.items() if k != "order"})
        for n, detail in enumerate(odd):
            with self.subTest(detail=detail):
                cache.clear()
                MemberOtpChallenge.objects.all().delete()
                OperatorAuditEntry.objects.create(action=ACTION, target_type="member", target_id=self.member.public_id,
                                                  detail=detail)  # the newest mark is the odd one
                self.assert_no_email(binding=f"odd-{n}-binding-0123456789abcdef")

    def test_the_mark_does_not_reach_another_site(self):
        self.save(new_mobile=OVERSEAS, new_email=EMAIL)
        ben_site = self.ben()[0]
        self.assertFalse(recovery.popup_email_signin(ben_site, Member.objects.get(pk=self.member.pk)))
        other = services.create_member(ben_site, full_name="Ben Buyer", mobile="09175550022", email="b2@buyer.test",
                                       email_state="pending")
        Member.objects.filter(pk=other.pk).update(mobile=OVERSEAS)
        self.assertEqual(signin._match(ben_site, "mobile", OVERSEAS, member_flow=True)[1], "sms")  # today's: no email

    def test_a_deactivated_member_is_answered_as_before(self):
        self.save(new_mobile=OVERSEAS, new_email=EMAIL)
        self.ask()
        code = self.code()
        Member.objects.filter(pk=self.member.pk).update(deactivated_at=timezone.now())
        self.err(self.signin_post("verify/", code=code), 403, "member_inactive")
        self.assert_no_email(binding="inactive-binding-0123456789abcdef")

    def test_a_closed_member_is_answered_as_before(self):
        self.save(new_mobile=OVERSEAS, new_email=EMAIL)
        closed = lambda member: member.pk == self.member.pk  # noqa: E731
        hooks.register_contact_release(closed)
        self.addCleanup(hooks._contact_releases.remove, closed)
        self.assert_no_email()

    def _update(self):
        return recovery.update_order_member_contact(
            self.site, self.order, new_mobile=OVERSEAS, new_email=EMAIL, actor_type="subscriber", actor_ref=1,
            actor_label="Ana")

    def test_a_rolled_back_save_leaves_no_mark(self):
        with mock.patch.object(holds, "start_recovery_hold", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self._update()
        self.member.refresh_from_db()
        self.assertEqual(self.member.email, self.old_email)
        self.assertFalse(self.marks().exists())

    def test_a_mark_that_cannot_be_written_rolls_back_the_save(self):
        with mock.patch.object(operator_audit, "record", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self._update()
        self.member.refresh_from_db()
        self.assertEqual(self.member.email, self.old_email)
        self.assertFalse(MemberContactAudit.objects.exists())
        self.assertFalse(MemberSecurityHold.objects.exists())
        self.assertFalse(mail.outbox)

    def test_the_buyer_portal_is_unchanged(self):
        """The portal routes call these with no member_flow."""
        self.save(new_mobile=OVERSEAS, new_email=EMAIL)
        answer = signin.request_code(self.site, OVERSEAS, binding_raw=BINDING)
        self.assertEqual((answer.sent_to, self.texts, mail.outbox), ("", [OVERSEAS], []))
        self.age()
        signin.resend(self.site, binding_raw=BINDING)
        self.assertEqual((self.texts, mail.outbox), ([OVERSEAS, OVERSEAS], []))
        self.age()
        signin.accept_email(self.site, binding_raw=BINDING)
        self.assertFalse(mail.outbox)

    def test_the_buyer_portal_still_signs_in_a_pending_email_from_any_source(self):
        """verify() is shared: the portal's own email code for a pending email keeps working with no mark."""
        Member.objects.filter(pk=self.member.pk).update(mobile=OVERSEAS, mobile_state="pending", email_state="pending")
        signin.request_code(self.site, self.old_email, binding_raw=BINDING)
        member, _ = signin.verify(self.site, binding_raw=BINDING, code=self.code())
        self.assertEqual((member.pk, member.email_state), (self.member.pk, "verified"))


class PopupEmailRetypeTests(PopupSigninCase):
    """Store staff's order popup only: the member's own UNCONFIRMED email typed again for an overseas mobile."""

    def held(self, mobile=OVERSEAS, email_state="pending", email=EMAIL):
        """A member as left before this release: the email is there, no mark."""
        Member.objects.filter(pk=self.member.pk).update(
            mobile=mobile, mobile_state="pending", email=email, email_state=email_state)
        self.member.refresh_from_db()

    def assert_refused(self, response):
        error = self.err(response, 422, "same_contact")
        self.assertEqual(list(error["fields"]), ["new_email"])
        self.assertFalse(self.marks().exists())
        self.assertFalse(MemberContactAudit.objects.exists())
        self.assertFalse(MemberSecurityHold.objects.exists())

    def test_a_retype_on_each_staff_route_signs_in_by_email(self):
        for i, route in enumerate(STAFF_ROUTES):
            with self.subTest(route=route):
                order, _ = make_order(self.site, status=PC.VERIFIED)
                self.credit(self.buyer, order)
                mobile, email, binding = f"+1415555014{i}", f"k{i}@buyer.test", f"keep-{i}-binding-0123456789abcdef"
                Member.objects.filter(pk=order.member_id).update(mobile=mobile, email=email, email_state="pending")
                self.assert_no_email(mobile, binding=binding)
                self.age()
                Member.objects.filter(pk=order.member_id).update(mobile_state="pending")
                self.save(route, order, new_email=email.upper())
                self.assert_code_emailed(self.ask(mobile, binding=binding), email)
                self.assert_signs_in(order.member, binding=binding)
                mail.outbox.clear()

    def test_a_retype_has_the_full_trail(self):
        self.held()
        Member.objects.filter(pk=self.member.pk).update(mobile_state="verified")
        session, _ = sessions.create_session(self.site, self.member)
        response = self.dash_contact(new_email=EMAIL)
        self.assertEqual(response.status_code, 200, response.content)
        audit = MemberContactAudit.objects.get(member=self.member)
        self.assertEqual((audit.field, audit.kind, audit.old_masked, audit.new_masked),
                         ("email", "subscriber_recovery", "a***@buyer.test", "a***@buyer.test"))
        self.assertEqual(MemberSecurityHold.objects.filter(member=self.member, kind="recovery").count(), 1)
        session.refresh_from_db()
        self.assertEqual(session.revoke_reason, "recovery")
        self.assertEqual([m.to for m in mail.outbox], [])  # the only earlier verified contact is the mobile: a text
        self.assertEqual(self.marks().get().detail["audit"], audit.pk)

    def test_an_unverified_email_and_a_mobile_changed_in_the_same_save(self):
        self.held(mobile=PH, email_state="unverified")
        self.save(new_mobile=OVERSEAS, new_email=EMAIL)
        self.assert_code_emailed(self.ask())
        self.assert_signs_in()

    def test_a_verified_email_is_still_refused(self):
        self.held(email_state="verified")
        self.assert_refused(self.dash_contact(new_email=EMAIL))

    def test_a_philippine_resulting_mobile_is_still_refused(self):
        self.held(mobile=PH)
        self.assert_refused(self.dash_contact(new_email=EMAIL))
        self.held()
        self.assert_refused(self.app(new_mobile=PH, new_email=EMAIL))
        self.member.refresh_from_db()
        self.assertEqual(self.member.mobile, OVERSEAS)

    def test_every_other_caller_still_refuses(self):
        self.held()
        for international in (False, True):
            with self.subTest(international=international), self.assertRaises(ApiError) as caught:
                recovery.update_contact(self.site, self.member.pk, new_email=EMAIL, actor_type="subscriber",
                                        actor_ref=1, actor_label="Ana", international=international)
            self.assertEqual(caught.exception.code, "same_contact")
        self.assertFalse(MemberContactAudit.objects.exists())

    def test_the_same_mobile_retyped_is_still_refused(self):
        self.held()
        error = self.err(self.dash_contact(new_mobile=OVERSEAS, new_email=EMAIL), 422, "same_contact")
        self.assertEqual(list(error["fields"]), ["new_mobile"])
        self.assertFalse(self.marks().exists())


class PopupEmailSigninSalesTests(PopupSigninCase):
    """My Sales: one member sets another member's contact."""

    def test_a_member_who_has_signed_in_cannot_be_redirected_by_another_member(self):
        self.credit(self.buyer)
        Member.objects.filter(pk=self.member.pk).update(
            mobile=OVERSEAS, email_state="verified", first_signed_in_at=timezone.now())
        self.err(self.sales(new_email="referrer@buyer.test"), 409, "member_signed_in")
        self.assertFalse(self.marks().exists())
        self.assert_code_emailed(self.ask(), self.old_email)

    def test_an_order_not_credited_to_them_writes_no_mark(self):
        self.err(self.sales(new_mobile=OVERSEAS, new_email="referrer@buyer.test"), 404, "not_found")
        self.assertFalse(self.marks().exists())

    def test_another_members_email_cannot_be_typed(self):
        self.credit(self.buyer)
        self.err(self.sales(new_mobile=OVERSEAS, new_email=self.buyer.email), 409, "contact_in_use")
        self.assertFalse(self.marks().exists())

    def test_another_member_asking_for_their_own_number_is_not_affected(self):
        self.save(new_mobile=OVERSEAS, new_email=EMAIL)
        other = services.create_member(self.site, full_name="Ola Other", mobile="09175550033", email="o@buyer.test",
                                       email_state="pending")
        Member.objects.filter(pk=other.pk).update(mobile=OVERSEAS_2)
        self.assert_no_email(OVERSEAS_2, binding="other-member-binding-0123456789abcdef")

    # --- OVERSEAS-POPUP-EMAIL-STAFF-ONLY: the referring member's popup makes no mark ---
    THEIRS = "referrer@buyer.test"

    def assert_nobody_signed_in(self):
        self.member.refresh_from_db()
        self.assertIsNone(self.member.first_signed_in_at)
        self.assertEqual(self.member.email_state, "pending")
        self.assertFalse(MemberSession.objects.filter(member=self.member).exists())

    def test_a_referring_members_change_saves_as_before_with_no_mark_and_no_code(self):
        self.credit(self.buyer)
        response = self.sales(new_mobile=OVERSEAS, new_email=self.THEIRS)
        self.assertEqual(response.status_code, 200, response.content)
        self.member.refresh_from_db()
        self.assertEqual((self.member.mobile, self.member.email, self.member.mobile_state, self.member.email_state),
                         (OVERSEAS, self.THEIRS, "pending", "pending"))
        audits = MemberContactAudit.objects.filter(member=self.member)
        self.assertEqual(sorted(audits.values_list("field", "actor_type", "actor_ref")),
                         [("email", "member", self.buyer.pk), ("mobile", "member", self.buyer.pk)])
        self.assertEqual(MemberSecurityHold.objects.filter(member=self.member, kind="recovery").count(), 1)
        self.assertFalse(self.marks().exists())
        self.assert_no_email()

    def test_a_referring_members_retype_is_refused(self):
        self.credit(self.buyer)
        for n, state in enumerate(("pending", "unverified")):
            with self.subTest(email_state=state):
                Member.objects.filter(pk=self.member.pk).update(
                    mobile=OVERSEAS, mobile_state="pending", email=EMAIL, email_state=state)
                error = self.err(self.sales(new_email=EMAIL), 422, "same_contact")
                self.assertEqual(list(error["fields"]), ["new_email"])
                self.assertFalse(self.marks().exists())
                self.assertFalse(MemberContactAudit.objects.exists())
                self.assertFalse(MemberSecurityHold.objects.exists())
                self.assert_no_email(binding=f"retype-{n}-binding-0123456789abcdef")

    def test_the_takeover_by_the_overseas_mobile_gets_no_email_and_no_session(self):
        """A referrer puts an overseas mobile and their own email on a member who never signed in."""
        self.credit(self.buyer)
        self.assertIsNone(self.member.first_signed_in_at)
        self.save("sales", new_mobile=OVERSEAS, new_email=self.THEIRS)
        self.assert_no_email()
        for path in ("resend/", "accept-email/"):
            with self.subTest(path=path):
                self.age()
                response = self.signin_post(path)
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(mail.outbox, [])
        self.assertEqual(self.texts, [])
        self.assert_nobody_signed_in()

    def test_the_takeover_by_text_instead_emails_nothing(self):
        """No route calls text_instead. As before this task, it texts the account mobile; it never emails."""
        self.credit(self.buyer)
        self.save("sales", new_mobile=OVERSEAS, new_email=self.THEIRS)
        self.assert_no_email()
        self.age()
        signin.text_instead(self.site, binding_raw=BINDING)
        self.assertEqual((mail.outbox, self.texts), ([], [OVERSEAS]))
        self.assert_nobody_signed_in()

    def test_a_referring_members_later_email_change_ends_the_staff_mark(self):
        self.credit(self.buyer)
        self.save(new_mobile=OVERSEAS, new_email=EMAIL)
        self.assert_code_emailed(self.ask())
        code = self.code()
        self.save("sales", new_email=self.THEIRS)
        self.assertEqual(self.marks().count(), 1)  # the staff one stays, and names the old change
        self.err(self.signin_post("verify/", code=code), 400, "code_expired")
        self.assert_no_email(binding="after-change-binding-0123456789abcdef")
        self.age()
        self.signin_post("accept-email/", binding="after-change-binding-0123456789abcdef")
        self.assertEqual(mail.outbox, [])
        self.assert_nobody_signed_in()

    def test_only_the_staff_actor_type_makes_a_mark_or_may_retype(self):
        for n, actor_type in enumerate(("member", "operator", "system", "partner", "")):
            with self.subTest(actor_type=actor_type):
                update = lambda **body: recovery.update_order_member_contact(  # noqa: E731
                    self.site, self.order, actor_type=actor_type, actor_ref=n, actor_label="x",
                    **{"new_mobile": None, "new_email": None, **body})
                Member.objects.filter(pk=self.member.pk).update(
                    mobile=OVERSEAS, mobile_state="pending", email=EMAIL, email_state="pending")
                with self.assertRaises(ApiError) as caught:
                    update(new_email=EMAIL)
                self.assertEqual(caught.exception.code, "same_contact")
                update(new_email=f"new{n}@buyer.test")
                self.assertFalse(self.marks().exists())
