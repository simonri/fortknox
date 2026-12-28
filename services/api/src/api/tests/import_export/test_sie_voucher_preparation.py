"""prepareSIEVouchers, seriesNumberedInOrder and computeVoucherNumberRanges (their cases of
src/lib/import/__tests__/sie-import.test.ts)."""

import json
from collections.abc import Collection
from datetime import date
from typing import Any

import pytest
from api.accounts.bas_reference import get_bas_reference
from api.common.js_json import to_js_value
from api.sie.voucher_preparation import compute_voucher_number_ranges, prepare_sie_vouchers, series_numbered_in_order
from api.tests.import_export.sie_files import balances, identity, parsed_file, sek, voucher

SALE = (("1510", 1000), ("3001", -1000))


def prepare(vouchers: list[dict[str, Any]], default_series: str = "A", *, file: dict[str, Any] | None = None, **options: Any) -> dict[str, Any]:
  parsed = parsed_file(**(file or {}), vouchers=vouchers)
  accounts = identity("1510", "3001", "1930", "2010", "5611")
  return prepare_sie_vouchers(parsed, accounts, default_series, "import-1", **{"start_ordinal": 0, "account_ids": {}, **options})


def each(result: dict[str, Any], key: str) -> list[Any]:
  return [entry[key] for entry in result["preparedEntries"]]


class TestVoucherNumberRanges:
  def test_none_for_no_mapping(self) -> None:
    assert compute_voucher_number_ranges([]) == []

  def test_one_range_per_series(self) -> None:
    rows = [("B", 1), ("B", 2), ("B", 3), ("C", 1), ("C", 2), ("V", 1)]
    ranges = compute_voucher_number_ranges([{"sourceId": f"{s}{n}", "series": s, "targetNumber": n} for s, n in rows])
    assert ranges == [{"series": "B", "from": 1, "to": 3}, {"series": "C", "from": 1, "to": 2}, {"series": "V", "from": 1, "to": 1}]

  def test_numbers_with_a_gap(self) -> None:
    rows = [{"sourceId": "B1", "series": "B", "targetNumber": 5}, {"sourceId": "B2", "series": "B", "targetNumber": 9}]
    assert compute_voucher_number_ranges(rows) == [{"series": "B", "from": 5, "to": 9}]


