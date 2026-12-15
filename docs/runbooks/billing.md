# Billing Runbook

Billing Build B1 (ClickUp z8uq9mdwrv): one subscription and one trial per website, billing cycles, the states and their transitions. Plan: `docs/superpowers/plans/2026-11-11-backend-billing-b1-subscription-lifecycle.md`.

B1 takes no payment. Nothing here charges anyone: there is no payment provider, no payment method and no statement until Billing Build B2.

Every step below that touches staging or production needs Coach Ed's approval for that step, the dry runs included. Nothing here is approved by this document. Production has been switched on since 2026-11-28 ("Production switches", below).

## Variable

| Name | Meaning |
|---|---|
| `BILLING_ENABLED` | `1` turns billing on. Unset: site creation writes no subscription, the billing endpoints answer 404, the by-host lookup answers 404 for every host, no owner endpoint is limited to Billing, the "Santé Site Owner" label ignores subscriptions, an account disposal skips its billing step, and every command below says the switch is off and reads and writes nothing. |

It is not a secret. It exists so the code can be deployed before the tables are created.

### Production switches

Set on the production Bunny Magic Containers app on 2026-11-28 by the Manager, on Coach Ed's go ("H billing switch-on go", Sat 2026-11-28 ~11:03 HKT; rulings log H-BILLING-SWITCH-ON-GO), the same set on `api`, `worker` and `beat`. `BILLING_ENABLED` was already `1` there before. The issuer and receiving-account check in production HQ Finance was confirmed by Coach Ed ("S2 Done", 2026-11-28; rulings log S2-DONE).

| Name | Production |
|---|---|
| `BILLING_ENABLED` | `1` |
| `BILLING_BANK_TRANSFER_ENABLED` | `1` |
| `BILLING_ANNUAL_ENABLED` | `1` |
| `BILLING_LAUNCH_PROMO_ENABLED` | `1` |
| `BILLING_INVOICE_REGISTER_ENABLED` | `1` |
| `BILLING_STATEMENTS_ENABLED` | `1` |
| `BILLING_LIVE_DOCUMENTS` | `1` |
| `OWNER_NOTICES_ENABLED` | `1` |
| `BILLING_STAFF_ALERT_EMAIL` | set (a shared mailbox address, name only here) |
| `BILLING_USAGE_ENABLED`, `BILLING_ORDER_OVERAGE_ENABLED`, `BILLING_ORDER_OVERAGE_FROM` | unset |
| `LEDGER_ENABLED`, `LEDGER_POST_BILLING_ENABLED`, `LEDGER_LIVE_BOOKS` | unset |
| `BILLING_REFERRALS_ENABLED`, `VIDEO_METER_ENABLED`, `MEDIA_VIDEO_BUNNY_ENABLED` | unset |
| `BUNNY_STATS_API_KEY` | unset |

Turning any of the unset ones on in production is its own approval from Coach Ed. Do not unset `BILLING_ANNUAL_ENABLED` once an annual has been sold, and do not unset `BILLING_INVOICE_REGISTER_ENABLED` after a confirmation. Never delete billing rows on production.

### Bank transfer with proof (Billing Build B2a)

