"""An SIE import leaves no amount out for a missing target account (port of
src/lib/import/__tests__/sie-amounts-without-target.test.ts, 14 cases). The ledger an import leaves behind is built by the
functions the job runs."""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

import pytest
from api.common.user_facing import user_facing_code
from api.money import round_ore, to_double
from api.sie.account_mapper import mappings_to_map
from api.sie.amounts_without_target import find_sie_amounts_without_target, sie_accounts_carrying_amounts, sie_accounts_offered_for_mapping
from api.sie.import_entries import build_sie_migration_adjustment_entry, build_sie_opening_balance_entry, validate_ib_balance
from api.sie.import_jobs import SIEJobValidationError
from api.sie.job_validation import validate_sie_job_input
from api.sie.parser import parse_sie_file
from api.sie.voucher_preparation import prepare_sie_vouchers
from api.tests.fixtures.fortnox_source_system_accounts import BAS_ACCOUNTS, FORTNOX_YEAR
from api.tests.import_export.sie_files import mapping

OPTIONS = {"filename": "migration-sie-2026-01-01.se", "createFiscalPeriod": True, "importOpeningBalances": True, "importTransactions": True}
PARSED = parse_sie_file(FORTNOX_YEAR)
BAS = [mapping(account, account) for account in BAS_ACCOUNTS]
MAPPED = [*BAS, mapping("0999", "4010")]


def admit(mappings: list[dict[str, Any]], **options: Any) -> None:
  validate_sie_job_input(FORTNOX_YEAR, parse_sie_file(FORTNOX_YEAR), mappings, {**OPTIONS, **options})


def refusal(mappings: list[dict[str, Any]]) -> SIEJobValidationError:
  with pytest.raises(SIEJobValidationError) as refused:
    admit(mappings)
  return refused.value


class Ledger:
  """The balances per account after the IB verifikat and every prepared voucher, and the vouchers' own movements."""

  def __init__(self, mappings: list[dict[str, Any]]) -> None:
    self.account_map = mappings_to_map(mappings)
    self.balances: dict[str, Decimal] = {}
    self.movements: dict[str, Decimal] = {}
    rounding = validate_ib_balance(PARSED, self.account_map).rounding_adjustment
    opening = build_sie_opening_balance_entry("period-1", PARSED, self.account_map, rounding, "IB", "2099")
    self._post(self.balances, opening["lines"] if opening else [])
    self.prepared = prepare_sie_vouchers(PARSED, self.account_map, "B", "import-1", start_ordinal=0, account_ids={})
    for entry in self.prepared["preparedEntries"]:
      self._post(self.balances, entry["lines"])
      self._post(self.movements, entry["lines"])

  @staticmethod
  def _post(sums: dict[str, Decimal], lines: list[Mapping[str, Any]]) -> None:
    for line in lines:
      amount = to_double(line["debit_amount"]) - to_double(line["credit_amount"])
      sums[line["account_number"]] = round_ore(to_double(sums.get(line["account_number"], 0)) + amount)

  def adjustment(self) -> Any:
    return build_sie_migration_adjustment_entry("period-1", PARSED, self.account_map, self.movements, self.prepared["skippedDetails"])


def carrying(parsed: dict[str, Any]) -> dict[str, tuple[int, str | None, float]]:
  found = sie_accounts_carrying_amounts(parsed, import_transactions=True, import_opening_balances=True)
  return {account: (amounts.vouchers, amounts.first_voucher, amounts.opening_balance) for account, amounts in found.items()}


def test_the_fixture_reads_without_an_error() -> None:
  assert [issue for issue in PARSED["issues"] if issue["severity"] == "error"] == []
  assert len(PARSED["vouchers"]) == 9


def test_an_account_carries_amounts_only_on_vouchers_that_move_a_balance() -> None:
  accounts = carrying(PARSED)
  # Fortnox 0099: the same amount in debit and credit, or zero rows.
  assert "0099" not in accounts
  assert accounts["0999"] == (2, "E12", 0)
  assert accounts["1930"] == (5, "A2", 100000)
  assert accounts["2081"] == (0, None, -50000)


def test_an_amount_moved_between_two_projects_on_one_account_counts() -> None:
  retag = parse_sie_file(
    '#FLAGGA 0\n#SIETYP 4\n#RAR 0 20260101 20261231\n#VER A 1 20260110 "Omföring projekt"\n{\n'
    + '#TRANS 5010 {6 "A"} -100.00\n#TRANS 5010 {6 "B"} 100.00\n#TRANS 0099 {} 0.00\n}'
  )
  # No account balance changes, each project's does: 0099 on it needs a target or the voucher is lost.
  assert sorted(carrying(retag)) == ["0099", "5010"]


def test_a_source_systems_account_is_offered_only_when_it_carries_amounts() -> None:
  offered = sie_accounts_offered_for_mapping(PARSED["accounts"], [PARSED])
  assert [account["number"] for account in offered if account["number"].startswith("0")] == ["0999"]


