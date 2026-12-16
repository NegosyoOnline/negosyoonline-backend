"""ACADEMY-STRUCTURE (16 Dec 2026): lessons without a playable video are "coming soon"; the loader."""
import io

from django.core.management import call_command
from django.core.management.base import CommandError

from apps.sites.models import Site
from apps.training.models import Course, Lesson, Module
from apps.training.tests.base import YT, make_course, make_lesson, make_module
from apps.training.tests.test_member_api import TrainingTestCase

READY = {"stream_library_id": 111, "stream_video_id": "g-1", "stream_status": "ready"}


def ready_lesson(module, title, **fields):
    return make_lesson(module, title, video_url="", **{**READY, **fields})


def soon_lesson(module, title, **fields):
    return make_lesson(module, title, video_url="", **fields)


class ComingSoonReadTests(TrainingTestCase):
    def setUp(self):
        super().setUp()
        self.course = make_course(self.site, "Mixed")
        self.m1 = make_module(self.course, "M1", order=1)
        self.m2 = make_module(self.course, "M2", order=2)
        self.m3 = make_module(self.course, "M3", order=3)
        self.a = ready_lesson(self.m1, "A", order=1)
        self.b = soon_lesson(self.m1, "B", order=2)
        self.c = ready_lesson(self.m1, "C", order=3)
        self.d = soon_lesson(self.m2, "D", order=1)
        self.e = ready_lesson(self.m3, "E", order=1, stream_video_id="g-2")

    def detail(self):
        return self.call(f"courses/{self.course.public_id}/").json()

    def test_lessons_are_listed_with_flags_and_coming_soon_never_locks_the_next(self):
        body = self.detail()
        rows = {x["title"]: x for m in body["modules"] for x in m["lessons"]}
        self.assertEqual([(t, rows[t]["coming_soon"], rows[t]["locked"]) for t in "ABCDE"],
                         [("A", False, False), ("B", True, False), ("C", False, True),
                          ("D", True, False), ("E", False, True)])
        self.assertEqual([m["coming_soon"] for m in body["modules"]], [False, True, False])

    def test_totals_percent_and_flags_leave_coming_soon_out(self):
        self.complete(self.a)
        body = self.detail()
        self.assertEqual((body["total_lessons"], body["completed_lessons"], body["percent"]), (3, 1, 33))
        self.assertEqual(body["module_count"], 3)
        self.assertFalse(body["coming_soon"])
        m1, m2, _ = body["modules"]
        self.assertEqual((m1["total_lessons"], m1["completed_lessons"]), (2, 1))
        self.assertEqual((m2["total_lessons"], m2["completed_lessons"]), (0, 0))
        listed = {c["id"]: c for c in self.call("courses/").json()["courses"]}[self.course.public_id]
        self.assertEqual((listed["total_lessons"], listed["percent"], listed["coming_soon"]), (3, 33, False))

    def test_coming_soon_lesson_cannot_be_opened_or_watched(self):
        for path in (f"lessons/{self.b.public_id}/", f"lessons/{self.b.public_id}/watch/"):
            r = self.call(path, json={"percent": 10}) if "watch" in path else self.call(path)
            self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "coming_soon"), path)
        self.assertFalse(LessonProgressExists(self.b, self.member))

    def test_the_chain_skips_coming_soon_lessons(self):
        self.complete(self.a)
        body = self.call(f"lessons/{self.c.public_id}/").json()  # C opens right after A: B is skipped
        self.assertEqual(body["previous_lesson"]["title"], "A")
        self.assertEqual(body["next_lesson"]["title"], "E")
        self.assertEqual([(x["title"], x["coming_soon"]) for x in body["lessons"]],
                         [("A", False), ("B", True), ("C", False)])
        self.assertEqual(self.detail()["next_lesson"]["title"], "C")

    def test_next_and_previous_module_include_coming_soon_modules_flagged(self):
        body = self.call(f"lessons/{self.a.public_id}/").json()
        nxt = body["next_module"]
        self.assertEqual((nxt["title"], nxt["module_number"], nxt["coming_soon"]), ("M2", 2, True))
        self.assertEqual(nxt["first_lesson_id"], self.d.public_id)  # opening it answers 409 coming_soon
        self.complete(self.a)
        self.complete(self.c)
        e = self.call(f"lessons/{self.e.public_id}/").json()
        self.assertEqual((e["previous_module"]["title"], e["previous_module"]["coming_soon"]), ("M2", True))
        self.assertIsNone(e["next_module"])

    def test_a_module_with_a_playable_first_lesson_points_at_it(self):
        e2 = ready_lesson(self.m2, "D2", order=2, stream_video_id="g-3")
        nxt = self.call(f"lessons/{self.a.public_id}/").json()["next_module"]
        self.assertEqual((nxt["coming_soon"], nxt["first_lesson_id"]), (False, e2.public_id))

    def test_course_with_no_playable_lesson_is_coming_soon_and_resume_skips_it(self):
        only = make_course(self.site, "Only soon")
        soon_lesson(make_module(only, "X"), "Y")
        listed = {c["id"]: c for c in self.call("courses/").json()["courses"]}[only.public_id]
        self.assertEqual((listed["coming_soon"], listed["total_lessons"], listed["percent"], listed["module_count"]),
                         (True, 0, 0, 1))
        self.call(f"lessons/{self.a.public_id}/")
        self.assertEqual(self.call("courses/").json()["resume"]["title"], "A")

    def test_a_module_with_no_active_lesson_stays_hidden(self):
        make_module(self.course, "Empty", order=4)
        self.assertEqual([m["title"] for m in self.detail()["modules"]], ["M1", "M2", "M3"])

    def test_legacy_link_lessons_behave_as_before(self):
        course = make_course(self.site, "Legacy")
        module = make_module(course, "LM")
        first = make_lesson(module, "L1", order=1)  # video_url set
        second = make_lesson(module, "L2", order=2)
        body = self.call(f"courses/{course.public_id}/").json()
        self.assertEqual([(x["coming_soon"], x["locked"]) for x in body["modules"][0]["lessons"]],
                         [(False, False), (False, True)])
        self.assertEqual((body["total_lessons"], body["coming_soon"]), (2, False))
        self.assertEqual(self.call(f"lessons/{first.public_id}/").status_code, 200)
        self.assertEqual(self.call(f"lessons/{second.public_id}/").status_code, 409)

    def test_a_video_attached_later_turns_coming_soon_into_playable(self):
        Lesson.objects.filter(pk=self.b.pk).update(**READY)
        self.assertEqual([x["coming_soon"] for x in self.detail()["modules"][0]["lessons"]], [False] * 3)
        self.assertEqual(self.call(f"lessons/{self.b.public_id}/").status_code, 409)  # locked behind A, not coming soon
        self.complete(self.a)
        self.assertEqual(self.call(f"lessons/{self.b.public_id}/").status_code, 200)


