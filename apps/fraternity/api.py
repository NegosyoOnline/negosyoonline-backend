"""The fraternity routes of the storefront surface, under /storefront/v1/fraternity/ (registered in
apps/storefront/api.py). The interface is API-CONTRACT.md. Every call is a POST from the storefronts
server with the server credential; `gates.py` decides who may pass.

One file per area:
    api_public.py          site, sign-in and claim          (signed out)
    api_member.py          me, account, dashboard, directory
    api_admin.py           people: members, roster, claims, batch changes, audit
    api_content.py         announcements, events, RSVP, heritage (member side)
    api_admin_content.py   the same, admin side
    api_sms.py             SMS campaigns (admin)
"""
from apps.fraternity import api_admin, api_admin_content, api_content, api_member, api_public, api_sms, web

router = web.router()
for part in (api_public, api_member, api_content):
    router.add_router("", part.router)
for part in (api_admin, api_admin_content, api_sms):
    router.add_router("/admin/", part.router)
