# Santé members runbook

ClickUp z8uq9me7x8 (Membership Package slice PK2). A Santé Member is the buyer of one Santé site: a new kind of identity, per site, never a NegosyoOnline Subscriber `Account`. App: `apps/members`. Routes: `/storefront/v1/member/…`, behind the storefront credential.

## The switch

| Where | Name | Meaning |
|---|---|---|
| Railway `api` | `MEMBERS_ENABLED` | `1` turns the four routes on. Unset: they answer the 404 of an unknown site and no member table is read or written. Needs `STOREFRONT_ENABLED=1` and the storefront secret too. |
| Railway `api` | `REDIS_URL` | Recommended before the switch is turned on. Sign-in codes are database rows and need no Redis. The request throttles and the per-site flood monitor use the Django cache; without `REDIS_URL` that cache is each process's own memory, so those limits are per Gunicorn worker. `manage.py check --deploy` reports `members.W001` when the switch is on and `REDIS_URL` is not set. |

Migration `members.0001` (tables for members, sessions, sign-in challenges, recovery checks, contact audits and security holds) must be applied in an environment before the switch is turned on there. It is run by the coordinator on staging after merge; never on production without Coach Ed.

## Routes

All are `POST`, JSON, `Authorization: Bearer <STOREFRONT_SERVER_SECRET>`, answers `Cache-Control: no-store`, and set no cookie. The storefronts server holds the visitor's cookie and the browser `binding` (16 to 200 characters, opaque, the same value for every step of one sign-in) and passes the raw session token as data. Signed-in change-mobile and change-email are built (`apps/members/api.py`). The Subscriber recovery routes (`/v1/sites/...`) are listed under Subscriber recovery below.

| Route | Body | Answer |
|---|---|---|
| `member/signin/request/` | `host`, `visitor_ip`, `binding`, `contact` (an email or a `+639` mobile) | `{"step", "message", "offer_email"}`; the same generic answer for a member, a stranger and a member of another site; 429 on a cooldown or limit; 400 `invalid_request` for a malformed contact or binding |
| `member/signin/resend/`, `member/signin/accept-email/` | `host`, `visitor_ip`, `binding` | the same answer shape |
| `member/signin/verify/` | `host`, `visitor_ip`, `binding`, `code` | `{"token", "member"}`; the token is shown once. 400 with a code such as `invalid_code` or `code_expired` |
| `member/me/` | `host`, `token` | `{"member"}`; 401 `member_session_invalid` |
| `member/signout/` | `host`, `token` | `{"status": "signed_out"}`, also for a token that is already gone |

