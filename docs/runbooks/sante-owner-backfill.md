# Santé owner backfill (`sante_owner_backfill`)

ClickUp z8uq9mptyy (slice S0b), plan section 12, ruling LINK-EVERYTHING-TO-OWNER-SANTE-ACCOUNT. A one-off that links
the past direct prospects of a Santé site to the site's owner member (`Site.owner_member`). It needs the owner link of
that environment (S0, `apps/members/owner_link.py`) and adds no migration (the log table is `sites.0005`).

## What it changes

Only rows of the given site with no referrer today, only to the owner member:

| Kind | Field | Changes when | Skipped |
|---|---|---|---|
| visit | `PackVisit.referrer` | null and `landed_at` before the link time | the owner's own visits (same mobile rule as the owner's Prospects); a visit whose order has another member's referral |
| order | `PackOrder.referred_by` | null and no other member's referral on a linked visit | the owner's own orders (`referral.is_self`) |
| member | `Member.referred_by` | null | the owner's own row, erased members, the owner by `is_self` |

Visits after the link are already covered at read time. Referred rows, other sites, billing, credits and any
commission or payout are never touched. Output holds counts, ids and a run id only, never a name, email or mobile.
A second run changes 0 rows. Every changed row is logged in `sites.OwnerAttributionBackfill` (site, kind, object id,
run id, time); the log is append-only and kept after a revert.

## Commands

Run from the `api` service shell of the environment (Railway SSH; see `railway-ssh-quoting` notes), never from a laptop
against a hosted database.

```
python manage.py sante_owner_backfill --site <host-or-site-public-id>             # dry run, writes nothing
python manage.py sante_owner_backfill --site <host-or-site-public-id> --apply     # one transaction, prints the run id
python manage.py sante_owner_backfill --site <host-or-site-public-id> --revert <run_id>
```

`--max-ids N` limits the ids printed per kind (default 200, 0 = all). The command refuses (nothing changed) when the
site has no owner link or the owner is erased, in every mode.

## Run order

1. S0 is released on the environment and the owner has linked the Santé Dashboard account (Account settings, owner link).
2. Staging: dry run. Check the counts against what you expect (visits, orders, members).
3. Staging: `--apply`. Keep the run id.
4. Verify as the owner: Partnership Prospects and My Team show the linked rows; a referred prospect still shows under
   its own referrer; nothing changed for another site.
5. Production: dry run only (reads, no writes) and send the counts to Coach Ed. Production stays at his gate: apply only
   after his GO through the Manager (PROD-GO-ALL-4).
6. Production: `--apply`, keep the run id, repeat the verification, report the facts.

## Revert

`--revert <run_id>` sets back to null exactly the rows that run logged, and only where they still point to the current
owner (a row that has since got another referrer is left alone). Rules to know:

- It needs the owner link: after an unlink the owner is unknown, so it refuses. Revert before unlinking.
- Revert the newest run first: a row also logged by a later run is left to that later run, so reverting an older run first leaves those rows on the owner.
- A revert does not delete log rows; reverting twice changes 0 rows the second time.
- To redo after a revert, run `--apply` again (a new run id).
