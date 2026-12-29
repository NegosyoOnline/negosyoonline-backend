"""The organisation's own list: one line at a time, or a CSV file that is previewed and then
confirmed. A line gives nobody access."""
import csv
import hashlib
import io
import json

from django.db import transaction

from apps.common.errors import ApiError
from apps.fraternity import audit, directory, fields, gates, web
from apps.fraternity.locks import lock_admin
from apps.fraternity.models import FraternityRosterEntry
from apps.members import contacts

COLUMNS = ("first_name", "last_name", "batch", "email", "mobile")
MAX_LINES = 5000
MAX_BYTES = 2 * 1024 * 1024
SHOWN_LINES = 200
NEW, DUPLICATE, REFUSED = "new", "duplicate", "refused"
CHANGED = "The file or the roster changed since the preview. Preview it again."
LINKED = "This roster line belongs to a member and cannot be removed."


def entry_out(entry):
    return {
        "id": entry.public_id,
        "first_name": entry.first_name,
        "last_name": entry.last_name,
        "batch": entry.batch,
        "email": entry.email,
        "mobile": entry.mobile,
        "linked": entry.profile_id is not None,
    }


def entries(gate, *, q="", batch=None, linked=None, page=1):
    rows = directory.search_name(FraternityRosterEntry.objects.filter(site=gate.site), q)
    if batch is not None:
        rows = rows.filter(batch=fields.batch(batch))
    if linked is not None:
        rows = rows.filter(profile__isnull=not linked)
    return web.page(rows, page, entry_out)


def _clean(key, value):
    """One field of a roster line. Contacts may be blank."""
    if key in fields.NAME_LIMITS:
        return fields.name(key, value)
    if key == "batch":
        return fields.batch(value)
    if not (value or "").strip():
        return ""
    if key == "email":
        value = contacts.clean_email(value)
        if len(value) > 254:
            raise web.invalid("email", contacts.EMAIL_ERROR)
        return value
    return contacts.clean_mobile(value, international=True)


@transaction.atomic
def save(gate, public_id, data):
    lock_admin(gate)
    if public_id:
        entry = gates.row(FraternityRosterEntry, gate.site, public_id, lock=True)
    else:
        entry = FraternityRosterEntry(site=gate.site)
        data = {"first_name": "", "last_name": "", "batch": None, **data}
    cleaned = {key: _clean(key, value) for key, value in data.items()}
    changed = sorted(key for key, value in cleaned.items() if value != getattr(entry, key))
    for key in ("email", "mobile"):
        value = cleaned.get(key)
        if value and FraternityRosterEntry.objects.filter(site=gate.site, **{key: value}).exclude(pk=entry.pk).exists():
            message = f"Another roster line has this {'email address' if key == 'email' else 'mobile number'}."
            raise ApiError("roster_duplicate", message, status=409, fields={key: [message]})
    for key, value in cleaned.items():
        setattr(entry, key, value)
    if not public_id or changed:
        entry.save()
        audit.note(gate.site, gate.profile, "roster_updated" if public_id else "roster_added", entry.public_id,
                   fields=changed)
    return entry_out(entry)


@transaction.atomic
def remove(gate, public_id):
    lock_admin(gate)
    entry = gates.row(FraternityRosterEntry, gate.site, public_id, lock=True)
    if entry.profile_id is not None:
        raise ApiError("roster_linked", LINKED, status=409)
    audit.note(gate.site, gate.profile, "roster_removed", entry.public_id)
    entry.delete()


# -- the CSV file ------------------------------------------------------------------------------


def _bad_file(message, code="invalid_file"):
    return ApiError(code, message, fields={"file": [message]})


def _content(upload):
    if upload is None:
        raise _bad_file("Choose a CSV file.")
    content = upload.read(MAX_BYTES + 1)
    if len(content) > MAX_BYTES:
        raise _bad_file("The file must be 2 MB or smaller.", "file_too_large")
    return content


def _cell(value):
    """Undoes the quote our own exports put before a cell that starts like a formula."""
    value = value.strip()
    return value[1:] if len(value) > 1 and value[0] == "'" and value[1] in web.FORMULA_STARTS else value


