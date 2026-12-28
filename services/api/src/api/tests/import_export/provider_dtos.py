"""What Accounted's provider mappers make of the payloads in provider_wires."""

import copy
import gzip
import json
from decimal import Decimal
from functools import cache
from pathlib import Path
from typing import Any

from api.tests.import_export.provider_wires import WIRES

_RECORDED = Path(__file__).parents[1] / "parity/import_export/provider_dtos.expected.json.gz"


@cache
def _recorded() -> dict[str, dict[str, Any]]:
  cases = json.loads(gzip.decompress(_RECORDED.read_bytes()))["cases"]
  # A payload edited without re-recording would silently test the old one.
  assert [case["args"] for case in cases] == [json.loads(json.dumps([mapper, wire])) for mapper, wire in WIRES.values()], "re-record provider_dtos"
  decimal = json.loads(gzip.decompress(_RECORDED.read_bytes()), parse_float=Decimal)["cases"]
  return {name: case["result"] for name, case in zip(WIRES, decimal, strict=True)}


def provider_dto(name: str) -> dict[str, Any]:
  return copy.deepcopy(_recorded()[name])


def as_json(value: Any) -> Any:
  """A DTO as JSON.stringify writes it: NaN (a text where a number belongs) as null, and -0 as 0."""
  if isinstance(value, dict):
    return {key: as_json(item) for key, item in value.items()}
  if isinstance(value, list):
    return [as_json(item) for item in value]
  if not isinstance(value, Decimal):
    return value
  return None if value.is_nan() else value or Decimal(0)
