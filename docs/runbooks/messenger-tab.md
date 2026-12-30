# The Messenger tab of the store Inbox (ClickUp z8uq9myugw)

The Santé Dashboard's store Inbox shows a Messenger tab beside SMS and Email when the server says so.
`INQUIRY_MESSENGER_TAB_ENABLED` is that switch. It is off by default and is the same for every store, unless the stores are limited (below).

## Switching on and off

Set it on the `api` service: exactly `1` is on, anything else is off. It counts only while
`INQUIRY_MESSENGER_ENABLED` and `INQUIRIES_ENABLED` are on too. It does not depend on the reviewer sign-in
(`META_REVIEWER_*`) or its expiry. Changing a variable on a live environment needs the usual approval. No migration
and no worker variable is added by this switch.

To switch off, unset it or set anything other than `1`. Nothing is deleted: Page connections and Messenger
conversations stay.

## Limiting the stores (ClickUp z8uq9n25hg)

`INQUIRY_MESSENGER_LIMIT_SITES` is a comma-separated list of site ids. Empty, the default, is every store. Not
empty, only the listed stores get the Messenger tab and Messenger Broadcast; any other store answers as with those
switches off (no key in the answers, `channel=messenger` 422, no Messenger in `all`, every broadcast route 404). It
switches nothing on by itself. No migration.

- **Set the same value on `api`, `worker` and `beat`.** The worker and beat send the broadcasts: without it there
  they ignore the limit, and with a different value they end a listed store's broadcast.
- Save it together with, or before, the tab and broadcast switches, never after.
- An entry that is not a site id matches no store (`check --deploy`: `inquiries.E015`).
- A value of only commas or spaces counts as empty, so every store (`check --deploy`: `inquiries.E016`).
- Taking a store off the list: its running broadcast ends at the next send step and sends nothing more, as
  "switched_off". A scheduled one stays scheduled until it is due, then ends the same way without sending; if the
  store is listed again before then, it is sent as planned.
- Emptying the list opens both to every store: to switch off, turn the switches off first and remove the limit last.
- Conversations, Page connections and `INQUIRY_MESSENGER_STORE_CONNECT_SITES` are not affected. A reviewer's store
  follows the same list.

## What each state shows

The answers are those of `inquiries/channels/`, `inquiries/unread/` and `inquiries/conversations/`, on both the
dash owner API and the Santé Dashboard owner routes (`/storefront/v1/member/owner/`).

| State | `channels/` and every `unread/` answer | `channel=messenger` | Store Inbox |
|---|---|---|---|
| Off, or Messenger off | no `messenger_available` key | 422 `invalid_channel` | no Messenger tab, no Messenger count request |
| On | `messenger_available: true`, a count of 0 too | the store's Messenger conversations and their count | Messenger tab; empty until a Page is connected and a customer writes |

- On, `channels/` also says `messenger_connection` (`unset`, `active` or `invalid`) and, while it is not `active`,
  `messenger_connect_url` (`DASHBOARD_URL` + `/inbox/settings/`) for a store account that may connect a Page. No
  token, Page or error detail. Neither key for a reviewer's session or when the connection cannot be read; no
  address when `DASHBOARD_URL` is empty or the Meta app id or secret is not set. The address ends `?site=<store id>`,
  and so does the Facebook return while the tab is on, so an account with several stores connects the right one.
- `DASHBOARD_URL` must be set in the environment: unset, it falls back to a localhost address, which would be sent
  in the connect address and the Facebook return.
- `sms` and `email` counts never include Messenger conversations. No channel and `nosms` include them, on or off,
  as before (while Messenger is on).
- The dash's own answers carry the key too (one builder serves both). The dash pages do not read it.
- The Page is connected on the dash, in Inbox Settings (`/inbox/settings/`), except for a store listed for
  connecting in its own dashboard (below).
- A reviewer's owner session keeps its list of allowed reads and writes and stays Messenger only, on or off.

## Connecting the Page in the store's own dashboard (ClickUp z8uq9n1e5e)

`INQUIRY_MESSENGER_STORE_CONNECT_SITES` on the `api` service is a comma-separated list of site ids. Empty, the
default, is off for every store. A listed store's owner member connects, picks and disconnects the Page inside
the store dashboard, with no NegosyoOnline sign-in. No migration. Meta's addresses do not change: Facebook still
returns to `.../v1/inquiries/messenger/callback/` on the API host.

