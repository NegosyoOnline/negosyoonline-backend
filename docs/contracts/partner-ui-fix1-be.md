# PARTNER-UI FIX1 backend contract (F2, F4, F5)

ClickUp z8uq9mpxgt, branch feat/partner-ui-u2-be. Ruling FIX1-F4-F5-F2-YES (Coach Ed, 2026-12-04). Every owner route is a
POST under `/storefront/v1/member/owner/` with the usual body `{host, token, visitor_ip?}` (the S0 owner gate: 404 for
anyone but the linked owner) and an unknown body key answers 400 `invalid_request`.

## F2. Funnel on the visit and on prospects

`POST /storefront/v1/visit/` (public, server-secret like the other visit routes)

| body field | type | note |
|---|---|---|
| host, visitor_ip, ref?, referrer? | as before | unchanged |
| **funnel?** | string | `"pack_page"` or `"upgrade_sale"`. Missing or any other value is `pack_page`. Never a 422. |

A new visit stores the funnel. A returning visit on `pack_page` that comes back with `upgrade_sale` becomes
`upgrade_sale`; it never goes back. Existing rows are not changed (default `pack_page`).

Prospect `source` (member `partnership/` prospects, and the owner Store Prospect List `pack/journey/prospects/`):

1. an order of package `sale_a` or `sale_b` is `"upgrade_sale"`;
2. otherwise the visit's funnel (`"pack_page"` or `"upgrade_sale"`).

Channel rows (`webchat`, `email`, `messenger`) keep their provider key. The field is still `source`, now a key, not a label.

## F4. "My referrals" on the owner's Store Contacts

* `contacts/` body gains **`referrals?: boolean`**. `true` keeps only the contacts whose number is a member of this
  store referred by the owner's own member (`Member.referred_by` = the owner). Missing or `false` is every contact.
  It combines with `group`, `q`, `cursor`, `limit`. The answer shape is the same; `count` is the filtered total.
* `contacts/status/` answers `{contacts, count, max, referrals}`. **`referrals`** is the number of such contacts,
  for the sidebar count. (This is the one owner-only field; the dash status has no `referrals`.)

## F5. SMS Marketing for the owner

**Inbox.** Nothing new. The S3 routes already take the SMS-only filter:

* `inquiries/conversations/ {channel: "sms"}` lists text conversations only (`"nosms"` is every other channel);
  `unread_total` follows the filter. `inquiries/unread/ {channel: "sms"}` is the SMS unread count.
* thread: `inquiries/conversations/{ref}/`; reply: `inquiries/conversations/{ref}/reply/ {text, idempotency_key}`;
  start a text: `inquiries/sms/compose/ {member_id | contact_id, text, idempotency_key}`; `inquiries/sms/status/`.

**Settings.** There is no separate dash `/sms/settings/`; the store's SMS switch lives with the channel switches of the dash
`GET/PUT /sites/{site_id}/inquiries/channels/` (`InquirySmsSettings.enabled`). The owner gets the same two calls:

* `inquiries/channels/` (existing, read): `{webchat_enabled, email_enabled, sms_enabled, sms_available, paused_until,
  webchat_available, contact_inbox_available, ...}`.
* **new** `inquiries/channels/update/` body `{webchat_enabled?, email_enabled?, sms_enabled?, paused_until?}`
  (all optional; `paused_until` null clears the pause, must be in the future and within 90 days, else 422 `invalid`;
  `sms_enabled` answers 404 while the text switch or its tables are off). It answers the same object as the read.
  Same function and validation as the dash PUT. Rate limit: the dash write bucket (20 per hour per account).

There is no forwarding-phone setting per store in the model (`InquirySmsSettings` holds `enabled` only), so none is exposed.

## F6 (FIX-2). SMS Marketing parity with the subscriber dash

Ruling PARTNER-UI-UPDATE-1-FIX-2 (Coach Ed, 2026-12-04). Same service functions, validation, rate limits and audit as the
dash routes; no migration, no new model field. Every route is a POST with `{host, token, visitor_ip?}`; unknown keys 422/400
as the neighbouring routes.

**1. Distributor close/reopen** (`/storefront/v1/member/sms/`, distributor gate, `write` bucket)

* `conversations/{ref}/close/` and `conversations/{ref}/reopen/`, body `{}` -> `{ref, status: "closed"|"open", unread}`
  (the dash's answer). Only the distributor's own conversation; anyone else's, the store's, a bad ref: 404 `not_found`.
  Idempotent. No live-stream event (the store stream never carries a distributor's conversations).
* `conversations/{ref}/` (thread) now also answers `status` (`"open"|"closed"`).

**2-5. Owner SMS gateway** (`/storefront/v1/member/owner/`, owner gate: 404 for anyone but the linked owner; 404 while the
gateway/site-line switches are off or the store has no line; 403 `billing_only`). Body `{host, token}`.

| route | extra body | answer |
|---|---|---|
| `sms-gateway/` | | `{server_address, device \| null, step_up: {channels: ["email","mobile"?], email_masked, mobile_masked}}` (`mobile_masked` is `""` without a verified mobile; `channels` is `[]` while ACCOUNT_EMAIL_CHANGE_HARDENED is off) |
| `sms-gateway/register/` | | 201 `{server_address, device, token}`; 409 `phone_exists` |
| `sms-gateway/rotate/` | `step_up_code` | `{server_address, device, token}`; `step_up_required` without a good code; 409 `phone_disabled` / `no_phone` |
| `sms-gateway/disable/` | | `{server_address, device}`; 409 `no_phone` |

429 `rate_limited` on the write routes (the dash bucket `sms-line-write`, 20 per hour per Account). The token is only in the
register/rotate answer, never logged or audited. Every answer is `Cache-Control: no-store`.

**6. Step-up for rotate** `sms-gateway/step-up/` `{channel: "email"|"mobile", purpose: "sms_line_rotate"}` -> `{sent: true}`.
Same `send_step_up` as the dash, for the store's own Account (the Account the owner routes already act as, bound to the
linked owner by the S0 link): the code goes to that Account's email or verified mobile. Only the purpose `sms_line_rotate`
is accepted here (400 `invalid_request` otherwise); `step_up_channel_unavailable` and the dash's resend limits apply.

**7. Prospects drawer lookup** `inquiries/conversations/` body gains `contact_mobile?` (E.164, `09xxxxxxxxx` or `9xxxxxxxxx`,
normalised by `normalise_ph_mobile`) and `contact_email?` (exact, case-insensitive). Combinable with `channel`, `q`, `status`...;
bad values 422 `invalid` with `fields`; empty or missing is no filter. Same answer shape.
