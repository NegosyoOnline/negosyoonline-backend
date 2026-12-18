"""H69-FIX-1 (ClickUp z8uq9murb5): the owner's Contacts list also answers the site's published Academy courses and each
member contact's progress in them. Every name and number is made up."""
from django.utils import timezone

from apps.inbox.models import Contact
from apps.members.tests.base import NOT_FOUND
from apps.members.tests.test_owner_contacts import OwnerContactsCase, BEN_HOST
from apps.members.tests.test_owner_routes import new_member
from apps.training.models import LessonProgress
from apps.training.tests.base import make_course, make_course_with_lessons


class ContactCoursesTests(OwnerContactsCase):
    def contact(self, member=None, mobile=None, site=None):
        site = site or self.site
        return Contact.objects.create(owner_kind="site", site=site, first_name="Cy", mobile=member.mobile if member else mobile,
                                      created_by_account=site.account)

    def rows(self, **fields):
        response = self.o("", **fields)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def test_courses_follow_the_academy_order_and_leave_out_unpublished(self):
        b, _ = make_course_with_lessons(self.site, (1,), title="Meta Marketing Mastery")
        a, _ = make_course_with_lessons(self.site, (1,), title="TWC Business Mastery")
        b.order, a.order = 2, 1
        b.save(); a.save()
        off, _ = make_course_with_lessons(self.site, (1,), title="Hidden")
        off.active = False
        off.save()
        make_course(self.site, "Old", slug="old", archived_at=timezone.now(), active=False)
        self.assertEqual([c["title"] for c in self.rows()["courses"]], ["TWC Business Mastery", "Meta Marketing Mastery"])
        a.active = False
        a.save()  # unpublishing changes the columns
        self.assertEqual([c["title"] for c in self.rows()["courses"]], ["Meta Marketing Mastery"])

    def test_always_open_courses_get_no_column_and_no_progress_key(self):
        """ClickUp z8uq9mwdbu: how-to (always-open) courses are not tracked."""
        tracked, _ = make_course_with_lessons(self.site, (1,), title="TWC Business Mastery")
        walk, _ = make_course_with_lessons(self.site, (1,), title="TWC & Santé Tech Walkthroughs")
        walk.always_open = True
        walk.save()
        member = new_member(self.site, name="Ida")
        self.contact(member)
        out = self.rows()
        self.assertEqual([c["title"] for c in out["courses"]], ["TWC Business Mastery"])
        progress = next(r for r in out["results"] if r["mobile"] == member.mobile)["progress"]
        self.assertEqual(list(progress), [tracked.public_id])
        self.assertNotIn(walk.public_id, progress)

    def test_progress_not_started_percent_completed_and_non_member_null(self):
        course, lessons = make_course_with_lessons(self.site, (2,), title="TWC Business Mastery")
        idle, partway, done = (new_member(self.site, name=n) for n in ("Ida", "Pat", "Dan"))
        for m in (idle, partway, done):
            self.contact(m)
        self.contact(mobile="+639170009999")  # no member
        LessonProgress.objects.create(member=partway, lesson=lessons[0], watched_percent=50)
        for lesson in lessons:
            LessonProgress.objects.create(member=done, lesson=lesson, completed_at=timezone.now(), watched_percent=100)
        by_mobile = {r["mobile"]: r["progress"] for r in self.rows()["results"]}
        cid = course.public_id
        self.assertEqual(by_mobile[idle.mobile][cid], {"state": "not_started", "percent": 0})
        self.assertEqual(by_mobile[partway.mobile][cid], {"state": "in_progress", "percent": 25})
        self.assertEqual(by_mobile[done.mobile][cid], {"state": "completed", "percent": 100})
        self.assertIsNone(by_mobile["+639170009999"])

    def test_two_sites_are_isolated(self):
        ben_site, ben_token = self.ben()
        course, lessons = make_course_with_lessons(self.site, (1,), title="Mine")
        other, other_lessons = make_course_with_lessons(ben_site, (1,), title="Bens")
        shared = new_member(ben_site, name="Shared", mobile="+639170007777")
        mine = new_member(self.site, name="Mine", mobile="+639170007777")
        self.contact(mine)
        self.contact(shared, site=ben_site)
        LessonProgress.objects.create(member=shared, lesson=other_lessons[0], completed_at=timezone.now(), watched_percent=100)
        out = self.rows()
        self.assertEqual([c["title"] for c in out["courses"]], ["Mine"])
        row = next(r for r in out["results"] if r["mobile"] == "+639170007777")
        self.assertEqual(row["progress"][course.public_id], {"state": "not_started", "percent": 0})
        self.assertEqual(list(row["progress"]), [course.public_id])
        ben = self.o("", token=ben_token, host=BEN_HOST).json()
        self.assertEqual([c["title"] for c in ben["courses"]], ["Bens"])

    def test_a_non_owner_gets_404(self):
        response = self.o("", token=self.buyer_token)
        self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND))

    def test_query_count_does_not_grow_with_contacts(self):
        make_course_with_lessons(self.site, (2, 2), title="A")
        make_course_with_lessons(self.site, (2,), title="B")

        def count():
            from django.db import connection
            from django.test.utils import CaptureQueriesContext
            with CaptureQueriesContext(connection) as q:
                self.rows()
            return len(q)

        for i in range(2):
            self.contact(new_member(self.site, name=f"M{i}"))
        few = count()
        for i in range(10):
            m = new_member(self.site, name=f"N{i}")
            self.contact(m)
            LessonProgress.objects.create(member=m, lesson=m.site.courses.first().modules.first().lessons.first(), watched_percent=10)
        self.assertLessEqual(count(), few + 1)
