"""What the three registers of Avtal och åtaganden share when they read an input."""

from collections.abc import Collection, Mapping, Sequence
from typing import Any

from api.bookkeeping.fiscal_year_service import OperationOutcome
from api.corporate.capital.values import refused
from api.money import round_ore


def unavailable() -> OperationOutcome:
  return refused("COMMITMENTS_UNAVAILABLE")


def columns_from(input_: Mapping[str, Any], columns: Sequence[str], *, text: Collection[str], money: Collection[str] = ()) -> dict[str, Any]:
  """The columns an input sets: an absent field is left out (left alone), a blank text becomes null, money is rounded to the öre."""
  given = {column: input_[column] for column in columns if column in input_}
  return {
    column: (value or None) if column in text else round_ore(value) if column in money and value is not None else value for column, value in given.items()
  }


def validity_refusal(changes: Mapping[str, Any], existing: Mapping[str, Any]) -> OperationOutcome | None:
  """The refusal of a change that would end a dated row before it starts."""
  valid_from, valid_to = ({**existing, **changes}[key] for key in ("valid_from", "valid_to"))
  if valid_from and valid_to and valid_to < valid_from:
    return refused("VALIDATION_ERROR", "Slutdatumet ligger före startdatumet.", {"field": "valid_to"})
  return None
