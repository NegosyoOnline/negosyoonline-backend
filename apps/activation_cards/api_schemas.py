"""Request bodies of the card routes, shared by the dash and the Santé Dashboard."""
from ninja import Schema
from pydantic import ConfigDict, Field


class ConfirmIn(Schema):
    model_config = ConfigDict(extra="forbid")
    confirm: bool = False


class CardIn(ConfirmIn):
    card_id: str = ""


class LoadIn(ConfirmIn):
    csv: str = Field("", repr=False)  # holds PINs: never in a repr
    packages: list[str] | None = None
