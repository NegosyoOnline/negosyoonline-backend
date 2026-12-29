"""Shared pieces of the fraternity routes (all of them POST on the storefront surface)."""
import csv
import io
import ipaddress
from datetime import date, datetime

from django.core.paginator import Paginator
from django.http import HttpResponse
from ninja import Router, Schema
from pydantic import ConfigDict, field_validator
from pydantic_core import PydanticCustomError

from apps.common.errors import ApiError
from apps.fraternity import gates

PAGE_SIZE = 20
FORMULA_STARTS = ("=", "+", "-", "@", "\t", "\r", "\n")


def _has_nul(value):
    """A NUL, or half of a surrogate pair: neither can be stored, hashed or searched for."""
    if isinstance(value, str):
        return "\x00" in value or any("\ud800" <= ch <= "\udfff" for ch in value)
    if isinstance(value, dict):
        return any(_has_nul(part) for pair in value.items() for part in pair)
    if isinstance(value, (list, tuple)):
        return any(_has_nul(part) for part in value)
    return False


class Body(Schema):
    """Every request body: unknown fields are refused, and so is a NUL character in any value, which
    PostgreSQL cannot store or search for."""

    model_config = ConfigDict(extra="forbid")

    host: str = ""
    visitor_ip: str = ""

    @field_validator("*", mode="before")
    @classmethod
    def _no_nul(cls, value):
        if _has_nul(value):
            raise PydanticCustomError("nul_character", "Remove the hidden characters and try again.")
        return value


class Private(Body):
    token: str = ""


class Paged(Private):
    page: int = 1


class ById(Private):
    id: str = ""


def switch(request):
    """Router auth: with the switch off every route is 404 before the body is even read."""
    if not gates.enabled():
        raise gates.not_found()
    return True


def router():
    return Router(auth=switch)


def ip(value):
    try:
        return str(ipaddress.ip_address((value or "").strip()))
    except ValueError:
        return ""


def invalid(field, message, code="invalid_request"):
    return ApiError(code, "Some values are missing or invalid.", fields={field: [message]})


def binding(value):
    value = (value or "").strip()
    if not 16 <= len(value) <= 200:
        raise invalid("binding", "A browser binding of 16 to 200 characters is required.")
    return value


def page(rows, number, out):
    """{items, page, pages, total}: PAGE_SIZE per page, from 1. A page past the end is empty."""
    paginator = Paginator(rows, PAGE_SIZE)
    number = max(1, number)
    items = paginator.page(number).object_list if number <= paginator.num_pages else []
    return {"items": [out(item) for item in items], "page": number, "pages": paginator.num_pages,
            "total": paginator.count}


def cell(value):
    """A spreadsheet cell that is never read as a formula."""
    if value is None:
        return ""
    if isinstance(value, (datetime, date)):
        value = value.isoformat()
    text = str(value)
    return f"'{text}" if text.startswith(FORMULA_STARTS) else text


def csv_response(filename, header, rows):
    """A CSV download, every cell formula-safe. The caller audits it."""
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(header)
    for values in rows:
        writer.writerow([cell(value) for value in values])
    response = HttpResponse(out.getvalue().encode("utf-8-sig"), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


def file_response(content, content_type, *, filename=None):
    """Private bytes. `filename` makes the browser download it."""
    response = HttpResponse(content, content_type=content_type)
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    if filename:
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response
