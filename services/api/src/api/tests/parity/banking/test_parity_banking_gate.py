"""banking.api.01's routes against Accounted (fixtures from docs/port/tools/parity/record_banking_gate.py, oracle
banking_gate_oracle.ts): ensureFiscalPeriod's räkenskapsår bounds and name (fiscal_period_for_date, shared by the
categorize route and categorize_core) and the book route's TRANSACTION_BOOK_BANK_LINE_DIRECTION texts with the
formatCurrency amount (bank_line_direction_refusal)."""

from api.transactions.categorize_core import fiscal_period_for_date
from api.transactions.endpoints import bank_line_direction_refusal


def test_fiscal_period_for_date_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(fiscal_period_for_date, parity_fixture("banking/fiscal_period_for_date.expected.json.gz"))


def test_bank_line_direction_refusal_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(bank_line_direction_refusal, parity_fixture("banking/bank_line_direction_refusal.expected.json.gz"))
