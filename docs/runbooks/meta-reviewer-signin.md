# Reviewer sign-in by one designated email address

Rulings META-REVIEWER-EMAIL-NO-OTP and META-REVIEWER-NEGOSYOONLINE-ONLY (Coach Ed, 2026-12-27), task
z8uq9myu18. One designated email address, typed in the "Email address" box of the NegosyoOnline store
owner sign-in (`/?signin=1`), signs straight in to one reviewer account with no code. It is the only
reviewer login: there is none on any store's member sign-in. There is no migration.

Code: `apps/accounts/reviewer.py` (settings, checks, limits, sign-in).

## Settings (all from the environment; no values are kept in this repository)

Set on the API. The storefronts and the worker need none of these.

| Name | Holds |
|---|---|
| `META_REVIEWER_SIGNIN_ENABLED` | The main switch. `1` is on. Anything else is off. |
| `META_REVIEWER_PRODUCTION_ENABLED` | The second switch, needed on `APP_ENVIRONMENT=production` only. Exactly `1`. It has no effect anywhere else. |
| `META_REVIEWER_EMAIL` | The one email address: plain ASCII, at most 254 characters. Matched after trimming and ignoring capitals; dots and `+` parts count. |
| `META_REVIEWER_ACCOUNT_ID` | Public id of the reviewer account (`acc_...`). |
| `META_REVIEWER_SITE_ID` | Public id of its one test store (`site_...`). |
| `META_REVIEWER_EXPIRES_AT` | ISO date and time with a time zone, for example `YYYY-MM-DDTHH:MM:SS+08:00`. |

| Where | Works when |
|---|---|
| staging | main switch on |
| local run with `DEBUG` (no environment name, or `local`) | main switch on |
| production | main switch on **and** `META_REVIEWER_PRODUCTION_ENABLED=1` |
| anything else, including a non-`DEBUG` run with no environment name | never |

Any one value missing, malformed or past means off. It is off by default. Never write the address in
code, a ticket title, a log or a URL.

## Switching on

1. Use a dedicated account that owns exactly one live store, the test store, with sample data only.
   The store must use the Santé template, or every Inbox route answers 404. The account's onboarding
   must be finished (store name, business name, public contact email and mobile saved): a reviewer
   session cannot finish it (the dash shows it no setup popup).
   Neither the account's email nor the designated address may belong to a staff or HQ user, to any
   member (email or alternate email) or distributor invite on any store, or to another account. No site
   of the account may have a linked owner member (the dash owns its Inbox; nothing is linked).
2. Set the values above and restart the API. Wait until the old API instance has stopped before anyone
   signs in as the reviewer: in a rolling restart an old instance that is still "off" revokes a fresh
   reviewer session for good (typing the address again gets a new one).
3. Type the address in the "Email address" box of the store owner sign-in. The dash shows its own Inbox
   for the test store (`GET /v1/sites/` says `inbox_here: true`, to this session only), not the "Moved
   to your Santé Dashboard" card.

Ordinary sign-in of every other address is not affected. If the designated address is the reviewer
account's own email, typing it gives the limited reviewer session and no code while the feature is on,
so switch off to sign in to that account fully. If it is not the account's email, an email-code sign-in
with it while the feature is off would create a new account for it, and the no-code sign-in is then
refused (`account`).

## Switching off and ending access

1. Do any one of: set `META_REVIEWER_SIGNIN_ENABLED` to anything but `1` (on production, also enough:
   `META_REVIEWER_PRODUCTION_ENABLED`), set a past `META_REVIEWER_EXPIRES_AT`, or change the account or
   store id.
2. Restart the API, and wait until the old API instance has stopped before step 3: a reviewer sign-in on
   the old instance after step 3 would survive it.
3. Required, not optional: sign in to the reviewer account in full, with its own email address and an
   emailed code, then sign out. This signs out every session of the account, reviewer and ordinary,
   including reviewer sessions that made no request while the feature was off. If the designated address
   is the account's own email, do this only after steps 1 and 2: while the feature is on, typing it gives
   no code. Do not switch on again before this step is done.

A reviewer session is checked on every signed-in request it makes. The first time it fails the check
(off, expired, wrong environment, a missing or malformed setting, changed account or store id, or a
failed account check) it is revoked, and stays ended when the setting or the account is put right again.
An error while checking (the database being down, for one) is not a failed check: the request fails and
the session is kept.
A request that the reviewer allowlist refuses (403) does not revoke anything.

**Limit:** a reviewer session that makes no signed-in request while it would fail the check is not
revoked, and works again if the feature is switched on again with the same account and store before the
session's own end. Step 3 closes this. (If one browser sends an ordinary session cookie ahead of the
reviewer one, the reviewer session is not checked on that request.)

