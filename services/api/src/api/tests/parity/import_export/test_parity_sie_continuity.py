"""What an SIE import and an append say about a file against the books, and a provider's payment state, against Accounted's
(docs/port/tools/parity/record_import_export_sie_continuity.py)."""

from collections.abc import Mapping, Sequence
from dataclasses import asdict
from decimal import Decimal
from typing import Any

from api.migration_providers.settlement import resolve_invoice_settlement
from api.sie import append
from api.sie.amounts_without_target import find_sie_amounts_without_target, sie_accounts_offered_for_mapping, sie_amounts_without_target_sentence
from api.sie.continuity import (
  books_match_file_previous_year,
  compare_opening_balances,
  continuity_notices,
  continuity_warnings,
  file_opening_balance_by_account,
  file_previous_closing_by_account,
  find_source_opening_balance_edits,
  stored_opening_balances,
  total_difference,
)
from api.sie.parser import parse_sie_file
from api.sie.result_transfer import ResultAccounts, file_result_transfer, result_transfer_notice

type Rows = Sequence[dict[str, Any]]


def _exact(amount: float) -> Decimal:
  return Decimal(repr(amount))


def _continuity(file: dict[str, Any], books: list[Any], mapped: list[list[str]], told: dict[str, Any], year: dict[str, str]) -> dict[str, Any]:
  mappings = [{"sourceAccount": source, "targetAccount": target} for source, target in mapped]
  opening = file_opening_balance_by_account(file["opening"], mappings)
  differences = compare_opening_balances(opening, dict(books))
  off = books_match_file_previous_year(differences, opening=file["opening"], closing=file["closing"], mappings=mappings)
  edits = find_source_opening_balance_edits({"openingBalances": file["opening"], "closingBalances": file["closing"]})
  ended = {"from": year["start"], "to": year["end"]} if told["noVouchers"] else None
  warnings, notices = continuity_notices(differences, no_vouchers=ended, file_opening_off=off)
  return {
    "opening": opening,
    "previous": file_previous_closing_by_account(file["closing"], mappings),
    "differences": differences,
    "fileOpeningOff": off,
    "sourceEdits": edits,
    "total": total_difference(differences),
    "warnings": warnings,
    "notices": notices,
    "lines": continuity_warnings({**told, "differences": differences, "fileOpeningOff": off, "sourceEdits": edits}, year),
  }


def test_sie_continuity(parity_fixture: Any, assert_parity: Any) -> None:
  fixture = parity_fixture("import_export/sie_continuity.expected.json.gz")
  # A previous year on unmapped accounts alone closes at zero everywhere: books that open on zero match it.
  assert {case.result["fileOpeningOff"] for case in fixture.cases if case.result["previous"] == {}} == {True, False}
  assert any(case.result["previous"] is None and case.result["differences"] for case in fixture.cases)
  assert_parity(_continuity, fixture, signed_zero=False)


def test_stored_opening_balances(parity_fixture: Any, assert_parity: Any) -> None:
  def stored(rows: Any) -> list[dict[str, Any]]:
    return [{**row, "amount": _exact(row["amount"])} for row in stored_opening_balances(rows)]

  assert_parity(stored, parity_fixture("import_export/stored_opening_balances.expected.json.gz"))


def test_file_result_transfer(parity_fixture: Any, assert_parity: Any) -> None:
  fixture = parity_fixture("import_export/file_result_transfer.expected.json.gz")
  assert {case.result and case.result["to"] for case in fixture.cases} == {"carry", "retained", None}
  assert_parity(lambda differences, accounts: file_result_transfer(differences, ResultAccounts(**accounts)), fixture)


def test_result_transfer_notice(parity_fixture: Any, assert_parity: Any) -> None:
  def notice(transfer: dict[str, Any]) -> dict[str, Any]:
    return dict(zip(("text", "notice"), result_transfer_notice(transfer), strict=True))

  assert_parity(notice, parity_fixture("import_export/result_transfer_notice.expected.json.gz"))


