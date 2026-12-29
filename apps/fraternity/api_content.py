"""Member side of announcements, events, RSVP and heritage, mounted at /storefront/v1/fraternity/.
Start each route with `gates.member_gate(body.host, body.token)`; take `web.Private`, `web.Paged` or
`web.ById` (or a subclass) as the body."""
from apps.fraternity import web

router = web.router()