class TestSourceReference:
  def test_each_verifikat_keeps_its_series(self) -> None:
    vouchers = [voucher("B", 1, *SALE), voucher("B", 2, *SALE), voucher("C", 1, *SALE), voucher("V", 1, *SALE)]
    result = prepare(vouchers, "B", account_ids={"1510": "acc-1510", "3001": "acc-3001"})
    assert each(result, "series") == ["B", "B", "C", "V"]
    assert [line["account_id"] for line in result["preparedEntries"][0]["lines"]] == ["acc-1510", "acc-3001"]

  def test_the_default_series_is_for_a_verifikat_without_one(self) -> None:
    assert each(prepare([voucher("", 1, *SALE), voucher("", 2, *SALE)], "V"), "series") == ["V", "V"]

  def test_verifikat_without_series_and_number_stay_apart(self) -> None:
    # SIE 4B leaves both to the receiver. They once shared the key "0", and all but the last were lost (#2546).
    vouchers = [voucher("", 0, *SALE, numberOmitted=True), voucher("", 0, ("1510", 2500), ("3001", -2500), numberOmitted=True)]
    result = prepare(vouchers, "V")
    assert (each(result, "sourceId"), each(result, "series")) == (["#1", "#2"], ["V", "V"])
    assert (each(result, "sourceSeries"), each(result, "sourceNumber")) == ([None, None], [None, None])

  def test_their_place_is_counted_in_the_file_and_not_in_the_group(self) -> None:
    result = prepare([voucher("", 0, *SALE, numberOmitted=True)], "V", start_ordinal=2)
    assert (each(result, "sourceId"), each(result, "sourceOrdinal")) == (["#3"], [2])

  def test_an_entry_is_keyed_by_its_source_reference(self) -> None:
    result = prepare([voucher("B", 1, *SALE), voucher("C", 7, *SALE)], "B")
    assert list(zip(each(result, "sourceId"), each(result, "series"), strict=True)) == [("B1", "B"), ("C7", "C")]

  def test_source_numbers_stay_across_a_skipped_verifikat(self) -> None:
    vouchers = [
      voucher("A", 1, *SALE, description="Receipt 2025-001, Acme AB"),
      voucher("A", 2),
      voucher("A", 3, *SALE, description="Invoice 2025-003, Jane Doe"),
    ]
    result = prepare(vouchers)
    assert [(row["voucherId"], row["reason"]) for row in result["skippedDetails"]] == [("A2", "zero_lines")]
    assert (each(result, "sourceSeries"), each(result, "sourceNumber")) == (["A", "A"], [1, 3])
    assert each(result, "description") == ["Receipt 2025-001, Acme AB", "Invoice 2025-003, Jane Doe"]

  def test_a_series_the_file_leaves_out_is_not_made_up(self) -> None:
    (entry,) = prepare([voucher("", 1, *SALE)], "V")["preparedEntries"]
    assert (entry["sourceSeries"], entry["sourceNumber"]) == (None, 1)

  def test_a_repeated_number_is_no_source_key_and_the_text_names_the_source(self) -> None:
    (entry,) = prepare([voucher("A", 762, *SALE, numberRepeated=True, description="Bokslut")], start_ordinal=908)["preparedEntries"]
    assert (entry["sourceId"], entry["sourceSeries"], entry["sourceNumber"]) == ("A762#909", "A", None)
    assert entry["description"] == "Bokslut (A762 i filen, numret upprepas)"

  def test_a_verifikat_without_a_text_is_named_after_its_reference(self) -> None:
    assert each(prepare([voucher("A", 4, *SALE, description="")]), "description") == ["Import: A4"]


class TestCorrectionHistory:
  def test_rides_beside_the_lines_and_never_as_lines(self) -> None:
    struck = [{"account": "1510", "amount": 1200, "description": "Fel konto", "signature": "EL"}]
    history = {"struck": struck, "added": [{"account": "3001", "amount": 1200, "signature": "EL"}]}
    corrected = voucher("A", 7, ("3001", 1200), ("1510", -1200), corrections=history)
    plain, entry = prepare([voucher("A", 6, *SALE), corrected])["preparedEntries"]
    assert "corrections" not in plain
    assert (plain["sieImportId"], plain["sourceOrdinal"]) == ("import-1", 0)
    assert (len(entry["lines"]), entry["sieImportId"]) == (2, "import-1")
    side = {"debit_amount": 1200, "credit_amount": 0, "sort_order": 0, "signature": "EL"}
    assert entry["corrections"] == {
      "struck": [{"account_number": "1510", "line_description": "Fel konto", **side}],
      "added": [{"account_number": "3001", "line_description": None, **side}],
      "signature": "EL",
    }

  def test_keeps_the_source_account_when_it_is_unmapped(self) -> None:
    corrected = voucher("A", 1, *SALE, corrections={"struck": [{"account": "9999", "amount": -1000}], "added": []})
    (entry,) = prepare([corrected])["preparedEntries"]
    row = {"account_number": "9999", "debit_amount": 0, "credit_amount": 1000, "line_description": None, "sort_order": 0, "signature": None}
    assert entry["corrections"] == {"struck": [row], "added": [], "signature": None}


class TestOpeningBalanceVoucher:
  CLOSING = balances(("1930", 37400.78), ("2010", -37400.78), year=-1)

  def source_type(self, description: str, amount: float) -> str:
    vouchers = [voucher("A", 1, ("1930", amount), ("2010", -amount), day=date(2024, 1, 1), description=description)]
    (entry,) = prepare(vouchers, file={"openingBalances": [], "closingBalances": self.CLOSING})["preparedEntries"]
    return entry["sourceType"]

  def test_is_tagged_even_when_the_file_has_last_years_ub(self) -> None:
    # The verifikat stands for the opening balance; deriving one too would book the amounts twice.
    assert self.source_type("Ingående balans", 37400.78) == "opening_balance"

  def test_other_wording_on_the_first_day_stays_an_import(self) -> None:
    assert self.source_type("Omföring", 1000) == "import"


