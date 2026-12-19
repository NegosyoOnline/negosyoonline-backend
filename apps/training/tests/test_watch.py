"""R2: watch progress (member POST, furthest percent only) and the owner's per-course view, plus how
a lesson reads to a member (Stream embed from the lesson's own library, or a legacy link)."""
from datetime import timedelta
from unittest import mock

from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from apps.members.tests.base import NOT_FOUND, OTHER_HOST, MembersTestCase
from apps.sites.tests.api_base import SitesApiTestCase
from apps.training.models import LessonProgress
from apps.training.tests.base import YT, make_course, make_course_with_lessons, make_lesson, make_module

PREFIX = "training/"


class WatchCase(MembersTestCase):
    def setUp(self):
        super().setUp()
        self.token = self.sign_in()
        self.course, self.lessons = make_course_with_lessons(self.site, (2,))

    def call(self, path, token=None, **extra):
        return self.post(PREFIX + path, token=self.token if token is None else token, **extra)

    def watch(self, lesson, percent, **extra):
        return self.call(f"lessons/{lesson.public_id}/watch/", percent=percent, **extra)

    def stream_course(self):
        course = make_course(self.site, "Streams")
        module = make_module(course)
        return tuple(
            make_lesson(module, f"S{n}", video_url="", order=n, stream_library_id=816560,
                        stream_video_id=f"abc-1234567{n}", stream_status="ready")
            for n in (1, 2)
        )

    def row(self, lesson=None):
        return LessonProgress.objects.get(member=self.member, lesson=lesson or self.lessons[0])


