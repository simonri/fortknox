"""bookkeeping.api.05's pure helpers against Accounted, recorded from Node
(docs/port/tools/parity/record_bookkeeping_entry_helpers.py): engine.ts validateBalance, entry-preview.ts
toEntryPreview, fiscal-year-gaps.ts findFiscalYearGaps and describeFiscalYearGap."""

from typing import Any

from api.bookkeeping.engine import validate_balance
from api.bookkeeping.entry_preview import to_entry_preview
from api.bookkeeping.fiscal_year_gaps import describe_fiscal_year_gap, find_fiscal_year_gaps


def _balance(lines: list[dict[str, Any]]) -> dict[str, Any]:
  valid, total_debit, total_credit = validate_balance(lines)
  return {"valid": valid, "totalDebit": total_debit, "totalCredit": total_credit}


def test_validate_balance_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(_balance, parity_fixture("bookkeeping/engine_validate_balance.expected.json.gz"))


def test_to_entry_preview_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(to_entry_preview, parity_fixture("bookkeeping/entry_preview.expected.json.gz"))


def test_find_fiscal_year_gaps_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(find_fiscal_year_gaps, parity_fixture("bookkeeping/fiscal_year_gaps_find.expected.json.gz"))


def test_describe_fiscal_year_gap_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(describe_fiscal_year_gap, parity_fixture("bookkeeping/fiscal_year_gaps_describe.expected.json.gz"))
