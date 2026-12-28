"""What the report PDFs print as plain characters: Accounted's standard fonts had no arrow, true minus, hard or narrow space, so its
templates replaced them. Each template's `pdfText` has its own set, ported as it is."""

from collections.abc import Mapping, Sequence
from typing import Any

_ARROWS_AND_MINUS = str.maketrans({"\u2192": "->", "\u2212": "-"})
_MINUS_AND_SPACES = str.maketrans({"\u2212": "-", "\u00a0": " ", "\u202f": " ", "\u2009": " "})


def arrows_and_minus(value: str) -> str:
  """pdfText of the behandlingshistorik and the systemdokumentation, whose hard and narrow spaces stay (the systemdokumentation's
  third rule names plain spaces only)."""
  return value.translate(_ARROWS_AND_MINUS)


def minus_and_spaces(value: str) -> str:
  """pdfText of the semesterskuld, whose arrows stay."""
  return value.translate(_MINUS_AND_SPACES)


def arrows_minus_and_spaces(value: str) -> str:
  """pdfText of the bokslutsbilagor."""
  return minus_and_spaces(arrows_and_minus(value))


def arrows_and_minus_deep(value: Any) -> Any:
  """`value` with arrows_and_minus on every string in it."""
  if isinstance(value, str):
    return arrows_and_minus(value)
  if isinstance(value, Mapping):
    return {key: arrows_and_minus_deep(item) for key, item in value.items()}
  return [arrows_and_minus_deep(item) for item in value] if isinstance(value, Sequence) else value
