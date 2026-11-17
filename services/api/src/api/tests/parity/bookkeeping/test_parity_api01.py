"""bookkeeping.api.01's early ports against Accounted, recorded by docs/port/tools/parity/record_bookkeeping_api01.py:
api.bookkeeping.opening_balance_split.build_opening_balance_lines (next year's IB lines, split per object), the
öre largest-remainder split api.bookkeeping.kontantmetod_cutoff.distribute_ore, and
api.bookkeeping.service.get_revenue_account.

The amounts are the TS's doubles: recorded numbers go in as floats, and a double the port returns is compared on its
shortest round-trip digits, the form JS wrote it in. build_opening_balance_lines calls ledger's dimension-carry
(carriesObjectBalances, splitBalanceLines); while those are PortStubs the year-end fakes stand in with their TS
bodies, and once ledger lands the case runs the real code with no edit.
"""

from decimal import Decimal
from typing import Any

import pytest
from api.bookkeeping.kontantmetod_cutoff import distribute_ore
from api.bookkeeping.opening_balance_split import build_opening_balance_lines
from api.bookkeeping.service import get_revenue_account
from api.tests.bookkeeping.year_end_fakes import install_year_end_fakes


def _double(value: Any) -> Any:
  if isinstance(value, Decimal) or (isinstance(value, int) and not isinstance(value, bool)):
    return float(value)
  if isinstance(value, dict):
    return {k: _double(v) for k, v in value.items()}
  if isinstance(value, list):
    return [_double(v) for v in value]
  return value


def _js_number(value: Any) -> Any:
  """A port's double as the recorded number: its shortest round-trip digits, as JS wrote them."""
  if isinstance(value, float):
    return Decimal(repr(value))
  if isinstance(value, dict):
    return {k: _js_number(v) for k, v in value.items()}
  if isinstance(value, list):
    return [_js_number(v) for v in value]
  return value


def _opening_lines(accounts: list[dict[str, Any]], objects: list[list[Any]]) -> Any:
  rows = [{**a, "net": _double(a["net"])} for a in accounts]
  by_account = {number: [{**p, "amount": _double(p["amount"])} for p in parts] for number, parts in objects}
  return _js_number(build_opening_balance_lines(rows, by_account))


def test_build_opening_balance_lines_matches_ts(parity_fixture, assert_parity, monkeypatch: pytest.MonkeyPatch) -> None:
  install_year_end_fakes(monkeypatch)
  assert_parity(_opening_lines, parity_fixture("bookkeeping/api01_opening_balance_lines.expected.json.gz"))


def test_distribute_ore_matches_ts(parity_fixture, assert_parity) -> None:
  # A negative total's empty buckets are `0 * -1`, JS -0; the port's whole öre are ints. Every caller takes
  # Math.abs of the part (signedLine) or adds it, so the sign of a zero part never reaches a line.
  assert_parity(
    lambda total, weights: distribute_ore(int(total), [_double(w) for w in weights]),
    parity_fixture("bookkeeping/api01_distribute_ore.expected.json.gz"),
    signed_zero=False,
  )


def test_get_revenue_account_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(get_revenue_account, parity_fixture("bookkeeping/api01_get_revenue_account.expected.json.gz"))
