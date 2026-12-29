"""Every fraternity route of the storefront surface, with the switch on: a served fraternity site
answers it, and the same site answers 404 once it is not served. So does a Santé site.

The routes are read from the surface's own urlpatterns and each needs a body here, so a new route
fails this test until it is added. apps/storefront/tests/test_every_route_refused.py leaves these
routes out of its served control (it asks a Santé host), and this file is that control."""
from django.core.cache import cache
from django.utils import timezone

from apps.billing.tests.base import T0, days, make_subscription
from apps.fraternity.models import FraternityBatchChange, FraternityClaim, FraternityRosterEntry
from apps.sites.models import Site
from apps.storefront import api as storefront
from apps.storefront.tests.base import SECRET

from .base import BINDING, HOST, NOT_FOUND
from .helpers import RouteTestCase, png

SANTE_HOST = "anas-store.negosyotest.com"
PREFIX = "fraternity/"
CSV = b"first_name,last_name,batch,email,mobile\nA,B,1,,\n"
# Routes that carry a file: they are multipart, the others JSON.
FILES = {
    "me/photo/": (png(), "a.png", "image/png", {}),
    "admin/roster/import/preview/": (CSV, "a.csv", "text/csv", {}),
    "admin/roster/import/confirm/": (CSV, "a.csv", "text/csv", {"digest": "x", "expected_new": "1", "confirm": "true"}),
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
        public = {
            "site/": {},
            "signin/request/": {"binding": BINDING, "contact": "nobody@example.test"},
            "signin/resend/": {"binding": BINDING},
            "signin/verify/": {"binding": BINDING, "code": "000000"},
            "claim/start/": {"binding": BINDING, "first_name": "A", "last_name": "B", "batch": 1,
                             "email": "n@example.test", "mobile": "09175550099", "note": "", "prove": "email"},
            "claim/resend/": {"binding": BINDING},
            "claim/finish/": {"binding": BINDING, "code": "000000"},
        }
        private = {
            "me/": {}, "me/update/": {"city": "Davao"}, "me/preferences/": {"sms_opt_in": True},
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