class TestBalance:
  def test_a_gap_below_a_krona_closes_on_3740(self) -> None:
    result = prepare([voucher("A", 1, ("1510", 100), ("3001", -99.63))])
    assert result["skippedDetails"] == []
    (line,) = [line for line in result["preparedEntries"][0]["lines"] if line["line_description"] == "Öresutjämning"]
    assert (line["account_number"], line["debit_amount"], line["credit_amount"], line["sort_order"]) == ("3740", 0, sek("0.37"), 2)
    account = get_bas_reference(line["account_number"])
    assert account is not None
    assert account["account_name"] == "Öres- och kronutjämning"

  def test_exactly_a_krona_is_rounded_and_an_ore_more_is_skipped(self) -> None:
    result = prepare([voucher("A", 1, ("1510", 99), ("3001", -100)), voucher("A", 2, ("1510", 98.99), ("3001", -100))])
    assert result["preparedEntries"][0]["lines"][2]["debit_amount"] == 1
    (row,) = result["skippedDetails"]
    assert row == {
      "voucherId": "A2",
      "date": "2024-01-15",
      "description": "Voucher A2",
      "reason": "unbalanced",
      "balanceDiff": sek("1.01"),
      "totalDebit": sek("98.99"),
      "totalCredit": 100,
      "mappedLineCount": 2,
      "originalLineCount": 2,
      "sourceLines": [{"account": "1510", "amount": 98.99}, {"account": "3001", "amount": -100}],
    }

  def test_says_which_accounts_have_no_mapping_and_that_one_line_is_no_verifikat(self) -> None:
    vouchers = [voucher("A", 1, ("9999", 5), ("8888", 5), ("9999", 5), ("1510", -15)), voucher("A", 2, ("1510", 5), ("3001", 0))]
    unmapped, single = prepare(vouchers)["skippedDetails"]
    assert (unmapped["reason"], unmapped["unmappedAccounts"], unmapped["mappedLineCount"]) == ("unmapped", ["9999", "8888"], 1)
    assert (single["reason"], single["mappedLineCount"], single["originalLineCount"]) == ("single_line", 1, 2)

  def test_lines_carry_their_objects_and_whole_ore(self) -> None:
    parsed = voucher("A", 1, ("1510", 1.005), ("3001", -1.005))
    parsed["lines"][1] |= {"dimensions": {"6": "P1", "01": " KS "}, "description": "Rad"}
    lines = prepare([parsed])["preparedEntries"][0]["lines"]
    assert [(line["debit_amount"], line["credit_amount"], line["line_description"], line["dimensions"]) for line in lines] == [
      (sek("1.01"), 0, None, {}),
      (0, sek("1.01"), "Rad", {"1": "KS", "6": "P1"}),
    ]
    assert {line["currency"] for line in lines} == {"SEK"}


def cancelled(series: str, number: int, **overrides: Any) -> dict[str, Any]:
  """A verifikat Fortnox cancelled: every row struck (#BTRANS), none left."""
  struck = [{"account": "5611", "amount": 500}, {"account": "1930", "amount": -500}]
  return voucher(series, number, corrections={"struck": struck, "added": []}, **overrides)


def booked(series: str, number: int, **overrides: Any) -> dict[str, Any]:
  return voucher(series, number, ("5611", 500), ("1930", -500), **overrides)


def gaps(result: dict[str, Any]) -> list[tuple[str, int]]:
  return [(entry["sourceId"], entry.get("numberGap", {}).get("count", 0)) for entry in result["preparedEntries"]]