Needs, on `api`: `INQUIRIES_ENABLED`, `INQUIRY_MESSENGER_ENABLED`, `STOREFRONT_ENABLED` and `MEMBERS_ENABLED` on
(`check --deploy`: `inquiries.E012`; a wrong entry is `inquiries.E013`), a shared cache (`REDIS_URL`), and the
storefronts release that draws the settings screen and forwards the routes.

**The listing goes off together with the combined Inbox switch.** Keep
`INQUIRY_MESSENGER_STORE_CONNECT_SITES` (on `api`) and `STOREFRONT_COMBINED_INBOX` (on the storefronts frontend;
only `1` or `true` is on, read in `apps/storefronts/src/lib/env.ts`) in step. To switch on, turn the frontend
switch on first, check the settings screen, then list the store. To turn the Inbox off or roll it back, in one
step empty the listing first, then turn the frontend switch off. Never leave a store listed with the Inbox off.
Why: with the store listed and the Inbox off, Facebook still
returns to the store's Inbox page, which then draws no settings screen, so nothing reads the return ticket and the
Page cannot be connected. Each variable change still needs its own approval.

**HARD LIMIT: list only a store whose owner is trusted and whose domain's DNS we control.** For now that means
TWCako only, after confirming who controls its domain's DNS. List no other independently owned store until the API
has a confirmation step: a page on the API host, shown before the ticket is issued, that names the store and host
receiving the Facebook Pages, with a one-use POST.

Why: the ticket is bound to the session that started, not to the browser that returns from Facebook, so an owner can
send another person their Facebook link, and if that person approves, the ticket goes to the store's host. An owner
who controls that host (their own domain's DNS), or a store whose Meta Pixel reported the fragment, could take the
ticket and connect that person's Page to their own store.

Before switch-on, the frontend must also:

- send a signed-out visitor away from the store inbox with an empty fragment (`/#`), so the ticket is not carried to
  a page with the store's Pixel;
- keep the fragment on the redirect to the member host;
- remove the fragment from the address before any other script runs.

These alone do not lift the hard limit above.

Before listing a store, verify:

- The storefronts server's `STOREFRONT_API_BASE` is the public API origin registered with Meta. The Facebook
  redirect address is built from the host the start arrives on; another host makes Facebook refuse it.
- The store's stored host (its active custom host, else its subdomain) opens its dashboard, and the owner signs
  in there. Facebook returns to that host only, never to the host the owner happened to use. An owner signed in on
  another address of the same store is signed out on return and must connect again.
- While comments are on, the Facebook dialog asks for the two comments permissions too, and a connect without
  them is refused (`permission_missing`).

How it runs: the start saves a one-use nonce with the store, account and a hash of the member session (10
minutes). The callback keeps the Pages, tokens encrypted, under a one-use ticket (10 minutes) and returns to
`https://<store host>/dashboard/partnership/store-inbox/#messenger_ticket=...`, or `#messenger_error=<code>`.
The page posts the ticket to `inquiries/messenger/finish/`; only the member session that started may. Any other
presentation spends the ticket. This does not check who approved on Facebook (see the hard limit above).

To switch off, take the site id out of the list. Connected Pages stay connected, and the store is offered the
dashboard link again.

## Production: findings to verify

Not approved actions. Nothing here was read from a live environment. The variables, migrations, Meta addresses and
the effect on staging are listed in
[What production needs before Meta can review there](meta-reviewer-signin.md#what-production-needs-before-meta-can-review-there);
its reviewer values and reviewer account are not needed for this tab. For the tab itself, also verify:

- `INQUIRY_MESSENGER_TAB_ENABLED=1` on the production `api`, after Messenger works there.
- The storefront release that draws the tab is deployed. The reviewer section names only the dash release.
- The Meta app may message through Pages of people who hold no role on the app: we understand this needs App Review
  approval (advanced access) for the Messenger permissions. Check in the Meta app dashboard.
- `DASHBOARD_URL` is set on the production `api` (see above).
- Store owners can sign in to the dash with their store's Account, to connect a Page.
