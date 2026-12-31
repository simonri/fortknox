"""Numbers and instants of the fact store and the graph, as Accounted's jsonb and texts carried them."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from api.common.format import intl_decimal
from api.money import Number, js_math_round, to_double


def whole(amount: Number) -> str:
  """`Math.round(n).toLocaleString('sv-SE')`, thousands separated by a plain space, so text renderings and tests never meet
  a non-breaking space."""
  return intl_decimal(js_math_round(to_double(amount)), maximum_fraction_digits=0).replace("\u00a0", " ")


def json_ready(value: Any) -> Any:
  """The value as jsonb and the API carry it: a Decimal is a JSON number, and a whole number has no decimals."""
  if isinstance(value, Decimal):
    return int(value) if value == value.to_integral_value() else float(value)
  if isinstance(value, float) and value.is_integer():
    return int(value)
  if isinstance(value, dict):
    return {k: json_ready(v) for k, v in value.items()}
  if isinstance(value, list | tuple):
    return [json_ready(v) for v in value]
  return value


def now_iso() -> str:
  """`new Date().toISOString()`."""
  return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
