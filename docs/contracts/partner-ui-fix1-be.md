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
