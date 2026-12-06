"""The bulk `distributor_import.load` gives the results of the one-row-at-a-time code it replaced (ClickUp z8uq9mq7wt).
`reference_load` is a copy of that old algorithm; mixed and randomized files are run through both on the same starting
rows and must give the same counts, refused lines and final rows."""
import random

from django.db import transaction
from django.utils import timezone

from apps.billing.tests.base import make_subscription
from apps.common.errors import ApiError
from apps.members import contacts, distributor_import as di, services
from apps.members.models import DISTRIBUTOR_TYPE, DistributorInvite
from apps.storefront.tests.base import SurfaceTestCase


def reference_load(site, rows, counts, lines):
    """The pre-bulk algorithm, verbatim: three queries per row."""
    def note(category, number):
        counts[category] += 1
        lines[category].append(number)

    seen = set()
    for number, row in rows:
        got, refused = di.clean(row)
        if refused:
            note(refused, number)
            continue
        username, mobile = got["username"], got["mobile"]
        if username.lower() in seen:
            note("duplicate_in_file", number)
            continue
        seen.add(username.lower())
        email = ""
        if row["email"]:
            try:
                email = contacts.clean_email(row["email"])
            except ApiError:
                note("invalid_email", number)
        invite = DistributorInvite.objects.select_for_update().filter(site=site, username__iexact=username).first()
        if invite is not None and invite.claimed_at is not None:
            note("already_claimed", number)
            continue
        clash = DistributorInvite.objects.filter(site=site, mobile=mobile)
        if invite is not None:
            clash = clash.exclude(pk=invite.pk)
        if clash.exists():
            note("mobile_used_by_another_invite", number)
            continue
        if invite is None:
            DistributorInvite.objects.create(
                site=site, username=username, mobile=mobile, full_name=got["full_name"], email=email, rank=got["rank"],
                membership_type=got["type"] or DISTRIBUTOR_TYPE, sponsor_username=got["sponsor"],
                diamond_username=got["diamond"])
            note("new", number)
            continue
        want = {"mobile": mobile, "full_name": got["full_name"] or invite.full_name, "email": email or invite.email,
                "rank": got["rank"] or invite.rank, "membership_type": got["type"] or invite.membership_type,
                "sponsor_username": got["sponsor"] or invite.sponsor_username,
                "diamond_username": got["diamond"] or invite.diamond_username}
        changed = [f for f, v in want.items() if getattr(invite, f) != v]
        if not changed:
            note("unchanged", number)
            continue
        for f in changed:
            setattr(invite, f, want[f])
        invite.save(update_fields=changed + ["updated_at"])
        note("updated", number)


def mob(n):
    return f"0917{n:07d}"


def pm(n):
    return "+63" + mob(n)[1:]


def line(username="", mobile="", name="", email="", kind="", rank="", sponsor="", diamond=""):
    return {"username": username, "mobile": mobile, "full_name": name, "email": email, "type": kind, "rank": rank,
            "sponsor": sponsor, "diamond": diamond}


FIELDS = ("username", "mobile", "full_name", "email", "rank", "membership_type", "sponsor_username",
          "diamond_username", "claimed_at")


def state(site):
    return sorted(DistributorInvite.objects.filter(site=site).values_list(*FIELDS), key=lambda r: r[0].lower())