def _lines(content):
    """[(line number, {column: text} or None for a wrong column count)], blank lines left out."""
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise _bad_file("Save the file as CSV UTF-8 and choose it again.") from None
    if "\x00" in text:
        raise _bad_file("This is not a CSV file.")
    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    lines, header = [], None
    try:
        for values in reader:
            if not any(value.strip() for value in values):
                continue
            if header is None:
                header = [value.strip().lower() for value in values]
                if sorted(header) != sorted(COLUMNS):
                    raise _bad_file(f"The first line must name these columns: {', '.join(COLUMNS)}.")
                continue
            if len(lines) >= MAX_LINES:
                raise _bad_file(f"The file may hold up to {MAX_LINES} people.", "too_many_lines")
            row = dict(zip(header, map(_cell, values))) if len(values) == len(header) else None
            lines.append((reader.line_num, row))
    except csv.Error:
        raise _bad_file("This is not a CSV file.") from None
    if header is None:
        raise _bad_file("The file is empty.")
    return lines


def _parse(row):
    """(the cleaned values, "") or (None, why the line is refused)."""
    if row is None:
        return None, "This line has the wrong number of columns."
    batch = row["batch"]
    values = {**row, "batch": int(batch) if batch.isascii() and batch.isdigit() and len(batch) < 4 else None}
    try:
        return {key: _clean(key, values[key]) for key in COLUMNS}, ""
    except ApiError as error:
        return None, " ".join(message for messages in (error.fields or {}).values() for message in messages)


def _name_key(values):
    return (values["first_name"].casefold(), values["last_name"].casefold(), values["batch"])


def _judge(site, content):
    """[(line number, result, reason, values or None)] against the roster as it is now."""
    emails, mobiles, names = set(), set(), {}

    def remember(values):
        if values["email"]:
            emails.add(values["email"])
        if values["mobile"]:
            mobiles.add(values["mobile"])
        names.setdefault(_name_key(values), []).append((values["email"], values["mobile"]))

    for values in FraternityRosterEntry.objects.filter(site=site).values(*COLUMNS):
        remember(values)

    def twin(values):
        if values["email"] and values["email"] in emails:
            return "This email address is already on the roster or higher up in the file."
        if values["mobile"] and values["mobile"] in mobiles:
            return "This mobile number is already on the roster or higher up in the file."
        for email, mobile in names.get(_name_key(values), []):
            # The same name and batch is the same person unless a contact says otherwise.
            differs = (email and values["email"] and email != values["email"]) or (
                mobile and values["mobile"] and mobile != values["mobile"])
            if not differs:
                return "This name and batch are already on the roster or higher up in the file."
        return ""

    judged = []
    for number, row in _lines(content):
        values, why = _parse(row)
        if values is None:
            raw = row or {}
            judged.append((number, REFUSED, why, {
                "first_name": fields.one_line(raw.get("first_name", ""))[:60],
                "last_name": fields.one_line(raw.get("last_name", ""))[:59], "batch": None}))
            continue
        why = twin(values)
        judged.append((number, DUPLICATE if why else NEW, why, values))
        if not why:
            remember(values)
    return judged


def _report(content, judged):
    """The preview. The digest covers the file and every line's result, so a confirm of another
    file, or of the same file against a changed roster, is refused."""
    results = json.dumps([(number, result) for number, result, _, _ in judged]).encode()
    counts = {key: sum(1 for line in judged if line[1] == key) for key in (NEW, DUPLICATE, REFUSED)}
    return {
        "digest": hashlib.sha256(content + b"\x00" + results).hexdigest(),
        **counts,
        "lines": [
            {"line": number, "result": result, "reason": why,
             "name": f"{values['first_name']} {values['last_name']}".strip(), "batch": values["batch"]}
            for number, result, why, values in judged[:SHOWN_LINES]
        ],
    }


def preview(gate, upload):
    content = _content(upload)
    return _report(content, _judge(gate.site, content))


def confirm(gate, upload, *, digest, expected_new, confirmed):
    if not confirmed:
        raise web.invalid("confirm", "Confirm the import.")
    content = _content(upload)
    with transaction.atomic():
        lock_admin(gate)
        judged = _judge(gate.site, content)
        report = _report(content, judged)
        if report["digest"] != digest or report[NEW] != expected_new:
            raise ApiError("import_changed", CHANGED, status=409)
        FraternityRosterEntry.objects.bulk_create(
            [FraternityRosterEntry(site=gate.site, **values) for _, result, _, values in judged if result == NEW],
            batch_size=500)
        audit.note(gate.site, gate.profile, "roster_imported", added=report[NEW], duplicate=report[DUPLICATE],
                   refused=report[REFUSED])
    return {"added": report[NEW]}