class TestSkippedNumber:
  """crm#1599: a source verifikat that is not booked keeps its number."""

  def test_the_next_booked_verifikat_of_the_series_holds_it(self) -> None:
    result = prepare([booked("A", 9), cancelled("A", 10), booked("A", 11), booked("A", 12)])
    assert [(row["voucherId"], row["reason"]) for row in result["skippedDetails"]] == [("A10", "zero_lines")]
    assert gaps(result) == [("A9", 0), ("A11", 1), ("A12", 0)]
    assert result["preparedEntries"][1]["numberGap"]["explanation"] == (
      "SIE-import: källsystemets verifikation A10 (makulerat i källsystemet) bokfördes inte. "
      + "Numret hålls tomt så att serien följer källsystemets numrering."
    )
    assert result["pendingNumberGaps"] == {}

  def test_a_run_is_held_per_series_whatever_the_reason(self) -> None:
    unbalanced = voucher("A", 3, ("5611", 500), ("1930", -400))
    result = prepare([booked("A", 1), cancelled("A", 2), unbalanced, booked("B", 1), booked("A", 4)])
    assert gaps(result) == [("A1", 0), ("B1", 0), ("A4", 2)]
    assert "A2 (makulerat i källsystemet), A3 (balanserar inte)" in result["preparedEntries"][2]["numberGap"]["explanation"]

  def test_a_hold_is_carried_to_the_next_group(self) -> None:
    first = prepare([booked("A", 1), cancelled("A", 2)])
    held = {"A": {"count": 1, "refs": ["A2 (makulerat i källsystemet)"]}}
    assert first["pendingNumberGaps"] == held
    second = prepare([cancelled("A", 3), booked("A", 4)], pending_number_gaps=first["pendingNumberGaps"])
    assert second["preparedEntries"][0]["numberGap"]["count"] == 2
    assert second["pendingNumberGaps"] == {}
    # The caller checkpoints its own state.
    assert first["pendingNumberGaps"] == held

  def test_names_five_and_counts_the_rest(self) -> None:
    (entry,) = prepare([*(cancelled("A", number) for number in range(2, 42)), booked("A", 42)])["preparedEntries"]
    assert entry["numberGap"]["count"] == 40
    assert "A6 (makulerat i källsystemet) och 35 till" in entry["numberGap"]["explanation"]
    assert len(entry["numberGap"]["explanation"]) <= 500

  def test_the_explanation_is_cut_at_what_the_column_holds(self) -> None:
    series = "S" * 100
    vouchers = [*(cancelled(series, number) for number in range(1, 6)), booked(series, 6)]
    explanation = prepare(vouchers)["preparedEntries"][0]["numberGap"]["explanation"]
    assert (len(explanation), explanation[-1]) == (500, "…")

  def test_a_verifikat_without_a_source_number_holds_none(self) -> None:
    (entry,) = prepare([cancelled("", 0, numberOmitted=True), booked("", 0, numberOmitted=True)])["preparedEntries"]
    assert "numberGap" not in entry

  def test_nothing_is_added_when_nothing_was_skipped(self) -> None:
    (entry,) = prepare([booked("A", 1)])["preparedEntries"]
    assert "numberGap" not in entry


