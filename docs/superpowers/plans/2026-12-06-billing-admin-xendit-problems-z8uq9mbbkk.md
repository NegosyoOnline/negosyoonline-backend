# Approved

Coach Ed 2026-12-06: "Billing admin plan OK" / "do as what you recommended" (Q1 YES, Q2 YES).

---

# Billing admin z8uq9mbbkk — design / plan-audit packet (owner Xendit payment-problem tool)

Authority: BILLING-P5-REMAINING-GO (~15:0x) + BILLING-P5-SCOPE-A-OWNER "Billing P5 remaining: A, owner" (~17:5x), Coach Ed, 2026-12-06. Gate (task text): "Nothing here is built ... until Coach Ed approves this task's own design and plan audit." Base: origin/main 2129f65.

## The problem today (code facts)
- A Santé Membership Pack Xendit order goes to `xendit_mismatch` in two cases (apps/pack/xendit.py `apply_state`):
  - M1 wrong amount: Xendit reported a different amount or currency than the order's frozen price.
  - M2 contact conflict: the right amount was paid, but the buyer's mobile/email now belongs to someone else (or their contacts were released), so no member account could be made (`_hold_for_review`).
- Both are hidden from the store owner (owner_visible.py, ORDERS-ONLY-PAID). The buyer sees "Under review". Only a log line records them. Nobody can resolve them. The money is in the STORE's own Xendit account.

## What the owner gets (dash, Orders page)
1. A small notice above the Orders list, only when there is at least one: "Payment problems (N) — Xendit payments that need your decision. [Review]". These are NOT listed as orders and NOT counted in the tiles/filters (ORDERS-ONLY-PAID stays true).
2. "Payment problems" pop-up/panel (house styles), one card per order: order number, placed date, buyer name + contact (as on Orders), pack price, what Xendit reported (amount, currency, method/channel, Xendit invoice id), the problem in plain words ("Paid ₱X, the price is ₱Y" / "Paid in full, but the buyer's mobile/email is already used by another member"), and the history (events).
3. Actions per card (each needs a typed reason, min 10 chars; confirm step):
   - **Check Xendit again** (both): server-to-server read of the invoice with the store's key (existing reconcile.verify_invoice). If Xendit now reports the correct amount, the order is verified by the normal path. No money decision.
   - **Accept as paid** (M1 only): the owner confirms they keep the amount received as full payment for this pack (e.g. overpaid, or they accept a short payment). The order becomes Verified through the same path as a normal Xendit payment (member made, registration starts, buyer gets the usual "payment confirmed" notice). Refused if the member cannot be made (then it becomes M2).
   - **Fix buyer contact, then accept** (M2): the owner enters a new mobile and/or email for the buyer (same format checks as checkout); the system retries making the member; if it works the order is Verified as above, else the refusal reason shows and nothing changes.
   - **Close: refunded in Xendit** (both): the owner records that they refunded the buyer themselves in their Xendit dashboard, with the Xendit refund reference (required). Order becomes Closed.
   - **Close: not collected** (both): the owner records that Xendit shows the money was not actually collected / was reversed, with the Xendit reference (required). Order becomes Closed.
4. After any action the card leaves the panel; a verified order then shows in the normal Orders list.

## States
- New payment status `xendit_closed`, label "Closed" (owner) / buyer sees "This payment was not accepted. Please contact the store." Terminal: not live, so the buyer may order again; stays hidden from the Orders list (added to XENDIT_UNPAID).
- Transitions (only by this tool, only from `xendit_mismatch`, under the Site then order row lock + state_version, like review.approve): → `verified` (check again / accept / fix contact) or → `xendit_closed`. Nothing leaves `xendit_closed`. A webhook arriving later on a closed order is recorded as an event and changes nothing (same as superseded today), and is logged for attention.

## Audit record (immutable)
New append-only table `PackPaymentResolution` (cannot be edited or deleted, like PackProofDecision): site, order, action (`rechecked` / `accepted_as_paid` / `contact_fixed_accepted` / `closed_refunded` / `closed_not_collected`), result status, reason text, Xendit reference (refund/charge ref; required for closes), what Xendit reported at that moment (amount, currency, invoice id), the order's price, actor type/id/label (owner, same as approve/reject), created_at. Plus a `PackOrderEvent` per action so the order history shows it.

## API (owner only, same sign-in and site check as the existing pack-orders routes, throttled like approve)
- GET  /sites/{site_id}/pack/payment-problems/ → count + cards above.
- POST /sites/{site_id}/pack/payment-problems/{order_id}/recheck/  {state_version, reason}
- POST /sites/{site_id}/pack/payment-problems/{order_id}/accept/   {state_version, reason}
- POST /sites/{site_id}/pack/payment-problems/{order_id}/contact/  {state_version, reason, new_mobile?, new_email?}
- POST /sites/{site_id}/pack/payment-problems/{order_id}/close/    {state_version, outcome: refunded|not_collected, xendit_reference, reason}
Errors: 404 other site/not found, 409 stale/wrong status, 400 missing reason/reference.

