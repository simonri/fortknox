"""parties.api.01 against Node (fixtures from docs/port/tools/parity/record_parties.py): the identifier display
formats every customer read and export answers (maskCustomerPersonalNumber, customerListIdentifier,
looksLikeSwedishPersonalNumber) and the supplier stats' roundOre totals (the route's inline stats block, recorded
through parity:parties_oracle.ts)."""

from collections.abc import Callable
from decimal import Decimal
from typing import Any

from api.customers.mask_personal_number import customer_list_identifier, mask_customer_personal_number
from api.customers.personal_number_shape import looks_like_swedish_personal_number
from api.suppliers.endpoints import supplier_stats


def _is_undefined(value: Any) -> bool:
  return type(value).__name__ == "_Undefined"


def _defined(value: Any) -> Any:
  """A recorded `undefined` (a missing argument or key) as Python's None / a missing key."""
  if _is_undefined(value):
    return None
  if isinstance(value, dict):
    return {k: _defined(v) for k, v in value.items() if not _is_undefined(v)}
  if isinstance(value, list):
    return [_defined(v) for v in value]
  return value


def _json_numbers(value: Any) -> Any:
  """The route's JSON numbers (floats at the response boundary) as the Decimal of their shortest digits, which is the
  value JSON.stringify printed."""
  if isinstance(value, float):
    return Decimal(repr(value))
  if isinstance(value, dict):
    return {k: _json_numbers(v) for k, v in value.items()}
  if isinstance(value, list):
    return [_json_numbers(v) for v in value]
  return value


def test_mask_customer_personal_number(parity_fixture: Callable[..., Any], assert_parity: Callable[..., None]) -> None:
  assert_parity(mask_customer_personal_number, parity_fixture("parties/mask_customer_personal_number.expected.json.gz"), args=_defined)


def test_customer_list_identifier(parity_fixture: Callable[..., Any], assert_parity: Callable[..., None]) -> None:
  assert_parity(customer_list_identifier, parity_fixture("parties/customer_list_identifier.expected.json.gz"), args=_defined)


def test_looks_like_swedish_personal_number(parity_fixture: Callable[..., Any], assert_parity: Callable[..., None]) -> None:
  assert_parity(looks_like_swedish_personal_number, parity_fixture("parties/looks_like_swedish_personal_number.expected.json.gz"))


def test_supplier_stats(parity_fixture: Callable[..., Any], assert_parity: Callable[..., None]) -> None:
  def stats(invoices: list[dict[str, Any]] | None) -> Any:
    # The numeric columns come out of Postgres as Decimal; the fixture's JSON numbers decode as Decimal (ints as int).
    return _json_numbers(supplier_stats(invoices or []))

  assert_parity(stats, parity_fixture("parties/supplier_stats.expected.json.gz"), args=_defined)