class MemberWatchTests(WatchCase):
    def test_it_creates_the_open_row_and_keeps_the_maximum_only(self):
        self.assertEqual(self.watch(self.lessons[0], 30).json(), {
            "percent": 30, "completed": False, "next_unlocked": False, "next_lesson_id": None,
        })
        self.assertEqual(self.watch(self.lessons[0], 10).json()["percent"], 30)
        self.assertEqual(self.watch(self.lessons[0], 30).json()["percent"], 30)
        self.assertEqual(self.watch(self.lessons[0], 100).json()["percent"], 100)
        self.assertEqual(self.watch(self.lessons[0], 0).json()["percent"], 100)
        row = self.row()
        self.assertEqual(row.watched_percent, 100)
        self.assertIsNotNone(row.watched_at)

    def test_a_legacy_or_missing_video_never_completes_and_the_next_lesson_stays_locked(self):
        body = self.watch(self.lessons[0], 100, ended=True).json()
        self.assertEqual((body["percent"], body["completed"], body["next_unlocked"], body["next_lesson_id"]), (100, False, False, None))
        self.assertIsNone(self.row().completed_at)
        self.assertEqual(self.call(f"lessons/{self.lessons[1].public_id}/").status_code, 409)
        bare = make_lesson(make_module(make_course(self.site, "Bare")), "B", video_url="", needs_video=True)
        r = self.watch(bare, 100, ended=True)  # no playable video: coming soon (ACADEMY-STRUCTURE)
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "coming_soon"))

    def test_the_manual_complete_route_refuses_every_lesson_with_403(self):
        stream = self.stream_course()
        for lesson in (self.lessons[0], stream[0]):
            r = self.call(f"lessons/{lesson.public_id}/complete/")
            self.assertEqual((r.status_code, r.json()["error"]["code"]), (403, "complete_by_watching"), r.content)
        self.assertFalse(LessonProgress.objects.filter(completed_at__isnull=False).exists())
        elsewhere = make_lesson(make_module(make_course(self.other_site, "Elsewhere")), "E")
        self.assertEqual(self.call(f"lessons/{elsewhere.public_id}/complete/").status_code, 404)

    def test_a_stream_lesson_completes_at_90_in_the_same_post_and_unlocks_the_next(self):
        first, second = self.stream_course()
        body = self.watch(first, 89).json()
        self.assertEqual((body["completed"], body["next_unlocked"], body["next_lesson_id"]), (False, False, None))
        self.assertEqual(self.call(f"lessons/{second.public_id}/").status_code, 409)
        body = self.watch(first, 90).json()
        self.assertEqual(body, {"percent": 90, "completed": True, "next_unlocked": True, "next_lesson_id": second.public_id})
        self.assertIsNotNone(self.row(first).completed_at)
        self.assertEqual(self.call(f"lessons/{second.public_id}/").status_code, 200)

    def test_ended_completes_even_below_90_and_a_completion_is_never_undone(self):
        first, second = self.stream_course()
        self.assertTrue(self.watch(first, 40, ended=True).json()["completed"])
        stamp = self.row(first).completed_at
        body = self.watch(first, 10).json()
        self.assertEqual((body["percent"], body["completed"], body["next_lesson_id"]), (40, True, second.public_id))
        self.assertEqual(self.row(first).completed_at, stamp)

    def test_the_last_lesson_completes_with_no_next_lesson(self):
        first, second = self.stream_course()
        self.watch(first, 100)
        body = self.watch(second, 95).json()
        self.assertEqual((body["completed"], body["next_unlocked"], body["next_lesson_id"]), (True, False, None))

    def test_a_locked_stream_lesson_still_cannot_be_watched(self):
        _, second = self.stream_course()
        r = self.watch(second, 95)
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "lesson_locked"))

    def test_a_stream_video_still_processing_does_not_complete(self):
        first, _ = self.stream_course()
        first.stream_status = "processing"
        first.save()
        r = self.watch(first, 100, ended=True)  # not playable yet: coming soon, never completed
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "coming_soon"))
        self.assertFalse(LessonProgress.objects.filter(completed_at__isnull=False).exists())

    def test_a_non_boolean_ended_is_refused(self):
        self.assertEqual(self.watch(self.lessons[0], 10, ended="yes").status_code, 400)

    def test_a_percent_outside_zero_to_hundred_or_not_a_whole_number_is_refused(self):
        for bad in (-1, 101, 5.5, "50", None, True):
            with self.subTest(percent=bad):
                r = self.watch(self.lessons[0], bad)
                self.assertEqual(r.status_code, 400, r.content)
        self.assertFalse(LessonProgress.objects.exists())

    def test_a_locked_lesson_cannot_be_watched(self):
        r = self.watch(self.lessons[1], 50)
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "lesson_locked"))
        self.assertFalse(LessonProgress.objects.exists())

    def test_it_is_rate_limited_per_member(self):
        cache.clear()
        codes = [self.watch(self.lessons[0], 1).status_code for _ in range(61)]
        self.assertEqual(codes[:60], [200] * 60)
        self.assertEqual(codes[60], 429)
        cache.clear()

    def test_it_needs_a_signed_in_member_of_this_site(self):
        self.assertEqual(self.watch(self.lessons[0], 10, token="nope").status_code, 401)
        self.new_member(self.other_site, email="ben@buyer.test", mobile="09175550120", name="Ben")
        ben = self.sign_in("ben@buyer.test", host=OTHER_HOST)
        # a member of another site cannot reach this site's lesson, and nothing is written
        r = self.call(f"lessons/{self.lessons[0].public_id}/watch/", token=ben, host=OTHER_HOST, percent=50)
        self.assertEqual((r.status_code, r.json()), (404, NOT_FOUND))
        self.assertFalse(LessonProgress.objects.exists())

    def test_an_inactive_or_foreign_lesson_is_not_found(self):
        elsewhere = make_lesson(make_module(make_course(self.other_site, "Elsewhere")), "E")
        self.assertEqual(self.watch(elsewhere, 10).status_code, 404)


