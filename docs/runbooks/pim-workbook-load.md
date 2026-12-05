# Product Information workbook load (PIM-WB-1)

Coach Ed's filled workbook (`Sante-Product-Information-Label-Updated.xlsx`, 2026-12-06) is loaded into
the Santé Product Information Center by one command, from one reviewed file. Text only: no media, no
videos, no private files, no migration. Authority: PIM-WORKBOOK-LOAD-GO (his words are quoted in the
task text); staging and production only after his local OK ("PIM workbook local OK"), and only on his
word for each environment.

## What ships

- `scripts/pim_workbook_to_json.py` (dev only, openpyxl through `uv run --no-project --with openpyxl`,
  never a runtime dependency): xlsx to JSON. Values are trimmed of surrounding whitespace only.
- `apps/education/data/pim_workbook_2026-12-06.json`: the product content, no customer data. It is the
  single source, so every environment loads the same bytes (check the sha256 the command prints).
- `manage.py pim_load_workbook`: dry run by default, `--apply`, `--reverse`.
- Source of the converter and the loader: written for this repository; no TWCinc code.

## How a row is loaded

Every row becomes the body the editor would receive and goes through `staff_pim._clean` (the Kind
config in `staff_kinds.py` and the checks in `staff_validate.py`), then submit, approve and publish with
the system actor (`editorial.SystemActor`): status published, `reviewed_at` and `published_at` set, every
`*_by` column null. A row that does not validate is rejected with its tab, row and reason; rows that
depend on it (its variants, its child rows, studies, resources and certificates linked to it) are
rejected too and name it. Nothing is guessed or fixed.

- Matching (second run reports `unchanged`): families, ingredients, health topics, research (title),
  marketing resources (title), certifications (name) by name, case-insensitive, within the Santé catalog;
  variants by SKU against the catalog product code, exactly as written (SPHPO1002 has a letter O).
  Rows with `is_sample` are never touched or reused; a name collision with one is printed under `notes`.
- A blank cell never clears an existing value. Content sections of a family (highlights, benefits, quick
  facts, nutrition rows, usage steps, talking points, customer questions) are replaced as a whole when the
  family has rows for them; if any row of a section is rejected, the whole section is skipped (never half a
  nutrition table) and the sibling rows are rejected naming it.
- Child rows are replaced per family in workbook order: FAQs, the claims item, product topics and research
  links of a family that are no longer in the file are archived (content kept, off the member API).
- Mapping that the workbook does not spell out: slug = slugified name (variant: the catalog product name);
  `order` = workbook position; Distributor Talk rows become the family's `talking_points` and
  `customer_questions`; Claims Guide rows become one claims distributor item per family; Related products
  point at the first variant of the named product; a study linked to a product and to a topic becomes a
  reference of that product topic; a certificate with no linked product is linked to every loaded product.
- The four categories are made sure first, matched by code within the Santé catalog (non-sample rows only).
  One that exists is left exactly as it is, whatever its name, and reported `unchanged`. A missing one is
  created and published: `barley` "Santé Barley" (order 1), `drinks` "Santé Special Drinks" (2),
  `essentials` "Santé Essentials" (3), `beauty` "Santé Beauty" (4); slug from the name, icon the model
  default, description and banner blank (names from the approved store design, storefront `education.ts`).
  Created categories are in the manifest, so `--reverse` removes them. A code held only by a sample row
  stays rejected on the families.

## Steps

Local (fresh database, Santé catalog seeded with `catalog_seed_sante`; no categories needed):

1. Dry run. It runs the whole load through the editor's rules and rolls it back:
   `uv run python manage.py pim_load_workbook apps/education/data/pim_workbook_2026-12-06.json`
2. Check the counts per kind and the rejected rows (expected on an empty PIC: 4 categories, 15 families, 18 variants, 16 ingredients,
   12 topics, 15 studies with 42 product links, 30 product topics, 28 FAQs, 15 claims items, 15 marketing
   resources, 3 certifications; zero rejected).
3. Apply: add `--apply` (and `--manifest PATH`; the default is a file in the current folder; `--manifest -`
   prints it to stdout, see below). It refuses
   while any row is rejected unless `--allow-rejected`, writes in one transaction, publishes, writes the
   manifest and one `OperatorAuditEntry` (`pim_workbook_loaded`: file sha256, counts, ids; no content).
4. Verify: member product pages and the owner editor (Dashboard > Product Information) show the content;
   a second run reports everything `unchanged` and writes no manifest or audit entry.
5. Reverse (only if needed): `pim_load_workbook --reverse MANIFEST.json` (`--reverse -` reads stdin) restores every updated or
   archived row from its before-state and deletes the created rows, in one transaction. Rows edited by
   hand after the load are overwritten or deleted; reverse before anyone edits.

Staging and production: the same steps through `railway ssh`, one environment at a time, each only on
Coach Ed's word, dry run first and its output shown to him. The container's files may not survive, so
apply with `--apply --manifest -`: the manifest is printed after the report between `===== BEGIN MANIFEST
=====` and `===== END MANIFEST =====`. Save that block to a local file first thing, in the Supervisor's
records, before anything else. To reverse, feed it back: `... --reverse - < manifest.json` (run the remote
command with its stdin attached, e.g. `railway ssh ... -- 'uv run python manage.py pim_load_workbook
--reverse -' < manifest.json`). The manifest holds product content only, no secrets; never commit it. Quote the whole remote command as in `catalog-seed.md`. A dry
run advances database sequences on PostgreSQL (the rows are rolled back); that is harmless.
