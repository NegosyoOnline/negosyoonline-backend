"""What the hq host answers itself: old sign-in bookmarks go to the staff app, the rest is neutral."""
from django.http import HttpResponse
from django.template.loader import render_to_string
from django.views.decorators.csrf import csrf_exempt

from apps.operators import checks
from apps.operators.pages import SeeOther

SIGN_IN = "/sign-in/"


@csrf_exempt
def to_staff_app(request):
    """GET on the old hq pages: 303 to the staff app's sign-in, or to the relative path if it is off.

    With no staff app, /sign-in/ itself answers the neutral 404, so the relative target never loops.
    Any other method gets the neutral 404 and no cookie. No form is left here, so none needs a token.
    """
    if request.method != "GET":
        return not_found(request)
    origin = checks.active_staff_origin()
    if origin:
        return SeeOther(f"{origin}{SIGN_IN}")
    if request.path == SIGN_IN:
        return not_found(request)
    return SeeOther(SIGN_IN)


def _neutral(status, title, message):
    html = render_to_string("hq/neutral.html", {"title": title, "message": message})
    return HttpResponse(html, status=status)


def not_found(request, exception=None):
    return _neutral(404, "Page not found", "Page not found.")


def bad_request(request, exception=None):
    return _neutral(400, "Not available", "This page is not available right now.")


def forbidden(request, exception=None):
    return _neutral(403, "Not available", "This page is not available right now.")


def server_error(request):
    return _neutral(500, "Not available", "This page is not available right now.")