A reviewer session never lasts past the expiry that was set when it signed in. A closed account's
sessions are refused while it is closed, but are not revoked. An ordinary email-code sign-in on the
reviewer account signs out all its sessions, reviewer sessions included (Google and Facebook sign-ins that are already linked do not). Changing only
`META_REVIEWER_EMAIL` stops new sign-ins with the old address but does not end open sessions.

## What a reviewer session may do

Default deny. Only the requests below answer; every other request of the session is a 403 (`HEAD`
included, and any route added later). `OPTIONS` passes so the browser's preflight works; it returns no
data. Routes with a site in the path answer only for the test store.

| Read (`GET`, under `/v1/`) | Why |
|---|---|
| `me/` | who is signed in |
| `sites/` | the dash shell and the Inbox (`inbox_here`) |
| `account/setup/` | the dash home |
| `sites/{site}/inquiries/channels/` | the Inbox and Inbox Settings |
| `.../messenger/start/`, `pages/`, `connection/`, and `inquiries/messenger/callback/` | Messenger connect, page choice, return and status |
| `.../messenger/latest-post/` | the connected Page's latest post in Inbox Settings |
| `.../inquiries/conversations/`, `unread/` | Messenger conversations only, totals too |
| `.../inquiries/conversations/{ref}/` | `fm_` (Messenger) refs only |

Writes: connect and disconnect a Facebook Page; reply to, mark read, close and reopen a Messenger
conversation; sign out. In the list and unread answers no channel and `nosms` (which the dash Inbox asks
for) both mean Messenger, rows and totals; `sms` and `email` are a 403. The live feed
(`inquiries/stream/`) and Facebook comments are refused, so the dash Inbox refreshes by polling and its
comment reads find nothing. A reviewer's Page connect never turns on comments: the comment permissions
are not asked for, the Page is subscribed without them and no comment settings are created or turned on,
even when Facebook had granted those permissions earlier. A setting the store already had is marked not
subscribed.

## What the reviewer sees on the dash

`GET /v1/me/` says `inbox_only: true` to a reviewer session only (the key is absent otherwise), and the
dash then offers only what the session can use (ruling META-REVIEWER-SETTINGS-ERRORS, 2026-12-29):

- **Pages:** Overview (`/`), the Inbox (`/inbox/`, Messenger only) and the Inbox's own Settings
  (`/inbox/settings/`, the Facebook Messenger card, also where the Facebook connect returns). Every other
  address, typed, bookmarked, reached by back or forward, or added later, goes to `/inbox/`; a `?site=`
  is kept.
- **Kept around them:** Sign out, the theme toggle, the legal links, the notification bell (it only says
  there is nothing yet) and the store menu.
- **Not offered:** every Settings page, Account Settings (its writes are refused), Help Center (its
  articles describe the removed pages), quick search, the phone's More button and its sheet, the
  Overview's Orders cards, the referral card, the setup popup and notice, and the website-chat pause
  notice in the Inbox.
- **Not asked for:** billing, overview figures, referrals, notices, training, media, domain, Meta Pixel,
  contacts and the other menu probes, and the live feed (the Inbox refreshes by polling).

This only hides things. What the session may do is still decided by the server (above).

## What is refused at sign-in

When the address is refused (off, expired, wrong environment, over a limit, or a failed account check)
it is treated as any other address: a sign-in code is emailed to it. A value with non-ASCII characters
never matches.

Attempts are limited to 10 email-shaped values (with an `@`) per IP per hour and 20 successful sign-ins
per hour. Every owner email typed counts, matching or not; nothing is counted while the feature is off,
expired or not configured. Going over a limit only stops the no-code sign-in; ordinary sign-in is never
slowed or blocked by it. A Redis failure in this feature also leaves ordinary sign-in to run as usual.
Email-code limits are unchanged.

## If a stranger types the address

Anyone who knows or guesses the address is signed in with no code. They can:

- see the reviewer account's id, email, name and creation date; the test store's name, addresses,
  business name, public contact email, mobile and social links, and its setup state;
- see the Inbox channel settings, the connected Facebook Page's id and name, and every Messenger
  conversation of the test store: customer names, pictures and messages (and search them); see the text
  and link of the connected Page's latest published post;
- reply to customers as the Page (a real Messenger message), mark read, close and reopen;
- disconnect the Page, and connect a Page of their own through their own Facebook login. Messages to
  their Page are then stored on the test store, and the earlier conversations stay listed;
- by connecting or disconnecting a Page, stop the store's existing comment collection until an ordinary
  owner reconnects;
