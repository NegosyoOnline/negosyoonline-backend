# Reviewer sign-in by one designated number (staging and local only)

Ruling META-REVIEWER-MOBILE-NO-OTP (Coach Ed, 2026-12-27), task z8uq9myu18. One designated mobile
number, typed in the "Email address" box of the store owner sign-in (`/?signin=1`), signs straight
in to one reviewer account with no code. It works only on staging or a local DEBUG run. It is
refused in production and on a non-DEBUG run with no environment name. There is no migration.

Code: `apps/accounts/reviewer.py`.

## Settings (all from the environment; no values are kept in this repository)

| Name | Holds |
|---|---|
| `META_REVIEWER_SIGNIN_ENABLED` | `1` is on. Anything else is off. |
| `META_REVIEWER_MOBILE` | The one Philippine mobile number. |
| `META_REVIEWER_ACCOUNT_ID` | Public id of the reviewer account (`acc_...`). |
| `META_REVIEWER_SITE_ID` | Public id of its one test store (`site_...`). |
| `META_REVIEWER_EXPIRES_AT` | ISO date and time with a time zone, for example `YYYY-MM-DDTHH:MM:SS+08:00`. |

Any one missing, malformed or past means off. It is off by default. Never write the number in code,
a ticket title, a log or a URL.

## Switching on

1. Use a dedicated account that owns exactly one live store, the test store, with sample data only.
   Its email belongs to no staff or HQ user and to no member or invite on any store, and the account
   is not linked to a member.
2. Set the five values and restart the API.
3. Type the number on the sign-in page. The dashboard opens.

Ordinary email-code sign-in is not affected, including for this account.

## Switching off and ending access

Do any one of: set `META_REVIEWER_SIGNIN_ENABLED` to anything but `1`, set a past
`META_REVIEWER_EXPIRES_AT`, or change the account or store id; then restart the API. Open reviewer
sessions end on their next request. A reviewer session never lasts past the expiry. Closing the
account, or a change that fails an account check, ends them too. An ordinary email-code sign-in on
the reviewer account signs out all its sessions, reviewer sessions included.

## What a reviewer session may do

Read; connect and disconnect a Facebook Page; read, reply to, close and reopen Messenger
conversations; sign out. Everything else is a 403: payments and Xendit, billing, domains, linking
Google or Facebook, email, mobile and name changes, SMS and email sending, site changes, comments,
and any route added later. Refreshing a training video's status (a read that writes) is refused too.

## What is refused at sign-in

A refused number gets the same answer as any other text that is not an email address. Attempts are
limited to 10 phone-shaped values per IP per hour and 20 successful sign-ins per hour. Email-code
limits are unchanged.

## Audit

Every use and every refused use of the designated number is an `AccountAuditEvent` on the reviewer
account: `reviewer_signin` (with the session id) or `reviewer_refused` with one reason word
(`off`, `environment`, `expired`, `rate_limited`, `closed`, `site`, `staff`, `member`). A blocked
write by a reviewer session is one line in the `security` log. The number is never recorded.
