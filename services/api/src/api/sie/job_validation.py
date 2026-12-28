"""What an SIE file's selected amounts must hold for the job to book them (validateSIEReportingMappings and
validateSIEAccountingAmounts of src/lib/import/sie-jobs.ts)."""

from collections.abc import Mapping
from typing import Any

from api.sie.effective_balances import get_effective_opening_balances, has_opening_balance_voucher_candidate, is_balance_sheet_account
from api.sie.import_jobs import SIEJobValidationError, assert_sie_reporting_accounts

_ERRORS_NAMED = 5


def _of_year(balances: list[dict[str, Any]], year: int) -> list[dict[str, Any]]:
  return [balance for balance in balances if balance["yearIndex"] == year]


def validate_sie_reporting_mappings(
  parsed: Mapping[str, Any], account_map: Mapping[str, str], *, import_transactions: bool, import_opening_balances: bool
) -> None:
  """An account may be defined with any target, but one with an amount needs a target the reports know. The current year's
  report balances count as used also when the opening balances are left out: they can drive a migration adjustment."""
  used: dict[str, None] = {}
  if import_transactions:
    used.update({line["account"]: None for voucher in parsed["vouchers"] for line in voucher["lines"] if line["amount"] != 0})
  if import_transactions or import_opening_balances:
    balances = [*get_effective_opening_balances(parsed)["balances"], *_of_year(parsed["closingBalances"], 0), *_of_year(parsed["resultBalances"], 0)]
    used.update({balance["account"]: None for balance in balances if balance["amount"] != 0})
  assert_sie_reporting_accounts([target for account in used if (target := account_map.get(account))])


def validate_sie_accounting_amounts(
  parsed: Mapping[str, Any],
  account_map: Mapping[str, str],
  *,
  import_transactions: bool,
  import_opening_balances: bool,
  migration_adjustment: bool = False,
  opening_balance_voucher_candidate: bool | None = None,
) -> None:
  """Refuse a file with an unreadable amount in a record the import books or compares with. In a preview the same amounts
  are only warnings."""
  invalid = [issue for issue in parsed["issues"] if issue.get("code") == "invalid_amount"]
  # No adjustment is made without report balances of the current year. A damaged one counts, or a report with nothing but
  # damaged rows would switch the check off.
  adjusts = migration_adjustment and bool(
    _of_year(parsed["closingBalances"], 0)
    or _of_year(parsed["resultBalances"], 0)
    or any(issue.get("yearIndex") == 0 and issue.get("tag") in ("UB", "RES") for issue in invalid)
  )
  opens = import_opening_balances or adjusts
  has_explicit_ib = bool(_of_year(parsed["openingBalances"], 0))
  opening_voucher = has_opening_balance_voucher_candidate(parsed) if opening_balance_voucher_candidate is None else opening_balance_voucher_candidate

  def matters(issue: Mapping[str, Any]) -> bool:
    tag, year, account = issue.get("tag"), issue.get("yearIndex"), issue.get("account") or ""
    if tag == "TRANS":
      # Without an explicit IB the lines also decide whether an opening voucher stands in for last year's UB.
      return import_transactions or (opens and not has_explicit_ib)
    if tag == "IB" and year == 0:
      return opens
    target = account_map.get(account)
    if tag == "UB" and year == -1:
      derives = opens and not has_explicit_ib and not opening_voucher and is_balance_sheet_account(account)
      return derives and (import_opening_balances or (bool(target) and is_balance_sheet_account(target or "")))
    if not adjusts or year != 0 or not target:
      return False
    return tag == ("UB" if is_balance_sheet_account(target) else "RES")

  refused = [issue for issue in invalid if matters(issue)]
  if refused:
    details = " ".join(f"Rad {issue['line']}: {issue['message']}" for issue in refused[:_ERRORS_NAMED])
    raise SIEJobValidationError(f"SIE-filen innehåller {len(refused)} ogiltiga belopp i bokföringsunderlaget. {details}")
