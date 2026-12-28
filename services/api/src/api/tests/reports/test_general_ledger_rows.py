"""Port of src/lib/reports/__tests__/general-ledger-rows.test.ts."""

from decimal import Decimal
from typing import Any

import pytest
from api.reports.general_ledger_rows import (
  LEDGER_ROW_ORDER,
  LedgerRowSort,
  arrange_ledger_rows,
  is_ledger_row_order,
  ledger_balance_runs,
  ledger_row_sort_token,
  matches_ledger_row_search,
  parse_ledger_row_sort,
)

Row = dict[str, Any]
TOKENS = ["date_asc", "date_desc", "voucher_asc", "voucher_desc", "debit_asc", "debit_desc", "credit_asc", "credit_desc"]


def row(date: str, voucher: str, description: str, debit: str, credit: str, balance: str) -> Row:
  return {
    "date": date,
    "voucher_series": voucher[0],
    "voucher_number": int(voucher[1:]),
    "description": description,
    "debit": Decimal(debit),
    "credit": Decimal(credit),
    "balance": Decimal(balance),
  }


# One account in ledger order (date, verifikat number), balances from 1 000.
ROWS = [
  row("2026-01-05", "A3", "Kundbetalning", "12500", "0", "13500"),
  row("2026-01-20", "B1", "Hyra januari", "0", "8000", "5500"),
  row("2026-02-01", "A7", "Insättning", "300", "0", "5800"),
  row("2026-02-01", "A71", "Bankavgift", "0", "45.5", "5754.5"),
  row("2026-03-15", "A72", "Hyra mars", "0", "8000", "-2245.5"),
  row("2026-03-15", "A80", "Kundbetalning 12500", "20000", "0", "17754.5"),
]

# Rows that tie: A12 books the account twice (a debit line, then a credit line) and A13 follows on the same day with the amount of
# A12's first line.
TIES = [
  row("2026-04-01", "A11", "Dagen före", "100", "0", "1100"),
  row("2026-04-02", "A12", "Första raden", "500", "0", "1600"),
  row("2026-04-02", "A12", "Andra raden", "0", "200", "1400"),
  row("2026-04-02", "A13", "Samma belopp", "500", "0", "1900"),
]


def arranged(sort: str | None = None, search: str | None = None) -> str:
  rows = arrange_ledger_rows(ROWS, sort=parse_ledger_row_sort(sort), search=search).rows
  return " ".join(f"{r['voucher_series']}{r['voucher_number']}" for r in rows)


def texts(sort: str) -> list[str]:
  return [r["description"] for r in arrange_ledger_rows(TIES, sort=parse_ledger_row_sort(sort)).rows]


class TestSortTokens:
  def test_reads_a_column_and_a_direction_and_writes_them_back(self) -> None:
    for token in TOKENS:
      sort = parse_ledger_row_sort(token)
      assert sort is not None
      assert ledger_row_sort_token(sort) == token
    assert parse_ledger_row_sort("date_desc") == LedgerRowSort("date", ascending=False)

  @pytest.mark.parametrize("token", [None, "", "date", "balance_asc", "date_up", "date_asc,voucher_asc", "DATE_ASC"])
  def test_reads_nothing_else_as_a_sort(self, token: str | None) -> None:
    assert parse_ledger_row_sort(token) is None

  def test_ledger_order_is_oldest_first_on_the_date_and_nothing_else(self) -> None:
    assert is_ledger_row_order(LEDGER_ROW_ORDER)
    assert [token for token in TOKENS if (sort := parse_ledger_row_sort(token)) and is_ledger_row_order(sort)] == ["date_asc"]


