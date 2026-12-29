"""Every fraternity route of the storefront surface, with the switch on: a served fraternity site
answers it, and the same site answers 404 once it is not served. So does a Santé site.

The routes are read from the surface's own urlpatterns and each needs a body here, so a new route
fails this test until it is added. apps/storefront/tests/test_every_route_refused.py leaves these
routes out of its served control (it asks a Santé host), and this file is that control."""
from django.core.cache import cache
from django.utils import timezone

from apps.billing.tests.base import T0, days, make_subscription
from apps.common import private_files
from apps.fraternity.models import (
    DRAFT, PUBLISHED, FraternityAnnouncement, FraternityBatchChange, FraternityClaim, FraternityEvent,
    FraternityHeritageItem, FraternityRosterEntry, FraternitySmsCampaign,
)
from apps.sites.models import Site
from apps.storefront import api as storefront
from apps.storefront.tests.base import SECRET

from .base import BINDING, HOST, NOT_FOUND, PASSWORD
from .helpers import RouteTestCase, png

SANTE_HOST = "anas-store.negosyotest.com"
PREFIX = "fraternity/"
CSV = b"first_name,last_name,batch,email,mobile\nA,B,1,,\n"
# Routes that carry a file: they are multipart, the others JSON.
FILES = {
    "me/photo/": (png(), "a.png", "image/png", {}),
    "admin/roster/import/preview/": (CSV, "a.csv", "text/csv", {}),
    "admin/roster/import/confirm/": (CSV, "a.csv", "text/csv", {"digest": "x", "expected_new": "1", "confirm": "true"}),
    "admin/heritage/save/": (png(), "a.png", "image/png", {"kind": "photo", "title": "t"}),
}


def paths():
    return [str(p.pattern)[len(PREFIX):] for p in storefront.urlpatterns[0] if str(p.pattern).startswith(PREFIX)]


