"""banking.api.05 against Accounted (fixtures from docs/port/tools/parity/record_banking_api05.py): external-id.ts'
amountToOre and buildStableExternalIds (ported early for the Enable Banking sync), the stored dedup key every synced
bank row carries."""

from decimal import Decimal
from typing import Any

from api.money import from_double
from api.transactions.external_id import amount_to_ore, build_stable_external_ids


def _ore(amount: Any) -> Decimal:
  """amount_to_ore answers the JS number (a double); the harness compares numbers as Decimals."""
  return from_double(amount_to_ore(amount))


def test_amount_to_ore_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(_ore, parity_fixture("banking/amount_to_ore.expected.json.gz"))


def test_build_stable_external_ids_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(build_stable_external_ids, parity_fixture("banking/build_stable_external_ids.expected.json.gz"))
