"""Several SIE files, one per year, as one view (port of src/lib/import/__tests__/sie-merge.test.ts)."""

from typing import Any

import pytest
from api.sie import service
from api.sie.import_preview import generate_import_preview
from api.sie.merge import merge_parsed_sie_files
from api.sie.parser import parse_sie_file as parse


def _voucher(number: int, day: str, description: str, account: str, amount: int = 100) -> list[str]:
  return [f'#VER A {number} {day} "{description}"', "{", f"#TRANS {account} {{}} {amount}.00", f"#TRANS 1930 {{}} -{amount}.00", "}"]


def _year(year: int, *rows: str, company: str = "Exempel Punkt Com AB", vouchers: tuple[list[str], ...] = ()) -> dict[str, Any]:
  """One provider-style SIE 4 export per fiscal year, as fetch_provider_sie_files returns them, oldest first."""
  head = ["#FLAGGA 0", "#SIETYP 4", f'#FNAMN "{company}"', "#ORGNR 5566778899"]
  years = [f"#RAR 0 {year}0101 {year}1231", f"#RAR -1 {year - 1}0101 {year - 1}1231"]
  accounts = ['#KONTO 1930 "Företagskonto"', '#KONTO 2641 "Ingående moms"']
  return parse("\n".join([*head, *years, *accounts, *rows, *(line for voucher in vouchers for line in voucher)]))


@pytest.fixture
def rich_and_empty() -> dict[str, Any]:
  """A full year and a mid-year export of the next, which has accounts but no vouchers."""
  vouchers = (_voucher(1, "20250110", "Loopia", "4010"), _voucher(2, "20250211", "Loopia", "4010"), _voucher(3, "20250320", "Kund AB", "3041", 900))
  rows = ('#KONTO 4010 "Material"', '#KONTO 3041 "Försäljning tjänster"', "#IB 0 1930 5000.00", "#IB 0 2081 -5000.00")
  return merge_parsed_sie_files([_year(2025, *rows, vouchers=vouchers), _year(2026)])


def test_refuses_an_empty_list_and_passes_a_single_file_through_unchanged() -> None:
  with pytest.raises(ValueError, match="at least one parsed file"):
    merge_parsed_sie_files([])
  parsed = _year(2026)
  assert merge_parsed_sie_files([parsed]) is parsed


def test_merges_distinct_years_with_the_fiscal_years_oldest_first() -> None:
  first = _year(2024, '#KONTO 4010 "Material"', vouchers=(_voucher(1, "20240315", "Bolagsverket", "4010"), _voucher(2, "20240601", "Loopia", "4010")))
  second = _year(2025, '#KONTO 3041 "Försäljning tjänster"', vouchers=(_voucher(1, "20250210", "Kund AB", "3041", 250),))
  merged = merge_parsed_sie_files([first, second, _year(2026)])
  assert len(merged["vouchers"]) == 3
  assert [(year["yearIndex"], year["start"]) for year in merged["header"]["fiscalYears"]] == [
    (-3, "2023-01-01"),
    (-2, "2024-01-01"),
    (-1, "2025-01-01"),
    (0, "2026-01-01"),
  ]
  assert merged["stats"] == {
    "totalAccounts": 4,
    "totalVouchers": 3,
    "totalTransactionLines": 6,
    "fiscalYearStart": "2026-01-01",
    "fiscalYearEnd": "2026-12-31",
  }
  assert sorted(account["number"] for account in merged["accounts"]) == ["1930", "2641", "3041", "4010"]
  assert (merged["header"]["companyName"], merged["header"]["orgNumber"]) == ("Exempel Punkt Com AB", "5566778899")


def test_an_account_keeps_its_first_name_and_gets_what_a_later_file_knows() -> None:
  older = _year(2024, '#KONTO 4010 "Material och varor"')
  merged = merge_parsed_sie_files([older, _year(2025, '#KONTO 4010 "Inköp material"', "#SRU 4010 7512")])
  [account] = [account for account in merged["accounts"] if account["number"] == "4010"]
  assert (account["name"], account["sruCode"]) == ("Material och varor", "7512")
  # The file itself is left as it was.
  assert not any(account.get("sruCode") for account in older["accounts"])


def test_an_empty_newest_file_and_a_rich_older_one_make_a_rich_view(rich_and_empty: dict[str, Any]) -> None:
  """The bug: "Hittade 740 konton och 0 verifikationer", from the newest file alone."""
  assert (rich_and_empty["stats"]["totalVouchers"], len(rich_and_empty["openingBalances"])) == (3, 2)
  preview = generate_import_preview(rich_and_empty, [])
  # 1930, 2641, 4010 and 3041 from #KONTO, and 2081 from its #IB.
  assert (preview["voucherCount"], preview["accountCount"]) == (3, 5)


@pytest.mark.needs_stub("api.sie.service.build_theater_model")
def test_the_theater_gets_the_whole_history(rich_and_empty: dict[str, Any]) -> None:
  model = service.build_theater_model(rich_and_empty)
  assert (model["totalVouchers"], len(model["years"]) >= 2, len(model["accounts"]) > 0) == (3, True, True)
  assert "Loopia" in [counterparty["name"] for counterparty in model["counterparties"]]


def test_the_most_common_company_name_wins_and_the_issues_follow_each_other() -> None:
  # An #OIB row without an object is a warning, so each file has one of its own.
  files = [_year(2024, "#OIB 0 1930 {} 1.00", company="Gamla Namnet AB"), _year(2025, "#OIB 0 2641 {} 2.00"), _year(2026)]
  merged = merge_parsed_sie_files(files)
  assert merged["header"]["companyName"] == "Exempel Punkt Com AB"
  assert merged["issues"] == [issue for file in files for issue in file["issues"]]
  assert len(merged["issues"]) >= 2


def test_a_tie_goes_to_the_company_name_that_reaches_the_highest_count_first() -> None:
  names = ["A AB", "B AB", "B AB", "A AB"]
  merged = merge_parsed_sie_files([_year(2022 + index, company=name) for index, name in enumerate(names)])
  assert merged["header"]["companyName"] == "B AB"


def test_dimensions_are_kept_once_per_number_and_their_values_per_number_and_code() -> None:
  shared = ('#DIM 6 "Projekt"', '#OBJEKT 6 "P1" "Bryggan"')
  merged = merge_parsed_sie_files([_year(2024, *shared), _year(2025, *shared, '#OBJEKT 6 "P2" "Kajen"')])
  assert len(merged["dimensions"]) == 1
  assert [value["code"] for value in merged["dimensionValues"]] == ["P1", "P2"]


def test_the_header_takes_the_highest_type_and_the_first_file_that_names_a_value() -> None:
  first, second = _year(2024), _year(2025)
  first["header"] |= {"sieType": 1, "flagga": 0, "program": None, "currency": ""}
  second["header"] |= {"sieType": 4, "flagga": 1, "program": "Fortnox", "currency": "EUR"}
  header = merge_parsed_sie_files([first, second])["header"]
  assert [header[key] for key in ("sieType", "flagga", "program", "currency")] == [4, 1, "Fortnox", "EUR"]
