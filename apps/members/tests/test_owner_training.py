"""Command Center 2b (ClickUp z8uq9m92fv): the store owner's Training editor routes,
/storefront/v1/member/owner/training/... They must give the dash's answers (apps/training/api_owner.py) for the owner's own site, behind the S0 owner gate."""
from django.test import override_settings

from apps.catalog.tests.base import FakeMedia, image_file
from apps.members import sessions
from apps.members.models import Member
from apps.members.tests.base import NOT_FOUND
from apps.members.tests.test_owner_orders import BASE, OwnerOrdersCase
from apps.storefront.tests.base import SECRET
from apps.training.models import Course, Lesson
from apps.training.tests.base import make_course_with_lessons

WHEN = "2026-12-01T10:00:00+08:00"


class OwnerTrainingCase(OwnerOrdersCase):
    def setUp(self):
        super().setUp()
        self.course, self.lessons = make_course_with_lessons(self.site, (2, 1))

    def durl(self, tail=""):
        return f"/v1/sites/{self.site_id}/training/{tail}"

    def routes(self):
        c, m, l = self.course.public_id, self.lessons[0].module.public_id, self.lessons[0].public_id
        return [
            ("courses/", {}), ("courses/add/", {"title": "New"}), ("courses/reorder/", {"ids": [c]}), (f"courses/{c}/", {}),
            (f"courses/{c}/update/", {"title": "X"}), (f"courses/{c}/delete/", {}), (f"courses/{c}/image/clear/", {}), (f"courses/{c}/watch/", {}),
            (f"courses/{c}/modules/add/", {"title": "M"}), (f"courses/{c}/modules/reorder/", {"ids": [m]}),
            (f"modules/{m}/update/", {"title": "X"}), (f"modules/{m}/delete/", {}), (f"modules/{m}/lessons/add/", {"title": "L"}),
            (f"modules/{m}/lessons/reorder/", {"ids": [l]}), (f"lessons/{l}/update/", {"title": "X"}), (f"lessons/{l}/delete/", {}),
            (f"lessons/{l}/image/clear/", {}), (f"lessons/{l}/video/", {}), (f"lessons/{l}/video/upload/", {}), (f"lessons/{l}/video/remove/", {}),
            ("live/", {}), ("live/add/", {"title": "T", "starts_at": WHEN}), ("live/lv_x/update/", {"title": "X"}), ("live/lv_x/delete/", {}), ("live/lv_x/thumbnail/clear/", {}),
        ]


class GateTests(OwnerTrainingCase):
    def test_every_route_is_404_for_everyone_but_the_linked_owner(self):
        ben_site, *_ = self.ben()
        ben_member = Member.objects.get(site=ben_site, full_name="Ben Owner")
        ben_token = sessions.create_session(ben_site, ben_member)[1]
        cases = {
            "signed out": {"token": ""}, "garbage token": {"token": "nope"},
            "non-owner member": {"token": self.buyer_token}, "another site's owner": {"token": ben_token},
            "unknown host": {"host": "nowhere.negosyotest.com"},
        }
        for label, kwargs in cases.items():
            for tail, fields in self.routes():
                with self.subTest(case=label, route=tail):
                    r = self.o("training/" + tail, **kwargs, **fields)
                    self.assertEqual((r.status_code, r.json()), (404, NOT_FOUND))
                    self.assertEqual(r["Cache-Control"], "no-store")
        for tail in ("courses/x/image/", "lessons/x/image/", "live/x/thumbnail/"):  # the multipart routes
            r = self.client.post(BASE + "training/" + tail, {"host": "anas-store.negosyotest.com", "token": self.buyer_token}, secure=True, HTTP_AUTHORIZATION=f"Bearer {SECRET}")
            self.assertEqual((r.status_code, r.json()), (404, NOT_FOUND), tail)

    def test_the_credential_is_required_and_unknown_keys_are_400(self):
        r = self.client.post(BASE + "training/courses/", {"host": "anas-store.negosyotest.com", "token": self.token}, content_type="application/json", secure=True)
        self.assertEqual(r.status_code, 401)
        self.assertEqual(self.o("training/courses/", surprise="x").json()["error"]["code"], "invalid_request")
        self.assertEqual(self.o("training/courses/add/", title="T", surprise="x").status_code, 400)

    def test_the_gate_comes_before_validation_and_a_foreign_course_is_404(self):
        self.assertEqual(self.o("training/courses/add/", token="nope", title="").status_code, 404)  # gate first
        r = self.o("training/courses/add/", title="")
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (400, "invalid_request"))
        ben_site, *_ = self.ben()
        other, other_lessons = make_course_with_lessons(ben_site, (1,), title="Ben Course")
        for tail, fields in ((f"courses/{other.public_id}/", {}), (f"courses/{other.public_id}/update/", {"title": "Hijack"}), (f"courses/{other.public_id}/delete/", {}),
                             (f"lessons/{other_lessons[0].public_id}/update/", {"title": "Hijack"}), (f"lessons/{other_lessons[0].public_id}/video/", {})):
            with self.subTest(route=tail):
                self.assertEqual(self.o("training/" + tail, **fields).status_code, 404)
        other.refresh_from_db()
        self.assertEqual(other.title, "Ben Course")
        self.assertEqual([c["title"] for c in self.o("training/courses/").json()["courses"]], ["Ways to Earn"])