Account settings (z8uq9mpgyw, `apps/members/api_account.py`, logic in `account_settings.py`), all `POST` with `host`, `token`, `visitor_ip`: `member/account/` (extended with profile, alt email, `has_avatar`, `setup`, `legal`, `address`), `account/profile/` (`full_name`, `gender`, `birth_date`), `account/avatar/` (multipart `image`, JPEG/PNG/WebP up to 5 MB, re-encoded to a square JPEG in the private store, key `member-avatars/<site>/<member>/...`), `account/avatar/read/`, `account/avatar/delete/`, `account/contact/{mobile|email|alt_email}/...` (the Security check gate and the new value, `contact_gate.py`), `account/legal/accept/` (`document` terms or privacy, `version` = the policy set's `POLICY_VERSION`). Needs migration `members.0010`.

An unknown host, a host that is not a served Santé site, and the switch off all answer `404 {"error": {"code": "not_found", "message": "Not found."}}`.

## Subscriber recovery routes (ClickUp z8uq9mek5y)

Owner session (not the storefront secret), `apps/members/api_owner.py`, prefix `/v1/sites/{site_id}/members/`. Gated by `MEMBERS_ENABLED` (off: every route 404, signed in or not); a missing, foreign or non-Santé site is 404, a Billing-only site 403. Every answer is `Cache-Control: no-store` and carries masked contacts only. Ids are public ids; a member of another site is 404.

| Route | Purpose |
|---|---|
| `GET members/?q=` | Search by name, mobile or email (2+ characters, 20 rows). |
| `GET members/by-order/?ids=` | The member row (masked contacts, running hold) for each Membership Package order id. |
| `GET members/{id}/recovery/` | Member row, checklist items with what the store holds, hold, recent recoveries, failed checks, `locked`. |
| `POST members/{id}/recovery/check/` | `{answers: {item: matched\|not_matched}}` records the owner-attested check (15 minutes, single use). |
| `POST members/{id}/recovery/` | `{check_id, new_email, new_mobile?}` saves the new contact as pending, starts the 24-hour hold, revokes sessions, tells the old contacts. |

Limits per account: search 60 per 10 minutes, check 10 per hour, recover 5 per day (cache; per process without `REDIS_URL`). There is no per-member lock: failed checks are audited and limited only by the per-account check rate, and a recovery during a running hold restarts the 24-hour hold and notifies the old verified contacts again (the Subscriber owns the recovery of their members, Coach Ed 2026-11-13). A closed member is 409 `member_closed`. While texts are off (`sms.available()` false) `new_email` is required (422 `email_required`), because a mobile sign-in goes to the old email. The Membership Package order number is a checklist item when the member has an order (`apps/pack/recovery_item.py`). No migration.

## Training routes (ClickUp z8uq9mezdj)

The Subscriber writes the courses, modules, lessons and live trainings of their own site in the dash; there is no HQ authoring and no content shared between sites. Code: `apps/training/api_owner.py` (owner) and `apps/training/api.py` (member reads). Owner routes sit under `/v1/sites/{site_id}/training/`, behind the same gates as the notices (owner session, Santé site, Billing-only 403, 404 while `MEMBERS_ENABLED` is off) and answer `Cache-Control: no-store`. A foreign id is the same 404 as a missing one.

| Method and path | Body | Answer |
| --- | --- | --- |
| `GET courses/`, `POST courses/` | `title`, `slug?`, `description?`, `order?`, `active?` | `{courses}`; 201 course |
| `POST courses/reorder/` | `ids` (every course) | `{courses}` |
| `GET`, `PATCH`, `DELETE courses/{course_id}/` | PATCH: any of the create keys plus `archived` | course + `modules[].lessons[]`; course; `{status}` |
| `POST`, `DELETE courses/{course_id}/image/` | multipart `file` (JPEG, PNG, WebP, 2 MB) | course |
| `POST courses/{course_id}/modules/`, `POST .../modules/reorder/` | `title`, `order?`, `active?`; `ids` | 201 module; `{modules}` |
| `PATCH`, `DELETE modules/{module_id}/` | any of `title`, `order`, `active` | module; `{status}` |
| `POST modules/{module_id}/lessons/`, `POST .../lessons/reorder/` | `title`, `duration?`, `description?`, `video_url?`, `order?`, `active?`; `ids` | 201 lesson; `{lessons}` |
| `PATCH`, `DELETE lessons/{lesson_id}/` | any of the lesson keys | lesson; `{status}` |
| `POST`, `DELETE lessons/{lesson_id}/image/` | multipart `file` | lesson |
| `GET`, `POST live/` | `title`, `starts_at` (with time zone), `duration_minutes?`, `description?`, `join_url?`, `active?` | `{live}`; 201 live |
| `PATCH`, `DELETE live/{live_id}/` | any of the live keys | live; `{status}` |
| `POST`, `DELETE live/{live_id}/thumbnail/` | multipart `file` | live |

`video_url` must be an https embed link of YouTube, Vimeo or Bunny Stream; `join_url` an https link. Creating a live training that is active rings the bell of that site's members only. The member routes (`/storefront/v1/member/training/...`) read only the member's own site's content.

## Rules

- Ported from the approved TWCinc code (`otp.py`, `signin.py`, `sessions.py`, `holds.py`, `recovery.py`, `contact_change.py`). Codes are database rows (`MemberOtpChallenge`) bound to the browser binding; six digits, 10 minutes, 5 guesses, a resend inside the window reuses the code unless under 2 minutes is left, decoy rows make an unknown contact look like a member, and an advisory lock serialises one contact.
- Email is the code channel in this build. A mobile sign-in answers `sms_unavailable` until the SMS slice (PK2b) registers a transport with `hooks.register_sms_transport` (and owns the purposes in `apps/notifications/sms.py`). Other hooks: `register_contact_release`, `register_session_issued_hook`, `register_sign_in_sms_first`.
- `create_member` starts the email unverified, as in TWCinc, and the member's code goes by SMS (PK2b adds the transport; the switches stay off until then). Pass `email_state="pending"` for an email a code may verify. The first valid code marks it verified and writes a `first_verification` audit row.
- The answer to a request takes at least 1.5 s whoever asked. One visitor address may make 10 sends an hour and 30 verifications in ten minutes; the per-site monitor counts requests (300 an hour), logs one warning naming the site, and never refuses.
- A session is a random token; only its SHA-256 is stored with site and member. It runs 30 days and use never extends it. Every call re-reads the session and the member row, and a token only works on the site it was issued for. A contact change or recovery revokes the member's sessions.
- `create_member` refuses a contact that already belongs to a member of that site or of any other live site (the refusal never names the store).
- Nothing in a log line, an error or an answer carries a code, a token or an address beyond what the route returns.

## Retention

See `docs/runbooks/retention.md`: the `expired_member_sessions` and `expired_member_challenges` rules, and what disposal and export do to members.

## Turning it on (staging)

1. Merge and deploy. The routes are dark: with the credential, `POST /storefront/v1/member/me/` answers `404`.
2. The coordinator applies `members.0001` on staging (`docs/runbooks/migrations.md`).
3. Confirm `REDIS_URL` is set on Railway `api` (by name only) for shared throttles.
4. Set `MEMBERS_ENABLED=1`. The same call now answers `401 member_session_invalid` for a made-up token.

To go back, unset `MEMBERS_ENABLED`; the tables and their rows stay. See the warning in the retention runbook before leaving it off after real members exist.

## Distributor claim (ClickUp z8uq9mn1qg, BE-1)

Santé has two membership types: `member` (Membership Pack buyers, the default) and `distributor`. Existing TWC distributors are pre-loaded as invites (`DistributorInvite`: site, TWC `username`, `mobile`, optional `full_name` and `email`, `claimed_at`, `claimed_member`). A person claims their invite by giving the exact username and mobile, proving the mobile with a text code, confirming their name and giving an email. Code: `apps/members/claim.py`, routes in `apps/members/api.py`, helper `apps.members.types.is_distributor(member)`. Rulings: DIST-Q1-Q3 (distributors only; unclaimed rows never expire and are never deleted; no extra consent step).

### Switches (both default off; system checks `members.E001`/`E002` need `MEMBERS_ENABLED`)

| Name | Meaning |
|---|---|
| `DISTRIBUTOR_CLAIM_ENABLED` | `1` turns on the five claim routes (`status`, `request`, `resend`, `verify`, `finish`). Off: every claim route answers the 404 of an unknown site and no claim row is read. |
| `DISTRIBUTOR_SMS_ENABLED` | `capabilities.sms_marketing` of the member answer (true only for a distributor while on) and the `/storefront/v1/member/sms/` routes (z8uq9mn1r8, BE-2): off, every one answers the 404 of an unknown site; on, a member of type `member` gets 403 `forbidden`. They also need the store text and bulk switches (`INQUIRY_SMS_ENABLED`, `SMS_GATEWAY_ENABLED`, `SMS_SITE_LINES_ENABLED`, `STORE_BULK_SMS_ENABLED`; `STORE_CONTACTS_ENABLED` for contacts). See `docs/runbooks/sms-gateway.md`, "Distributor SMS Marketing". |

### Legacy claim through sign-in (ClickUp z8uq9mrr6p)

The claim starts from the sign-in box (Coach Ed, LEGACY-CLAIM-VIA-SIGNIN: check the registered mobile first, then the legacy invites). The sign-in takes a MOBILE only; there is no separate claim page. `POST signin/request/` answers with `next` (missing means `code_sent`), in this order after the usual prechecks and send limits:

1. A Member of this site holds the mobile, or (no Member holds it) the mobile is on an invite that a member claimed (`DistributorInvite.claimed_member`): the normal sign-in, `next: "code_sent"`, even when an unclaimed invite also exists. For the claimed-invite case the code goes to that member's own account contact, never the invite's, with the same channel rules as a member typing their own mobile, decided on the member's account mobile: PH mobile, SMS first and `offer_email` only when a verified email is on file; overseas mobile, the verified email, else `next: "no_email"` with the message-Cyra text and nothing sent. The same member is resolved again for `signin/resend/`, `signin/text/` and `signin/accept-email/`, and a correct code signs that member in. Any mobile on a Member (claimed or registered) always gets the normal sign-in (D1).
2. An unclaimed invite of this site has that mobile and `DISTRIBUTOR_CLAIM_ENABLED` is on: `step: "username"`, `next: "username"` ("Enter your TWC username to activate your account.").
3. Otherwise `step: "contact"`, `next: "not_found"` with a visible "This mobile number is not registered in our system." message (this includes a claimed invite with no `claimed_member` link). There is no `claimed` outcome any more.

Branches 2 and 3 write a decoy `signin` challenge (the limits still count) that stores the typed contact; all answers are 200.

`POST signin/username/` (body `host`, `visitor_ip`, `binding`, `username`; 404 while the switch is off) takes the contact from that stored challenge, never from the browser. Order: signed-out IP throttle, username 1 to 80 characters (400 `invalid_request` `fields.username`), `latest_recent` signin challenge (none: 400 `code_expired`), then 5 guesses per 10 minutes per site and contact (429). The invite is an unclaimed one of that contact with the username (case-insensitive). Answers are 200 with `next`: `username_mismatch` (also when the invite was claimed after the request); `no_email` (overseas mobile with no email on the invite, nothing sent; the message asks the person to message the page Cyra, the storefront adds the link); or `code_sent` with `channel` (`sms` or `email`) and `sent_to` (masked invite email, empty for SMS). A send runs the claim send limits (`claim:<invite mobile>`): a +63 invite is texted at its mobile, an overseas invite is emailed at its email. The SMS outage prechecks (503 `sms_paused` / `sms_unavailable`) apply only to an SMS send, so an overseas claim by email works while SMS is paused. Every answer, errors included, is padded to 1.5 s; no username or mobile is logged.

The proof is the ordinary `claim` challenge: `requested_contact` is `claim:<mobile>` and `target` is the mobile (SMS) or the invite email. The mobile is always read from `requested_contact` (`claim._proof_mobile`), so a claim row written by the old SMS flow still verifies and finishes. `claim/verify/` also returns `email_verified` (true for an emailed code) and `email_proof_required` (overseas and not emailed). At `finish`, an emailed code that proved the invite email makes that same email `verified` with no `email_verify` code; any other email follows the old rule. The mobile is marked verified only by an SMS code. The old `POST claim/request/` route is retired (F5, D5 reversed): it now answers 404, nothing in the frontend calls it, and the claim code is sent only by the sign-in username step. `claim/resend`, `verify`, `email/*` and `finish` stay. No migration.

**Addendum, mobile-only sign-in (SIGNIN-MOBILE-ONLY-EMAIL-FALLBACK, Coach Ed, 2026-12-10).** The member `signin/request/` and `signin/resend/` (not the pack buyer portal, which shares `signin.request_code` and keeps its old behaviour: `member_flow=False`) take a mobile number only. An email answers `400 invalid_request` `fields.contact` "Enter your mobile number.", the same for every address with no exception (F4: the store owner is a Member like any other and signs in by their own mobile; the old owner-email exception, `_owner_email`, is gone). Invites are matched by mobile only; an unknown mobile is `next: "not_found"` "This mobile number is not registered in our system." Every answer carries `next`: `code_sent`, `username`, `not_found`, `no_email` or `sms_down`. A PH member is texted first; `offer_email` is true only when a verified email is on file (the page then shows "Send to my email" after the resend countdown, which posts `signin/accept-email/`; that email code verifies the member as before). An SMS outage (nothing sent) answers `next: "sms_down"` with `offer_email` true only when an email is on file. An overseas member gets the code by email when a verified email is on file; otherwise nothing is sent and the answer is `next: "no_email"` with the "message our page Cyra" text.

**Sign-in answers carry `sent_to` (Coach Ed, 2026-12-10, reversing the no-address choice).** `signin/request/`, `signin/resend/` and `signin/accept-email/` return `sent_to`: the masked verified email (`l***@example.test`, `mask_email`) whenever the code in that answer went by email (overseas request or resend, the PH "Send to my email" step, the SMS-outage "Email me a code" step), and `""` for an SMS send and every no-send, decoy, `not_found`, `username`, `no_email` or `sms_down` answer. The full address is never returned or logged. No migration.

### Claim routes

All `POST`, JSON, storefront bearer secret, `Cache-Control: no-store`, no cookie. Every body carries `host`, `visitor_ip` and `binding` (16 to 200 characters, the same browser binding as sign-in). Under `/storefront/v1/member/claim/`.

| Route | Extra body | Answer |
|---|---|---|
| `status/` | none (only `host`) | `200 {"enabled": true}`; `404` while the switch is off. Sends nothing, writes nothing, counts toward no limit. For showing the "Activate your account" link. |
| `request/` (RETIRED, answers 404; see above) | `username`, `mobile` (any `09...`/`+639...` form) | `200 {"step": "code", "message": "If these details match an invited distributor, we sent a code to the mobile number."}` for **every** outcome (match, wrong username, wrong mobile, unknown, already claimed). A code goes by SMS to the invite's mobile only on an exact match (username case-insensitive, mobile normalised) with an unclaimed invite; every other input writes a decoy challenge and sends nothing. Padded to 1.5 s like sign-in. |
| `resend/` | none | the same answer. A decoy stays a decoy; a real code is sent again (same code inside its 10 minutes). |
| `verify/` | `code` (6 digits) | `200 {"ticket": str, "full_name": str, "email": str}`. `full_name` and `email` are the invite's (either may be `""`), to prefill the finish step. The ticket is valid 15 minutes, only with the same `binding`. Nobody is signed in yet. |
| `finish/` | `ticket`, `full_name` (1 to 120), `email` | `200 {"token": str, "member": {...}}` exactly like sign-in `verify` (the token is shown once). |

Errors: `404 not_found` (switch off, unknown or non-Santé host, `MEMBERS_ENABLED` off); `400 invalid_request` with `fields` (blank or too long username, malformed mobile, blank name, bad email); `429 rate_limited` (3 sends per 10 minutes and 10 per 24 hours per mobile, 60-second resend wait, per-IP limits); `503 sms_paused` "Please try again shortly." at the SMS ceiling, `503 sms_unavailable` with no SMS gateway (the same for every input, decided before any lookup); `400 wrong_code`, `code_burned` (5 wrong guesses), `code_expired` (also a bad or foreign ticket or binding); `422 claim_refused` at finish: the invite was claimed already, or the mobile or email is in use on another live Site, or the email is taken on this Site. It never says which field.

`finish` does everything in one transaction under the Site lock: it creates the Member (type `distributor`, source `distributor_claim`, mobile verified by the code, email `pending`, so the first sign-in code to it verifies it), or, if a Member of this Site already has that mobile, switches that Member to `distributor` (name, email and orders are kept; the email typed is ignored), marks the invite claimed, and opens a 30-day member session. A claimed row can never be claimed again.

### Member answers

`member` objects (sign-in `verify`, claim `finish`, `me/`) now also carry `membership_type` (`"member"` or `"distributor"`) and `capabilities: {"sms_marketing": bool}` (true only for a distributor while `DISTRIBUTOR_SMS_ENABLED` is on). The owner members API row (`/v1/sites/{site_id}/members/...`) carries `membership_type`.

### Distributor rank (display only, ClickUp z8uq9mn6nu)

`DistributorInvite.rank` (nullable; migration `members.0007_distributorinvite_rank`, additive) is the single source of a distributor's rank; there is no copy on `Member`. The six TWC ranks in ladder order: `director` Director, `senior_director` Senior Director, `executive_director` Executive Director, `gold_ed` Gold ED, `platinum_ed` Platinum ED, `diamond_ed` Diamond ED (`services.RANKS`). No commission, payout, recruit count or requirement logic hangs on it. `member` objects carry a read-only `rank`: the rank of the invite the member claimed, else `null` (pack members, and distributors with no rank, are "Not ranked yet"). No member route changes it.

Import: the optional 5th CSV column `rank` takes a label or code, case-insensitive with spaces collapsed ("Gold ED", "gold ed", "gold_ed"). Blank keeps the existing rank on a re-import (none on a new row); a different rank updates it (the list wins; the owner can change it again). An unknown label refuses that line (`unknown_rank`, nothing written for the row, line number reported, the value never printed).

Owner change: `services.set_distributor_rank(site, invite_public_id, rank, actor)` (site-scoped: another site's invite is not found; `rank` is a code or `None`, else a validation error on `rank`) writes audit `members_distributor_rank_changed` with the invite public_id and old/new codes only. The HQ Distributors page wires the site-scoped PATCH.

Owner edit (LEGACY-DIST-EDIT, LEGACY-DIST-TABLE-REWORK, LEGACY-DIST-CLAIMED-FIELDS): `services.edit_distributor(site, invite_public_id, data, actor, via="")` edits first_name, last_name, mobile, username, rank, sponsor_username and diamond_username of one row. An omitted key keeps its value; a blank mobile keeps the mobile; rank `""` clears. Validation and field errors (keys are the request keys) as Add; username unique per site ignoring case and mobile unique per site, the row's own allowed. Unclaimed row: a username change cascades in the same transaction (`referral._cascade`: the site's invites whose sponsor/diamond username equals the old one, any case, take the new). Claimed row: name, rank, sponsor and diamond are editable; a username change moves the Member's `referral_username` through `referral._change_username` (same checks and cascade, also writes `members_referral_username_changed`) and the invite's username; a mobile that differs from the invite's or the Member's number answers 400 `fields.mobile` "This member changes their mobile number in their own Account." A rank change goes through `set_distributor_rank` (own audit entry, claimed member's auto-groups). 404 for an unknown or foreign invite; a no-change save answers 200 with no audit. Audit `members_distributor_edited` holds the invite public_id, the changed model field names, `via` and for a cascade `invites_updated`/`invite_ids`: never a username, mobile or name. Only the Santé owner storefront routes add a full `mobile` to each Legacy row (the claimed Member's number, else the invite's); the dash/HQ rows stay `mobile_masked`; no-store, never logged or audited.

### Legacy Subscribers: one list, Affiliate is a Rank (LEGACY-SUBSCRIBERS-ONE-PAGE, Coach Ed 2026-12-07)

The owner page "Legacy Distributor" is now "Legacy Subscribers": ONE list and one table with a Rank column (the Distributors / Legacy Affiliates pills are gone). **Affiliate is a value of Rank in the UI, the API and the import only.** It is stored as `DistributorInvite.membership_type = affiliate` with `rank = NULL`; `DISTRIBUTOR_RANKS`, `RANK_CODES` and the models are unchanged and there is no migration. The list answer's `ranks` is the six ranks plus `{code: "affiliate", label: "Affiliate"}`, and an affiliate row is output as `rank: "affiliate"`, `rank_label: "Affiliate"`. `GET .../members/distributors/` takes no `type` filter now (an old `type` is ignored) and `counts` cover the whole list.

- Add / Edit: the Rank dropdown includes Affiliate. Editing an UNCLAIMED row to Affiliate sets type affiliate and clears the rank; a real rank (or a cleared one) on an unclaimed affiliate row sets type distributor. A claimed row is never switched (a different rank class answers 400 on `rank`). Sponsor and diamond are stored for every row. The optional `type` key still works for an old caller; a `type` that disagrees with Rank Affiliate is refused.
- Import (owner layout `username,mobile,first_name,last_name,type,rank,sponsor_username,diamond_username`): Rank `Affiliate` (any case or spacing) means type affiliate, no rank. A `type` column that disagrees (for example `distributor` with Rank Affiliate) refuses the row as `conflicting_type` ("Rank Affiliate and Type disagree..."). A real rank with a blank type on an existing unclaimed affiliate row moves it to distributor. The roster layout (`account_type`) and the old positional layout read as before; `--type affiliate|distributor` stays as a filter.
- Claim is unchanged: it follows the invite's `membership_type`, and an affiliate invite never downgrades a member or distributor who already holds a type.

### Loading the list: `members_import_distributors`

```
manage.py members_import_distributors --site SITE_PUBLIC_ID --file /path/outside/the/repo/list.csv            # dry run (default)
manage.py members_import_distributors --site SITE_PUBLIC_ID --file ... --apply --operator STAFF_USERNAME
```

CSV columns in order: `username`, `mobile`, `name` (optional), `email` (optional), `rank` (optional); a first line starting `username` is a header. Refuses a file inside the repository work tree and a site that is not a Santé site. The dry run does the whole run in a transaction and rolls it back. Upserts by (site, lower(username)); never touches a claimed row; a re-run reports every row `unchanged`. An invalid email is reported (`invalid_email`) and the row is imported without it. It prints counts (`new`, `updated`, `unchanged`, `already_claimed`, `invalid_mobile`, `invalid_row`, `duplicate_in_file`, `mobile_used_by_another_invite`, `invalid_email`, `unknown_rank`) and rejected line numbers, never a name, username, mobile or email. `--apply` writes one `members_distributors_imported` audit entry with the counts and the operator. The list file is never committed. **Production import only on Coach Ed's explicit OK after the dry-run counts.** Staging: fake rows only.

Migration `members.0006` (adds `Member.membership_type`, widens `Member.source`, adds the `claim` code purpose and the `DistributorInvite` table) is additive; apply it on an environment before turning either switch on there.

### Distributors list (owner, read-only)

`GET /v1/sites/{site_id}/members/distributors/?state=all|claimed|unclaimed&q=&page=` in `apps/members/api_distributors.py`. Same owner gates as the other owner members routes (`member_site`: 404 for a missing, foreign or non-Santé site, 403 Billing-only, 404 while `MEMBERS_ENABLED` is off, 401 signed out). Answer, `Cache-Control: no-store`:

```
{"counts": {"invited": n, "claimed": n, "unclaimed": n},
 "distributors": [{"username", "name", "mobile_masked", "membership_type", "claimed_at", "member_id"}],
 "page": 1, "has_more": false}
```

`counts` are always for the whole site, not the filter or search. Rows are in username order (case-insensitive), 20 a page; `q` matches the username or the name, case-insensitively, and a `q` that is a whole mobile (`09...`, `63...`, `+63...`, spaces or dashes, normalised like the import) also matches the invite's mobile or the claimed Member's mobile exactly (no partial digits; LEGACY-LIST-MOBILE-SEARCH); an unknown `state` means `all`. `mobile_masked` is `+63917***4567`, never the full number; `membership_type` is `"member"` or `"distributor"` (the claimed Member's; `"distributor"` while unclaimed); `member_id` is the claimed Member's public id, `null` while unclaimed. No export, no edit, no new data, no migration. Nothing is logged.

## Auto-fill Contacts groups (ClickUp z8uq9mn888, AUTO-GROUPS BE)

A store owner links up to four of the store's own Contacts groups to a Santé status. A linked group fills itself;
a person is in exactly one linked group and moves when their status changes. Groups that are not linked are never
touched. STOP and opt-out (DoNotText, InquirySmsOptOut, `promo_sms_ok`) are never read or written: a STOP'd member is
placed in their group and every bulk send still skips them at send time.

### Switch
`SANTE_AUTO_GROUPS_ENABLED` (default off). Off: the hooks do nothing, `PATCH .../groups/{id}/auto-fill/` is 404, the
group list has no `auto_fill` fields, the blocks below are dormant, the nightly reconcile returns at once and
`members_fill_auto_groups --apply` refuses. Migration `inbox/0006_contactgroup_auto_fill` (additive; depends on inbox 0005) must be
applied first; there is no members migration.

### Status map (`apps/members/auto_groups.py`, fixed; owner approved "Groups map OK", 2026-12-01)
| Person | Status |
|---|---|
| Distributor, no rank / Director / Senior Director | `distributor` ("Distributors") |
| Distributor, Executive Director / Gold ED / Platinum ED | `executive_director` ("Executive Directors") |
| Distributor, Diamond ED | `diamond_ed` ("Diamond ED") |
| Not a distributor, verified pack (`PackOrder.benefits_active_at` set) | `member` ("Members") |
| Anyone else (pending or rejected payment, no pack) | none |

A distributor who also bought a pack is a distributor. The rank is the one on the claimed invite.

### What runs when
`apps.inbox.auto_groups.member_changed(member, old_mobile=None)` runs after the commit and queues the Celery task
`inbox.sync_member_groups(member_id, old_contact_id)` (ids only, never a number). It never fails its caller. Called from: pack bank approval
(`pack/review.py`), Xendit paid (`pack/xendit.py`), claim finish (`members/claim.py`), `set_distributor_rank` (claimed invite only),
`confirm_pending_mobile` and the self-service mobile change (the old number leaves, the new one joins), and
`delete_member` (the contact leaves the linked groups; the contact row stays). `add_distributor` / `import_distributors` only create unclaimed
rows, which have no member, so they need no hook (the claim is the trigger). The site erasure removes the store's contacts and groups itself.

The sync matches the store contact by mobile (`owner_kind="site"`), creates it if missing (`auto_created=True`, `created_by_account` = the site's
account, name split from the member's full name), never overwrites an existing contact's name, and never touches HQ or distributor-owned contacts.

### Owner API
`groups_list` rows gain `auto_fill` and `auto_fill_label`. `PATCH /v1/sites/{site_id}/contacts/groups/{group_id}/auto-fill/` with
`{"auto_fill": ""|member|distributor|executive_director|diamond_ed}`. Linking queues `inbox.fill_site_groups` (replaces the linked groups' contacts with the
computed list); another group already holding the status is 409 `auto_fill_taken`; unlinking keeps the contacts as ordinary members.
For a linked group these are refused with 400 `auto_group`: manual add or an edit that changes it, upload into it, removing the group ("Turn off Auto-fill first."),
and deleting a contact that is in it. Rename is allowed.

### Fill and reconcile
- `manage.py members_fill_auto_groups --site SITE_PUBLIC_ID` is a dry run (counts: add, remove, move, create_contacts). `--apply` writes, in batches of 500
  contacts, needs the switch on, and is safe to repeat. Output holds counts only.
- Celery beat `inbox.reconcile_auto_groups` runs daily while the switch is on, for every store with a linked group, and logs counts only.
- Staging: run after the release, the switch and the owner's links. Production: only at Coach Ed's gate.

## Link a store owner to their own Legacy invite (`members_link_owner_invite`)
Purpose: the Partnership rank is the rank of the invite a Member *claimed*. An owner whose invite was never claimed through
the claim flow (row "Not yet claimed") shows no rank. This one-off command sets `claimed_member` and `claimed_at` on that
invite, exactly as `claim.finish` marks it, and refreshes the auto-groups. It never changes the rank or any other invite field.
The Member is always `site.owner_member`; the invite is the site's invite with that username (case-insensitive). Never matched by name.

Refuses (nothing written, non-zero exit): no owner or a foreign-site owner, invite not found (another site's is never found),
invite claimed by someone else, owner already claimed another invite of the site. Already linked to the same member exits 0.
Prints WARNINGS (not refusals) when the member's mobile or username differs from the invite's. Output: ids, codes and counts only.

Run from the `api` service shell (Railway SSH), never from a laptop against a hosted database. Dry run is the default:
```
python manage.py members_link_owner_invite --site <site_public_id> --username <invite_username>                      # dry run
python manage.py members_link_owner_invite --site <site_public_id> --username <invite_username> --apply              # link only
python manage.py members_link_owner_invite --site <site_public_id> --username <invite_username> --apply --as-claim   # link + member side
python manage.py members_link_owner_invite --site <site_public_id> --username <invite_username> --reverse            # dry run of the undo
python manage.py members_link_owner_invite --site <site_public_id> --username <invite_username> --reverse --apply
```
`--as-claim` also does the claim flow's member-side steps, reported separately in the dry run: the Member's Type becomes the invite's
Type, and the username step (handle taken from the invite when the member has none and it is free, then confirmed). The downline
username cascade is not run. `--reverse` undoes exactly the last `--apply` of this command from its audit row
(`members_distributor_owner_linked` / `..._unlinked`, target = site, detail = ids and flags), and refuses a link it did not make.
Production: only after Coach Ed's explicit go; dry run first.
