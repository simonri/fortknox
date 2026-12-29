"""Port of src/lib/import/__tests__/sie-parser-pbudget.test.ts: #PBUDGET (accounted#134) is the month's budget per account
and object, read apart from the bookkeeping. The ledger import leaves it and says where it goes; the budget import reads it."""

from decimal import Decimal
from typing import Any

import pytest
from api.sie.parser import parse_sie_file
from api.tests.import_export.sie_files import sie

HEAD = (
  "#FLAGGA 0",
  "#SIETYP 4",
  '#FNAMN "Budget AB"',
  "#RAR 0 20270101 20271231",
  "#RAR -1 20260101 20261231",
  '#KONTO 3010 "Försäljning"',
  '#KONTO 5010 "Lokalhyra"',
  '#DIM 6 "Projekt"',
  '#OBJEKT 6 "H1" "Hem 1"',
)


def read(*records: str) -> dict[str, Any]:
  return parse_sie_file(sie(*HEAD, *records))


def test_reads_year_month_account_objects_and_amount() -> None:
  parsed = read("#PBUDGET 0 202701 3010 {} -100000.00", '#PBUDGET 0 202702 5010 {6 "H1"} 12500.50 3', "#PBUDGET -1 202612 3010 {} -90000")
  assert parsed["periodBudgets"] == [
    {"yearIndex": 0, "month": "2027-01", "account": "3010", "amount": -100000, "line": 10},
    {"yearIndex": 0, "month": "2027-02", "account": "5010", "dimensions": {"6": "H1"}, "amount": Decimal("12500.5"), "quantity": 3, "line": 11},
    {"yearIndex": -1, "month": "2026-12", "account": "3010", "amount": -90000, "line": 12},
  ]


def test_is_kept_out_of_the_bookkeeping_and_says_where_it_goes() -> None:
  parsed = read("#PBUDGET 0 202701 3010 {} -100000.00")
  assert (parsed["vouchers"], parsed["resultBalances"]) == ([], [])
  [notice] = [issue for issue in parsed["issues"] if issue.get("tag") == "PBUDGET"]
  assert notice["severity"] == "info"
  assert "1 budgetrader" in notice["message"]
  assert "Budget" in notice["message"]
  assert not any("Okänd tagg: #PBUDGET" in issue["message"] for issue in parsed["issues"])


def test_reads_an_amount_whose_writer_left_the_object_list_out() -> None:
  assert read("#PBUDGET 0 202703 3010 -5000")["periodBudgets"] == [{"yearIndex": 0, "month": "2027-03", "account": "3010", "amount": -5000, "line": 10}]


@pytest.mark.parametrize("record", ["0 2027-01 3010 {} -1", "0 202713 3010 {} -1", "0 202701 3010 {} abc"])
def test_a_broken_month_or_amount_is_skipped_with_a_warning(record: str) -> None:
  parsed = read(f"#PBUDGET {record}")
  assert parsed["periodBudgets"] == []
  assert [issue["severity"] for issue in parsed["issues"] if issue.get("tag") == "PBUDGET"] == ["warning"]


def test_psaldo_is_skipped_in_silence() -> None:
  parsed = read("#PSALDO 0 202701 3010 {} -42000.00")
  assert parsed["periodBudgets"] == []
  assert not any("#PSALDO" in issue["message"] for issue in parsed["issues"])