class BulkLoadCase(SurfaceTestCase):
    def setUp(self):
        super().setUp()
        super().setUp()
        self.site = make_subscription().site
        self.other = make_subscription(email="ben@example.test", name="bens-store").site

    def seed(self, specs, site=None):
        for username, mobile, extra in specs:
            DistributorInvite.objects.create(site=site or self.site, username=username, mobile=mobile, **extra)

    def run_with(self, load, rows):
        counts, lines = di.new_tallies()
        sid = transaction.savepoint()
        try:
            with transaction.atomic():
                load(self.site, rows, counts, lines)
            return counts, lines, state(self.site)
        finally:
            transaction.savepoint_rollback(sid)

    def assert_same(self, rows):
        old = self.run_with(reference_load, rows)
        new = self.run_with(di.load, rows)
        counts, lines = dict(new[0]), {k: list(v) for k, v in new[1].items()}
        # the bulk load names a mobile taken by an earlier row of the same file duplicate_mobile (Q4); the old code
        # called both mobile_used_by_another_invite
        counts["mobile_used_by_another_invite"] += counts["duplicate_mobile"]
        lines["mobile_used_by_another_invite"] = sorted(lines["mobile_used_by_another_invite"] + lines["duplicate_mobile"])
        counts["duplicate_mobile"], lines["duplicate_mobile"] = 0, []
        self.assertEqual(counts, old[0])
        self.assertEqual(lines, old[1])
        self.assertEqual(new[2], old[2])
        return new

    def test_a_mixed_file_matches_the_old_code(self):
        self.seed([
            ("Same", pm(1), {"full_name": "Same One", "rank": "GOLD_ED"}),
            ("Moves", pm(2), {"full_name": "Mover"}),
            ("Keep", pm(3), {"full_name": "Keeper", "email": "k@example.test", "sponsor_username": "s1"}),
            ("Claimed", pm(4), {"claimed_at": timezone.now()}),
            ("Holder", pm(5), {}),
            ("Chain", pm(6), {}),
        ])
        self.seed([("Other", pm(1), {})], site=self.other)  # another site's identical mobile is no clash
        rows = [
            (1, line("same", mob(1), "Same One")),                       # unchanged
            (2, line("MOVES", mob(20), "")),                              # updated: mobile moves, blank name keeps
            (3, line("fresh", mob(2))),                                   # new: takes the mobile freed on line 2
            (4, line("Keep", mob(3), email="bad-email", sponsor="")),     # invalid_email + unchanged (blank keeps)
            (5, line("claimed", mob(30))),                                # already_claimed
            (6, line("Holder", mob(1))),                                  # mobile_used_by_another_invite (DB row)
            (7, line("Dup", mob(40))),                                    # new
            (8, line("dup", mob(41))),                                    # duplicate_in_file
            (9, line("Clash", mob(40))),                                  # clash with a row created in this file
            (10, line("Chain", mob(2))),                                  # clash with the new row from line 3
            (11, line("Moves2", mob(20))),                                # clash with a mobile moved to on line 2
            (12, line("", mob(50))),                                      # missing_username
            (13, line("badmob", "123")),                                  # invalid_mobile
            (14, line("rk", mob(51), rank="Nonsense")),                   # unknown_rank
            (15, line("ty", mob(52), kind="boss")),                       # unknown_type
            (16, line("x" * 81, mob(53))),                                # invalid_row
            (17, line("Holder", mob(5), "Holder Name", "H@Example.test", "member", "gold ed", "sp", "dia")),  # duplicate_in_file (line 6 already saw Holder)
            (18, line("Keep", mob(60))),                                  # duplicate_in_file of line 4
            (19, line("Chain", mob(6))),                                  # duplicate of line 10
            (20, line("late", mob(5))),                                   # clash with Holder (unchanged mobile)
        ]
        counts, lines, final = self.assert_same(rows)
        self.assertEqual((counts["new"], counts["updated"], counts["unchanged"]), (2, 1, 2))
        self.assertEqual(lines["duplicate_in_file"], [8, 17, 18, 19])
        self.assertEqual(counts["invalid_email"], 1)
        self.assertEqual(sorted(lines["mobile_used_by_another_invite"] + lines["duplicate_mobile"]), [6, 9, 10, 11, 20])
        by = {r[0]: r for r in final}
        self.assertEqual(by["fresh"][1], pm(2))
        self.assertEqual(by["Moves"][2], "Mover")

    def test_a_mobile_freed_in_the_file_is_seen_as_the_old_code_sees_it(self):
        self.seed([("a", pm(1), {}), ("b", pm(2), {}), ("c", pm(3), {})])
        rows = [
            (1, line("a", mob(9))),     # a: 1 -> 9
            (2, line("b", mob(1))),     # b: 2 -> 1 (freed by a)
            (3, line("c", mob(2))),     # c: 3 -> 2 (freed by b)
            (4, line("d", mob(3))),     # d new on 3 (freed by c)
            (5, line("e", mob(9))),     # clash with a
        ]
        counts, lines, _ = self.assert_same(rows)
        self.assertEqual((counts["new"], counts["updated"]), (1, 3))
        self.assertEqual(sorted(lines["mobile_used_by_another_invite"] + lines["duplicate_mobile"]), [5])

    def test_a_swap_is_refused_like_the_old_code(self):
        self.seed([("a", pm(1), {}), ("b", pm(2), {})])
        counts, lines, _ = self.assert_same([(1, line("a", mob(2))), (2, line("b", mob(1)))])
        self.assertEqual(lines["mobile_used_by_another_invite"], [1, 2])

    def test_randomized_files_match_the_old_code(self):
        rnd = random.Random(20261205)
        names = [f"U{n}" for n in range(14)]
        for trial in range(120):
            DistributorInvite.objects.filter(site=self.site).delete()
            pool = rnd.sample(range(1, 30), 20)
            for username in rnd.sample(names, rnd.randint(0, 9)):
                mobile = pm(pool.pop())
                DistributorInvite.objects.create(
                    site=self.site, username=username.lower() if rnd.random() < .5 else username, mobile=mobile,
                    full_name=rnd.choice(["", "Ann"]), email=rnd.choice(["", "a@example.test"]),
                    rank=rnd.choice([None, "GOLD_ED"]), sponsor_username=rnd.choice(["", "sp"]),
                    claimed_at=timezone.now() if rnd.random() < .12 else None)
            rows = []
            for number in range(1, rnd.randint(5, 40)):
                username = rnd.choice(names)
                username = rnd.choice([username, username.lower(), username.upper()])
                if rnd.random() < .04:
                    username = ""
                rows.append((number, line(
                    username, rnd.choice([mob(rnd.randint(1, 29)), mob(rnd.randint(1, 29)), mob(rnd.randint(1, 29)),
                                          "bad"]),
                    rnd.choice(["", "", "Bo"]), rnd.choice(["", "", "x@example.test", "nope"]),
                    rnd.choice(["", "", "member", "distributor", "zzz"]), rnd.choice(["", "", "gold ed", "zzz"]),
                    rnd.choice(["", "sp2"]), rnd.choice(["", "d2"]))))
            self.assert_same(rows)

    def test_a_rerun_of_the_same_file_changes_nothing(self):
        rows = [(n, line(f"u{n}", mob(n), f"Name {n}", f"u{n}@example.test", "", "gold ed")) for n in range(1, 60)]
        counts, lines = di.new_tallies()
        di.load(self.site, rows, counts, lines)
        self.assertEqual(counts["new"], 59)
        before = state(self.site)
        counts, lines = di.new_tallies()
        di.load(self.site, rows, counts, lines)
        self.assertEqual((counts["new"], counts["updated"], counts["unchanged"]), (0, 0, 59))
        self.assertEqual(state(self.site), before)
        self.assertEqual(DistributorInvite.objects.filter(site=self.site).count(), 59)

    def test_updated_at_moves_only_for_updated_rows(self):
        self.seed([("a", pm(1), {}), ("b", pm(2), {})])
        stamp = timezone.now() - timezone.timedelta(days=3)
        DistributorInvite.objects.filter(site=self.site).update(updated_at=stamp)
        counts, lines = di.new_tallies()
        di.load(self.site, [(1, line("a", mob(1), "New Name")), (2, line("b", mob(2)))], counts, lines)
        got = {i.username: i.updated_at for i in DistributorInvite.objects.filter(site=self.site)}
        self.assertGreater(got["a"], stamp)
        self.assertEqual(got["b"], stamp)

    def test_the_owner_import_answer_is_unchanged(self):
        text = "username,mobile\nA,09170000001\nB,09170000002\nA,09170000003\nC,09170000001\n"
        answer = services.import_distributors(self.site, text, None)
        self.assertEqual(answer["counts"], {"new": 2, "updated": 0, "unchanged": 0, "refused": 2})
        self.assertEqual([r["line"] for r in answer["refused"]], [4, 5])


