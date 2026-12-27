# The Messenger tab of the store Inbox (ClickUp z8uq9myugw)

The Santé Dashboard's store Inbox shows a Messenger tab beside SMS and Email when the server says so.
`INQUIRY_MESSENGER_TAB_ENABLED` is that switch. It is off by default and is the same for every store.

## Switching on and off

Set it on the `api` service: exactly `1` is on, anything else is off. It counts only while
`INQUIRY_MESSENGER_ENABLED` and `INQUIRIES_ENABLED` are on too. It does not depend on the reviewer sign-in
(`META_REVIEWER_*`) or its expiry. Changing a variable on a live environment needs the usual approval. No migration
and no worker variable is added by this switch.

To switch off, unset it or set anything other than `1`. Nothing is deleted: Page connections and Messenger
conversations stay.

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
- The Page is connected on the dash, in Inbox Settings (`/inbox/settings/`), not in the Santé Dashboard.
- A reviewer's owner session keeps its list of allowed reads and writes and stays Messenger only, on or off.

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
