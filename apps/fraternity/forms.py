"""Multipart bodies. Every field of a form arrives as text, and ninja drops a field it was not told
about, so the "no unknown fields" rule is checked here."""
from apps.common.errors import ApiError


def only(request, *fields, file="file"):
    unknown = (set(request.POST) - {"host", "visitor_ip", "token", *fields}) | (set(request.FILES) - {file})
    if unknown:
        raise ApiError("invalid_request", "Some values are missing or invalid.",
                       fields={name: ["Unknown field."] for name in sorted(unknown)})
