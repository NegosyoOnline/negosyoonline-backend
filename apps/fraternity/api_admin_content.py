"""Admin side of announcements, events, RSVP records and heritage, mounted at
/storefront/v1/fraternity/admin/ (so a path here is "announcements/save/"). Start each route with
`gates.admin_gate(body.host, body.token)`."""
from apps.fraternity import web

router = web.router()
