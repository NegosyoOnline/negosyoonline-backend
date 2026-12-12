"""LOCAL ONLY: make Ready-to-ship orders in a local dev database, one with an address J&T recognises and three whose
province, city or barangay J&T will not recognise, so the J&T area notice on the owner's Orders page can be looked at
(ClickUp z8uq9mrxxn).

    manage.py pack_seed_jnt_area_check --site SITE_PUBLIC_ID [--broad [--picker-data DIR]]

Buyer names start with "Test J&T". With --broad it also makes one order per province of the J&T sheet plus the tricky
spellings (dashed cities, (POB.), Ñ, numbered barangays, punctuation, Metro Manila, one barangay name in several
cities), all written the way OUR address picker stores them (the picker's own provinces.json / city-mun.json /
barangays.json in the frontend repo, apps/storefronts/public/assets/sante/data), for one J&T test upload. Every run
adds new orders (duplicates are fine; receiver mobiles keep counting up). Refuses unless DEBUG is on and
APP_ENVIRONMENT is empty or "local"; it never calls anything outside the local database."""
import collections
import json
import re
import secrets
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.members.models import Member
from apps.pack import constants as C, jnt_areas
from apps.pack.management.commands.pack_seed_payment_problems import _next_number, local_only
from apps.pack.models import PackOrder, SanteRegistration
from apps.sites.models import Site

# (label, province, city, barangay): the first is the exact row J&T once rejected, now matched; the other three are
# deliberate fakes J&T cannot know.
CASES = (
    ("known row", "RIZAL", "ANTIPOLO CITY", "DELA PAZ (POB.)"),
    ("FAKE province", "Narnia", "Cair Paravel", "Lantern Waste"),
    ("FAKE city", "RIZAL", "Atlantis", "DELA PAZ (POB.)"),
    ("FAKE barangay", "RIZAL", "ANTIPOLO CITY", "Nowhere Barangay"),
)

PICKER_DATA_SUBPATH = Path("negosyoonline-frontend/apps/storefronts/public/assets/sante/data")
PER_TRICKY = 4  # orders per tricky-spelling category (dashed, POB, Ñ, numbered, punctuation, same-name)


def find_picker_data():
    for parent in Path(__file__).resolve().parents:
        if (parent / PICKER_DATA_SUBPATH / "provinces.json").is_file():
            return parent / PICKER_DATA_SUBPATH
    raise CommandError("Picker data not found; pass --picker-data DIR (the frontend's sante/data folder).")


def load_picker(directory):
    directory = Path(directory)
    try:
        provinces, cities, brgys = (json.loads((directory / f).read_text(encoding="utf-8"))
                                    for f in ("provinces.json", "city-mun.json", "barangays.json"))
    except OSError as exc:
        raise CommandError(f"Cannot read picker data in {directory}: {exc}")
    by_prov = collections.defaultdict(list)
    for c in cities:
        by_prov[c["prov_code"]].append(c)
    by_mun = collections.defaultdict(list)
    for b in brgys:
        by_mun[b["mun_code"]].append(b["name"])
    # Every (province, city, barangay) as the picker stores it: its `name` fields, in file order.
    return [(p["name"], c["name"], b) for p in provinces for c in by_prov[p["prov_code"]] for b in by_mun[c["mun_code"]]]