class EveryFraternityRouteTests(RouteTestCase):
    def setUp(self):
        super().setUp()
        self.boss = self.admin()
        self.member = self.person()
        self.ok(self.form(self.member, "me/photo/", png(), name="a.png", content_type="image/png"))  # not the caller: me/photo/delete/ comes first

    def bodies(self):
        """{path: (signed in, body)}, each valid, with rows of its own so no route spoils another."""
        other = self.person()
        entry = FraternityRosterEntry.objects.create(site=self.site, first_name="A", last_name="B", batch=1)

        def claim(n):
            return FraternityClaim.objects.create(
                site=self.site, first_name="A", last_name="B", batch=1, email=f"c{n}-{other.pk}@example.test",
                mobile=f"+6391800{other.pk:05d}", proved_channel="email", proved_at=timezone.now()).public_id

        change = FraternityBatchChange.objects.create(site=self.site, profile=other, from_batch=5, to_batch=6)
        def announcement(state):
            return FraternityAnnouncement.objects.create(
                site=self.site, title="t", body="b", state=state,
                published_at=timezone.now() if state == PUBLISHED else None).public_id

        def event(state):
            return FraternityEvent.objects.create(
                site=self.site, title="t", state=state, starts_at=timezone.now() + days(5)).public_id

        def heritage(state, position):
            key = private_files.save(f"fraternity/heritage/site-{self.site.pk}", png(), "image/png")
            return FraternityHeritageItem.objects.create(
                site=self.site, kind="photo", title="t", state=state, position=position, file_key=key,
                content_type="image/png", size=1).public_id

        self.person(batch=33, sms_opt_in=True)  # the one recipient of a send to batch 33
        campaign = FraternitySmsCampaign.objects.create(
            site=self.site, text="t", audience="all", state="test_not_sent", request_id=f"row-{other.pk}")
        published_event, published_item = event(PUBLISHED), heritage(PUBLISHED, 1)
        text = {"text": "Hello", "audience": "batches", "batches": [33]}
        public = {
            "site/": {},
            "signin/": {"email": "nobody@example.test", "password": PASSWORD},
            "password/forgot/": {"binding": BINDING, "email": "nobody@example.test"},
            "password/resend/": {"binding": BINDING},
            "password/reset/": {"binding": BINDING, "code": "000000", "password": PASSWORD},
            "claim/start/": {"binding": BINDING, "first_name": "A", "last_name": "B", "batch": 1,
                             "email": "n@example.test", "mobile": "09175550099", "note": "", "password": PASSWORD},
            "claim/resend/": {"binding": BINDING},
            "claim/finish/": {"binding": BINDING, "code": "000000"},
        }
        private = {
            "me/": {}, "me/update/": {"city": "Davao"}, "me/preferences/": {"sms_opt_in": True},
            "me/password/": {"current_password": PASSWORD, "new_password": f"{PASSWORD}-next"},
            "me/batch/": {"batch": 9}, "me/batch/cancel/": {}, "me/photo/": {}, "me/photo/delete/": {},
            "me/contact/gate-send/": {"kind": "email"}, "me/contact/gate-verify/": {"kind": "email", "code": "1"},
            "me/contact/new-send/": {"kind": "email", "value": "z@example.test"},
            "me/contact/new-verify/": {"kind": "email", "code": "1"}, "signout/": {}, "signout-others/": {},
            "dashboard/": {}, "members/": {}, "members/photo/": {"id": self.member.public_id},
            "admin/summary/": {}, "admin/members/": {},
            "admin/members/update/": {"id": other.public_id, "city": "Cebu"},
            "admin/members/role/": {"id": other.public_id, "role": "member"},
            "admin/members/suspend/": {"id": self.member.public_id, "reason": "r"},
            "admin/members/restore/": {"id": self.member.public_id, "reason": "r"},
            "admin/members/export/": {}, "admin/roster/": {},
            "admin/roster/save/": {"id": entry.public_id, "batch": 2},
            "admin/roster/remove/": {"id": entry.public_id},
            "admin/roster/import/preview/": {}, "admin/roster/import/confirm/": {},
            "admin/claims/": {}, "admin/claims/approve/": {"id": claim(1)},
            "admin/claims/reject/": {"id": claim(2), "reason": "r"}, "admin/batches/": {},
            "admin/batches/decide/": {"id": change.public_id, "approve": True}, "admin/audit/": {},
            "announcements/": {}, "events/": {}, "events/rsvp/": {"id": published_event, "answer": "going"},
            "heritage/": {}, "heritage/file/": {"id": published_item},
            "admin/announcements/": {},
            "admin/announcements/save/": {"id": announcement(DRAFT), "title": "x", "body": "x"},
            "admin/announcements/state/": {"id": announcement(DRAFT), "state": "published"},
            "admin/events/": {},
            "admin/events/save/": {"id": event(DRAFT), "title": "x", "starts_at": "2030-01-01T10:00:00+08:00"},
            "admin/events/state/": {"id": event(DRAFT), "state": "published"},
            "admin/events/rsvps/": {"id": published_event}, "admin/events/export/": {"id": published_event},
            "admin/heritage/": {}, "admin/heritage/save/": {},
            "admin/heritage/state/": {"id": heritage(DRAFT, 2), "state": "published"},
            "admin/heritage/move/": {"id": heritage(DRAFT, 3), "direction": "up"},
            "admin/sms/status/": {}, "admin/sms/preview/": text,
            "admin/sms/send/": {**text, "request_id": "walk", "expected_count": 1, "confirm": True},
            "admin/sms/campaigns/": {}, "admin/sms/campaigns/open/": {"id": campaign.public_id},
        }
        return {**{p: (False, b) for p, b in public.items()}, **{p: (True, b) for p, b in private.items()}}

    def ask(self, path, signed_in, body, token, host=HOST):
        cache.clear()  # the send and check limits are per caller and are tested elsewhere
        if path in FILES:
            content, name, content_type, fields = FILES[path]
            return self.form(None, path, content, name=name, content_type=content_type, token=token, host=host,
                             **fields)
        if signed_in:
            body = {**body, "token": token}
        return self.post(path, host=host, **body)

    def walk(self):
        """[(path, response)] for every route, each called with a session of its own."""
        bodies = self.bodies()
        self.assertEqual(set(bodies), set(paths()), "give a new fraternity route a body here")
        # A new session before each call: signout/ and signout-others/ end sessions.
        return [(path, self.ask(path, *bodies[path], self.token(self.boss))) for path in paths()]

    def assert_all_refused(self, switch_off=lambda: None, host=HOST):
        bodies = self.bodies()  # made while the site is still served
        token = self.token(self.boss)
        switch_off()
        for path in paths():
            response = self.ask(path, *bodies[path], token, host=host)
            self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND), path)

    def test_a_served_site_answers_every_route(self):
        for path, response in self.walk():
            self.assertNotIn(response.status_code, (401, 404, 405, 500), (path, response.content))

    def test_billing_off_is_404_on_every_route(self):
        self.assert_all_refused(lambda: self.at(T0 + days(400)))  # the trial ended long ago, nothing paid

    def test_a_site_on_hold_is_404_on_every_route(self):
        self.assert_all_refused(lambda: Site.objects.filter(pk=self.site.pk).update(operator_hold=True))

    def test_a_deleted_site_is_404_on_every_route(self):
        self.assert_all_refused(lambda: Site.objects.filter(pk=self.site.pk).update(deleted_at=timezone.now()))

    def test_a_served_sante_host_is_404_on_every_route(self):
        make_subscription()
        self.assertEqual(self.client.get(
            "/storefront/v1/site/", {"host": SANTE_HOST}, secure=True,
            HTTP_AUTHORIZATION=f"Bearer {SECRET}").status_code, 200)
        self.assert_all_refused(host=SANTE_HOST)