class ParityTests(OwnerTrainingCase):
    def test_reads_are_the_dash_answers(self):
        c, l = self.course.public_id, self.lessons[0].public_id
        for tail, dash in (("courses/", "courses/"), (f"courses/{c}/", f"courses/{c}/"), (f"courses/{c}/watch/", f"courses/{c}/watch/"), ("live/", "live/")):
            with self.subTest(route=tail):
                mine, theirs = self.o("training/" + tail), self.get(self.durl(dash))
                self.assertEqual((mine.status_code, mine.json()), (theirs.status_code, theirs.json()))
                self.assertEqual(mine["Cache-Control"], "no-store")

    def test_writes_do_what_the_dash_does_for_the_owners_own_site(self):
        made = self.o("training/courses/add/", title="Fresh", description="d")
        self.assertEqual(made.status_code, 201, made.content)
        cid = made.json()["id"]
        self.assertTrue(Course.objects.filter(site=self.site, public_id=cid).exists())
        self.assertEqual(self.o(f"training/courses/{cid}/update/", title="Renamed", active=True).json()["title"], "Renamed")
        mod = self.o(f"training/courses/{cid}/modules/add/", title="Mod").json()
        les = self.o(f"training/modules/{mod['id']}/lessons/add/", title="Les", duration="5:00")
        self.assertEqual((les.status_code, les.json()["title"]), (201, "Les"))
        self.assertEqual(self.o(f"training/lessons/{les.json()['id']}/update/", description="hi").json()["description"], "hi")
        order = [self.course.public_id, cid]
        self.assertEqual([c["id"] for c in self.o("training/courses/reorder/", ids=order).json()["courses"]], order)
        self.assertEqual(self.o("training/live/add/", title="Q&A", starts_at=WHEN).status_code, 201)
        self.assertEqual([x["title"] for x in self.o("training/live/").json()["live"]], ["Q&A"])
        self.assertEqual(self.o(f"training/lessons/{les.json()['id']}/delete/").json(), {"status": "deleted"})
        self.assertFalse(Lesson.objects.filter(public_id=les.json()["id"]).exists())
        self.assertEqual(self.o(f"training/courses/{cid}/delete/").json(), {"status": "deleted"})

    @override_settings()
    def test_the_picture_is_a_multipart_post_like_the_dash(self):
        with FakeMedia():
            r = self.client.post(BASE + f"training/courses/{self.course.public_id}/image/", {"host": "anas-store.negosyotest.com", "token": self.token, "file": image_file()},
                                 secure=True, HTTP_AUTHORIZATION=f"Bearer {SECRET}")
            self.assertEqual(r.status_code, 200, r.content)
            self.assertTrue(r.json()["image_url"])
            r = self.o(f"training/courses/{self.course.public_id}/image/clear/")
            self.assertEqual((r.status_code, r.json()["image_url"]), (200, None))