## Migrations (under the standing staging rule once this plan is approved; production at his gate)
pack: one CreateModel (PackPaymentResolution) + choices-only AlterField (payment_status gets `xendit_closed`; event kinds get the new kinds). Additive, no data change.

## Builders and files
- BE builder: apps/pack (new resolution.py, api_owner.py routes, constants.py, models.py, migration, owner_visible.py, tests). Tests: each action and refusal, cross-site 404, stale 409, M1 vs M2 rules, closed is terminal, late webhook on closed changes nothing, audit row immutable, list never shows non-mismatch orders, Orders list/counts unchanged.
- FE builder (after BE API is fixed): dash Orders notice + Payment problems panel (pack-orders.js area), house dropdown/buttons/colours.
- Overlap: SANTE owns the Orders page work; its ORDERS rework is merged (#258). Manager to confirm no open SANTE branch on apps/pack owner routes or dash pack-orders before start.
- Local visual packet for Coach Ed before READY (fake Xendit, local test orders only).

## Explicitly NOT done
- Never charges, never refunds, never creates a new Xendit invoice or calls any Xendit write API. Refunds are done by the owner in Xendit; the tool only records them.
- No HQ/staff tool; no Django admin.
- Subscription billing items (needs_review PaymentAttempt, released, OperatorFinanceGrant, G4a) — still parked.
- No automatic email to the buyer on Close (the store contacts the buyer); "Accept" sends the existing payment-confirmed notice only.
- Late payments on an already closed/replaced order (`xendit_paid_superseded` events, status unchanged) are NOT in this tool (see question Q1).
- No live keys, switches, prod data or spending.

## Questions for Coach Ed (with recommendation)
- Q1: include late payments on replaced/closed orders (money arrived on an order that was already superseded) in the same panel, with only "Close: refunded in Xendit"? Recommend YES (same money-in-your-Xendit problem, same audit), small addition.
- Q2: allow "Accept as paid" for a SHORT payment (less than the price)? Recommend YES with the reason required — it is the owner's own money; overpaid and short both allowed.

## Approval sentence
"Billing admin plan OK" (add "Q1 no" / "Q2 no" to change a recommendation).

---

## Builder decisions (BE, z8uq9mqbbw)

- **Q1 late payments (L).** One card per unresolved `xendit_paid_superseded` event (an order with two such events shows two cards). The resolution row points at its event (`source_event`, unique), so each late payment is resolved once and leaves the list; the card carries `event_id` and close sends it back. L close is `refunded` only, records the resolution and an order event, and changes neither `payment_status` nor `state_version`. Superseded events from before this tool shipped also show as L cards.
- **Q2.** Accept allowed for short and over payments, reason (10 to 500 characters) required.
- **Webhook on a closed order.** `apply_state` records an `xendit_paid_superseded` event (`order_closed: true`), logs, and changes nothing else. It therefore appears as a new L card, so money arriving after a close can be recorded as refunded.
- **M1 vs M2.** Classified by the latest `xendit_mismatch` event (a `reason` key means contact conflict). `_hold_for_review` now adds a contact event when an M1 order later receives the right amount with a contact problem, so the case moves to M2. Accept on M1 that cannot make the member returns 409 `contact_conflict` and the order becomes M2 (the hold event is committed).
- **Recheck** reads the invoice (GET only) outside any lock, then applies it with `apply_state` under the Site then order lock. It bypasses the XenditEvent dedupe on purpose (an explicit owner action) and records no XenditEvent. Every recheck writes a `rechecked` resolution row, also when nothing changed.
- **Contact fix (M2).** Order without a member: the new mobile/email replace `buyer_mobile`/`buyer_email` and `buyer.attach_member` runs (same format and uniqueness checks as checkout); a refusal returns its error and saves nothing. Order whose member had its contacts released: both new values are required, checked with `contact_taken`/`require_free_elsewhere`, written to the member as pending/unverified with a `MemberContactAudit` row. An order whose member has working contacts answers 409 `wrong_case`. No mobile proof exists for a new number, so the member's mobile starts `pending` (the buyer confirms it after payment, as for any unproven number).
- **Accepted payments** have no method/channel (shown as not recorded), `paid_at` is the acceptance time.
- **Buyer payment-status** answers `not_accepted` for `xendit_closed` (FE copy: "This payment was not accepted. Please contact the store."). Member panel tone `att`.
- **Out of scope, flagged:** `apps/billing/meters.orders_in` still counts a closed order toward the monthly orders allowance (as it counted it when it was xendit_mismatch). Changing that is a billing decision.
