"""Create the TWC Academy structure (ACADEMY-STRUCTURE, Coach Ed, 16 Dec 2026): 3 courses, 11 modules,
one lesson per module, titles only. No lesson content is written; every module shows "Coming soon"
until a video is attached through Command Center > Training.

    manage.py training_seed_academy --site <public_id>            # dry run: prints the plan, changes nothing
    manage.py training_seed_academy --site <public_id> --apply    # writes, in one transaction

Idempotent. A course is matched by its exact title among the site's non-archived courses, a module by
its exact title in the course, a lesson by its exact title in the module. What exists is reused and
never edited or deleted (an existing course keeps its own active flag and description). New courses
are created active, with an empty description, ordered after the existing courses, through the same
service functions the owner API uses. New modules and lessons are active with an empty description.

"TWC & Sante Tech Walkthroughs" (how-to videos) is created with always_open True. An existing row is never
edited, except by the explicit --open-walkthroughs flag, which only sets always_open=True on a non-archived
course of that exact title (dry run by default too):

    manage.py training_seed_academy --site <public_id> --open-walkthroughs --apply
"""
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.sites.models import Site
from apps.training import services
from apps.training.models import Course, Lesson, Module

ACADEMY = [
    ("TWC Business Mastery", [
        "Welcome to TWC", "Digital Duplication Blueprint", "Organic Marketing", "Sales Techniques",
        "Team Onboarding & Leadership",
    ]),
    ("Meta Marketing Mastery", [
        "Page Setup", "Messenger Chatbot Setup", "Facebook Ads Setup", "Ad Tracking & Optimization",
    ]),
    ("TWC & Sante Tech Walkthroughs", ["TWC Dashboard Navigation", "Sante Dashboard & Order Tracking"]),
]


WALKTHROUGHS = "TWC & Sante Tech Walkthroughs"


def seed(site, apply, open_walkthroughs=False):
    """Walk ACADEMY for the site. With apply=False nothing is written (a reused row is looked up, a new
    one is only counted). Returns [{course, course_id, created, modules: [(title, created, lesson_created)]}]."""
    plan = []
    for course_title, module_titles in ACADEMY:
        course = Course.objects.filter(site=site, title=course_title, archived_at__isnull=True).order_by("pk").first()
        course_created = course is None
        if course_created and apply:
            course = services.create_course(site, {
                "title": course_title, "description": "", "active": True,
                "always_open": course_title == WALKTHROUGHS,
            })
        opened = False
        if open_walkthroughs and course_title == WALKTHROUGHS and course is not None and not course_created:
            opened = not course.always_open
            if opened and apply:
                services.update_course(site, course.public_id, {"always_open": True})
        entry = {"course": course_title, "course_id": course.public_id if course else None,
                 "created": course_created, "modules": [], "opened": opened}
        for module_title in module_titles:
            module = (
                Module.objects.filter(course=course, title=module_title).order_by("pk").first() if course else None
            )
            module_created = module is None
            if module_created and apply:
                module = services.create_module(site, course.public_id, {"title": module_title, "active": True})
            lesson = Lesson.objects.filter(module=module, title=module_title).order_by("pk").first() if module else None
            lesson_created = lesson is None
            if lesson_created and apply:
                services.create_lesson(
                    site, module.public_id, {"title": module_title, "description": "", "active": True}
                )
            entry["modules"].append((module_title, module_created, lesson_created))
        plan.append(entry)
    return plan


class Command(BaseCommand):
    help = "Create the TWC Academy courses, modules and lessons (titles only). Dry run unless --apply."

    def add_arguments(self, parser):
        parser.add_argument("--site", required=True, help="The site's public id.")
        parser.add_argument("--open-walkthroughs", action="store_true", dest="open_walkthroughs",
                            help="Set always_open on the existing Tech Walkthroughs course (nothing else is edited).")
        parser.add_argument("--apply", action="store_true", help="Write the rows. Without it nothing changes.")

    def handle(self, *args, site, apply, open_walkthroughs=False, **options):
        row = Site.objects.filter(public_id=site.strip()).first()
        if row is None:
            raise CommandError("No such site.")
        with transaction.atomic():
            plan = seed(row, apply, open_walkthroughs)
        out = self.stdout.write
        out(f"{'APPLY' if apply else 'DRY RUN (nothing is written; add --apply)'} - site {row.public_id}")
        totals = {"courses": 0, "modules": 0, "lessons": 0}
        for entry in plan:
            modules_new = sum(1 for _, m, _ in entry["modules"] if m)
            lessons_new = sum(1 for _, _, x in entry["modules"] if x)
            totals["courses"] += entry["created"]
            totals["modules"] += modules_new
            totals["lessons"] += lessons_new
            verb = ("created" if apply else "would create") if entry["created"] else "reused"
            out(f"course {entry['course']!r}: {verb}"
                + (f" ({entry['course_id']})" if entry["course_id"] else "")
                + f"; modules new {modules_new}/{len(entry['modules'])}, lessons new {lessons_new}/{len(entry['modules'])}")
            if entry["opened"]:
                out(f"    {'set' if apply else 'would set'} always_open on {entry['course']!r}")
            for title, m, x in entry["modules"]:
                out(f"    module {title!r}: {'new' if m else 'reused'}; lesson: {'new' if x else 'reused'}")
        out(f"{'Created' if apply else 'Would create'}: {totals['courses']} course(s), "
            f"{totals['modules']} module(s), {totals['lessons']} lesson(s).")