On production the ones marked in "Production switches" above are set (2026-11-28, Coach Ed's go). Setting any other in a shared environment needs Coach Ed's approval for that variable.

| Name | Meaning |
|---|---|
| `BILLING_BANK_TRANSFER_ENABLED` | `1` lets a Subscriber pay by bank transfer with proof, and only while `BILLING_ENABLED` is on, at least one receiving account is active (set in HQ, Finance, Accounts) and a proof store is available. Unset, or with any of those missing: nothing can be submitted, confirmed or rejected, and the three tables of `billing.0002_bank_transfer` are not read or written. |
| `BILLING_LAUNCH_PROMO_ENABLED` | `1` offers the six-month Launch Promo (PHP 4,999.00 once, then PHP 2,499.00 monthly) beside Monthly, to a site that never had a paid cycle, and only where paying by bank transfer works. Unset: only Monthly is offered; a promo proof already sent can still be confirmed. The promo's end date is not named yet and none is in code: to end the promo, unset this. |
| `BILLING_ANNUAL_ENABLED` | `1` offers the Annual Plan (PHP 24,990.00 for twelve months, paid in advance) beside Monthly, only where paying by bank transfer works, and lists it on `GET /v1/plan/`. Unset: `plan=annual` is refused with 400 and the public plan list shows Monthly only; an annual proof already sent can still be confirmed. On for launch (Coach Ed, 2026-11-13: "no the annual must be there.. dont turn it off"); the Manager sets it. Once Annual has been sold it must not be switched off: `plan.following()` renews Annual as Annual whatever the switch says, so a term that was sold keeps renewing as Annual. Switching it on in any environment needs Coach Ed's approval. |
| `BILLING_USAGE_ENABLED` | `1` lets the storage usage ledger (Billing Build B4) decide snapshots, and only while `BILLING_ENABLED` is on. Unset: `usage.record_storage_snapshot` writes nothing and returns `disabled`. Even when set, no snapshot is charged until `plan.STORAGE_METERED` is changed by the media upload task (L13). NegosyoOnline never meters orders. With it on, a collection (a renewal or a new term) freezes its price plus the open overage of ended periods; a cancelled site or a running multi-month term can pay overage alone (`usage_only`, no base fee, no cycle); the sweep writes off the open overage of a suspended site at its deletion date (R-4c). The staff routes `finance/usage/review/{list,detail,admit,dismiss}/` (an operator admits a snapshot that arrived after 72 hours, or dismisses a record, each with a reason and an audit entry) and `GET /v1/sites/{site_id}/billing/usage/` answer 404 while it is off. Migration `0007_transfer_usage` adds two payment columns and widens one constraint. Stays unset on staging and production (still unset on production after the 2026-11-28 switch-on) until Coach Ed turns usage on (his ruling of 2026-11-13: "there will be no extra charge during lunch. we will turn this on later"). Setting it alone changes nothing: `plan.usage_enabled()` also requires `plan.STORAGE_METERED`, so no usage amount is billed or shown, the owner and staff usage routes answer 404 and a snapshot is not charged. Turning usage on later takes the variable and a reviewed change of `STORAGE_METERED`. |
| `BILLING_ORDER_OVERAGE_ENABLED` | `1` bills the orders over the 500 a billing month includes, at PHP 5 each (OV-9), only while `BILLING_ENABLED` is on; independent of `BILLING_USAGE_ENABLED`. Unset: nothing is counted, collected or emailed, and the meters API shows `overage_applies` false. See "Order overage". Unset on production. |
| `BILLING_ORDER_OVERAGE_FROM` | An ISO date (Manila), for example `2026-12-27`. Only billing months that start on or after it are charged (OV-8). Empty or not a date: no month is charged. |
| `BILLING_INVOICE_REGISTER_ENABLED` | `1` turns on the manual BIR invoice register (Billing Build B5): a pending item per confirmed payment and the staff routes to record, scan and verify the handwritten invoice. Unset: nothing is opened and its tables are not read or written. Built and switched on before the statements. Tables arrive with migrations `statements.0001`, `invoices.0001` and `statements.0002` (PostgreSQL triggers that refuse an update or delete of a statement, its lines and an invoice event). Staging: on at api and worker (read 2026-11-16 ~20:05 HKT); production: on at api, worker and beat (set 2026-11-28, Coach Ed's go). |
| `BILLING_STATEMENTS_ENABLED` | `1` turns on Internal Billing Statements (B5): issue, PDF, delivery and the owner API. Unset: nothing is issued or sent. The email wording was approved on 2026-11-14; the issuer profile (verified) and the private store are still needed. Staging: on at api and worker (read 2026-11-16 ~20:05 HKT); production: on at api, worker and beat (set 2026-11-28, Coach Ed's go). |
| *(register jobs)* | With `BILLING_INVOICE_REGISTER_ENABLED` on, a confirmed payment opens one pending invoice item in its own savepoint (an error is logged and never fails the confirmation). Safety net: Celery task `invoices.ensure_items` every 5 minutes, and `manage.py invoices_backfill_items --dry-run` (default) or `--apply` for payments confirmed before the switch was on: turn the switch on before the first real confirmation or run the backfill. Staff routes: `finance/issuer/{get,set,verify}/`, `finance/invoices/{books,books/set,books/active,queue,detail,record,void,reconcile}/`; scan, verify and reject arrive with the private store. Daily alert: Celery task `invoices.daily_alert` at 08:00 Manila time, an internal email to every active staff user's address (read at send time) while at least one item is pending: counts per queue tab, the oldest sale date, the no-Monday-batch notice and the link `{HQ_STAFF_ORIGIN}/finance/invoices/`; no customer data; once per Manila day (a cache key); reads and sends nothing with the switch off. |
| *(statement issue)* | With `BILLING_STATEMENTS_ENABLED` on, Celery task `statements.ensure` (every 5 minutes) issues one numbered statement (`NOBS-YYYY-######`, Manila year, gap-free) for each confirmed payment that has none, linking the register's item when there is one. The confirmation itself does not call it, so a payment is never held up. It writes nothing, and takes no number, while there is no verified issuer with every field filled, or the private store is unavailable: The PDF is rendered once at issue (ReportLab, built-in fonts, byte-stable) and kept in the private store under `statements/pdf/`; `manage.py check` fails with `statements.E001` when the switch is on and no private store is available. Refusals are logged by code only. |
| *(statement delivery)* | With `BILLING_STATEMENTS_ENABLED` on, each newly issued statement is emailed once by `statements.ensure`, and Celery task `statements.deliver` (every 5 minutes) sends any statement not yet delivered and retries failed ones. One `StatementDelivery` row per attempt (key `deliver:<statement>:<n>`); the email goes through `apps/notifications` (category `billing_statement`) to the billing profile's billing email, else the account email, with no attachment. A failure keeps an `error_code` only (`email_not_sent`, `error`, `disposed_address`, `account_gone`). Retries wait 15 minutes, 1 hour, 6 hours, then 24 hours, up to 5 attempts in all, then the delivery stays `failed`; a disposed address or a closed account is not retried. HQ, Finance shows each statement's latest delivery (list with `delivery_failed: true` for the failed ones) and `finance/statements/resend/` sends one more email at any time, audited as `billing_statement_resent` (ids and outcome, never the address). Adjustments are not emailed. Test statements (`BILLING_LIVE_DOCUMENTS` off) are never emailed; resend answers 409 `test_document`. |
| `BILLING_LIVE_DOCUMENTS` | `1` marks new statements and register items as live; anything else marks them as test, labelled so and never shown as a paid charge. Staging: on at api and worker (set by the Manager ~19:05 HKT 2026-11-16, read ~20:05 HKT); production: on at api, worker and beat (set 2026-11-28, Coach Ed's go). |
| *(receiving accounts)* | Not a variable. The account or accounts Subscribers pay to are rows of `billing.ReceivingAccount` (migration `billing.0009_receiving_account`), added, edited and switched on or off by staff in HQ Finance, Accounts (staff routes `finance/accounts/{list,add,edit,active}/`; open while `BILLING_ENABLED` is on, so the first account can be entered). Coach Ed types the values; none is in code, a migration or a seed. The old `BILLING_TRANSFER_ACCOUNTS` variable is gone and ignored if it is still set. Only active rows are offered or count for payment; with none active bank transfer stays off (fail closed, never cached). The last active account cannot be switched off while the transfer switch is on (409 `last_active_account`). Rows are never deleted. Every add, edit and switch is audited (`billing_receiving_account_*`, with before and after values). |
| `PRIVATE_BLOB_READ_WRITE_TOKEN` | The private Vercel Blob store that also holds billing proofs, under the key prefix `billing/proofs/` (a random name, no URL; sibling prefixes for later billing files). A proof is a billing record: it is kept five years and no route deletes it. Needed on staging. With no token a developer's machine uses `PRIVATE_FILES_DIR` while `DJANGO_DEBUG` is on; a shared environment with no token has no store, so the switch stays off. If the store fails, sending a proof answers 503 `proof_store_unavailable` and writes nothing. |
| `FILE_BACKUP_ENABLED` and the other `FILE_BACKUP_*` variables | Names only; values are Coach Ed's, set on `worker` only. They switch and configure the daily private file backup, which copies the private store (billing proofs included) to an object-storage bucket, encrypted (built against a Railway Storage Bucket; not in use, Coach Ed declined the bucket on cost on 2026-11-14; the private Blob files have no backup for now, see that runbook). The full list is in `docs/runbooks/backups-and-restore.md`, section 7. Unset: off, no client is called. |
| `OWNER_NOTICES_ENABLED` | `1` sends the service-end export notice (subject "Your NegosyoOnline store data: how to ask for your export") once per service end to the owner of a cancelled site or an unpaid trial that ended, within 48 hours of the service end (or of the dates starting). Default off: nothing is read or sent. Still needs `BILLING_ENABLED` and payment collection live. Turning it on sends no backlog. Production: on at api, worker and beat (set 2026-11-28, Coach Ed's go). |
| `BILLING_REFERRALS_ENABLED` | `1` turns on referral codes and the Subscription Credit (Billing B6): `GET /v1/referrals/{code}/`, recording who referred a new account at signup, and everything that earns, reserves or spends credit (`apps/billing/credits.py`); the referrals staff routes. Unset on every environment: the lookup answers `{"valid": false}` for every code, signup ignores a code, `find_referrer` finds nobody, the staff Referrals routes answer 404, and nothing earns, reserves or spends. Needs `BILLING_ENABLED` as well. Table `billing.CreditEntry` arrives with `billing.0011_subscription_credit`. |
| `VIDEO_METER_ENABLED` | `1` turns on the video delivery meter (V-1): the daily beat task (05:30 Manila time) that reads each store's Bunny Stream library statistics, and the `video` block of `GET /v1/sites/{site_id}/billing/meters/`. Unset on every environment: the task returns at once and calls no Bunny, and the meters route has no `video` block. Also needs `BUNNY_STATS_API_KEY`: with it unset the task skips and logs one line. Columns arrive with `training.0004_stream_library_video_meter`. |
| `MEDIA_VIDEO_BUNNY_ENABLED` | `1` sends Media Library video to the store's own Bunny Stream library (V-1), for a store that has a library with its key set. Unset on every environment: Media Library video goes to the public store as before, and `manage.py media_video_to_bunny` refuses (`MEDIA_VIDEO_BUNNY_ENABLED is off`). |
| `BUNNY_STATS_API_KEY` | Name only; a server secret, not set on any environment. The one key the video meter reads Bunny statistics with, read in `apps/training/stream.py` only, never logged or returned. Unset: the meter task skips. |
| `BILLING_STAFF_ALERT_EMAIL` | One address (a shared mailbox) told when a proof waits for review. Unset or empty: no alert is sent. Set on the staging `worker` (Coach Ed, 2026-11-14); set on production `api`, `worker` and `beat` on 2026-11-28 (Coach Ed's go; the address is the same mailbox as staging's, not repeated here). The alert carries the amount and plan only, no customer detail. |
| `LIFECYCLE_ALERT_EMAIL` | One address (a shared mailbox) told each morning, 09:00 Manila time, that stores are due for data erasure and in no batch (`lifecycle.due_reminder`, `docs/runbooks/retention.md`). Empty: `BILLING_STAFF_ALERT_EMAIL` is used; with neither, nothing is sent. Needs `SITE_ERASURE_ENABLED`. The email carries a count and dates only. |

`manage.py check` fails with `billing.E002` (no private file store) when the switch is on without one. `billing.W001` (no active receiving account) is a warning, not an error, so it never stops `migrate`. It reads the database, so it is a database check: `migrate` and `manage.py check --database default` show it, a plain `check`, `runserver` and `check --deploy` do not run it, and it does nothing while the `billing_receivingaccount` table does not exist. To make it fail, run `manage.py check --database default --fail-level WARNING`. Payment collection stays closed until an account is saved; the HQ Accounts page says why Subscribers cannot pay yet.

Billing emails (Celery task `billing.notices`, every 5 minutes on `worker`/`beat`): proof received, payment approved (with the next payment, and "your site is active again" for a paused site), payment rejected with the reason (the operator's note only for reason `other`), trial ending (3 days and 24 hours before), renewal reminder (7 and 3 days before the due date), site paused, trial ended, the staff alert, and, behind `OWNER_NOTICES_ENABLED`, the service-end export notice for a cancelled site or an unpaid trial that ended (a second email after "trial ended"; the deletion itself is not part of it). They are sent only while bank transfer can take a payment (`collection_live`); with it off the task reads nothing. Each is sent once (`BillingNotice.idempotency_key`); an event is announced only within 48 hours of happening, a failed send is retried until then, and a disposed address is never emailed. They are sent by this task and never inside a payment action, so a slow mail server cannot hold a payment. Texts say "payment can be accepted until {date}" and promise no deletion. The link is `{DASHBOARD_URL}/settings/billing/`.

While the switch works, a signed-in Subscriber reaches five routes under `/v1/sites/{site_id}/billing/`: `payment/` (how to pay), `payments/` (list, and `POST` to send a proof), `payments/{payment_id}/` and `payments/{payment_id}/proof/`. Otherwise each answers 404. A proof file has no address of its own; it is sent only through the last route, to the Subscriber it belongs to.

Order on staging, each step its own approval: merge and deploy; the coordinator applies `billing.0002_bank_transfer`; the Supervisor applies `billing.0009_receiving_account`; staff add the receiving account in HQ, Finance, Accounts (the private store token must be set on the `api` service); only then the switch. The transfer switch never goes on before `0009` is applied and an active account is saved: the first read of the table would fail, and with no account bank transfer stays off.

The day the switch first works, the next sweep writes one `clocks_started` transition for each ended subscription that never paid and has no dates: its download and deletion dates become that sweep's time plus 30 days (R-4a). It happens once per subscription and turning the switch off does not take the dates back. Run `billing_sweep --dry-run` first to see the count.

## Staging holds real billing records

From the first real Santé member, staging carries real billing records: bank-transfer proofs, payments and invoices (Coach Ed's ruling of 2026-11-13, rulings log comment 1100430000509745). So no database reset, test billing seed, fixture issuer profile or fixture invoice book is put on staging. Test new billing work locally first; on staging only with clearly named test accounts.

## Order on staging

The receiving account (`billing.0009_receiving_account`, then the account entered in HQ, Finance, Accounts) comes before `BILLING_BANK_TRANSFER_ENABLED`; see the bank transfer section above. Each step is its own approval. All six steps are done on staging, each with Coach Ed's approval at the time. That covers staging only: in any other environment each step is again its own approval, and none of this is done on production unless that environment's own approval says so. The 2026-11-28 production switch-on set the switches in "Production switches" above; the subscription backfill and the Live4More exemption were done earlier in P7 job 36 ("Production reset after the P7 copy").

1. Merge and deploy. The code is dark while `BILLING_ENABLED` is unset.
2. Apply `billing.0001_initial` (`docs/runbooks/migrations.md`). It only adds three tables. **Done on staging on 2026-11-11.**
3. Set `BILLING_ENABLED=1` on `api`. Never before step 2: site creation and the billing endpoints would fail on the missing tables. From this moment every new site gets its subscription when it is created. **Done on staging on 2026-11-11**, set by Coach Ed himself.
4. Dry-run the backfill and read the counts ("Backfill", below). **Done on staging on 2026-11-11.**
5. Run the backfill with `--apply`. **Done on staging on 2026-11-11:** 1 site, its trial running (recorded on pull request 64).
6. Check: `GET /v1/sites/{site_id}/billing/` for a test site, signed in as its owner. Then `GET /v1/public/sites/by-host/?host=NAME.PARENT` with no sign-in, where `NAME` is that site's web address and `PARENT` is the value of `SITE_PARENT_HOST`: 200 with seven public fields for a site on trial, and the plain 404 for an ended one and for a name nobody holds. **Done on staging on 2026-11-11**, with Coach Ed signed in as the owner: the owner's billing read answered 200 (`state: trial_active`, `storefront_served: true`, `billing_only: false`, `clocks_started: false`) and 401 with no sign-in; the by-host lookup answered 200 with seven public fields for the site's host and 404 for a name nobody holds. **Not checked:** the 404 for an ended site, because staging has none.

To go back, unset `BILLING_ENABLED`. The tables and their rows stay; nothing reads them.

## What the switch does to existing sites

A site's trial counts from its account's creation date, not from the site's creation or from the day billing is switched on. So when the backfill is applied, every site whose account is older than 14 days is ended at once (`cancelled_no_payment_method`), and nothing brings it back until B2 takes payments, except an exemption (below). A site whose account is younger than 14 days stays on trial until its own day 14.

From the moment the switch is on, an ended or suspended site (one whose `GET billing/` answers `billing_only: true`):

- is not served: `GET /v1/public/sites/by-host/` answers 404 for its host, the same 404 as for a name nobody holds. A served site's answer may be cached for at most 60 seconds, and never past the moment it goes off; a 404 for 30 seconds. The lookup has no rate limit of its own.
- is limited to Billing for its owner: `PATCH sites/{site_id}/` and `GET` and `PATCH sites/{site_id}/business-profile/` answer 403 `billing_only`. Sign-in, the account endpoints, `GET sites/`, `GET sites/{site_id}/`, `GET account/setup/` and the billing endpoints answer as before.
- no longer counts for the "Santé Site Owner" label. A cancellation still inside its paid period is served and not limited, but does not count for the label either. An exempt site counts by its stored state, so one exempted after it ended is served and gets no label.

A site with no subscription (made before billing and not yet backfilled) is not served by the by-host lookup and gets no label, but its owner is not limited to Billing. So between step 3 and step 5 no older site is served.

A never-paid subscription that ends before payment collection is live has no download date, no deletion date and no last date to pay: `GET billing/` answers `clocks_started: false`. B2 starts those clocks on the day collection goes live.

## Where the commands run

The three commands below (`billing_backfill_subscriptions`, `billing_exempt`, `billing_sweep`) run inside the Bunny staging `api` container, where `python` is the project's own environment and `manage.py` is in `/app`. Bunny has no shell, exec or one-off job API (`docs/runbooks/bunny-staging.md`). The documented route for running a management command in the api image is a temporary extra container whose startup command is overridden, with the output written to the private Blob store and the container removed afterwards (`docs/runbooks/migrations.md`, "Reading the migration state on staging", and `docs/runbooks/catalog-seed.md`). Adding or removing it rolls the whole app (1 to 3 minutes of 503 while Postgres shares the pod), so it belongs in the 02:00-05:00 HKT quiet window, announced to SANTE. The Manager, or GATES, runs them, with Coach Ed's approval for the step.

## Backfill

Gives each site made before billing its subscription. It writes exactly what site creation writes. A removed site gets none. A site that already has a subscription is skipped, so it is safe to run again. The output is counts only.

Count first. This writes nothing:

```bash
python manage.py billing_backfill_subscriptions
```

It prints `sites_without_subscription`, `trial_still_running` and `trial_already_ended`. The last one is the number of sites that are ended when it is applied. An approved test site cannot be exempted beforehand, because an exemption needs the subscription to exist: apply first, then exempt it, and it is served again.

Apply:

```bash
python manage.py billing_backfill_subscriptions --apply
```

A second run answers "Every site already has a subscription."

## Exempting an approved test site

An approved test site is never billed. The exemption is set once and **cannot be undone**: no command, screen or endpoint clears it. An exempt site is always served, and nothing changes its subscription again: the sweep skips it, and a cancel, a reactivation and every payment function refuse it with `billing_exempt`.

```bash
python manage.py billing_exempt SITE --actor USERNAME --reason "approved test site"
```

`SITE` is the site's public id (`site_...`). `--actor` is your own staff username. The reason is written to the admin audit log (action `billing_exempt_set`, kept whole), so it must hold no personal value. A second run answers "was already exempt" and writes nothing.

## Production reset after the P7 copy

The P7 copy restores everything to production except the billing and ledger rows (production plan P7c, approved by Coach Ed). `billing_reset_for_production` empties those tables once, after the restore and before the first real record, and checks that they are empty. The Supervisor runs it once, in the P7 production job, on the Manager's GO. A builder never runs it, and never against staging, a local copy of real data or production.

```bash
python manage.py billing_reset_for_production                                   # dry run: row counts only
python manage.py billing_reset_for_production --apply --operator USERNAME       # one transaction
```

- It refuses (`CommandError`, nothing touched) unless `APP_ENVIRONMENT` is exactly `production`, in every mode.
- `--database ALIAS` (default `default`) picks the database, for the restored copy. `--operator` must be an active staff user of that database; `--apply` without one is refused.
- The dry run is the default and changes nothing. `--apply` counts, empties, counts again, and rolls back and fails if any count is above 0. It writes one audit entry, `billing_reset_for_production` (kept whole), with the database alias and the count deleted per model. The output is model names and counts only.
- The list is the constant `RESET_MODELS` in the command: all of billing (11 models), invoices (5), ledger (8), and statements (6: the statements, their lines, deliveries, the number series, the issuer profile and the billing profiles). Nothing is kept: `KEPT_MODELS` is empty, and the coverage test still fails when a model is added to these four apps without being placed in one list. The issuer profile and the billing profiles are reset so that staging's issuer never prints on a production BIR document. Sites, users, accounts, orders, members, the catalog, `payments` and the audit log are not touched, and plans and prices live in code.
- These rows are final by design (guards on the managers, PostgreSQL triggers on statements, statement lines, invoice events and the ledger), so the command does not use the ORM delete. On PostgreSQL it runs one `TRUNCATE ... RESTART IDENTITY` of the listed tables, which the triggers do not cover and which rolls back with the transaction; there is no `CASCADE`, so a table outside the list that points into one of them makes it fail and roll back. It needs the TRUNCATE privilege on those tables (the owner has it).
- After it: the ledger has no book, accounts, periods or access rows, so the live book is set up again from scratch; no receiving account exists, so bank transfer stays off until staff add one in HQ Finance, Accounts; sites have no subscription until the backfill (`billing_backfill_subscriptions`) runs; statement numbers start again at 1; no issuer profile exists, so staff enter the production issuer in HQ before any statement or BIR document; billing profiles are empty, so Subscribers re-enter their billing details. Proof files already in the private store are not deleted by this command.

**Sequencing.** After the reset no site has a subscription, and the backfill starts each trial from its account's creation date, so first confirm that Live4More is the only real site in the copy.

1. `python manage.py billing_reset_for_production` (dry run), then `python manage.py billing_reset_for_production --apply --operator USERNAME`.
2. `python manage.py billing_backfill_subscriptions` (dry run, the default), then `python manage.py billing_backfill_subscriptions --apply`, with `BILLING_ENABLED` on (the command writes nothing while it is off).
3. `python manage.py billing_exempt SITE_ID --actor USERNAME --reason "TEXT"` for Live4More (production plan B-P4, its own approval).

## The sweep

The sweep catches the stored rows up with the time: a trial past its end, a payment needing attention past 7 days, a paid cycle past its end plus 7 days. A site's state never waits for it, because every read computes the state from the current time; a late sweep shuts nobody early and serves nobody late.

On staging the `worker` and `beat` containers exist ("Worker and beat", below), so the sweep also runs every 5 minutes; running it by hand stays safe. Where they do not exist, the sweep runs only by hand (see "Where the commands run").

Print what is due. This writes nothing:

```bash
python manage.py billing_sweep --dry-run
```

Run it:

```bash
python manage.py billing_sweep
```

The output is a count per transition. A second run answers "Nothing is due."

A proof of payment waiting for an operator holds a trial past its end for the 7 days and no longer. It does not hold a paid cycle past its due date plus 7 days. A payment confirmed after a suspension starts a new paid cycle at the confirmation time.

## The Finance routes (reviewing a proof)

An operator reviews proofs on the Finance page of the HQ staff app. The page calls five routes on the hq host, under `/staff/v1/finance/payments/`: `list/`, `detail/`, `proof/`, `confirm/` and `reject/`. Each is a `POST` with a small JSON body and needs the staff app's Origin and a session that passed both sign-in steps. There is no terminal command for confirming or rejecting a proof (Coach Ed, 2026-11-11).

- `confirm/` needs the amount received, typed by the operator, equal to the amount due. It settles exactly one cycle and writes `billing_payment_confirmed` to the admin audit log. Confirming the same payment again changes nothing.
- `reject/` needs a reason and changes nothing about the subscription. It writes `billing_payment_rejected`. The Subscriber sees the reason and the note and can send another proof.
- `proof/` answers the file itself, which has no address. Each read writes `billing_proof_viewed`.
- A proof the Subscriber replaced cannot be confirmed or rejected: the answer is `not_under_review`, and the newer proof is its own payment.

The routes do not exist while `HQ_STAFF_ORIGIN` is unset, and answer 404 and read no billing table while bank transfer is off. So they are closed wherever no proof store is available, which today is every shared environment. The page itself is a later pull request in the frontend.

## An account disposal

`manage.py dispose_account` cancels the account's subscriptions first. It is refused with `payment_under_review` while a site of the account has a proof of payment waiting for an operator; confirm or reject the proof first. See "A request to delete an account" in `docs/runbooks/retention.md`.

## Worker and beat

Staging runs the sweep on a schedule with two containers beside `api`: `worker` and `beat`. All three are containers of the Bunny Magic Containers app `negosyoonline-backend-staging`, built from the one `deploy/bunny/Dockerfile` (targets `api`, `worker`, `beat`, one image per role, all from the same commit). **A new container, and any change to a container's settings, needs Coach Ed's approval.** Production runs the same three containers on its own Bunny Magic Containers app, released from a `v*` tag (`docs/runbooks/bunny-production.md`); this section's staging details are in `docs/runbooks/bunny-staging.md`. Release, rollback, settings names and the Bunny API used are in `docs/runbooks/bunny-staging.md`; this runbook does not repeat them.

| | `api` | `worker` | `beat` |
|---|---|---|---|
| What it does | Serves the API | Runs queued jobs | Queues the sweep every 5 minutes |
| Entrypoint (in `deploy/bunny/`) | `init-api.sh`, then `start-api.sh` | `start-worker.sh` | `start-beat.sh` |
| Command it ends in | `gunicorn config.asgi:application -k uvicorn_worker.UvicornWorker --bind 0.0.0.0:${PORT:-8000} --access-logfile - --error-logfile -` | `celery -A config worker --loglevel=info --concurrency=2` | `celery -A config beat --loglevel=info --schedule=/tmp/celerybeat-schedule` |
| Migrations | Runs `migrate.sh` first, under a PostgreSQL advisory lock | Waits until `migrate --check` passes (`wait-migrated.sh`) | Waits until `migrate --check` passes (`wait-migrated.sh`) |
| Instances | not set here | not set here | exactly `1` |

- `api` migrates at start: `init-api.sh` runs `migrate.sh` (the advisory lock, `migrate --noinput`, then `migrate --check`) and then `start-api.sh`, which never migrates. `MIGRATE_ON_START=0` skips the migration. `worker` and `beat` run no migration: their start scripts wait, up to 15 minutes by default, until `migrate --check` passes, so they never run new code on the old schema. Migrations stay an explicit reviewed release step and must be backward-compatible with the previous release.
- `api` runs on ASGI workers (the `uvicorn_worker.UvicornWorker` in `start-api.sh`) since the live Inbox (z8uq9mg7ah), so the Inbox can hold server-sent events open (`GET /v1/sites/{site_id}/inquiries/stream/`; see `docs/runbooks/inquiries.md`). Going back to polling needs the `gunicorn` line in `deploy/bunny/start-api.sh` changed to the WSGI form (`gunicorn config.wsgi:application --bind ...`) and released; this repository documents no settings-only switch on Bunny for it. It is a code change, so it goes through the normal reviewed release.
- The image runs as `nobody` (`USER nobody` in the Dockerfile), so `worker` and `beat` do no privilege drop. The beat schedule file is in `/tmp`, so a restart loses only the last-run times.
- The start scripts first wait up to 60 seconds for `DATABASE_URL` to accept a connection (`_wait_db.sh`) and `api` needs `REDIS_URL` set.

Health. `/healthz/` answers `{"status":"ok","commit":"<first 12 characters of the commit>"}`; `/readyz/` answers 200 with every check true, `beat` included. After a release the Bunny staging workflow checks both from outside over HTTPS (`deploy/bunny/ci/verify-release.sh`); by hand, see "Verify a release by hand" in `docs/runbooks/bunny-staging.md`.

`/healthz/` is exempt from the HTTPS redirect: `SECURE_REDIRECT_EXEMPT = [r"^healthz/$"]` in `config/settings.py` matches only that exact path, while every other plain-HTTP request is answered with a redirect to HTTPS (`SECURE_SSL_REDIRECT`). Do not widen it, and do not remove it while any caller reaches `/healthz/` over plain HTTP. The Bunny verification calls the API over HTTPS.

The queue uses the Redis server of `REDIS_URL` on the database number after the cache's (cache on 0, queue on 1), so clearing the cache never drops queued work. It needs no variable of its own. Nothing is stored about a finished job.

While `BILLING_ENABLED` is unset on `worker`, every sweep it runs returns at once and reads nothing. So the containers can run before the switch is on. On staging `BILLING_ENABLED` is set on `worker`. Each container has the variables it needs, by name only: `DATABASE_URL`, `REDIS_URL`, `DJANGO_SECRET_KEY`, `DJANGO_DEBUG=false` and `BILLING_ENABLED` at the least.

Check, in the container logs:

- `worker`: a line listing `billing.sweep` under `[tasks]`, then `ready`. After `beat` is up, every 5 minutes: `Task billing.sweep[...] received` and `succeeded ...: {...}`. The braces hold a count per transition, or nothing when nothing was due. No log line holds a personal value.
- `beat`: `beat: Starting...`, then `Scheduler: Sending due task billing-sweep (billing.sweep)` every 5 minutes. The first one comes 5 minutes after the start.
- Retention, once a day at 03:00 Manila time (`docs/runbooks/retention.md`): `beat` shows `Scheduler: Sending due task retention-daily (retention.run)`, and `worker` shows `Task retention.run[...] received` then `succeeded` with the counts per rule and the rules `switched_off`. `retention.run` is listed under `[tasks]` with `billing.sweep`.

Run exactly one `beat`: two would queue every sweep twice (harmless to the data, since a second sweep finds nothing due, but wasteful).

If `worker` is down, queued sweeps are dropped after 5 minutes instead of piling up, and no site's state is wrong meanwhile: every read computes the state from the time. If `beat` is down, nothing is queued, and `/readyz/` reports `beat` false; run the sweep by hand.

On pull requests GitHub runs the SQLite checks only ("Django checks and tests"); the PostgreSQL and Redis job is skipped there. PostgreSQL and Redis are proven by the Release Builders' local run (ruling 1100430000509948) and by the tagged-release run (`promote-production` calls `ci.yml`).

## Plan usage meters

`GET /v1/sites/{site_id}/billing/meters/` (owner only, 404 while `BILLING_ENABLED` is off) shows media storage used against 5 GB and orders this period against the 500 included. Storage is the sum of `MediaAsset.file_size` over every media-library row of the site, hidden or unpublished rows included; thumbnails, posters, catalog photos, proofs and documents are not counted. Orders are the site's `ShopOrder` rows (cancelled left out) plus its `PackOrder` rows (rejected and expired-invoice ones left out), by `created_at` in the period: the paid cycle's allowance month (`billing_month`), else the trial window while now is inside it, whatever the state, so also after an early payment (`trial`), else the current Manila calendar month (`calendar_month`). Display only: nothing is written, charged or blocked. The storage source for the monthly snapshot (P6.2d) is `apps/media_library/ledger.py` `bytes_at(site, period_end)`, which sums the media library's byte ledger (`MediaObject`) at the period end and reads nothing else; nothing calls it yet and this meter is unchanged.

## Order overage

OV-9 (Coach Ed, 2026-11-23): a SaaS plan with 500 orders included, a flat fee per extra order, never a share of sales. `BILLING_ORDER_OVERAGE_ENABLED=1` (with `BILLING_ENABLED`) turns it on; it is independent of `BILLING_USAGE_ENABLED`, the storage switch, and off by default. `BILLING_ORDER_OVERAGE_FROM` is an ISO date (Manila): only billing months that start on or after it are charged, and empty means no month is charged (the entry is `not_billable`, `before_notice`). The billing sweep (`services.sweep`) is the producer: for each paid monthly allowance period that ended 72 hours or more ago and has no orders entry, it counts the orders with `meters.orders_in` (the meter's rule, cancelled left out, so a cancel inside the 72 hours comes off), and a count over 500 writes one `UsageEntry` (`orders:<cycle id>:<period index>`) and one `ChargeLine` of the orders over 500 at PHP 5 each; at or below 500 writes nothing. It looks back 60 days; a count made more than 7 days after the period end goes to review as `late_producer`. The line label is "Orders over 500: N × PHP 5". A monthly plan pays it on its next renewal; an annual or Launch Promo term is billed for it alone (the usage-only payment, due 7 days after the count, with one email from the notices scan). The 80% and 100% owner emails need `OWNER_NOTICES_ENABLED` too. Checkout never reads this ledger: an order is never blocked.

## Not in this runbook yet

- The Finance page itself, in the HQ staff app: a later pull request, in the frontend.
- The emails: a later pull request of B2a.
- Card payments, reminders by a gateway and statements: B2 and later.