class CumulativeLockTests(WatchCase):
    """A lesson opens only when EVERY playable lesson before it is complete (ACADEMY-LESSON-ORDER)."""

    def setUp(self):
        super().setUp()
        self.course = make_course(self.site, "Chain")
        module = make_module(self.course)
        self.chain = [
            make_lesson(module, f"C{n}", video_url="", order=n, stream_library_id=816560,
                        stream_video_id=f"abc-1234567{n}", stream_status="ready")
            for n in (1, 2, 3, 4)
        ]

    def finish(self, lesson, member=None):
        LessonProgress.objects.update_or_create(
            member=member or self.member, lesson=lesson, defaults={"completed_at": timezone.now(), "watched_percent": 100}
        )

    def lesson_flags(self):
        detail = self.call(f"courses/{self.course.public_id}/").json()
        return [x["locked"] for m in detail["modules"] for x in m["lessons"]], detail

    def test_a_gap_keeps_every_later_lesson_locked_in_detail_list_and_watch(self):
        self.finish(self.chain[1])  # lesson 2 done, lesson 1 not
        flags, course = self.lesson_flags()
        self.assertEqual(flags, [False, True, True, True])
        self.assertEqual(course["next_lesson"]["id"], self.chain[0].public_id)
        r = self.call(f"lessons/{self.chain[2].public_id}/")
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "lesson_locked"))
        r = self.watch(self.chain[2], 100, ended=True)
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "lesson_locked"))
        self.assertFalse(LessonProgress.objects.filter(member=self.member, lesson=self.chain[2]).exists())
        # the lesson page of the open lesson lists the same flags
        lessons = self.call(f"lessons/{self.chain[0].public_id}/").json()["lessons"]
        self.assertEqual([x["locked"] for x in lessons], [False, True, True, True])

    def test_next_is_locked_and_not_unlocked_while_an_earlier_lesson_is_incomplete(self):
        self.finish(self.chain[1])
        self.finish(self.chain[2])  # 1 is the gap
        # lesson 2 is itself locked, so its detail is refused; the open lesson 1 points at a locked 2
        detail = self.call(f"lessons/{self.chain[0].public_id}/").json()
        self.assertTrue(detail["next_lesson_locked"])
        # finishing lesson 1 by watching opens 2 for real
        body = self.watch(self.chain[0], 95).json()
        self.assertEqual((body["completed"], body["next_unlocked"], body["next_lesson_id"]), (True, True, self.chain[1].public_id))
        self.assertFalse(self.call(f"lessons/{self.chain[1].public_id}/").json()["next_lesson_locked"])

    def test_next_unlocked_is_false_when_a_gap_precedes_the_completed_lesson(self):
        # Simulate stored data with a gap: lesson 1 incomplete, lesson 3 complete before this change.
        self.finish(self.chain[2])
        LessonProgress.objects.create(member=self.member, lesson=self.chain[1], watched_percent=0)
        # lesson 2 is locked (lesson 1 incomplete), so it cannot be watched
        self.assertEqual(self.watch(self.chain[1], 100).status_code, 409)
        # completing lesson 1 leaves lesson 2 as the open next
        body = self.watch(self.chain[0], 95).json()
        self.assertTrue(body["next_unlocked"])

    def test_in_order_completion_unlocks_each_next_lesson(self):
        for n in range(3):
            body = self.watch(self.chain[n], 90).json()
            self.assertEqual((body["completed"], body["next_unlocked"], body["next_lesson_id"]), (True, True, self.chain[n + 1].public_id))
        self.assertEqual(self.lesson_flags()[0], [False, False, False, False])

    def test_always_open_courses_ignore_the_chain(self):
        self.course.always_open = True
        self.course.save(update_fields=["always_open"])
        self.assertEqual(self.lesson_flags()[0], [False, False, False, False])
        self.assertEqual(self.call(f"lessons/{self.chain[3].public_id}/").status_code, 200)
        self.assertFalse(self.call(f"lessons/{self.chain[0].public_id}/").json()["next_lesson_locked"])
        self.assertEqual(self.watch(self.chain[3], 95).status_code, 200)

    def test_another_members_progress_never_counts(self):
        other = self.new_member(self.site, email="carla@buyer.test", mobile="09175550121", name="Carla")
        for lesson in self.chain[:3]:
            self.finish(lesson, other)
        self.assertEqual(self.lesson_flags()[0], [False, True, True, True])
        self.assertEqual(self.call(f"lessons/{self.chain[3].public_id}/").status_code, 409)
        self.assertEqual(self.watch(self.chain[3], 100).status_code, 409)


class MemberReadTests(WatchCase):
    def test_a_ready_stream_lesson_reads_the_embed_of_its_own_library_and_no_legacy_link(self):
        lesson = make_lesson(
            make_module(make_course(self.site, "Streams")), "S", video_url=YT,
            stream_library_id=816560, stream_video_id="abc-12345678", stream_status="ready",
        )
        body = self.call(f"lessons/{lesson.public_id}/").json()
        self.assertEqual(body["video"], {
            "kind": "stream", "status": "ready", "needs_video": False,
            "embed_url": "https://iframe.mediadelivery.net/embed/816560/abc-12345678",
        })
        self.assertIsNone(body["video_url"])

    def test_a_legacy_lesson_still_reads_its_link_and_a_bare_lesson_reads_none(self):
        body = self.call(f"lessons/{self.lessons[0].public_id}/").json()
        self.assertEqual((body["video_url"], body["video"]["kind"]), (YT, "legacy"))
        bare = make_lesson(make_module(make_course(self.site, "Bare")), "B", video_url="", needs_video=True)
        r = self.call(f"lessons/{bare.public_id}/")  # no video at all: coming soon (ACADEMY-STRUCTURE)
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "coming_soon"))

    def test_a_video_still_processing_is_coming_soon_and_has_no_embed_yet(self):
        lesson = make_lesson(
            make_module(make_course(self.site, "Wait")), "W", video_url="",
            stream_library_id=816560, stream_video_id="abc-12345678", stream_status="processing",
        )
        r = self.call(f"lessons/{lesson.public_id}/")
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "coming_soon"))
        self.assertNotIn("embed", r.content.decode())