def _append_group(entries: Rows, verdicts: Rows, vouchers: Rows, mapped: list[list[str]], options: Mapping[str, Any], skipped: Rows) -> dict[str, Any]:
  accounts: dict[str, str] = dict(mapped)
  group = append.select_sie_append_entries(entries, {row["sourceOrdinal"]: row for row in verdicts}, vouchers.__getitem__, accounts, options)
  return {
    "imbalances": [append.append_voucher_imbalance(voucher, accounts) for voucher in vouchers],
    "group": {
      "entries": group.entries,
      "present": group.present,
      "possibleDuplicatesSkipped": group.possible_duplicates_skipped,
      "possibleDuplicatesIncluded": group.possible_duplicates_included,
      "conflicts": group.conflicts,
      "invalid": group.invalid,
    },
    "conflict": append.append_conflict_refusal(group.conflicts),
    "invalid": append.append_invalid_refusal([*append.invalid_skipped_vouchers(skipped), *group.invalid]),
    "nothingNew": append.append_nothing_new_refusal(group.present, group.possible_duplicates_skipped),
  }


def test_sie_append_group(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(_append_group, parity_fixture("import_export/sie_append_group.expected.json.gz"), signed_zero=False)


def _plan_refusal(opening: Rows, books: Rows, locked_through: str | None, day: str) -> append.SIEAppendRefusal | None:
  differences = compare_opening_balances({row["account"]: row["amount"] for row in opening}, {row["account_number"]: row for row in books})
  if differences:
    return append._opening_balance_refusal(differences)
  return append._lock_date_refusal(locked_through, day) if locked_through and day <= locked_through else None


def test_sie_append_plan_refusal(parity_fixture: Any, assert_parity: Any) -> None:
  fixture = parity_fixture("import_export/sie_append_plan_refusal.expected.json.gz")
  codes = {case.result and case.result["code"] for case in fixture.cases}
  assert codes == {"SIE_IMPORT_APPEND_OPENING_BALANCE_DIFFERS", "SIE_IMPORT_PERIOD_LOCKED", None}
  assert_parity(_plan_refusal, fixture, signed_zero=False)


def _without_target(content: str, mapped: list[str], selection: dict[str, bool]) -> dict[str, Any]:
  parsed = parse_sie_file(content)
  wanted = {"import_transactions": selection["importTransactions"], "import_opening_balances": selection["importOpeningBalances"]}
  rows = find_sie_amounts_without_target(parsed, set(mapped), **wanted)
  return {
    "rows": [
      {
        "account": row.account,
        "name": row.name,
        "vouchers": row.amounts.vouchers,
        "firstVoucher": row.amounts.first_voucher,
        "openingBalance": _exact(row.amounts.opening_balance),
      }
      for row in rows
    ],
    "sentence": sie_amounts_without_target_sentence(rows) if rows else None,
    "offered": [account["number"] for account in sie_accounts_offered_for_mapping(parsed["accounts"], [parsed])],
  }


def test_sie_amounts_without_target(parity_fixture: Any, assert_parity: Any) -> None:
  fixture = parity_fixture("import_export/sie_amounts_without_target.expected.json.gz")
  # None, one, several, and more than the sentence names.
  counts = {len(case.result["rows"]) for case in fixture.cases}
  assert {0, 1, 2} < counts and max(counts) > 8
  assert_parity(_without_target, fixture, signed_zero=False)


def test_resolve_invoice_settlement(parity_fixture: Any, assert_parity: Any) -> None:
  def settle(status: dict[str, Any], lifecycle: str, total: Decimal | int) -> dict[str, Any]:
    settled = asdict(resolve_invoice_settlement(status, lifecycle, Decimal(total)))
    return dict(zip(("status", "paidAmount", "remainingAmount", "paidAt"), settled.values(), strict=True))

  assert_parity(settle, parity_fixture("import_export/resolve_invoice_settlement.expected.json.gz"), signed_zero=False)