class BulkTimingTests(SurfaceTestCase):
    """5000 rows (MAX_ROWS) in one owner upload: the storefront waits 10 s for the answer. Generous bound so a slow CI
    machine passes; the measured time is printed with `-v 2`."""

    def test_a_full_file_imports_fast_and_a_retry_changes_nothing(self):
        import time

        site = make_subscription().site
        text = "username,mobile,first_name,last_name,type,rank,sponsor_username,diamond_username\n" + "".join(
            f"dist{n:05d},{mob(n)},First{n},Last{n},distributor,gold ed,sponsor{n % 50},diamond{n % 7}\n"
            for n in range(1, di.MAX_ROWS + 1))
        start = time.perf_counter()
        first = services.import_distributors(site, text, None)
        took = time.perf_counter() - start
        self.assertEqual(first["counts"], {"new": 5000, "updated": 0, "unchanged": 0, "refused": 0})
        start = time.perf_counter()
        again = services.import_distributors(site, text, None)
        retry = time.perf_counter() - start
        self.assertEqual(again["counts"], {"new": 0, "updated": 0, "unchanged": 5000, "refused": 0})
        self.assertEqual(DistributorInvite.objects.filter(site=site).count(), 5000)
        print(f"\n5000-row import: first {took:.2f}s, retry {retry:.2f}s ({len(text)} bytes)")
        self.assertLess(took, 8)
        self.assertLess(retry, 8)