class TestNumberMissingFromTheFile:
  """A number the source system left out of the export keeps its place."""

  @staticmethod
  def prepare(vouchers: list[dict[str, Any]], numbered_in_order: Collection[str] | None = None, **options: Any) -> dict[str, Any]:
    return prepare(vouchers, numbered_in_order=series_numbered_in_order(vouchers) if numbered_in_order is None else numbered_in_order, **options)

  def test_holds_the_numbers_between_two_verifikat(self) -> None:
    result = self.prepare([booked("A", 1), booked("A", 2), booked("A", 5), booked("A", 6)])
    assert gaps(result) == [("A1", 0), ("A2", 0), ("A5", 2), ("A6", 0)]
    assert result["preparedEntries"][2]["numberGap"]["explanation"] == (
      "SIE-import: källsystemets verifikationer A3-A4 (finns inte i filen) bokfördes inte. "
      + "Numren hålls tomma så att serien följer källsystemets numrering."
    )

  def test_names_one_missing_number_on_its_own(self) -> None:
    assert self.prepare([booked("A", 1), booked("A", 3)])["preparedEntries"][1]["numberGap"] == {
      "count": 1,
      "explanation": "SIE-import: källsystemets verifikation A2 (finns inte i filen) bokfördes inte. "
      + "Numret hålls tomt så att serien följer källsystemets numrering.",
    }

  def test_holds_a_missing_and_a_cancelled_one_in_number_order(self) -> None:
    result = self.prepare([booked("A", 1), cancelled("A", 3), booked("A", 4)])
    assert gaps(result) == [("A1", 0), ("A4", 2)]
    assert "A2 (finns inte i filen), A3 (makulerat i källsystemet)" in result["preparedEntries"][1]["numberGap"]["explanation"]

  def test_counts_the_numbers_a_range_covers(self) -> None:
    result = self.prepare([booked("A", 1), cancelled("A", 5), cancelled("A", 7), cancelled("A", 9), booked("A", 12)])
    gap = result["preparedEntries"][1]["numberGap"]
    # A2-A4, A5, A6, A7 and A8 are named (7 numbers), A9 and A10-A11 counted.
    assert gap["count"] == 10
    assert (
      "A2-A4 (finns inte i filen), A5 (makulerat i källsystemet), A6 (finns inte i filen), "
      + "A7 (makulerat i källsystemet), A8 (finns inte i filen) och 3 till"
    ) in gap["explanation"]

  def test_holds_nothing_before_the_first_of_a_series(self) -> None:
    # The source may number on from an earlier year.
    assert gaps(self.prepare([booked("A", 221), booked("A", 222)])) == [("A221", 0), ("A222", 0)]

  def test_holds_nothing_in_a_series_out_of_order_or_not_named(self) -> None:
    disordered = [booked("A", 1), booked("A", 5), booked("A", 3), booked("B", 1), booked("B", 3)]
    assert series_numbered_in_order(disordered) == ["B"]
    assert gaps(self.prepare(disordered)) == [("A1", 0), ("A5", 0), ("A3", 0), ("B1", 0), ("B3", 1)]
    assert gaps(self.prepare([booked("A", 1), booked("A", 3)], [])) == [("A1", 0), ("A3", 0)]

  def test_repeated_and_omitted_numbers_do_not_count_for_the_order(self) -> None:
    assert series_numbered_in_order([booked("A", 1), booked("A", 1, numberRepeated=True), booked("", 0, numberOmitted=True)]) == ["A"]

  def test_the_last_number_is_carried_to_the_next_group(self) -> None:
    first = self.prepare([booked("A", 1), booked("A", 2)], {"A"})
    second = self.prepare([booked("A", 5)], {"A"}, last_source_numbers=first["lastSourceNumbers"])
    assert second["preparedEntries"][0]["numberGap"]["count"] == 2
    assert (first["lastSourceNumbers"], second["lastSourceNumbers"]) == ({"A": 2}, {"A": 5})

  def test_adds_to_a_hold_checkpointed_before_ranges_were_counted(self) -> None:
    held = {"A": {"count": 1, "refs": ["A2 (makulerat i källsystemet)"]}}
    (entry,) = self.prepare([booked("A", 5)], {"A"}, last_source_numbers={"A": 2}, pending_number_gaps=held)["preparedEntries"]
    assert entry["numberGap"]["count"] == 3
    assert "A2 (makulerat i källsystemet), A3-A4 (finns inte i filen) bokfördes" in entry["numberGap"]["explanation"]
    assert "till" not in entry["numberGap"]["explanation"]


@pytest.mark.parametrize("key", ["preparedEntries", "skippedDetails", "pendingNumberGaps", "lastSourceNumbers"])
def test_the_result_is_stored_as_json(key: str) -> None:
  result = prepare([booked("A", 1), voucher("A", 2, ("5611", 5)), booked("A", 5), cancelled("A", 6)], numbered_in_order={"A"})
  assert json.loads(json.dumps(to_js_value(result[key])))
