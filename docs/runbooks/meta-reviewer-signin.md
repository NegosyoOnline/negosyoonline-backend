# Reviewer sign-in by one designated number (staging and local only)

Ruling META-REVIEWER-MOBILE-NO-OTP (Coach Ed, 2026-12-27), task z8uq9myu18. One designated mobile
number, typed in the "Email address" box of the store owner sign-in (`/?signin=1`), signs straight
in to one reviewer account with no code. The same number, on the member sign-in page of the one test
store (`/dashboard/sign-in/`), signs in the one configured member with no code. It works only on staging or a local DEBUG run. It is
refused in production and on a non-DEBUG run with no environment name. There is no migration.

Code: `apps/accounts/reviewer.py` (settings, checks, limits, owner sign-in) and
`apps/members/reviewer.py` (member sign-in and its route list).

## Messenger tab (test store only)

The store Inbox (`/dashboard/partnership/store-inbox/`) has a Messenger tab, and the list and unread
routes accept `channel=messenger`, **only** on the configured test store while this feature is on, not
expired, and Messenger itself is on (`INQUIRY_MESSENGER_ENABLED`). The channels read then says
`messenger_available: true`. Every other store answers as before: no tab, no such key, and
`channel=messenger` gets the ordinary 422. Opening the tab to all stores is a later decision.

Also on that one store only, a signed-out visitor to the Inbox is sent to the sign-in page and back
(`?next=store-inbox`). The storefronts learn this from the key `inbox_signin` in Django's site
answer, which never reaches the browser. The storefronts reuse a site answer for 30 seconds (up to
60 while the API cannot be reached), so after switching off or expiry that redirect can last that
much longer. Signing in, sessions and the Messenger tab are decided by Django on every request.

## Settings (all from the environment; no values are kept in this repository)

| Name | Holds |
|---|---|
| `META_REVIEWER_SIGNIN_ENABLED` | `1` is on. Anything else is off. |
| `META_REVIEWER_MOBILE` | The one Philippine mobile number. |
| `META_REVIEWER_ACCOUNT_ID` | Public id of the reviewer account (`acc_...`). |
| `META_REVIEWER_SITE_ID` | Public id of its one test store (`site_...`). |
| `META_REVIEWER_MEMBER_ID` | Public id of the one member of that store (`mem_...`). |
| `META_REVIEWER_EXPIRES_AT` | ISO date and time with a time zone, for example `YYYY-MM-DDTHH:MM:SS+08:00`. |

Any one missing, malformed or past means off. It is off by default. Never write the number in code,
a ticket title, a log or a URL.

## The sample member (copy this exactly)

One member of the test store:

- linked as that store's owner (Account Settings on the dash), so the owner screens open;
- not deactivated, membership type `member`, source not a Legacy import;
- a full name, a made-up mobile with state `verified`, and an `@example.test` email with state
  `verified` (an unverified email stops at the confirm-email page);
- no Membership Pack or Upgrade Sale order (a paid one stops at the registration form);
- no distributor invite.

The store's owner is never asked for a username step or the app and Home Screen popups. The store
must be served (a running trial or paid subscription).

## Switching on

1. Use a dedicated account that owns exactly one live store, the test store, with sample data only.
   Its email belongs to no staff or HQ user, to no other member or alternate email and to no invite on
   any store, and no other member is linked to the account. Set up the sample member above.
2. Set the six values, on the API only, and restart it. The storefronts need no setting.
3. Owner: type the number on the dash sign-in page. Member: on the test store's sign-in page, type it
   in the mobile number box. The dash card's link to the store Inbox leads to that page and back.

Ordinary email-code sign-in is not affected, including for this account.

## Switching off and ending access

Do any one of: set `META_REVIEWER_SIGNIN_ENABLED` to anything but `1`, set a past
`META_REVIEWER_EXPIRES_AT`, or change the account, store or member id; then restart the API. Open
reviewer sessions, owner and member, end on their next request. A reviewer session never lasts past the expiry. Closing the
account, or a change that fails an account check, ends them too. An ordinary email-code sign-in on
the reviewer account signs out all its sessions, reviewer sessions included.

## What an owner reviewer session may do

Default deny. Only the requests below answer; every other request of an owner session is a 403
(`HEAD` included, and any route added later). `OPTIONS` passes so the browser's preflight works; it
returns no data. Routes with a site in the path answer only for the test store.

| Read (`GET`, under `/v1/`) | Why |
|---|---|
| `me/` | who is signed in |
| `sites/` | the dash shell and the "Moved to your Santé Dashboard" card |
| `account/setup/` | the dash home |
| `sites/{site}/inquiries/channels/` | Inbox Settings |
| `.../messenger/start/`, `pages/`, `connection/`, and `inquiries/messenger/callback/` | Messenger connect, page choice, return and status |
| `.../inquiries/conversations/`, `unread/` | Messenger conversations only, totals too |
| `.../inquiries/conversations/{ref}/` | `fm_` (Messenger) refs only |

Writes: connect and disconnect a Facebook Page; reply to, mark read, close and reopen a Messenger
conversation; sign out. In the list and unread answers no channel and `nosms` (which the dash Inbox asks
for) both mean Messenger, rows and totals; `sms` and `email` are a 403.

So contacts, the Prospect list, orders, members, billing, referrals, SMS, email, Facebook comments,
bulk sends, the live feed (`inquiries/stream/`), Account Settings, linking Google or Facebook, and
every change to the account or the store are refused. The dash home shows no figures or referral
card, pages outside the list do not load, and the dash's own channel badges stay empty.

## What a member reviewer session may do

Only these storefront routes (all under `/storefront/v1/member/`); everything else is a 403,
including every route added later:

| Route | Why |
|---|---|
| `me/` | every member page asks who is signed in |
| `owner/ping/` | the owner check of the Inbox page |
| `owner/inquiries/channels/`, `email/status/` | the Inbox page asks which tabs to show (texts are reported not available and email status is a 404, so only Messenger is offered) |
| `owner/inquiries/unread/` | the unread bubble, Messenger only |
| `owner/inquiries/conversations/` | the conversation list, Messenger only |
| `owner/inquiries/conversations/{ref}/` and `read/`, `reply/`, `close/`, `reopen/` | `fm_` (Messenger) refs only |
| `signout/` | sign out |

So the dashboard Home, Account, orders, contacts, SMS, email and the bell do not work for this session.
The token starts with `rv.`, a mark the storefronts cookie accepts and that cannot be removed: only
the hash of the whole token is stored. The list and unread routes are narrowed to Messenger as
above. The test store must hold sample data only.

## What is refused at sign-in

A refused number gets the same answer as any other text that is not an email address (on the member
page: the ordinary code step). On every other store the number behaves as any number does. Attempts are
limited to 10 phone-shaped values per IP per hour and 20 successful sign-ins per hour, shared by the two
sign-ins; other stores are not counted. Email-code
limits are unchanged.

## Audit

Every use and every refused use of the designated number is an `AccountAuditEvent` on the reviewer
account: `reviewer_signin` or `reviewer_refused` with `where` (`owner` or `store`); a refusal has one
reason word (`off`, `environment`, `expired`, `rate_limited`, `closed`, `site`, `staff`, `member`). A blocked
request (read or write) by a reviewer session is one line in the `security` log. The number is never recorded.
