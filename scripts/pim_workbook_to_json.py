"""Dev-only converter: Coach Ed's Product Information workbook (.xlsx) -> the JSON file that
`manage.py pim_load_workbook` reads. Not a runtime dependency (uv fetches openpyxl for this run only):

    uv run --no-project --with openpyxl python scripts/pim_workbook_to_json.py IN.xlsx \
        apps/education/data/pim_workbook_2026-12-06.json

Row 2 of each data tab holds the headers (a trailing "*" marks a required column), row 3 the notes, the
data starts on row 4. Values are trimmed of surrounding whitespace only, otherwise exactly as written:
text stays text, a numeric cell stays a number (3.0 becomes 3), a date cell becomes YYYY-MM-DD. An empty
cell is left out. Each row keeps its sheet row number ("_row") so a rejection can name it. Start Here
and Lists carry no content and are skipped; so are rows that are empty in every column.
"""
import datetime
import json
import sys

import openpyxl

SKIP = {"Start Here", "Lists"}
FIRST_DATA_ROW = 4
HEADER_ROW = 2


def cell(value):
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else value
    if isinstance(value, datetime.datetime):
        return value.date().isoformat()
    if isinstance(value, datetime.date):
        return value.isoformat()
    if isinstance(value, str):
        value = value.strip()
        return value or None
    return value


def convert(path):
    book = openpyxl.load_workbook(path, data_only=True)
    tabs = {}
    for sheet in book.worksheets:
        if sheet.title in SKIP:
            continue
        headers = [str(c.value).strip().rstrip("*").strip() if c.value is not None else None
                   for c in sheet[HEADER_ROW]]
        rows = []
        for number in range(FIRST_DATA_ROW, sheet.max_row + 1):
            values = {h: cell(c.value) for h, c in zip(headers, sheet[number]) if h}
            values = {h: v for h, v in values.items() if v is not None}
            if values:
                rows.append({"_row": number, **values})
        tabs[sheet.title] = rows
    return {"format": "pim-workbook/1", "tabs": tabs}


def main():
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    document = convert(sys.argv[1])
    with open(sys.argv[2], "w", encoding="utf-8") as out:
        json.dump(document, out, ensure_ascii=False, indent=1)
        out.write("\n")
    print({tab: len(rows) for tab, rows in document["tabs"].items()})


if __name__ == "__main__":
    main()
