"""Redirects for the hq host."""
from django.http import HttpResponseRedirect


class SeeOther(HttpResponseRedirect):
    """A 303, so a redirect after a POST is always fetched with GET."""

    status_code = 303
