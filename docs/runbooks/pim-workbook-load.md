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
   12 topics, 28 studies with 94 product links (z8uq9mqqua), 30 product topics, 28 FAQs, 15 claims items, 15 marketing
   resources, 3 certifications; zero rejected).
3. Apply: add `--apply` (and `--manifest PATH`; the default is a file in the current folder; `--manifest -`
   prints it to stdout, used on Bunny, see below). It refuses
   while any row is rejected unless `--allow-rejected`, writes in one transaction, publishes, writes the
   manifest and one `OperatorAuditEntry` (`pim_workbook_loaded`: file sha256, counts, ids; no content).
4. Verify: member product pages and the owner editor (Dashboard > Product Information) show the content;
   a second run reports everything `unchanged` and writes no manifest or audit entry.
5. Reverse (only if needed): `pim_load_workbook --reverse MANIFEST.json` restores every updated or
   archived row from its before-state and deletes the created rows, in one transaction. Rows edited by
   hand after the load are overwritten or deleted; reverse before anyone edits.

Staging and production run on Bunny Magic Containers, which have no shell, exec, ssh or one-off job
(`bunny-staging.md`; `catalog-seed.md` "Staging runs on Bunny"; `billing.md`). The command therefore runs as
a temporary extra container, one environment at a time:

1. Add a temporary container to the app with the `api` image, its tag and env copied from the running
   `django-api` container and never printed. The workbook JSON is in the image (committed file); the entry
   script checks the sha256 the command prints (d87bcb11...64cc for the 2026-12-06 file as of z8uq9mqqua).
2. Its entry script runs the command and writes stdout to the private Blob store, then sleeps. It must never
   exit: Bunny marks the whole app failed if a container exits. First the dry run
   (`uv run python manage.py pim_load_workbook apps/education/data/pim_workbook_2026-12-06.json`); after the
   stop-rule check below, the apply with `--apply --manifest -`.
3. The manifest comes back in the Blob output of the apply, between `===== BEGIN MANIFEST =====` and
   `===== END MANIFEST =====`. The Supervisor saves that block to a local file first thing, in its records,
   before anything else. It holds product content only, no secrets; never commit it.
4. Reverse (only if needed): the container fetches the saved manifest from the private Blob store, checks
   its sha256 against the saved copy, and runs `uv run python manage.py pim_load_workbook --reverse <path>`;
   the output goes to the Blob store the same way.
5. Quiet window: adding or removing the container rolls the whole app (1-3 minutes of 503), so run it only
   at 02:00-05:00 HKT, announced to the SANTE Supervisor first. The operator checks `/readyz/` before and
   after and removes the container at the end. GATES or the Manager runs it.

Authority and stop rules: PIM-WORKBOOK-LOAD-GO and PIM-LOAD-NO-LOCAL-CHECK (Coach Ed, 2026-12-06) cover
staging. Production needs his go for the production container and the key use. Before any apply, check the
dry run output against the stop rules: 0 rejected, 0 updated, 0 archived, and only the expected creates
(the counts in step 2 above). Anything else stops the load. A dry run advances database sequences on
PostgreSQL (the rows are rolled back); that is harmless.
