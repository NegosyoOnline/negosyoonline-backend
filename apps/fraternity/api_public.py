"""The signed-out routes."""
from apps.fraternity import gates, web
from apps.sites.models import SiteBusinessProfile

router = web.router()


@router.post("/site/")
def site(request, body: web.Body):
    found = gates.served_fraternity_site(body.host)
    profile = SiteBusinessProfile.objects.filter(site=found).first()
    return {
        "display_name": found.display_name,
        "privacy_contact": profile.privacy_contact_email if profile else "",
    }
