"""The owner's card list (CSV). The whole file is refused for any bad row, naming row numbers only,
never a value. Only ID, PIN, Package and Status are read; nothing is kept between the preview and
the load, and the file itself is never stored."""
import csv
import io
import re

from django.db import transaction
from django.db.models import Max
from django.views.decorators.debug import sensitive_variables

from apps.activation_cards.models import FREE, USED, ActivationCard, ActivationCardEvent
from apps.common.errors import ApiError
from apps.payments import crypto
from apps.sites.models import Site

MAX_ROWS = 5000
MAX_CHARS = 1_500_000  # under Django's 2.5 MB request body limit; 5,000 rows fit with room
MAX_VALUE = 64
COLUMNS = ("id", "pin", "package", "status")
# How Excel writes a long number it has damaged: 1.23E+11, 1.23e11, 1E+05. The whole value only.
SCIENTIFIC = re.compile(r"[+-]?\d+(?:[.,]\d+)?[eE][+-]?\d+")
STATUS_WORDS = {"used": USED, "free": FREE, "unused": FREE, "available": FREE, "not used": FREE}


def _refuse(message, field="csv"):
    raise ApiError("invalid_file", "The card list could not be used.", status=422, fields={field: [message]})


def _rows_message(problem, numbers):
    shown = ", ".join(str(n) for n in numbers[:20])
    more = f" and {len(numbers) - 20} more" if len(numbers) > 20 else ""
    return f"{problem} (row {shown}{more})."


@sensitive_variables()
def _records(text):
    try:
        return list(csv.reader(io.StringIO(text.lstrip("\ufeff"), newline=""), strict=True))
    except csv.Error:
        pass
    _refuse("The file is not a readable CSV.")  # outside the handler: no parser error chained to it


@sensitive_variables()
def parse(text):
    """[(id, pin, package, status)] in file order, or ApiError. Row 1 is the header."""
    if len(text) > MAX_CHARS:
        _refuse("The file is too large.")
    records = _records(text)
    header = ["".join(h.split()).casefold() for h in records[0]] if records else []
    if any(header.count(name) != 1 for name in COLUMNS):
        _refuse("The first row needs one column each named ID, PIN, Package and Status.")
    at = [header.index(name) for name in COLUMNS]
    rows, bad, seen = [], {}, set()
    for number, record in enumerate(records[1:], start=2):
        if not any(value.strip() for value in record):
            continue
        card_id, pin, package, word = (record[i].strip() if i < len(record) else "" for i in at)
        status = STATUS_WORDS.get(" ".join(word.split()).casefold())
        problem = None
        if not all(value.isprintable() and len(value) <= MAX_VALUE for value in (card_id, pin, package)):
            problem = "A value is too long or has characters that are not allowed"
        elif not card_id:
            problem = "The ID is empty"
        elif SCIENTIFIC.fullmatch(card_id) or SCIENTIFIC.fullmatch(pin):
            problem = "Excel changed an ID or PIN into scientific notation; make those columns Text and save the file again"
        elif card_id in seen:
            problem = "The ID is repeated in the file"
        elif status is None:
            problem = "The Status must be Used or Unused"
        elif status == FREE and not pin:
            problem = "The PIN of an unused card is empty"
        seen.add(card_id)
        if problem:
            bad.setdefault(problem, []).append(number)
        else:
            rows.append((card_id, pin, package, status))
    if len(rows) + sum(len(n) for n in bad.values()) > MAX_ROWS:
        _refuse(f"The file has more than {MAX_ROWS:,} rows.")
    if bad:
        _refuse(" ".join(_rows_message(problem, numbers) for problem, numbers in bad.items()))
    if not rows:
        _refuse("The file has no cards.")
    return rows


@sensitive_variables()
def load(site, text, *, confirm, packages, actor):
    """Preview (`confirm` false, writes nothing) or load. An ID already loaded is skipped and counted,
    never changed. `added`, `free` and `used` count the rows of this file that are (or would be) new."""
    rows = parse(text)
    found = list(dict.fromkeys(row[2] for row in rows))
    if packages and not set(packages) <= set(found):
        _refuse("Choose from the packages in the file.", "packages")
    if confirm and len(found) > 1 and not packages:
        _refuse("Choose which packages to load.", "packages")
    if not crypto.key_ready():
        raise ApiError("not_set_up", "Activation cards are not set up on this server.", status=503)
    if packages:
        rows = [row for row in rows if row[2] in packages]
    with transaction.atomic():
        if confirm:  # one load per store at a time
            Site.objects.select_for_update(no_key=True).get(pk=site.pk)
        ids = [row[0] for row in rows]
        mine = ActivationCard.objects.filter(site=site)
        loaded = set(mine.filter(id_number__in=ids).values_list("id_number", flat=True))
        new = [row for row in rows if row[0] not in loaded]
        if confirm:
            _create(site, new, mine.aggregate(top=Max("list_order"))["top"] or 0, actor)
    used = sum(1 for row in new if row[3] == USED)
    return {
        "added": len(new), "already_loaded": len(rows) - len(new), "free": len(new) - used, "used": used,
        "packages": found, "loaded": confirm,
    }


@sensitive_variables()
def _create(site, rows, top, actor):
    cards = ActivationCard.objects.bulk_create(
        [
            ActivationCard(
                site=site, id_number=card_id, package=package, status=status, list_order=top + position,
                pin_encrypted=crypto.encrypt(pin) if status == FREE else "",  # a used card keeps no PIN
            )
            for position, (card_id, pin, package, status) in enumerate(rows, start=1)
        ],
        batch_size=500,
    )
    actor_type, actor_ref, actor_label = actor
    # Inserts only, many at once: the append-only queryset refuses bulk writes, so the base manager.
    ActivationCardEvent._base_manager.bulk_create(
        [
            ActivationCardEvent(
                site=site, card=card, change="loaded", actor_type=actor_type, actor_ref=actor_ref,
                actor_label=actor_label,
            )
            for card in cards
        ],
        batch_size=500,
    )
