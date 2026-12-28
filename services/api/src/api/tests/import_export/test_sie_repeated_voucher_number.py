"""Port of src/lib/import/__tests__/sie-repeated-voucher-number.test.ts: a file that uses a series and number twice
(crm#1653: two year-end vouchers numbered again with numbers the year's own vouchers already had).

journal_import_source_owned_idx keeps (series, source number) unique per year, so the import wrote everything before the
repeat and then failed the same chunk on every retry. Both vouchers are bookkeeping: the repeat is booked last without a
source key, and every other voucher keeps its place and its source number."""

from datetime import date
from typing import Any

from api.sie.file_validation import validate_sie_file
from api.sie.parser import move_repeated_voucher_numbers_last, parse_sie_file
from api.sie.voucher_preparation import prepare_sie_vouchers
from api.tests.import_export.sie_files import identity, sie


def ver(series: str, number: int, day: str, description: str, amount: int) -> list[str]:
  return [f'#VER {series} {number} {day} "{description}"', "{", f"#TRANS 1930 {{}} {amount}.00", f"#TRANS 3001 {{}} -{amount}.00", "}"]


FILE = sie(
  "#FLAGGA 0",
  '#PROGRAM "Capego Bokslut" "1.0"',
  "#SIETYP 4",
  "#RAR 0 20250201 20260131",
  *ver("A", 1, "20250203", "Första", 100),
  *ver("A", 2, "20250207", "Andra", 200),
  *ver("A", 2, "20260131", "Bokslut", 300),
  *ver("A", 3, "20250210", "Tredje", 400),
  *ver("B", 1, "20250301", "Annan serie", 500),
)


def prepare(parsed: dict[str, Any]) -> dict[str, Any]:
  return prepare_sie_vouchers(parsed, identity("1930", "3001"), "A", "import-1", start_ordinal=0, account_ids={})


def numbers(vouchers: list[dict[str, Any]]) -> list[str]:
  return [f"{voucher['series']}{voucher['number']}" for voucher in vouchers]


def warnings(parsed: dict[str, Any]) -> list[str]:
  return [issue["message"] for issue in parsed["issues"] if issue.get("tag") == "VER" and issue["severity"] == "warning"]


def bare(series: str, number: int, **overrides: Any) -> dict[str, Any]:
  return {"date": date(2026, 1, 1), "description": "", "lines": [], "series": series, "number": number, **overrides}


def test_the_repeat_moves_after_every_other_voucher_and_is_marked() -> None:
  parsed = parse_sie_file(FILE)
  assert [(voucher["description"], voucher.get("numberRepeated", False)) for voucher in parsed["vouchers"]] == [
    ("Första", False),
    ("Andra", False),
    ("Tredje", False),
    ("Annan serie", False),
    ("Bokslut", True),
  ]
  assert numbers(parsed["vouchers"]) == ["A1", "A2", "A3", "B1", "A2"]
  assert parsed["stats"]["totalVouchers"] == 5


def test_the_repeat_is_booked_without_a_source_key_under_a_reference_of_its_own() -> None:
  prepared = prepare(parse_sie_file(FILE))
  entries = prepared["preparedEntries"]
  assert [(entry["sourceId"], entry["series"], entry["sourceSeries"], entry["sourceNumber"]) for entry in entries] == [
    ("A1", "A", "A", 1),
    ("A2", "A", "A", 2),
    ("A3", "A", "A", 3),
    ("B1", "B", "B", 1),
    ("A2#5", "A", "A", None),
  ]
  # The text names the source voucher the number no longer does; nothing is held.
  assert entries[4]["description"] == "Bokslut (A2 i filen, numret upprepas)"
  assert [entry.get("numberGap") for entry in entries] == [None] * 5
  assert prepared["pendingNumberGaps"] == {}


def test_the_preview_warns_naming_the_numbers_and_does_not_refuse() -> None:
  parsed = parse_sie_file(FILE)
  [warning] = warnings(parsed)
  assert "A2" in warning
  assert "Båda verifikationerna bokförs" in warning
  assert validate_sie_file(parsed)["valid"] is True


def test_a_file_without_repeats_is_left_as_it_was() -> None:
  parsed = parse_sie_file(FILE.replace("#VER A 2 20260131", "#VER A 4 20260131"))
  assert numbers(parsed["vouchers"]) == ["A1", "A2", "A4", "A3", "B1"]
  assert not any(voucher.get("numberRepeated") for voucher in parsed["vouchers"])
  assert [entry["sourceId"] for entry in prepare(parsed)["preparedEntries"]] == ["A1", "A2", "A4", "A3", "B1"]
  assert warnings(parsed) == []


def test_vouchers_without_a_number_or_a_series_are_no_repeats() -> None:
  vouchers = [bare("", 0, numberOmitted=True), bare("", 0, numberOmitted=True), bare("", 7), bare("", 7), bare("A", 7)]
  assert move_repeated_voucher_numbers_last(vouchers) == []
  assert not any(voucher.get("numberRepeated") for voucher in vouchers)


def test_names_every_repeat_of_a_number_used_three_times() -> None:
  vouchers = [bare("A", 1), bare("A", 1), bare("A", 1), bare("A", 2)]
  assert move_repeated_voucher_numbers_last(vouchers) == ["A1", "A1"]
  assert [(voucher["number"], voucher.get("numberRepeated", False)) for voucher in vouchers] == [(1, False), (2, False), (1, True), (1, True)]