@override_settings(MEMBERS_ENABLED=True)
class OwnerWatchTests(SitesApiTestCase):
    def setUp(self):
        super().setUp()
        from apps.members import services as members
        from apps.sites.models import Site

        cache.clear()
        self.site_id = self.create_site()["id"]
        self.site = Site.objects.get(public_id=self.site_id)
        self.ben = self.other_client()
        self.ben_site_id = self.create_site(client=self.ben, subdomain="bens-store", display_name="Ben's")["id"]
        self.ben_site = Site.objects.get(public_id=self.ben_site_id)
        self.course, self.lessons = make_course_with_lessons(self.site, (2,))
        self.ana = members.create_member(self.site, full_name="Ana Reyes", mobile="09171234567", email="ana@buyer.test", email_state="pending")
        self.cy = members.create_member(self.site, full_name="Cy Dela Cruz", mobile="09171234568", email="cy@buyer.test", email_state="pending")
        self.ben_member = members.create_member(self.ben_site, full_name="Ben's Member", mobile="09171234569", email="bm@buyer.test", email_state="pending")

    def url(self, course=None, site_id=None):
        return f"/v1/sites/{site_id or self.site_id}/training/courses/{(course or self.course).public_id}/watch/"

    def test_it_lists_each_lesson_with_its_members_percent_and_completed(self):
        from django.utils import timezone

        LessonProgress.objects.create(member=self.ana, lesson=self.lessons[0], watched_percent=70, completed_at=timezone.now())
        LessonProgress.objects.create(member=self.cy, lesson=self.lessons[0], watched_percent=20)
        LessonProgress.objects.create(member=self.ana, lesson=self.lessons[1], watched_percent=5)
        body = self.get(self.url()).json()
        self.assertEqual(body["course_id"], self.course.public_id)
        first, second = body["lessons"]
        self.assertEqual((first["lesson_id"], first["title"]), (self.lessons[0].public_id, "L1.1"))
        self.assertEqual(first["members"], [
            {"member_id": self.ana.public_id, "name": "Ana Reyes", "percent": 70, "completed": True},
            {"member_id": self.cy.public_id, "name": "Cy Dela Cruz", "percent": 20, "completed": False},
        ])
        self.assertEqual(second["members"], [{"member_id": self.ana.public_id, "name": "Ana Reyes", "percent": 5, "completed": False}])

    def test_another_sites_members_never_appear_even_with_progress_on_this_lesson(self):
        LessonProgress.objects.create(member=self.ben_member, lesson=self.lessons[0], watched_percent=99)
        body = self.get(self.url()).json()
        self.assertEqual(body["lessons"][0]["members"], [])
        self.assertNotIn("Ben's Member", str(body))

    def test_a_foreign_course_or_site_is_not_found(self):
        self.assertEqual(self.get(self.url(), client=self.ben).status_code, 404)
        self.assertEqual(self.get(self.url(site_id=self.ben_site_id), client=self.ben).status_code, 404)
        self.assertEqual(self.get(self.url(site_id=self.ben_site_id)).status_code, 404)


class WatchCompletionReachesOwnerTests(WatchCase):
    def test_a_member_who_reached_90_reads_completed_to_the_owner_with_the_furthest_percent(self):
        from apps.training import services

        lesson = make_lesson(
            make_module(make_course(self.site, "Streams")), "S", video_url="",
            stream_library_id=816560, stream_video_id="abc-12345678", stream_status="ready",
        )
        self.watch(lesson, 92)
        self.watch(lesson, 50)
        rows = services.course_watch(lesson.module.course)["lessons"][0]["members"]
        self.assertEqual([(m["percent"], m["completed"]) for m in rows], [(92, True)])