class TestArrangement:
  def test_leaves_the_rows_as_they_are_in_ledger_order_without_a_search(self) -> None:
    assert arrange_ledger_rows(ROWS) == (ROWS, None)
    assert arrange_ledger_rows(ROWS, sort=LEDGER_ROW_ORDER, search="  ").rows == ROWS

  @pytest.mark.parametrize("token", TOKENS[1:])
  def test_never_changes_a_row(self, token: str) -> None:
    rows = arrange_ledger_rows(ROWS, sort=parse_ledger_row_sort(token)).rows
    assert sorted(id(r) for r in rows) == sorted(id(r) for r in ROWS)

  def test_shows_newest_first_as_ledger_order_backwards(self) -> None:
    assert arranged("date_desc") == "A80 A72 A71 A7 B1 A3"
    rows = arrange_ledger_rows(ROWS, sort=LedgerRowSort("date", ascending=False)).rows
    assert [str(r["balance"]) for r in rows] == ["17754.5", "-2245.5", "5754.5", "5800", "5500", "13500"]

  def test_sorts_on_the_verifikat_by_series_then_number_as_a_number(self) -> None:
    assert arranged("voucher_asc") == "A3 A7 A71 A72 A80 B1"
    assert arranged("voucher_desc") == "B1 A80 A72 A71 A7 A3"
    rows = [{**ROWS[0], "voucher_number": number} for number in (10, 9)]
    assert [r["voucher_number"] for r in arrange_ledger_rows(rows, sort=LedgerRowSort("voucher", ascending=True)).rows] == [9, 10]

  def test_sorts_on_one_side_with_the_rows_that_have_nothing_on_it_last(self) -> None:
    assert arranged("debit_desc") == "A80 A3 A7 B1 A71 A72"
    assert arranged("debit_asc") == "A7 A3 A80 B1 A71 A72"
    # Equal amounts keep their ledger order (B1 before A72).
    assert arranged("credit_desc") == "B1 A72 A71 A3 A7 A80"
    assert arranged("credit_asc") == "A71 B1 A72 A3 A7 A80"

  def test_narrows_to_a_verifikat_label_exactly(self) -> None:
    assert [arranged(search=needle) for needle in ("A71", "a 7", "B-1")] == ["A71", "A7", "B1"]

  def test_narrows_to_the_rows_whose_text_holds_the_needle_whatever_its_case(self) -> None:
    assert arranged(search="HYRA") == "B1 A72"

  def test_narrows_to_an_amount_on_either_side_next_to_the_text_match(self) -> None:
    # A3 has the amount, A80 mentions it.
    assert arranged(search="12500") == "A3 A80"
    assert [arranged(search=needle) for needle in ("12 500 kr", "8 000", "45,50")] == ["A3", "B1 A72", "A71"]
    # The amount is exact: 800 is not 8 000, and a balance is not an amount.
    assert [arranged(search=needle) for needle in ("800", "5 500")] == ["", ""]

  def test_narrows_to_a_bokforingsdatum_or_a_month(self) -> None:
    assert [arranged(search=needle) for needle in ("2026-02-01", "2026-03")] == ["A7 A71", "A72 A80"]

  def test_sums_what_the_search_found_and_sorts_it_like_any_rows(self) -> None:
    assert arranged("date_desc", "hyra") == "A72 B1"
    assert arrange_ledger_rows(ROWS, search="hyra").matched == {"debit": 0, "credit": 16000}
    assert arrange_ledger_rows(ROWS, search="kundbetalning").matched == {"debit": 32500, "credit": 0}

  def test_answers_no_rows_and_zero_sums_when_nothing_matches(self) -> None:
    assert arrange_ledger_rows(ROWS, search="finns inte") == ([], {"debit": 0, "credit": 0})

  def test_does_not_reorder_the_rows_it_was_given(self) -> None:
    before = list(ROWS)
    arrange_ledger_rows(ROWS, sort=LedgerRowSort("debit", ascending=False), search="a")
    assert before == ROWS


class TestRowsThatTie:
  def test_keeps_the_lines_of_one_verifikat_in_ledger_order_whichever_way_the_verifikat_run(self) -> None:
    assert texts("voucher_asc") == ["Dagen före", "Första raden", "Andra raden", "Samma belopp"]
    assert texts("voucher_desc") == ["Samma belopp", "Första raden", "Andra raden", "Dagen före"]

  def test_keeps_equal_amounts_in_ledger_order_whichever_way_the_amounts_run(self) -> None:
    assert texts("debit_desc") == ["Första raden", "Samma belopp", "Dagen före", "Andra raden"]
    assert texts("debit_asc") == ["Dagen före", "Första raden", "Samma belopp", "Andra raden"]

  def test_turns_ties_around_when_the_newest_comes_first_so_the_balance_reads_backwards(self) -> None:
    rows = arrange_ledger_rows(TIES, sort=LedgerRowSort("date", ascending=False)).rows
    assert [r["description"] for r in rows] == ["Samma belopp", "Andra raden", "Första raden", "Dagen före"]
    # A row's balance, less what the row itself moved, is the balance of the row under it.
    assert [r["balance"] - r["debit"] + r["credit"] for r in rows[:-1]] == [r["balance"] for r in rows[1:]]


class TestSearchAndBalance:
  def test_reads_the_needle_as_the_verifikat_list_does(self) -> None:
    needles = ["A71", "45,5", "2026-02", "avgift", "A72", "2026-03"]
    assert [matches_ledger_row_search(ROWS[3], needle) for needle in needles] == [True] * 4 + [False] * 2

  @pytest.mark.parametrize(("token", "search"), [("date_asc", ""), ("date_desc", None), ("date_desc", "  ")])
  def test_the_balance_runs_in_date_order_with_every_row_present(self, token: str, search: str | None) -> None:
    sort = parse_ledger_row_sort(token)
    assert sort is not None
    assert ledger_balance_runs(sort, search)

  @pytest.mark.parametrize(("token", "search"), [("voucher_asc", ""), ("debit_desc", ""), ("date_asc", "hyra")])
  def test_the_balance_does_not_run_on_another_order_or_under_a_search(self, token: str, search: str) -> None:
    sort = parse_ledger_row_sort(token)
    assert sort is not None
    assert not ledger_balance_runs(sort, search)