class AlwaysOpenTests(TrainingTestCase):
    def setUp(self):
        super().setUp()
        self.course = make_course(self.site, "How to", always_open=True)
        self.m1 = make_module(self.course, "M1", order=1)
        self.m2 = make_module(self.course, "M2", order=2)
        self.a = ready_lesson(self.m1, "A", order=1)
        self.b = ready_lesson(self.m1, "B", order=2, stream_video_id="g-2")
        self.c = soon_lesson(self.m2, "C", order=1)
        self.d = ready_lesson(self.m2, "D", order=2, stream_video_id="g-3")

    def detail(self):
        return self.call(f"courses/{self.course.public_id}/").json()

    def test_no_lock_chain_and_coming_soon_lessons_still_flagged(self):
        body = self.detail()
        rows = {x["title"]: x for m in body["modules"] for x in m["lessons"]}
        self.assertEqual([(t, rows[t]["coming_soon"], rows[t]["locked"]) for t in "ABCD"],
                         [("A", False, False), ("B", False, False), ("C", True, False), ("D", False, False)])
        self.assertTrue(body["always_open"])
        self.assertEqual((body["total_lessons"], body["percent"]), (3, 0))

    def test_any_playable_lesson_opens_and_can_be_watched_out_of_order(self):
        self.assertEqual(self.call(f"lessons/{self.d.public_id}/").status_code, 200)
        r = self.call(f"lessons/{self.b.public_id}/watch/", percent=95, ended=True)
        self.assertEqual(r.status_code, 200, r.content)
        body = self.call(f"lessons/{self.d.public_id}/").json()
        self.assertFalse(body["next_lesson_locked"])
        self.assertTrue(all(not x["locked"] for x in body["lessons"]))

    def test_no_video_lesson_still_answers_coming_soon(self):
        for path in (f"lessons/{self.c.public_id}/", f"lessons/{self.c.public_id}/watch/"):
            r = self.call(path, json={"percent": 10}) if "watch" in path else self.call(path)
            self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "coming_soon"), path)

    def test_course_with_no_playable_lesson_is_not_coming_soon_but_a_plain_one_is(self):
        empty = make_course(self.site, "Empty how to", always_open=True)
        soon_lesson(make_module(empty, "X"), "Y")
        plain = make_course(self.site, "Plain empty")
        soon_lesson(make_module(plain, "X"), "Y")
        listed = {c["id"]: c for c in self.call("courses/").json()["courses"]}
        self.assertEqual((listed[empty.public_id]["coming_soon"], listed[empty.public_id]["always_open"],
                          listed[empty.public_id]["total_lessons"], listed[empty.public_id]["module_count"]),
                         (False, True, 0, 1))
        self.assertEqual((listed[plain.public_id]["coming_soon"], listed[plain.public_id]["always_open"]), (True, False))
        detail = self.call(f"courses/{empty.public_id}/").json()
        self.assertEqual((detail["coming_soon"], detail["next_lesson"]), (False, None))

    def test_resume_and_next_follow_the_first_unfinished_playable_lesson(self):
        self.call(f"lessons/{self.d.public_id}/")  # touched out of order
        self.assertEqual(self.detail()["next_lesson"]["title"], "A")
        self.complete(self.d)
        self.assertEqual(self.call("courses/").json()["resume"]["title"], "A")

    def test_percent_stays_over_playable_lessons(self):
        self.complete(self.a)
        self.complete(self.d)
        body = self.detail()
        self.assertEqual((body["completed_lessons"], body["total_lessons"], body["percent"]), (2, 3, 66))


