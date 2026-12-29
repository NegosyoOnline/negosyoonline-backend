"""The member's own routes, the dashboard and the directory."""
import datetime

from django.core import mail
from django.utils import timezone

from apps.fraternity.models import (
    SUSPENDED, FraternityAnnouncement, FraternityBatchChange, FraternityEvent, FraternityProfile,
)
from apps.members.models import Member, MemberSession

from .base import NOT_FOUND, OTHER_HOST
from .helpers import RouteTestCase, png

MEMBER_ROUTES = (
    ("me/", {}), ("me/update/", {"city": "Davao"}), ("me/preferences/", {"sms_opt_in": True}),
    ("me/batch/", {"batch": 9}), ("me/batch/cancel/", {}), ("me/photo/delete/", {}),
    ("me/contact/gate-send/", {"kind": "email"}), ("me/contact/gate-verify/", {"kind": "email", "code": "1"}),
    ("me/contact/new-send/", {"kind": "email", "value": "a@example.test"}),
    ("me/contact/new-verify/", {"kind": "email", "code": "1"}), ("signout/", {}), ("signout-others/", {}),
    ("dashboard/", {}), ("members/", {}), ("members/photo/", {"id": "frp_x"}),
)


class GateOnEveryRouteTests(RouteTestCase):
    def test_no_session_another_sites_session_and_a_suspended_person_are_signed_out(self):
        member, rival = self.person(), self.person(self.other_site)
        token = self.token(member)
        for path, body in MEMBER_ROUTES:
            self.assert_error(self.post(path, **body), 401, "signed_out")
            self.assert_error(self.post(path, token=self.token(rival), **body), 401, "signed_out")
        FraternityProfile.objects.filter(pk=member.pk).update(status=SUSPENDED)
        for path, body in MEMBER_ROUTES:
            self.assert_error(self.post(path, token=token, **body), 401, "signed_out")
        for path in ("me/photo/",):
            self.assert_error(self.form(member, path, png(), name="a.png", content_type="image/png", token=token),
                              401, "signed_out")

    def test_unknown_fields_are_refused_json_and_multipart(self):
        member = self.person()
        self.assert_error(self.as_(member, "me/update/", role="admin"), 400, "invalid_request")
        self.assert_error(self.as_(member, "me/preferences/", share_contact="yes"), 400, "invalid_request")
        self.assert_error(self.form(member, "me/photo/", png(), name="a.png", content_type="image/png", role="x"),
                          400, "invalid_request")
        member.refresh_from_db()
        self.assertEqual(member.role, "member")


class ProfileTests(RouteTestCase):
    def test_update_saves_and_the_member_name_follows(self):
        member = self.person()
        me = self.ok(self.as_(member, "me/update/", first_name="New", city="Davao", link="example.com/me"))["me"]
        self.assertEqual((me["full_name"], me["city"], me["link"]),
                         ("New Person", "Davao", "https://example.com/me"))
        self.assertEqual(Member.objects.get(pk=member.member_id).full_name, "New Person")
        self.assert_error(self.as_(member, "me/update/", first_name=""), 400, "invalid_request")
        self.assert_error(self.as_(member, "me/update/", link="javascript:alert(1)"), 400, "invalid_request")

    def test_completion_counts_eight_items(self):
        member = self.person(verified=False)
        self.assertEqual(self.ok(self.as_(member, "me/"))["me"]["completion"], 25)

    def test_preferences_answer_what_is_saved(self):
        member = self.person()
        me = self.ok(self.as_(member, "me/preferences/", share_contact=True, sms_opt_in=True))["me"]
        self.assertEqual((me["share_contact"], me["sms_opt_in"]), (True, True))
        member.refresh_from_db()
        first = member.sms_opt_in_at
        self.assertIsNotNone(first)
        me = self.ok(self.as_(member, "me/preferences/", sms_opt_in=True))["me"]
        member.refresh_from_db()
        self.assertEqual((me["share_contact"], member.sms_opt_in_at), (True, first))

    def test_preferences_answer_reads_the_locked_row(self):
        from apps.fraternity import account, gates

        member = self.person()
        stale = gates.member_gate("broadsword.negosyotest.com", self.token(member))
        FraternityProfile.objects.filter(pk=member.pk).update(share_contact=True)
        account.preferences(stale, {"share_contact": True, "sms_opt_in": None})
        self.assertTrue(stale.profile.share_contact)

    def test_batch_change_is_asked_once_reviewed_and_cancellable(self):
        member = self.person(batch=5)
        for batch in (0, 36, "7", None):
            self.assert_error(self.as_(member, "me/batch/", batch=batch), 400, "invalid_request")
        me = self.ok(self.as_(member, "me/batch/", batch=9))["me"]
        self.assertEqual((me["batch"], me["pending_batch"]), (5, 9))
        self.assert_error(self.as_(member, "me/batch/", batch=10), 409, "batch_pending")
        me = self.ok(self.as_(member, "me/batch/cancel/"))["me"]
        self.assertIsNone(me["pending_batch"])
        self.assertFalse(FraternityBatchChange.objects.exists())


