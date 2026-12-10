"""J&T's own province / city / barangay names for the bulk order file (ClickUp z8uq9mrxxn, JNT-AREA-NAMES).

J&T rejects names it does not know ("Inbox Province Not Found", "The Destination City Was Not Found"), and it spells
them its own way: hyphenated provinces (METRO-MANILA, DAVAO-DEL-NORTE), ambiguous cities prefixed with the province
(DAVAO-DEL-NORTE-CARMEN) or suffixed (BATANGAS-CITY, ANTIPOLO-CITY), plain barangays. The only source is the
"Addressing guide" sheet of our own template (data/jnt-bulk-template.xls); it is read once and cached, no copy exists.

`resolve(province, city, barangay)` takes the names as our address picker stores them and answers J&T's exact names,
plus a reason for every field it could not match (that field is then returned unchanged, as the owner typed it).
"""
import re
from functools import lru_cache
from pathlib import Path

import xlrd

TEMPLATE = Path(__file__).resolve().parent / "data" / "jnt-bulk-template.xls"
SHEET = "Addressing guide"

# Reasons (also shown to the owner by the export check).
PROVINCE_NOT_FOUND = "province_not_found"
CITY_NOT_FOUND = "city_not_found"
BARANGAY_NOT_FOUND = "barangay_not_found"

# Reviewed leftovers only, folded (see `fold`). Each entry says why it exists.
# Our picker's province name (or a form an older address may still carry) -> J&T's province.
PROVINCE_ALIASES = {
    # J&T has one province, METRO MANILA, for the whole National Capital Region.
    "NCR": "METRO MANILA",
    "NATIONAL CAPITAL REGION": "METRO MANILA",
    "NCR NATIONAL CAPITAL REGION": "METRO MANILA",
}
# (folded J&T province, folded picker city) -> folded J&T city. Filled only from the coverage run's leftovers.
CITY_ALIASES = {}


def fold(value):
    """Uppercase, every run of non-alphanumerics (hyphens, spaces, dots, brackets) folded to one space."""
    return " ".join(re.sub(r"[^A-Z0-9]+", " ", str(value or "").upper().replace("Ñ", "N")).split())


def _city_variants(key):
    """The folded forms a city name can take: as is, 'CITY OF X' -> X, 'X CITY' -> X."""
    out = [key]
    if key.startswith("CITY OF "):
        out.append(key[8:])
    if key.endswith(" CITY"):
        out.append(key[:-5])
    return [v for v in dict.fromkeys(out) if v]


def _city_keys(city, pkey):
    """Folded keys of a J&T city, strongest first: the whole name, then without its province prefix, then the
    CITY OF / CITY forms. 'BATANGAS-CITY' in BATANGAS keeps 'BATANGAS CITY' and 'BATANGAS'; the bare 'CITY' left by
    stripping the prefix is never a key."""
    full = fold(city)
    keys = [full]
    if full.startswith(pkey + " ") and full[len(pkey) + 1:] not in ("", "CITY"):
        keys.append(full[len(pkey) + 1:])
    for k in list(keys):
        keys.extend(_city_variants(k)[1:])
    return list(dict.fromkeys(keys))


@lru_cache(maxsize=1)
def _index():
    """{folded province: (J&T province, {J&T city: (folded keys, {folded barangay: J&T barangay})})}."""
    sheet = xlrd.open_workbook(TEMPLATE).sheet_by_name(SHEET)
    raw = {}
    for r in range(1, sheet.nrows):
        prov, city, brgy = (str(v).strip() for v in sheet.row_values(r)[:3])
        if not (prov and city and brgy) or not any(ch.isalpha() for ch in prov):  # the sheet's one junk province "42"
            continue
        raw.setdefault(fold(prov), (prov, {}))[1].setdefault(city, {})[fold(brgy)] = brgy
    return {
        pkey: (prov, {c: (_city_keys(c, pkey), b) for c, b in cities.items()})
        for pkey, (prov, cities) in raw.items()
    }


def province_entry(name):
    pkey = fold(name)
    return _index().get(fold(PROVINCE_ALIASES.get(pkey, pkey)))


def _city_candidates(cities, pkey, city):
    """J&T cities matching our city name, best match first."""
    ckey = fold(city)
    variants = _city_variants(fold(CITY_ALIASES.get((pkey, ckey), ckey)))
    scored = []
    for jcity, (keys, _b) in cities.items():
        hits = [(keys.index(v), vi) for vi, v in enumerate(variants) if v in keys]
        if hits:
            scored.append((min(hits), jcity))
    return [c for _s, c in sorted(scored)]


def resolve(province, city, barangay):
    """-> ((province, city, barangay), [reason]).

    Matched: the three names are ONE row of the Addressing guide sheet, character for character (normalising only
    finds the row; it is never written). Not matched, for any field (province, city, or a barangay not in the matched
    city): the owner's own three names come back unchanged with the first reason, so the owner sees and fixes the
    address. A matched province is never mixed with an unmatched city. Where two J&T cities fit, the one holding the
    barangay wins."""
    original = (province, city, barangay)
    entry = province_entry(province)
    if entry is None:
        return original, [PROVINCE_NOT_FOUND]
    jprov, cities = entry
    candidates = _city_candidates(cities, fold(jprov), city)
    if not candidates:
        return original, [CITY_NOT_FOUND]
    bkey = fold(barangay)
    chosen = next((c for c in candidates if bkey in cities[c][1]), None)
    if chosen is None:
        return original, [BARANGAY_NOT_FOUND]
    return (jprov, chosen, cities[chosen][1][bkey]), []


def sheet_triples():
    """Every (province, city, barangay) row of the Addressing guide, as written in the sheet."""
    return {(prov, city, b) for _k, (prov, cities) in _index().items() for city, (_ck, brgys) in cities.items()
            for b in brgys.values()}
