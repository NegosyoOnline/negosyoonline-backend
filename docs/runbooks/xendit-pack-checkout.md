# Xendit Membership Pack checkout: go-live safety and sandbox runbook

ClickUp z8uq9mb22w (P11.1, re-scoped 2026-12-06 under Coach Ed's rulings BILLING-P5-REMAINING-GO and BILLING-P5-SCOPE-A-OWNER). Docs only. This is the safety runbook for the live Santé Membership Pack checkout paid by a Xendit hosted invoice. It does not repeat the build notes in `docs/runbooks/xendit.md` or the checkout rules in `docs/runbooks/pack.md`; it says what is live, how test and live are kept apart, how to switch it off, how to watch it, and where it is weak.

Every claim cites code on `origin/main` at release `2026-12-06-7` (`2129f65`) as `file:line`. No key, token, customer record or production value is written here. Nothing in this runbook was checked against production, staging, Xendit or the hosting dashboard. Whether `XENDIT_ENABLED` is set on any live environment is not known from code and is not stated here.

Each site uses its OWN Xendit key. No platform key exists (`apps/pack/xendit.py:4`, `apps/payments/models.py:103-106`). Only a Santé site can use Xendit (`apps/payments/services.py:113-115`).

## 1. What is live

One path, from the buyer's click to a verified order.

1. **Offer.** The checkout lists Xendit only while the platform switch `XENDIT_ENABLED` is on, the site is a Santé site, the owner switched Xendit on, a key is saved, it has not failed, and the encryption key can read it (`apps/payments/services.py:113-141`, `apps/sante/pack.py:43-52`). The pack is "available" with a bank account or a working Xendit (`apps/sante/pack.py:52`).
2. **Placement.** `POST /storefront/v1/checkout/place/` with `pay_method=xendit` takes no proof. Under the Site row lock it asks again whether Xendit is usable, else 409 `method_unavailable` (`apps/pack/placement.py:153-160`). It makes the order `awaiting_xendit` with the frozen price, our reference `np-{site row id}-{24 hex}`, and the buyer's contacts kept on the order. No Member exists yet (`apps/pack/placement.py:166-180`, `apps/pack/constants.py:104`, `apps/pack/xendit.py:43-44`).
3. **Invoice.** After the commit, `ensure_invoice` finds an invoice by our reference at Xendit, adopts the newest unexpired one, or creates one for PHP, 24 hours, with the order's own amount (`apps/pack/placement.py:204-209`, `apps/pack/xendit.py:84-125`, `apps/payments/xendit_client.py:99-116`, `apps/pack/constants.py:103`). The calls use the site's decrypted key and run outside the order lock. If Xendit cannot be reached the order stays `awaiting_xendit` with no invoice and the buyer's return page offers Try again, 5 an hour per order (`apps/pack/xendit.py:111-117,156-163`, `apps/pack/constants.py:108`). A 401 from Xendit marks the key failed (`apps/pack/xendit.py:112-116`).
4. **Payment confirmed, three ways, one handler.** All reach `apply_state` (`apps/pack/xendit.py:181-272`):
   - the webhook `POST /v1/webhooks/xendit/{webhook_key}/` (`apps/payments/api_xendit.py:50-52`, `apps/payments/webhooks.py:65-113`);
   - the buyer's return page, which only asks the server to read the invoice at Xendit with the site's key, at most once every 5 seconds (`apps/pack/api.py:231-256`, `apps/pack/xendit.py:166-176`, `apps/payments/reconcile.py:106-122`);
   - the reconcile task every 15 minutes (`apps/payments/reconcile.py:26-62`, `config/settings.py:706-711`).
   Nothing the browser sends marks an order paid (`apps/pack/xendit.py:4-7`).
5. **Verified.** Status `PAID` or `SETTLED` with the exact amount and `PHP`: the Member is made now, the order becomes `verified`, benefits turn on, registration starts, and the buyer gets the "payment verified" email after commit (`apps/pack/xendit.py:246-272`, `apps/pack/buyer.py:49`). An `EXPIRED` invoice makes the order `xendit_expired` (`apps/pack/xendit.py:206-212`).
6. **Receipt.** Each event is one `XenditEvent` row with ids, a body hash and an outcome, never a body or a secret. It is unique per site and event id and cannot be updated or deleted (`apps/payments/models.py:128-156`).

The task and the webhook do nothing, and the webhook answers 404, while `XENDIT_ENABLED` is off (`apps/payments/webhooks.py:67-68`, `apps/payments/reconcile.py:27-28`, `apps/payments/tasks.py:1-9`).

## 2. Test and live key separation

**How a key is stored.** The owner saves the key and a webhook token on the dash Payments page (`PUT /v1/sites/{id}/payment-methods/xendit/`, `apps/payments/api_xendit.py:27-37`). Both are encrypted with Fernet under `PAYMENT_CREDENTIALS_ENCRYPTION_KEY` and stored as ciphertext only (`apps/payments/crypto.py:14-42`, `apps/payments/services.py:340-370`, `config/settings.py:240`). Nothing returns or logs a plaintext (`apps/payments/crypto.py:1-3`, `apps/payments/xendit_client.py:1-3`). Before saving, one `GET /balance` at Xendit proves the key works (`apps/payments/xendit_client.py:94-96`, `apps/payments/services.py:354-360`).

**How test and live are told apart.** Only by the key's prefix, read once at save: `xnd_production_` is `live`, `xnd_development_` is `test`, `xnd_public_` is refused (`apps/payments/services.py:54,306-312`). The result is kept in `SiteXenditCredential.key_mode` (`apps/payments/models.py:111`, written at `apps/payments/services.py:365`).

**What stops a wrong key in the wrong place.** At save time only (`apps/payments/services.py:315-325`, error text at `:58-59`):

| `APP_ENVIRONMENT` | Test key | Live key |
|---|---|---|
| `production` | refused | accepted |
| any other name (staging) | accepted | refused, unless the site's public id is in `XENDIT_LIVE_KEY_SITES` |
| empty (local run) | accepted only while `DEBUG` is on | accepted only while `DEBUG` is on |

`APP_ENVIRONMENT` is read from that variable, else from the older `RAILWAY_ENVIRONMENT_NAME` (`apps/common/environment.py:7-15`, `config/settings.py:248`).

`XENDIT_LIVE_KEY_SITES` is the live-sites guard added in release #188: a comma-separated list of site public ids, empty by default, read at `config/settings.py:800` and used at `apps/payments/services.py:324,328-332`. It matters on non-production environments only. Production and local runs ignore it. It is set by the Manager after Coach Ed approves; never on production.

**The fake is local only.** `XENDIT_FAKE` has no effect unless `DJANGO_DEBUG` is true and `APP_ENVIRONMENT` is empty (`config/settings.py:249-251`); `check --deploy` raises `payments.E002` if it is set anywhere else (`apps/payments/checks.py:21-33`). `payments.E001` stops a deploy that has `XENDIT_ENABLED` on with no usable encryption key (`apps/payments/checks.py:10-18`).

**Where nothing enforces separation.** See section 9, gaps 1, 2 and 3. In short: the mode is checked at save only, never when the key is used. The webhook no longer trusts a posted PAID or SETTLED body (section 3, step 7a and gap 2).

## 3. Webhook validation

All in `apps/payments/webhooks.py`, in this order:

1. 404 while `XENDIT_ENABLED` is off (`:67-68`).
2. The path carries the site's random `webhook_key` (`apps/payments/models.py:98-99,113`). 404 for an unknown key, a site with no stored token, a deleted site, or a site that is not Santé (`:69-74`).
3. The token header `x-callback-token` is compared with that site's own decrypted token using `hmac.compare_digest`. A mismatch is 401 `invalid_token` and logs `xendit webhook refused site=<id> code=invalid_token` (`:77-83`). An unreadable encryption key answers 503 (`:78-79`).
4. Body cap 64 KB (413), then JSON parse. A missing `external_id` or `status` is 400 (`:26,84-99`).
5. **Site matching.** The order is found by (this site, `xendit_external_id`) only, so an event verified for one site cannot touch another site's order (`apps/pack/xendit.py:186-192`). A reference that is not found is recorded as `no_match`.
6. **Reference prefix.** An `external_id` that does not start with `np-` is not a pack reference and is recorded as `no_match` (`apps/pack/xendit.py:298-302`, `apps/pack/constants.py:104`, `apps/payments/webhooks.py:38-41`).
7. **Duplicates.** The event id is the `webhook-id` header, else `invoice_id:status`. A repeat answers 200 and changes nothing (`:100-102,108-109`, constraint `apps/payments/models.py:145-147`).
7a. **PAID and SETTLED are re-read at Xendit (task z8uq9mqbcu, Coach Ed 2026-12-06).** The posted body is only a hint. After the duplicate check and before any transaction or lock, the server reads `GET /v2/invoices/{posted invoice id}` with the site's own key (`xendit_client.get_invoice`) and applies only Xendit's answer (amount, currency, status, `paid_at`, method and channel all come from the fetched invoice, never from the body). The fetched `external_id` and invoice id must equal the posted ones and the fetched status must be PAID or SETTLED.
   - Xendit cannot be reached (timeout, 5xx, 429, any unexpected error in the read): 500, nothing written, no event row; Xendit redelivers and the redelivery is handled as new.
   - Anything else that is not a confirmation (no usable key, no invoice id in the body, a 401, Xendit does not know the invoice such as a test-mode invoice id under a live key, a different `external_id`, fetched status PENDING/EXPIRED): nothing is applied, an event row is recorded with outcome `unverified` (its id is the event id plus `:unverified`, so it never blocks the real event or the reconcile run), the answer is 200, and one warning `xendit webhook unverified site=<id>` is logged (site id only). The same delivery again is a duplicate (200); a later delivery that Xendit does confirm is applied.
   - `EXPIRED` and every other status are unchanged: applied or recorded from the body with no Xendit call.
8. Any other failure answers 500 and logs `xendit webhook failed site=<id>`, so Xendit redelivers (`:110-112`).
9. **Amount.** The paid amount and currency must equal the order's frozen price and `PHP`, else the order goes to `xendit_mismatch` (`apps/pack/xendit.py:235-245`).

The webhook URL is `https://<api host>/v1/webhooks/xendit/<webhook_key>/`. The key is made at the first save and kept after a key removal (`apps/payments/services.py:373-389,422-425`).

## 4. Per-site control and the kill switch

There is no per-site allowlist for Xendit in production. A live site is controlled by what is saved for it, plus one platform switch. Only these exist today.

| Switch | Who | Where | What it does |
|---|---|---|---|
| `XENDIT_ENABLED` unset or not `1` | Operator (Manager, with Coach Ed's approval) | Environment variable on the `api`, `worker` and `beat` services (`config/settings.py:239`) | Xendit is off for ALL sites. The owner routes answer 404 (`apps/payments/services.py:113-115,335-337`), the checkout no longer offers it (`:128-141`), placement refuses with 409 `method_unavailable` (`apps/pack/placement.py:153-160`), the webhook answers 404 (`apps/payments/webhooks.py:67-68`), reconcile and read-once do nothing (`apps/payments/reconcile.py:27-28,111-112`), and `/readyz/` `xendit_queue` reads true (`apps/health/views.py:133-134`). |
| Owner's Xendit switch | Site owner | Dash Payments page, `PATCH .../payment-methods/` `xendit_enabled` (`apps/payments/services.py:150-175`) | Off for one site. The checkout stops offering it (`apps/payments/services.py:128-133`). It can only be turned on with a working key (`:162-163`). |
| Remove the key | Site owner | `DELETE .../payment-methods/xendit/` (`apps/payments/api_xendit.py:40-47`) | Blanks the key and the mode and turns the owner switch off. The webhook key and webhook token stay, but with no key a real PAID callback cannot be re-read: it is recorded `unverified` and nothing is applied (`apps/payments/webhooks.py:51-52,99`), and reconcile skips the site (`apps/payments/reconcile.py:35-36`). A buyer who pays an open invoice after the key is removed gets no order applied (the money sits in the owner's Xendit); the order expires on its window (`apps/payments/services.py:373-389`). Remove a key only when no invoice is open (invoices last 24 hours), or save a new key: reconcile then applies the payment within the read window. |
| Key failed | Automatic | `mark_key_failed` on a 401 from Xendit (`apps/payments/services.py:403-419`) | Xendit stops being offered for that site until a new key is saved. The owner gets one email, if the owner's email is verified. |
| Owner's "Bank or e-wallet transfer" switch | Site owner | same PATCH, `direct_enabled` (`apps/payments/services.py:128-133`) | Turns the bank option off or on for a site. |

**What the buyer sees when Xendit is off.** The Xendit option is absent from the offered methods (`apps/sante/pack.py:43,52`). A buyer who still sends `pay_method=xendit` gets 409 `method_unavailable`, "Payment is not available right now." (`apps/pack/placement.py:159-160`, `apps/pack/constants.py:203`). If the site's bank transfer is still on with an account, the buyer pays by bank proof as before. If the bank option is also off or has no account, and Xendit is off, the pack is not available (`apps/sante/pack.py:52`).

**Cautions about switching off.**
- Switching `XENDIT_ENABLED` off while buyers hold open invoices means a payment they make is not applied while it is off: the webhook answers 404 and reconcile does not run. Xendit may redeliver. After it is back on, reconcile reads each waiting order until one hour after the invoice expiry, and a late authenticated `PAID` still applies to an expired order (`apps/pack/xendit.py:35,333-343`, `apps/pack/xendit.py:363-366`). Switch back on within that window, and check `awaiting_xendit` orders after.
- No operator-side switch for ONE site exists in the code I searched. The owner holds the per-site switch. Do not invent one; a per-site operator switch is a separate task (gap 4).

## 5. Monitoring

| What | Where | Meaning |
|---|---|---|
| `/readyz/` field `xendit_queue` | `apps/health/views.py:129-145,223` | False when an order is still `awaiting_xendit` after its sweep window plus one reconcile tick plus 15 minutes (`:36,139-143`). True while `XENDIT_ENABLED` is off. It is one of the checks the 5-minute `readyz` monitor watches (`docs/runbooks/monitoring.md`, api readiness row). |
| Reconcile cadence | `config/settings.py:706-711` | Beat queues `payments.xendit_reconcile` every 900 seconds; a tick not picked up in 15 minutes is dropped. It reads each waiting order older than 15 minutes (`apps/pack/xendit.py:333-343`), then expires orders past their window (`apps/payments/reconcile.py:61,65-76`). |
| Log `pack xendit payment needs attention site=<id> order=<id> kind=<kind>` | `apps/pack/xendit.py:59-62` | A payment that needs a person. Kinds: `several_invoices`, `second_invoice`, `superseded`, `other_invoice`, `amount_mismatch`, `contact_conflict`, `invoiceless_expired`, `window_expired`. |
| Log `xendit webhook refused site=<id> code=invalid_token` | `apps/payments/webhooks.py:82` | A callback with a wrong token. |
| Log `xendit webhook failed site=<id>` | `apps/payments/webhooks.py:111` | The event could not be applied; Xendit will redeliver. |
| Log `pack xendit invoice not created site=<id> order=<id>` | `apps/pack/placement.py:208` | The buyer paid nothing yet and sees Try again. |
| Logs `xendit reconcile read failed`, `... apply failed`, `... window expiry failed`, `... key-failed handling failed` | `apps/payments/reconcile.py:40,50,56,76,101,47` | A reconcile step failed and is retried next run. |
| Owner email "Your Xendit key no longer works" | `apps/payments/services.py:403-419` | The only message that leaves the system on a failed key. |

Logs carry site and order ids only, never a key, token, header or body.

## 6. Rollback

If a release breaks the Xendit checkout, in this order, with no production data touched:

1. Confirm it is Xendit and not the whole site: `/healthz/` and `/readyz/` (`apps/health/views.py`). The `xendit_queue` field is the Xendit one.
2. Roll back the release through the normal release path (`docs/runbooks/bunny-production.md`). Xendit orders already placed keep their state; nothing in a rollback deletes a row. Pack migrations are additive; a Xendit migration must never be reversed on production without Coach Ed.
3. If the code cannot be rolled back at once, turn Xendit off with the platform switch (section 4), after Coach Ed approves a production variable change. Buyers then get the bank-transfer option where the site has one on. Then see the caution in section 4 about open invoices.
4. A single site: ask the owner to turn Xendit off on the Payments page, or remove the key (section 4).
5. After the fix, turn it back on, then read the waiting orders: reconcile does this by itself within 15 minutes for orders inside the read window.
6. Never delete or edit an order, an event or a credential row to "fix" a state. Orders, events and evidence rows are append-only in this app (`apps/payments/models.py:150-156`).

## 7. Test-mode procedure (no real charge)

Use a Xendit TEST key (`xnd_development_...`) only.

**Local, fully fake (no network).** Needs `DJANGO_DEBUG=true` and no `APP_ENVIRONMENT`. The exact steps and environment variables are in `docs/runbooks/xendit.md`, section "Local preview with a fake Xendit". In short:
- `XENDIT_FAKE=1` sends every Xendit call to an in-memory fake (`apps/payments/xendit_client.py:64-66`, `apps/payments/fake_xendit.py:44-75`). A key containing `rejected` is answered 401, one containing `down` is answered unavailable (`:46-49`).
- The fake invoice page is `/fake-xendit/invoice/<id>/`, routed only in that local mode (`config/urls.py:47-49`, `apps/payments/fake_views.py:61-64`). Its buttons play Pay, Pay a different amount (PHP 1,000.00, which makes `xendit_mismatch`), and Let it expire. Pay and Expire POST the signed callback to the real webhook code with the site's own token (`apps/payments/fake_views.py:35-48,69-77`).
- Restarting the server forgets the fake invoices (`apps/payments/fake_xendit.py:22`).

**Staging, real Xendit test mode.** `APP_ENVIRONMENT` must be a named non-production value so only test keys save (section 2). Steps for the operator:
1. Confirm `XENDIT_ENABLED=1` and the encryption key on staging, and that `check --deploy` shows no `payments.E001` or `E002`.
2. On a staging Santé site, save a Xendit TEST key and a webhook token on the dash Payments page. Copy the webhook URL shown there into the Xendit TEST dashboard callback settings, with the same token. Switch Xendit on.
3. Place a pack order with "Pay online". Pay the hosted invoice with a Xendit test payment method from the Xendit test dashboard. Confirm the order becomes `verified` and a Member exists only after payment.
4. Check the failure paths in test mode: let an invoice expire, pay a different amount, and replay the same callback (it must answer 200 with no second effect).
5. Never use a live key on staging unless Coach Ed has approved the site in `XENDIT_LIVE_KEY_SITES`, and then it makes real charges.

This runbook did not run any of these steps.

## 8. Payment problems and who sees them

| State or event | Meaning | Where set |
|---|---|---|
| `awaiting_xendit` | Placed, not paid yet, or no invoice yet | `apps/pack/placement.py:174` |
| `xendit_expired` | The invoice expired unpaid, or no invoice was found in time, or the read window passed. The buyer can start a new checkout | `apps/pack/xendit.py:206-212,305-324,363-382` |
| `xendit_mismatch` | Money arrived and a person must decide. Two causes: the paid amount or currency differs from the order (`apps/pack/xendit.py:235-245`), or the buyer cannot be given an account because the contact was taken or the earlier member's contacts were released (`contact_conflict`, `apps/pack/xendit.py:249-254,286-295`). The event row says which, in `new` | `apps/pack/xendit.py` |
| `xendit_paid_superseded` (order event) | A second invoice was paid after the first, or a payment came on a closed order while the member has a newer live order, or the contacts were released. It is recorded and never applied | `apps/pack/xendit.py:198-202,218-231` |

**Who sees them today.**
- The buyer's return page says `waiting`, `no_invoice`, `paid`, `expired`, `mismatch` ("Under review") (`apps/pack/api.py:218-228`). Onboarding stays closed with 409 `payment_pending` until paid (`apps/pack/api.py:335-337`).
- The Subscriber does NOT see unpaid Xendit orders. By ruling ORDERS-ONLY-PAID (Coach Ed, 2026-12-03), `awaiting_xendit`, `xendit_expired` and `xendit_mismatch` are hidden from every owner list, count and by-id read (`apps/pack/owner_visible.py:1-16`, used at `apps/pack/api_owner.py:150,260`, `apps/pack/journey.py:70`, `apps/members/api_member_sales.py:133`). They remain in the database for the funnel, prospects, recovery and audit trail.
- The `xendit_mismatch` order counts as a pack order for the billing count (`apps/billing/meters.py:57-58`) and has a label in the panels (`apps/pack/panels.py:99`).
- The only operator signal is the warning log line in section 5.
- **There is no tool today to resolve a mismatch, release a held order, or refund.** The manual payment-resolution tool is planned in ClickUp z8uq9mbbkk and is gated and not built. Until it exists, a held payment is found from the logs and the database by an operator with Coach Ed's approval, and refunds are made at Xendit by the site owner, outside this system.

## 9. Gaps found (findings only, not fixed here)

1. **Mode is checked at save only.** `key_mode` is stored and shown (`apps/payments/services.py:365,433`) but never read when the key is used (`apps/payments/services.py:392-400`, `apps/pack/xendit.py:94`, `apps/payments/reconcile.py:34`). A live key saved on staging through `XENDIT_LIVE_KEY_SITES` keeps working after that site is removed from the list, and any key saved before an environment name changed keeps working. Only a new save is judged.
2. **Webhook and invoice mode (closed by task z8uq9mqbcu).** A PAID or SETTLED webhook is now re-read at Xendit with the site's own key, and only Xendit's answer is applied. A test-mode invoice id posted to a live site is not found under the live key, so it is recorded `unverified` and applied to nothing. What remains: `parse_invoice` still reads no live/test marker, and EXPIRED is still taken from the body (it can only expire an awaiting order of that site, never pay one).
3. **The only gate for live keys is the name `APP_ENVIRONMENT=production`.** A production host started with an EMPTY name, with `DEBUG` off, refuses both test and live keys. A production host started with a WRONG non-empty name (for example `prod`) accepts test keys only and refuses live keys, unless the site is in `XENDIT_LIVE_KEY_SITES` (`apps/payments/services.py:315-325`). The opposite error, a test host named `production`, would accept live keys and refuse test keys. Nothing cross-checks the name against the host or the database.
4. **No operator-side per-site kill switch, and no production per-site allowlist.** `XENDIT_LIVE_KEY_SITES` is staging only. In production the only operator control is the platform-wide `XENDIT_ENABLED`, which also turns off the webhook and reconcile, so payments on open invoices are not applied while it is off (section 4).
5. **No alert on a held payment.** `xendit_mismatch`, `contact_conflict`, `superseded` and `second_invoice` produce one warning log line (`apps/pack/xendit.py:59-62`) and nothing else. `/readyz/` `xendit_queue` covers only a stuck `awaiting_xendit` (`apps/health/views.py:129-145`). An invalid-token refusal, a failed key and a failed event are logs, and a failed key sends only the owner an email.
6. **A held order is invisible to the Subscriber** (`apps/pack/owner_visible.py:12-16`) while Xendit holds the money in the Subscriber's own account. No in-product tool resolves it (z8uq9mbbkk, not built). The buyer sees "Under review" with nothing to act on.
7. **Removing the key stops payments being applied.** `clear_xendit` blanks the key but leaves the webhook and token on (`apps/payments/services.py:373-389`). Since task z8uq9mqbcu a PAID callback is applied only from a re-read with the site's key, so with no key the callback is recorded `unverified` and nothing is applied (`apps/payments/webhooks.py:51-52,99`), and reconcile skips every site with no key (`apps/payments/reconcile.py:35-36`). A buyer who pays an open invoice after the owner removed the key gets no order applied, and the money is in the owner's Xendit. Mitigation: remove a key only when no invoice is open (invoices last 24 hours), or save a new key, after which reconcile applies payments within the read window.
8. **Key-failed state is recoverable only by the owner.** A 401 from Xendit (for example after the key is rotated or revoked) stops Xendit for that site until the owner saves a new key (`apps/payments/services.py:122-125,403-419`). The owner email is skipped if the owner's email is not verified.
9. **Hosting words in other docs are stale.** `docs/runbooks/xendit.md` and `docs/runbooks/pack.md` say "Railway" for environment variables, while the production rulings and `docs/runbooks/bunny-production.md` put production on Bunny. Verify where `XENDIT_ENABLED`, `PAYMENT_CREDENTIALS_ENCRYPTION_KEY` and `XENDIT_LIVE_KEY_SITES` are set before using either runbook.
10. **Not verified here.** Whether `XENDIT_ENABLED` is on in any environment, which sites hold a key, what mode those keys are, and whether a Xendit callback is configured. These need a read-only look at each environment, which this task did not do.