class PhotoTests(RouteTestCase):
    def upload(self, member, content=None, **kwargs):
        return self.form(member, "me/photo/", content or png(), name="a.png", content_type="image/png", **kwargs)

    def test_upload_read_by_a_fellow_member_and_delete(self):
        member, fellow = self.person(), self.person()
        self.assertTrue(self.ok(self.upload(member))["me"]["has_photo"])
        response = self.as_(fellow, "members/photo/", id=member.public_id)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual((response["Content-Type"], response["X-Content-Type-Options"]), ("image/jpeg", "nosniff"))
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(self.as_(member, "members/photo/", id=member.public_id).status_code, 200)
        self.assertFalse(self.ok(self.as_(member, "me/photo/delete/"))["me"]["has_photo"])
        self.assertEqual(self.as_(fellow, "members/photo/", id=member.public_id).status_code, 404)

    def test_another_sites_photo_and_a_suspended_persons_photo_are_404(self):
        member, rival = self.person(), self.person(self.other_site)
        self.ok(self.upload(rival, host=OTHER_HOST))
        response = self.as_(member, "members/photo/", id=rival.public_id)
        self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND))
        hidden = self.person()
        self.ok(self.upload(hidden))
        FraternityProfile.objects.filter(pk=hidden.pk).update(status=SUSPENDED)
        self.assertEqual(self.as_(member, "members/photo/", id=hidden.public_id).status_code, 404)

    def test_bad_files_are_refused(self):
        member = self.person()
        self.assert_error(self.upload(member, b"not a picture"), 400, "invalid_image_type")
        self.assert_error(self.form(member, "me/photo/"), 400, "invalid_image")


class ContactTests(RouteTestCase):
    def test_the_email_is_changed_after_the_security_check(self):
        member = self.person()
        token = self.token(member)
        other = self.token(member)

        def call(path, **body):
            return self.post(path, token=token, **body)

        self.assert_error(call("me/contact/new-send/", kind="email", value="new@example.test"),
                          403, "current_proof_required")
        answer = self.ok(call("me/contact/gate-send/", kind="email"))
        self.assertEqual(answer["step"], "gate_code")
        again = self.ok(call("me/contact/gate-send/", kind="email"))
        self.assertFalse(again["sent"])
        self.ok(call("me/contact/gate-verify/", kind="email", code=self.texts[-1][1]))
        self.ok(call("me/contact/new-send/", kind="email", value="new@example.test"))
        done = self.ok(call("me/contact/new-verify/", kind="email", code=self.mailed_code()))
        self.assertTrue(done["changed"])
        self.assertEqual((done["me"]["email"], done["me"]["email_verified"]), ("new@example.test", True))
        self.assertEqual(done["other_sessions_signed_out"], 1)
        self.assert_error(self.post("me/", token=other), 401, "signed_out")

    def test_a_contact_in_use_and_other_kinds_are_refused(self):
        member, fellow = self.person(), self.person()
        token = self.token(member)
        for kind in ("alt_email", "x", ""):
            self.assert_error(self.post("me/contact/gate-send/", token=token, kind=kind), 400, "invalid_request")
        self.ok(self.post("me/contact/gate-send/", token=token, kind="email"))
        self.ok(self.post("me/contact/gate-verify/", token=token, kind="email", code=self.texts[-1][1]))
        self.assert_error(
            self.post("me/contact/new-send/", token=token, kind="email", value=fellow.member.email),
            409, "contact_in_use")
        self.assertEqual(len(mail.outbox), 0)


