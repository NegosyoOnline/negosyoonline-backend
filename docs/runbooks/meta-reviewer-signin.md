# Reviewer sign-in by one designated number (staging and local only)

Ruling META-REVIEWER-MOBILE-NO-OTP (Coach Ed, 2026-12-27), task z8uq9myu18. One designated mobile
number, typed in the "Email address" box of the store owner sign-in (`/?signin=1`), signs straight
in to one reviewer account with no code. The same number, on the member sign-in page of the one test
store (`/dashboard/sign-in/`), signs in the one configured member with no code. It works only on staging or a local DEBUG run. It is
refused in production and on a non-DEBUG run with no environment name. There is no migration.

Code: `apps/accounts/reviewer.py` (settings, checks, limits, owner sign-in) and
`apps/members/reviewer.py` (member sign-in and its route list).

**Known gap:** the Santé Dashboard Inbox page shows only SMS and Email. It has no Messenger tab, and
the list route refuses `channel=messenger`, so a reviewer cannot yet see a Messenger conversation
on `/dashboard/partnership/store-inbox/`.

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

Read; connect and disconnect a Facebook Page; read, reply to, close and reopen Messenger
conversations; sign out. Everything else is a 403: payments and Xendit, billing, domains, linking
Google or Facebook, email, mobile and name changes, SMS and email sending, site changes, comments,
and any route added later. Refreshing a training video's status (a read that writes) is refused too.

## What a member reviewer session may do

Only these storefront routes (all under `/storefront/v1/member/`); everything else is a 403,
including every route added later:

| Route | Why |
|---|---|
| `me/` | every member page asks who is signed in |
| `owner/ping/` | the owner check of the Inbox page |
| `owner/inquiries/channels/`, `email/status/` | the Inbox page asks which tabs to show |
| `owner/inquiries/unread/` | the unread bubble |
| `owner/inquiries/conversations/` | the conversation list |
| `owner/inquiries/conversations/{ref}/` and `read/`, `reply/`, `close/`, `reopen/` | `fm_` (Messenger) refs only |
| `signout/` | sign out |

So the dashboard Home, Account, orders, contacts, SMS, email and the bell do not work for this session.
The token starts with `rv.`, a mark the storefronts cookie accepts and that cannot be removed: only
the hash of the whole token is stored. The list route also returns other channels' rows when asked
for them, so the test store must hold sample data only.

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
write by a reviewer session is one line in the `security` log. The number is never recorded.