- while a Facebook Page choice is pending on the account (someone is in the middle of connecting), see
  those Page names and connect one of them;
- use up the 20 sign-ins an hour, and the account's hourly Inbox request limits, locking the reviewer
  out for a while; sign out their own session.

They cannot see or change contacts, prospects, orders, members, billing, referrals, SMS or email
conversations, Facebook comments, bulk sends, Account Settings (devices and account mobile included),
the live feed, or anything on another store, and cannot link a sign-in or change the account or store.

Mitigations: a short expiry; switching off as soon as the review is done, all the steps above (the
switch alone ends only the sessions that make a request while it is off); and only a test Page and
sample data on the account. If the address may be known, switch off and do the full sign-in (changing
the address alone leaves open sessions running), then set a new one.
On production the Page and the messages are real Facebook ones, so use a Page made only for the review.

## Audit

Every use and every refused use of the designated address is an `AccountAuditEvent` on the reviewer
account: `reviewer_signin` or `reviewer_refused` with `where` (`owner`); a refusal has one reason word
(`off`, `environment`, `expired`, `rate_limited`, `closed`, `site`, `staff`, `account`, `member`). A
blocked request (read or write) by a reviewer session is one line in the `security` log, except on the
live feed (`inquiries/stream/`), which answers 403 without one. The address is never recorded.
A revocation writes no audit row: the session's `revoked_at` is the evidence, until retention deletes
the row (30 days after it expired or was revoked, `retention.md`).

## What production needs before Meta can review there

Findings from the code and runbooks only. No live environment was read. Nothing here switches anything
on: each step is a production change that needs Coach Ed's approval.

Shown by the repository:

- **API variables.** `APP_ENVIRONMENT=production`, `INQUIRIES_ENABLED=1`, `INQUIRY_MESSENGER_ENABLED=1`,
  `META_MESSENGER_APP_ID`, `META_MESSENGER_APP_SECRET`, `MESSENGER_VERIFY_TOKEN`, optional
  `META_MESSENGER_CONFIG_ID`, a valid `PAYMENT_CREDENTIALS_ENCRYPTION_KEY` (`inquiries.E001`),
  `DASHBOARD_URL` (where the Facebook connect returns), and the reviewer values above. `check --deploy`
  reports `inquiries.E004`/`E005` when Messenger is incomplete.
- **Worker variables.** The `worker` needs the same `META_MESSENGER_APP_ID` and
  `META_MESSENGER_APP_SECRET`, or customer names and pictures are silently not fetched
  (`inquiries.md`, Messenger).
- **Migrations.** The stored Inbox needs the `inquiries` migrations, `0004_messenger` and
  `0005_message_seen_state` among them. `inquiries.md` records `0002` as not run on production.
- **Addresses on the production API host.** `monitoring.md` names `https://api.negosyoonline.com`
  (two "o"; staging is `api-staging.negosyonline.com`, one "o"):
  - OAuth redirect URI `https://api.negosyoonline.com/v1/inquiries/messenger/callback/` (the code builds
    it from the host of the request);
  - webhook callback `https://api.negosyoonline.com/v1/webhooks/messenger/` with the verify token,
    object `Page`, fields `messages`, `messaging_postbacks`, `message_echoes`, `message_deliveries`,
    `message_reads`;
  - deauthorize `https://api.negosyoonline.com/v1/webhooks/messenger/deauthorize/`;
  - data deletion `https://api.negosyoonline.com/v1/webhooks/messenger/data-deletion/`.
- **Account and data.** A dedicated production account with one live test store, sample data only.
- **Frontend.** The dash release that honours `inbox_here` and `inbox_only` must be on production.

To verify (the repository does not prove any of these):

- That the variables, migrations and the frontend release above are or are not already on production.
- **Effect on staging.** Staging and production would use the same Meta app. The repository configures
  the app for staging only. As we understand Meta, an app has **one** webhook callback URL for the
  `Page` object, and one deauthorize and one data-deletion address. If so, pointing them at production
  stops staging receiving Messenger messages (and comments) until they are pointed back, and staging
  deauthorize and deletion requests would go to production. Check in the Meta app dashboard before
  changing anything. A second Meta app for one environment would avoid it, but has its own review.
- That the app accepts both environments' OAuth redirect URIs at once, so staging connect keeps working.
- That one Page connected on both environments is safe: `disconnect` removes the app's subscription
  from the Page (`DELETE /{page-id}/subscribed_apps`), which would likely stop the other environment's
  messages for that Page too. Use a different test Page for each.
- That production Redis and the worker are running, and that the access log there masks the verify token
  and the OAuth `code` and `state` as described in `inquiries.md`.
