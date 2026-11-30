"""Everything the hq host serves. HqHostMiddleware selects this instead of config.urls."""
from django.urls import path, re_path

from apps.operators import hq_views

urlpatterns = [
    # The old hq pages are gone: bookmarks land on the staff app's sign-in.
    path("", hq_views.to_staff_app),
    path("sign-in/", hq_views.to_staff_app),
    path("code/", hq_views.to_staff_app),
    path("verify/", hq_views.to_staff_app),
    # Matched here rather than left to handler404, so that DEBUG shows the same page.
    re_path(r"^.*$", hq_views.not_found),
]

handler400 = "apps.operators.hq_views.bad_request"
handler403 = "apps.operators.hq_views.forbidden"
handler404 = "apps.operators.hq_views.not_found"
handler500 = "apps.operators.hq_views.server_error"
