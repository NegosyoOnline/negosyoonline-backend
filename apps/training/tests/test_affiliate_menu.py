"""AFFILIATE-MENU (Coach Ed, 2026-12-20): an affiliate reads Product Information and the Academy, and records
their own Academy progress; everything else stays refused. Fake data only."""
from django.test import override_settings

from apps.education.models import ProductArticle
from apps.education.tests.test_pic import PicBase
from apps.catalog.tests.base import make_product
from apps.members.types import AFFILIATE
from apps.training.models import LessonProgress
from apps.training.tests.base import make_course_with_lessons


class AffiliateMenuTests(PicBase):
    def setUp(self):
        super().setUp()
        self.member.membership_type = AFFILIATE
        self.member.save(update_fields=["membership_type"])
        self.family_row = self.family(self.category())
        self.variant(self.family_row)
        product = make_product(code="FX-A", name="Fixture A")
        ProductArticle.objects.create(title="Article", product=product, site=self.site, status="published")
        self.course, self.lessons = make_course_with_lessons(self.site, (2, 1))

    def test_products_reads_are_open(self):
        catalog = self.post("pic/catalog/", token=self.token)
        self.assertEqual(catalog.status_code, 200, catalog.content)
        self.assertEqual(catalog.json()["total"], 1)
        self.assertEqual(self.detail().status_code, 200)
        self.assertEqual(self.post("pic/products/canister/research/", token=self.token).status_code, 200)
        articles = self.post("product-articles/", token=self.token)
        self.assertEqual(articles.status_code, 200, articles.content)
        self.assertEqual(len(articles.json()["articles"]), 1)
        article_id = articles.json()["articles"][0]["id"]
        self.assertEqual(self.post(f"product-articles/{article_id}/", token=self.token).status_code, 200)

    def test_academy_reads_and_progress_are_open(self):
        courses = self.post("training/courses/", token=self.token)
        self.assertEqual(courses.status_code, 200, courses.content)
        self.assertEqual([c["id"] for c in courses.json()["courses"]], [self.course.public_id])
        detail = self.post(f"training/courses/{self.course.public_id}/", token=self.token)
        self.assertEqual(detail.status_code, 200, detail.content)
        first = self.lessons[0]
        lesson = self.post(f"training/lessons/{first.public_id}/", token=self.token)
        self.assertEqual(lesson.status_code, 200, lesson.content)
        watch = self.post(f"training/lessons/{first.public_id}/watch/", token=self.token, percent=30)
        self.assertEqual(watch.status_code, 200, watch.content)
        self.assertEqual(watch.json()["percent"], 30)
        row = LessonProgress.objects.get(lesson=first)
        self.assertEqual(row.member_id, self.member.pk)
        self.assertEqual(self.post("training/live/", token=self.token).status_code, 200)

    def test_the_manual_complete_route_still_answers_its_own_403(self):
        r = self.post(f"training/lessons/{self.lessons[0].public_id}/complete/", token=self.token)
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (403, "complete_by_watching"))

    def test_the_distributor_module_stays_refused(self):
        for module in ("marketing", "research"):
            r = self.post(f"pic/products/canister/distributor/{module}/", token=self.token)
            self.assertEqual(r.status_code, 403, r.content)

    @override_settings(PACK_ENABLED=True)
    def test_the_rest_stays_refused(self):
        for path in ("partnership/", "media/", "sales/"):
            r = self.post(path, token=self.token)
            self.assertEqual((r.status_code, r.json()["error"]["code"]), (403, "affiliate_not_allowed"), path)