class NulCharacterTests(RouteTestCase):
    """PostgreSQL refuses a NUL byte, so no request body may carry one: a field error, never a 500."""

    def refused(self, response, field):
        self.assert_error(response, 400, "invalid_request")
        self.assertIn(field, response.json()["error"]["fields"], response.content)

    def test_every_route_refuses_one(self):
        for path in paths():
            with self.subTest(path=path):
                if path in FILES:
                    content, name, content_type, fields = FILES[path]
                    self.refused(self.form(None, path, content, name=name, content_type=content_type,
                                           token="a\x00", **fields), "token")
                else:
                    self.refused(self.post(path, host="a\x00"), "host")

    def test_values_ids_nested_values_and_forms(self):
        boss = self.admin()
        for path, body, field in (
                ("admin/announcements/save/", {"title": "a\x00b", "body": "b"}, "title"),
                ("admin/members/role/", {"id": "frp_\x00", "role": "member"}, "id"),
                ("admin/sms/send/", {"text": "Hi", "audience": "all", "request_id": "a\x00", "expected_count": 0,
                                     "confirm": True}, "request_id"),
                ("admin/sms/send/", {"text": "Hi", "audience": "batches", "batches": ["a\x00"]}, "batches"),
                ("claim/start/", {"binding": BINDING, "batch": {"a": ["b\x00"]}}, "batch"),
                ("claim/start/", {"binding": BINDING, "batch": {"b\x00": 1}}, "batch"),
                ("me/update/", {"city": "a", "link": "https://example.com/\x00"}, "link"),
                ("members/", {"q": "a\x00"}, "q"),
                ("members/photo/", {"id": "\x00"}, "id")):
            with self.subTest(path=path, field=field):
                self.refused(self.post(path, token=self.token(boss), **body), field)
        self.refused(self.form(boss, "admin/heritage/save/", png(), name="a.png", content_type="image/png",
                               kind="photo", title="a\x00"), "title")
        self.assertFalse(FraternityAnnouncement.objects.exists())
        self.assertFalse(FraternityHeritageItem.objects.exists())
