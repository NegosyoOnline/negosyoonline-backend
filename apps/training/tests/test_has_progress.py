"""The owner read field has_progress: true once any member has a progress row (ACADEMY-LIKE-TWC-CATALOG)."""
from apps.members.models import Member
from apps.training.models import LessonProgress
from apps.training.tests.base import (
    make_course,
    make_course_with_lessons,
    make_lesson,
    make_module,
)
from apps.training.tests.test_owner_api import TrainingOwnerCase


class HasProgressTests(TrainingOwnerCase):
    def member(self, site=None, n=1):
        return Member.objects.create(
            site=site or self.site, full_name="M", mobile=f"+63917222000{n}", email=f"m{n}@x.test"
        )

    def course_json(self, course):
        response = self.get(self.url(f"courses/{course.public_id}/"))
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_false_everywhere_with_no_progress(self):
        course, _ = make_course_with_lessons(self.site, (2, 1))
        body = self.course_json(course)
        self.assertIs(body["has_progress"], False)
        for module in body["modules"]:
            self.assertIs(module["has_progress"], False)
            for lesson in module["lessons"]:
                self.assertIs(lesson["has_progress"], False)
        (row,) = [c for c in self.get(self.url("courses/")).json()["courses"] if c["id"] == course.public_id]
        self.assertIs(row["has_progress"], False)

    def test_true_for_the_lesson_its_module_and_course_only(self):
        course, lessons = make_course_with_lessons(self.site, (2, 2))
        other = make_course(self.site, "Other")
        other_lesson = make_lesson(make_module(other, "M"), "X")
        LessonProgress.objects.create(member=self.member(), lesson=lessons[0])
        body = self.course_json(course)
        self.assertIs(body["has_progress"], True)
        first, second = body["modules"]
        self.assertIs(first["has_progress"], True)
        self.assertIs(second["has_progress"], False)
        self.assertEqual([x["has_progress"] for x in first["lessons"]], [True, False])
        self.assertEqual([x["has_progress"] for x in second["lessons"]], [False, False])
        self.assertIs(self.course_json(other)["has_progress"], False)
        self.assertIs(other_lesson.progress.exists(), False)

    def test_other_endpoints_return_it(self):
        course, lessons = make_course_with_lessons(self.site, (2, 1))
        LessonProgress.objects.create(member=self.member(), lesson=lessons[0])
        mods = self.get(self.url(f"courses/{course.public_id}/")).json()["modules"]
        m1, m2 = mods[0]["id"], mods[1]["id"]
        patched = self.send("patch", self.url(f"modules/{m1}/"), {"title": "Renamed"}).json()
        self.assertIs(patched["has_progress"], True)
        self.assertIs(self.send("patch", self.url(f"modules/{m2}/"), {"title": "Renamed"}).json()["has_progress"], False)
        lp = self.send("patch", self.url(f"lessons/{lessons[0].public_id}/"), {"title": "R"}).json()
        self.assertIs(lp["has_progress"], True)
        lq = self.send("patch", self.url(f"lessons/{lessons[1].public_id}/"), {"title": "R"}).json()
        self.assertIs(lq["has_progress"], False)
        created = self.send("post", self.url(f"modules/{m1}/lessons/"), {"title": "New"})
        self.assertEqual(created.status_code, 201)
        self.assertIs(created.json()["has_progress"], False)
        reordered = self.send("post", self.url(f"courses/{course.public_id}/modules/reorder/"), {"ids": [m2, m1]}).json()
        self.assertEqual([m["has_progress"] for m in reordered["modules"]], [False, True])
        tree = self.get(self.url(f"courses/{course.public_id}/")).json()
        ids = [x["id"] for x in next(m for m in tree["modules"] if m["id"] == m1)["lessons"]]
        lr = self.send("post", self.url(f"modules/{m1}/lessons/reorder/"), {"ids": ids[::-1]}).json()
        self.assertEqual(sorted(x["has_progress"] for x in lr["lessons"]), [False, False, True])
        listed = self.get(self.url("courses/")).json()["courses"]
        self.assertIs(listed[0]["has_progress"], True)

    def test_another_sites_progress_does_not_count(self):
        course, _ = make_course_with_lessons(self.site, (1,))
        _theirs, their_lessons = make_course_with_lessons(self.ben_site, (1,), title="Theirs")
        LessonProgress.objects.create(member=self.member(self.ben_site, 2), lesson=their_lessons[0])
        self.assertIs(self.course_json(course)["has_progress"], False)

    def test_course_get_query_count_does_not_grow_with_the_tree(self):
        small, small_lessons = make_course_with_lessons(self.site, (1, 1), title="Small")
        big, big_lessons = make_course_with_lessons(self.site, (3, 3, 3, 3), title="Big")
        member = self.member()
        LessonProgress.objects.create(member=member, lesson=small_lessons[0])
        for lesson in big_lessons[::2]:
            LessonProgress.objects.create(member=member, lesson=lesson)
        self.course_json(small)  # warm caches (session, ...)
        with self.assertNumQueries(self._count(small)):
            self.course_json(small)
        with self.assertNumQueries(self._count(small)):
            self.course_json(big)

    def _count(self, course):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as ctx:
            self.course_json(course)
        return len(ctx)
