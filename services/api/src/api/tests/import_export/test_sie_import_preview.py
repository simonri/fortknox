"""generateImportPreview (the preview cases of src/lib/import/__tests__/sie-import.test.ts)."""

from typing import Any

from api.sie.effective_balances import is_balance_sheet_account
from api.sie.import_preview import generate_import_preview
from api.tests.import_export.sie_files import balances, mapping, parsed_file, sek, voucher

MAPPINGS = [mapping("1510", "1510"), mapping("1930", "1930"), mapping("2440", "2440")]


def trial_balance(*rows: tuple[str, float]) -> tuple[Any, Any, bool]:
  found = generate_import_preview(parsed_file(openingBalances=balances(*rows)), MAPPINGS)["trialBalance"]
  return found["totalDebit"], found["totalCredit"], found["isBalanced"]


class TestTrialBalance:
  def test_adds_the_debit_side_from_positive_amounts(self) -> None:
    assert generate_import_preview(parsed_file(), MAPPINGS)["trialBalance"]["totalDebit"] == 150000

  def test_adds_the_credit_side_from_negative_amounts(self) -> None:
    assert generate_import_preview(parsed_file(), MAPPINGS)["trialBalance"]["totalCredit"] == 150000

  def test_tells_a_balanced_file(self) -> None:
    assert generate_import_preview(parsed_file(), MAPPINGS[:1])["trialBalance"]["isBalanced"] is True

  def test_tells_an_unbalanced_file(self) -> None:
    assert trial_balance(("1510", 50000), ("1930", 100000)) == (150000, 0, False)

  def test_judges_the_opening_balance_on_what_it_books_each_line_in_whole_ore(self) -> None:
    # 100,0075 books as 100,01, though the raw difference is under one öre.
    assert trial_balance(("1930", 100), ("2081", -100.0075)) == (100, sek("100.01"), False)

  def test_no_opening_balance_is_balanced(self) -> None:
    assert trial_balance() == (0, 0, True)


class TestPassedThrough:
  def test_company_name(self) -> None:
    assert generate_import_preview(parsed_file(), [])["companyName"] == "Test AB"

  def test_org_number(self) -> None:
    assert generate_import_preview(parsed_file(), [])["orgNumber"] == "5566778899"

  def test_a_file_that_names_no_company(self) -> None:
    header = {**parsed_file()["header"], "companyName": None, "orgNumber": None}
    preview = generate_import_preview(parsed_file(header=header), [])
    assert (preview["companyName"], preview["orgNumber"]) == (None, None)

  def test_account_count(self) -> None:
    assert generate_import_preview(parsed_file(), [])["accountCount"] == 3

  def test_voucher_count(self) -> None:
    assert generate_import_preview(parsed_file(), [])["voucherCount"] == 1

  def test_transaction_line_count(self) -> None:
    assert generate_import_preview(parsed_file(), [])["transactionLineCount"] == 3

  def test_the_parsers_issues(self) -> None:
    issues = [
      {"severity": "warning", "line": 5, "message": "Okänd tagg: #FOO, ignoreras", "tag": "FOO"},
      {"severity": "error", "line": 10, "message": "Invalid voucher", "tag": "VER"},
    ]
    assert generate_import_preview(parsed_file(issues=issues), [])["issues"] == issues

  def test_the_series_of_the_file_once_each_in_order(self) -> None:
    vouchers = [voucher("V", 1), voucher(" B ", 1), voucher("B", 2), voucher("", 3)]
    assert generate_import_preview(parsed_file(vouchers=vouchers), [])["voucherSeriesInFile"] == ["B", "V"]


class TestMappingStatus:
  def test_counts_mapped_and_unmapped(self) -> None:
    status = generate_import_preview(parsed_file(), [*MAPPINGS[:2], mapping("2440", "", 0)])["mappingStatus"]
    assert status == {"total": 3, "mapped": 2, "unmapped": 1, "lowConfidence": 0}

  def test_counts_the_uncertain_ones(self) -> None:
    status = generate_import_preview(parsed_file(), [mapping("1510", "1510"), mapping("3400", "3001", 0.3)])["mappingStatus"]
    assert status["lowConfidence"] == 1


class TestDerivedOpeningBalance:
  """Issue #675: a file without #IB 0 opens on last year's #UB."""

  @staticmethod
  def parsed() -> dict[str, Any]:
    closing = [*balances(("1930", 37400.78), ("2440", -37400.78), year=-1), *balances(("1930", 160406), ("2440", -160406))]
    return parsed_file(openingBalances=[], closingBalances=closing)

  def test_totals_come_from_the_derived_balances(self) -> None:
    preview = generate_import_preview(self.parsed(), MAPPINGS)
    # The review step offers the opening balance only when its total is above zero.
    assert preview["openingBalanceTotal"] == sek("37400.78")
    assert preview["trialBalance"] == {"totalDebit": sek("37400.78"), "totalCredit": sek("37400.78"), "isBalanced": True}

  def test_an_issue_says_so_without_touching_the_files_own(self) -> None:
    parsed = self.parsed()
    (issue,) = generate_import_preview(parsed, MAPPINGS)["issues"]
    assert issue["severity"] == "info"
    assert "härleds från föregående års utgående balans" in issue["message"]
    assert parsed["issues"] == []

  def test_no_issue_when_the_file_has_its_own_ib(self) -> None:
    assert generate_import_preview(parsed_file(), MAPPINGS)["issues"] == []


class TestBalanceSheetAccount:
  def test_class_1_is(self) -> None:
    assert is_balance_sheet_account("1510")
    assert is_balance_sheet_account("1930")

  def test_class_2_is(self) -> None:
    assert is_balance_sheet_account("2099")
    assert is_balance_sheet_account("2440")

  def test_class_3_is_not(self) -> None:
    assert not is_balance_sheet_account("3001")
    assert not is_balance_sheet_account("3740")

  def test_classes_4_to_8_are_not(self) -> None:
    assert not any(map(is_balance_sheet_account, ("4010", "5010", "6211", "7210", "8999")))
