"""`api.bookkeeping.ore_rounding` against `src/lib/bookkeeping/ore-rounding.ts`, recorded from Node."""

from api.bookkeeping.ore_rounding import ore_rounding_line, ore_settlement_residual


def test_ore_settlement_residual_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(ore_settlement_residual, parity_fixture("bookkeeping/ore_settlement_residual.expected.json.gz"))


def test_ore_rounding_line_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(ore_rounding_line, parity_fixture("bookkeeping/ore_rounding_line.expected.json.gz"))