class SignoutTests(RouteTestCase):
    def test_signout_and_signout_others(self):
        member = self.person()
        mine, second, third = self.token(member), self.token(member), self.token(member)
        self.assertEqual(self.ok(self.post("signout-others/", token=mine)), {"ended": 2})
        self.assert_error(self.post("me/", token=second), 401, "signed_out")
        self.assertEqual(self.ok(self.post("signout/", token=mine)), {"ok": True})
        self.assert_error(self.post("me/", token=mine), 401, "signed_out")
        self.assertFalse(MemberSession.objects.filter(revoked_at__isnull=True).exists())
        self.assertTrue(third)


class DirectoryTests(RouteTestCase):
    def test_hidden_contacts_are_absent_from_every_member_answer(self):
        me = self.person(first="Viewer")
        hidden = self.person(first="Hidden", city="Davao", profession="Nurse")
        shown = self.person(first="Shown", share_contact=True)
        unconfirmed = self.person(first="Unconfirmed", verified=False, share_contact=True)
        cards = {c["id"]: c for c in self.ok(self.as_(me, "members/"))["items"]}
        for person, visible in ((hidden, False), (shown, True), (unconfirmed, False)):
            card = cards[person.public_id]
            self.assertEqual("email" in card, visible)
            self.assertEqual("mobile" in card, visible)
        for path in ("members/", "dashboard/"):
            response = self.as_(me, path)
            text = response.content.decode()
            if path == "dashboard/":
                text = text.replace(me.member.email, "").replace(me.member.mobile, "")
            self.assertNotIn(hidden.member.email, text)
            self.assertNotIn(hidden.member.mobile, text)
            self.assertNotIn(unconfirmed.member.email, text)
        # A contact is never searchable.
        self.assertEqual(self.ok(self.as_(me, "members/", q=hidden.member.email))["total"], 0)

    def test_filters_pages_and_only_active_members_of_this_site(self):
        me = self.person(first="Viewer", batch=1)
        nurse = self.person(first="Ana", last="Cruz", batch=35, city="Davao City", profession="Nurse")
        shop = self.person(first="Ben", last="Santos", batch=1, business="Nursery supplies")
        self.person(self.other_site, first="Ana", last="Cruz", batch=35)
        gone = self.person(first="Gone")
        FraternityProfile.objects.filter(pk=gone.pk).update(status=SUSPENDED)

        def ids(**body):
            return {c["id"] for c in self.ok(self.as_(me, "members/", **body))["items"]}

        self.assertEqual(ids(), {me.public_id, nurse.public_id, shop.public_id})
        self.assertEqual(ids(q="cruz ana"), {nurse.public_id})
        self.assertEqual(ids(batch=35), {nurse.public_id})
        self.assertEqual(ids(city="davao"), {nurse.public_id})
        self.assertEqual(ids(profession="nurs"), {nurse.public_id, shop.public_id})
        for batch in (0, 36):
            self.assert_error(self.as_(me, "members/", batch=batch), 400, "invalid_request")
        for _ in range(20):
            self.person()
        page = self.ok(self.as_(me, "members/", page=2))
        self.assertEqual((page["page"], page["pages"], page["total"], len(page["items"])), (2, 2, 23, 3))
        self.assertEqual(self.ok(self.as_(me, "members/", page=9))["items"], [])

    def test_dashboard_shows_published_and_upcoming_of_this_site(self):
        me = self.person()
        now = timezone.now()
        for n in range(4):
            FraternityAnnouncement.objects.create(
                site=self.site, title=f"News {n}", body="b", state="published",
                published_at=now - datetime.timedelta(days=n))
        FraternityAnnouncement.objects.create(site=self.site, title="Draft", body="b")
        FraternityAnnouncement.objects.create(
            site=self.other_site, title="Rival", body="b", state="published", published_at=now)

        def event(title, days, state="published", site=None):
            return FraternityEvent.objects.create(
                site=site or self.site, title=title, state=state, starts_at=now + datetime.timedelta(days=days))

        event("Past", -3)
        event("Cancelled", 1, "cancelled")
        event("Rival", 1, site=self.other_site)
        event("Later", 9)
        event("Next", 2)
        body = self.ok(self.as_(me, "dashboard/"))
        self.assertEqual([a["title"] for a in body["announcements"]], ["News 0", "News 1", "News 2"])
        self.assertEqual(body["next_event"]["title"], "Next")
        self.assertEqual((body["batches"], body["members"], body["me"]["id"]), (35, [], me.public_id))