def test_the_year_is_refused_while_the_companys_own_0999_has_no_target() -> None:
  """2026-10-22: 0xxx accounts never reached the mapping page, 65 supplier payments were skipped and the import read
  completed."""
  error = refusal(BAS)
  assert (error.code, user_facing_code(error)) == ("SIE_IMPORT_UNMAPPED_ACCOUNTS", "SIE_IMPORT_UNMAPPED_ACCOUNTS")
  assert str(error) == (
    "Ett konto med belopp i SIE-filen saknar målkonto: 0999 Inköp gården (2 verifikationer, till exempel E12). "
    + "Utan målkonto kan beloppen varken bokföras eller stämmas av mot bokföringen. "
    + "Välj målkonto för kontot i kontomappningen och starta importen igen."
  )
  assert error.details == {
    "accounts_without_target": [{"account": "0999", "name": "Inköp gården", "vouchers": 2, "first_voucher": "E12", "opening_balance": 0}],
    "accounts_without_target_count": 1,
  }


def test_a_blank_target_is_refused_as_a_missing_row_is() -> None:
  error = refusal([*BAS, mapping("0999", "")])
  assert error.code == "SIE_IMPORT_UNMAPPED_ACCOUNTS"
  assert "0999 Inköp gården" in str(error)


def test_a_mapping_list_that_covers_only_some_of_the_accounts_is_refused() -> None:
  """2026-11-11, MCP: 14 of the 47 mappings the file needed; 410 of 411 vouchers were skipped."""
  error = refusal([*(mapping(account, account) for account in ("1510", "2081", "2099", "3001")), mapping("0999", "4010")])
  assert error.code == "SIE_IMPORT_UNMAPPED_ACCOUNTS"
  assert error.details is not None
  assert [row["account"] for row in error.details["accounts_without_target"]] == ["1930", "2611", "2641", "5010", "6570"]
  assert "5 konton med belopp i SIE-filen saknar målkonto: 1930 Företagskonto (5 verifikationer, till exempel A2; ingående balans 100\xa0000,00\xa0kr)" in str(
    error
  )
  assert "Välj målkonto för kontona i kontomappningen" in str(error)


def test_eight_accounts_are_named_and_the_rest_counted() -> None:
  assert len(find_sie_amounts_without_target(PARSED, set(), import_transactions=True, import_opening_balances=True)) == 10
  error = refusal([mapping("0099", "2999")])
  assert "10 konton med belopp i SIE-filen saknar målkonto" in str(error)
  assert "och 2 konton till." in str(error)


def test_an_opening_balance_that_is_left_out_needs_no_target() -> None:
  # 2081 and 2099 only carry an opening balance.
  mappings = [row for row in MAPPED if row["sourceAccount"] not in ("2081", "2099")]
  admit(mappings, importOpeningBalances=False)
  assert (
    "2 konton med belopp i SIE-filen saknar målkonto: 2081 Aktiekapital (ingående balans \u221250\xa0000,00\xa0kr), "
    + "2099 Årets resultat (ingående balans \u221262\xa0500,00\xa0kr)"
  ) in str(refusal(mappings))


class TestOnce0999HasATarget:
  def test_the_year_is_admitted_with_fortnox_0099_left_without_one(self) -> None:
    admit(MAPPED)

  def test_only_vouchers_that_move_no_balance_are_skipped(self) -> None:
    prepared = Ledger(MAPPED).prepared
    skipped = [(voucher["voucherId"], voucher["reason"]) for voucher in prepared["skippedDetails"]]
    assert skipped == [("X1", "unmapped"), ("A3", "unmapped"), ("A6", "zero_lines")]
    assert [entry["sourceId"] for entry in prepared["preparedEntries"]] == ["A1", "A2", "E12", "A4", "E13", "A5"]

  def test_every_account_ends_on_the_balance_the_file_reports(self) -> None:
    ledger = Ledger(MAPPED)
    reported: dict[str, Decimal] = {}
    for row in (*PARSED["closingBalances"], *PARSED["resultBalances"]):
      if row["yearIndex"] == 0:
        target = ledger.account_map[row["account"]]
        reported[target] = round_ore(to_double(reported.get(target, 0)) + to_double(row["amount"]))
    balances = ledger.balances
    assert {account: amount for account, amount in balances.items() if amount} == {account: amount for account, amount in reported.items() if amount}
    # The two that went wrong on 2026-10-22, and the cost that landed on 3740.
    assert (balances["1930"], balances["2641"], balances["4010"]) == (Decimal("97218.5"), Decimal("3038.4"), Decimal("2153.6"))
    assert "3740" not in balances
    assert sum(balances.values()) == 0

  def test_no_adjustment_verifikat_is_needed(self) -> None:
    adjustment = Ledger(MAPPED).adjustment()
    assert (adjustment.input, adjustment.delta_accounts) == (None, 0)


def test_what_the_old_gate_let_through() -> None:
  """The mapping list of 2026-10-22 without the gate: the skipped payments leave 1930 and 2641 off and their cost on
  öresutjämning."""
  ledger = Ledger(BAS)
  assert [row["voucherId"] for row in ledger.prepared["skippedDetails"] if row["reason"] == "unmapped"] == ["X1", "A3", "E12", "E13"]
  assert ledger.balances["1930"] == Decimal("99910.5")
  adjustment = ledger.adjustment().input
  assert adjustment is not None
  assert [line["debit_amount"] for line in adjustment["lines"] if line["account_number"] == "3740"] == [Decimal("2153.6")]