def LessonProgressExists(lesson, member):
    from apps.training.models import LessonProgress

    return LessonProgress.objects.filter(lesson=lesson, member=member).exists()


class LoaderTests(TrainingTestCase):
    def run_cmd(self, *args, site=None):
        out = io.StringIO()
        call_command("training_seed_academy", "--site", site or self.site.public_id, *args, stdout=out)
        return out.getvalue()

    def counts(self):
        return Course.objects.count(), Module.objects.count(), Lesson.objects.count()

    def test_dry_run_writes_nothing(self):
        before = self.counts()
        out = self.run_cmd()
        self.assertEqual(self.counts(), before)
        self.assertIn("DRY RUN", out)
        self.assertIn("Would create: 3 course(s), 11 module(s), 11 lesson(s).", out)

    def test_apply_creates_3_11_11_then_a_second_run_creates_nothing(self):
        before = self.counts()
        out = self.run_cmd("--apply")
        self.assertIn("Created: 3 course(s), 11 module(s), 11 lesson(s).", out)
        self.assertEqual(self.counts(), (before[0] + 3, before[1] + 11, before[2] + 11))
        courses = list(Course.objects.filter(site=self.site).order_by("order"))
        self.assertEqual([c.title for c in courses[-3:]],
                         ["TWC Business Mastery", "Meta Marketing Mastery", "TWC & Sante Tech Walkthroughs"])
        self.assertTrue(all(c.active and c.description == "" for c in courses[-3:]))
        first = courses[-3]
        self.assertEqual([m.title for m in first.modules.order_by("order")],
                         ["Welcome to TWC", "Digital Duplication Blueprint", "Organic Marketing", "Sales Techniques",
                          "Team Onboarding & Leadership"])
        for module in Module.objects.filter(course__in=courses[-3:]):
            lessons = list(module.lessons.all())
            self.assertEqual([(x.title, x.description, x.active) for x in lessons], [(module.title, "", True)])
        again = self.run_cmd("--apply")
        self.assertIn("Created: 0 course(s), 0 module(s), 0 lesson(s).", again)
        self.assertEqual(self.counts(), (before[0] + 3, before[1] + 11, before[2] + 11))

    def test_an_existing_same_title_course_is_reused_and_left_alone(self):
        mine = make_course(self.site, "Meta Marketing Mastery", active=False, description="Mine")
        module = make_module(mine, "Page Setup")
        out = self.run_cmd("--apply")
        self.assertIn(mine.public_id, out)
        mine.refresh_from_db()
        self.assertEqual((mine.active, mine.description, mine.modules.count()), (False, "Mine", 4))
        self.assertEqual(Course.objects.filter(site=self.site, title="Meta Marketing Mastery").count(), 1)
        self.assertEqual(module.lessons.count(), 1)  # the lesson is added to the reused module

    def test_walkthroughs_is_created_always_open_and_others_are_not(self):
        self.run_cmd("--apply")
        flags = dict(Course.objects.filter(site=self.site).values_list("title", "always_open"))
        self.assertTrue(flags["TWC & Sante Tech Walkthroughs"])
        self.assertFalse(flags["TWC Business Mastery"])
        self.assertFalse(flags["Meta Marketing Mastery"])

    def test_open_walkthroughs_is_explicit_dry_by_default_and_touches_only_that_title(self):
        walk = make_course(self.site, "TWC & Sante Tech Walkthroughs", description="Mine")
        other = make_course(self.site, "Meta Marketing Mastery")
        self.run_cmd("--apply")  # plain run never edits an existing row
        walk.refresh_from_db()
        self.assertFalse(walk.always_open)
        out = self.run_cmd("--open-walkthroughs")
        self.assertIn("would set always_open", out)
        walk.refresh_from_db()
        self.assertFalse(walk.always_open)
        out = self.run_cmd("--open-walkthroughs", "--apply")
        self.assertIn("set always_open", out)
        walk.refresh_from_db(); other.refresh_from_db()
        self.assertEqual((walk.always_open, walk.description, other.always_open), (True, "Mine", False))
        self.assertNotIn("always_open on", self.run_cmd("--open-walkthroughs", "--apply"))  # already on

    def test_other_sites_are_untouched_and_unknown_site_is_refused(self):
        other = Site.objects.exclude(pk=self.site.pk).first()
        other_before = Course.objects.filter(site=other).count() if other else 0
        self.run_cmd("--apply")
        if other:
            self.assertEqual(Course.objects.filter(site=other).count(), other_before)
        with self.assertRaises(CommandError):
            self.run_cmd(site="site_nope")
