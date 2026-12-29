"""SMS campaigns, mounted at /storefront/v1/fraternity/admin/ (so a path here is "sms/status/").
Start each route with `gates.admin_gate(body.host, body.token)`."""
from apps.fraternity import web

router = web.router()