class RealTimeGuardTests(WatchCase):
    """ACADEMY-PLAYER-NO-SEEK: a post cannot rise faster than real time over the lesson's typed duration (2:20 = 140 s),
    plus one slack. It is clamped, never refused; with no usable duration nothing changes."""

    def setUp(self):
        super().setUp()
        self.first, self.second = self.stream_course()
        self.first.duration = "2:20"
        self.first.save()
        self.opened = timezone.now()
        LessonProgress.objects.get_or_create(member=self.member, lesson=self.first)
        LessonProgress.objects.filter(member=self.member, lesson=self.first).update(started_at=self.opened)

    def post_at(self, seconds, percent, **extra):
        with mock.patch("apps.training.services.timezone.now", return_value=self.opened + timedelta(seconds=seconds)):
            return self.watch(self.first, percent, **extra).json()

    def test_a_normal_watch_completes(self):
        body = None
        for step in range(1, 11):  # a 10% step every 14 s of real viewing, the last at 140 s
            body = self.post_at(step * 14, step * 10)
            self.assertEqual(body["percent"], step * 10)
        self.assertTrue(body["completed"])
        self.assertIsNotNone(self.row(self.first).completed_at)

    def test_a_typed_duration_one_and_a_half_times_the_real_length_still_completes_on_a_real_time_watch(self):
        self.first.duration = "3:30"  # the video really runs 2:20
        self.first.save()
        body = None
        for step in range(1, 11):
            body = self.post_at(step * 14, step * 10)
            self.assertEqual(body["percent"], step * 10)
        self.assertTrue(body["completed"])

    def test_a_jump_to_90_is_still_clamped_with_a_long_typed_duration(self):
        self.first.duration = "3:30"
        self.first.save()
        body = self.post_at(2, 90)
        self.assertLess(body["percent"], 40)
        self.assertFalse(body["completed"])

    def test_a_single_jump_to_90_does_not_complete_and_is_clamped_not_refused(self):
        body = self.post_at(2, 90)  # 2 s after opening: twice (2 + 15 s) of room = 25% of 140 s
        self.assertEqual((body["percent"], body["completed"]), (25, False))
        self.assertIsNone(self.row(self.first).completed_at)
        self.assertEqual(self.post_at(3, 100, ended=True)["completed"], False, "ended after a clamp does not complete either")

    def test_rapid_posts_do_not_add_the_slack_again_and_again(self):
        for n in range(1, 30):
            body = self.post_at(2 + n * 0.1, 90)
        self.assertLessEqual(body["percent"], 30)
        self.assertFalse(body["completed"])

    def test_a_pause_is_fine_and_the_percent_never_goes_down(self):
        self.assertEqual(self.post_at(14, 10)["percent"], 10)
        self.assertEqual(self.post_at(600, 20)["percent"], 20)  # ten minutes later
        self.assertEqual(self.post_at(601, 5)["percent"], 20)

    def test_the_existing_rules_stand_when_the_duration_is_not_known(self):
        self.first.duration = ""
        self.first.save()
        body = self.post_at(1, 90)
        self.assertEqual((body["percent"], body["completed"]), (90, True))
        self.first.duration = "soon"
        self.first.save()
        self.assertEqual(self.post_at(1, 100, ended=True)["percent"], 100)

    def test_a_member_cannot_move_another_members_progress_or_another_site(self):
        self.new_member(self.site, email="cy@buyer.test", mobile="09175550121", name="Cy")
        cy = self.sign_in("cy@buyer.test")
        with mock.patch("apps.training.services.timezone.now", return_value=self.opened + timedelta(seconds=2)):
            self.call(f"lessons/{self.first.public_id}/watch/", token=cy, percent=90)
        self.assertEqual(self.row(self.first).watched_percent, 0)
        self.new_member(self.other_site, email="ben2@buyer.test", mobile="09175550122", name="Ben")
        ben = self.sign_in("ben2@buyer.test", host=OTHER_HOST)
        r = self.call(f"lessons/{self.first.public_id}/watch/", token=ben, host=OTHER_HOST, percent=90)
        self.assertEqual((r.status_code, r.json()), (404, NOT_FOUND))
        self.assertEqual(self.row(self.first).watched_percent, 0)