def broad_cases(directory):
    """[(label, province, city, barangay)]: one per province, then the tricky spellings (the labelled fakes are CASES)."""
    triples = load_picker(directory)
    out, seen = [], set()

    def add(label, triple):
        if triple not in seen:
            seen.add(triple)
            out.append((label, *triple))

    def add_some(label, pool, count=PER_TRICKY):
        """Spread over the pool so the picks differ in province."""
        pool = list(dict.fromkeys(pool))
        step = max(len(pool) // count, 1)
        for t in pool[::step][:count]:
            add(label, t)

    first_of = {}
    for t in triples:
        first_of.setdefault(t[0], t)
    for t in first_of.values():
        add("province", t)
    # Metro Manila: one barangay of every city and municipality the picker has there.
    ncr = {}
    for t in triples:
        if jnt_areas.fold(t[0]) in ("METRO MANILA", "NCR"):
            ncr.setdefault(t[1], t)
    for t in ncr.values():
        add("NCR", t)
    add_some("dashed city", [t for t in triples if jnt_areas.resolve(*t)[0][1].endswith("-CITY")])
    add_some("(POB.) barangay", [t for t in triples if "(POB.)" in t[2]])
    add_some("Ñ city", [t for t in triples if "Ñ" in t[1].upper()])
    add_some("Ñ barangay", [t for t in triples if "Ñ" in t[2].upper()])
    numbered = [t for t in triples if re.fullmatch(r"BARANGAY \d+", t[2])]
    for t in numbered:
        if t[2] == "BARANGAY 287":
            add("numbered barangay", t)
    add_some("numbered barangay", numbered)
    add_some("apostrophe", [t for t in triples if "'" in t[2] or "'" in t[1]])
    add_some("period", [t for t in triples if "." in t[2].replace("(POB.)", "") or "." in t[1]])
    # one barangay name in several cities: the three most common names, two cities each
    names = collections.defaultdict(list)
    for t in triples:
        names[t[2]].append(t)
    for name in sorted(names, key=lambda n: (-len({(t[0], t[1]) for t in names[n]}), n))[:3]:
        per_city = {(t[0], t[1]): t for t in names[name]}
        for t in list(per_city.values())[:2]:
            add("same barangay name", t)
    return out


class Command(BaseCommand):
    help = "LOCAL ONLY: seed Ready-to-ship orders with matched and unmatched J&T addresses."

    def add_arguments(self, parser):
        parser.add_argument("--site", required=True, help="the Santé site's public id (site_...)")
        parser.add_argument("--broad", action="store_true", help="also seed every province and the tricky spellings")
        parser.add_argument("--picker-data", help="folder holding the picker's provinces/city-mun/barangays .json")

    def handle(self, *args, site, broad=False, picker_data=None, **options):
        local_only()
        site = Site.objects.filter(public_id=site, deleted_at__isnull=True).first()
        if site is None:
            raise CommandError("No such site.")
        cases = list(CASES)
        if broad:
            cases += broad_cases(picker_data or find_picker_data())
        start = PackOrder.objects.filter(site=site, buyer_name__startswith="Test J&T").count()
        now = timezone.now()
        categories, reasons, matched = collections.Counter(), collections.Counter(), 0
        for index, (label, province, city, barangay) in enumerate(cases):
            number = _next_number(site)
            receiver_mobile = f"0917000{(start + index) % 10000:04d}"
            _names, why = jnt_areas.resolve(province, city, barangay)
            categories[label] += 1
            reasons[why[0] if why else "matched"] += 1
            matched += not why
            stamp = f"{secrets.randbelow(10**8):08d}"
            member = Member.objects.create(
                site=site, full_name=f"Test J&T {label}"[:120], mobile=f"+6395{stamp}", email=f"jnt-{stamp}@buyer.test",
                mobile_state="verified", email_state="verified",
            )
            order = PackOrder.objects.create(
                site=site, member=member, order_number=number, price_centavos=C.PRICE_CENTAVOS, buyer_name=f"Test J&T {label}"[:120],
                idempotency_key=f"seed-jnt-{number}-{secrets.token_hex(3)}", payment_status=C.VERIFIED,
                paid_at=now, verified_at=now, benefits_active_at=now,
                delivery_address={
                    "receiver_name": f"Test J&T {label}", "receiver_mobile": receiver_mobile, "line": "1 Test St",
                    "landmark": "Gate", "province": province, "city": city, "barangay": barangay,
                },
            )
            # Ready to ship needs the member registered (Coach Ed, 2026-12-12), so the seeded orders are too.
            SanteRegistration.objects.create(site=site, member=member, pack_order=order, status="registered")
            self.stdout.write(f"{label}: {order.order_number} ({order.public_id})")
        self.stdout.write(f"Orders created: {len(cases)}; fully matched by the resolver: {matched}; unmatched: "
                          f"{len(cases) - matched} ({', '.join(f'{r} {n}' for r, n in sorted(reasons.items()) if r != 'matched')})")
        self.stdout.write("By category: " + ", ".join(f"{k} {v}" for k, v in categories.items()))
