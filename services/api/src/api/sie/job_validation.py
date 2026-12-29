"""What an SIE file must hold for a job to book it (validateSIEJobInput, validateSIEReportingMappings and
validateSIEAccountingAmounts of src/lib/import/sie-jobs.ts). A preview only warns of most of it."""

import re
from collections.abc import Mapping, Sequence
from typing import Any

from api.common.format import intl_decimal
from api.common.invariants.account_number import is_account_number
from api.common.user_facing import user_facing
from api.sie.amounts_without_target import find_sie_amounts_without_target, sie_amounts_without_target_sentence
from api.sie.effective_balances import get_effective_opening_balances, has_opening_balance_voucher_candidate, is_balance_sheet_account
from api.sie.file_currency import sie_currency_refusal
from api.sie.fiscal_year import voucher_date
from api.sie.import_jobs import SIEJobValidationError, assert_sie_reporting_accounts
from api.sie.job_contract import CHUNK_BYTES, CHUNK_LINES, FILE_BYTES, FILE_VOUCHERS, json_bytes

_ERRORS_NAMED = 5
_VOUCHER_RECORD = re.compile(r"^\s*#VER(?!\w)", re.MULTILINE)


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
    raise SIEJobValidationError(f"SIE-filen innehåller {len(refused)} ogiltiga belopp i bokföringsunderlaget. {_name_issues(refused)}")


def _name_issues(issues: Sequence[Mapping[str, Any]]) -> str:
  return " ".join(f"Rad {issue['line']}: {issue['message']}" for issue in issues[:_ERRORS_NAMED])


def _booked_voucher_accounts(parsed: Mapping[str, Any]) -> set[str]:
  """The accounts of the vouchers that will be booked, each within the size and the year an entry may have. A voucher without
  lines (#BTRANS alone, or an empty block) is skipped as empty, so neither its size nor its date can refuse the file."""
  start, end = parsed["stats"]["fiscalYearStart"], parsed["stats"]["fiscalYearEnd"]
  accounts: set[str] = set()
  for voucher in parsed["vouchers"]:
    lines = voucher["lines"]
    if not lines:
      continue
    accounts.update(line["account"] for line in lines)
    source = f"{voucher['series']}{voucher['number']}"
    if len(lines) > CHUNK_LINES or json_bytes(voucher) > CHUNK_BYTES:
      raise SIEJobValidationError(f"SIE-verifikation {source} överskrider gränsen på 2 000 rader eller 1 MB.")
    day = voucher_date(voucher)
    if not start <= day <= end:
      raise SIEJobValidationError(f"SIE-verifikation {source} ({day}) ligger utanför räkenskapsåret.")
  return accounts


def validate_sie_job_input(content: str, parsed: Mapping[str, Any], mappings: Sequence[Mapping[str, Any]], options: Mapping[str, Any]) -> None:
  """validateSIEJobInput: refuse a file, a mapping or a choice no job may start on. The submission and the worker both ask."""
  size = len(content.encode("utf-8", "replace"))
  if not size or size > FILE_BYTES:
    raise SIEJobValidationError("SIE-filen måste vara högst 50 MB och får inte vara tom.")
  currency_refusal = sie_currency_refusal(parsed["header"])
  if currency_refusal is not None:
    raise SIEJobValidationError(currency_refusal)
  errors = [issue for issue in parsed["issues"] if issue["severity"] == "error"]
  if errors:
    raise SIEJobValidationError(f"SIE-filen innehåller {len(errors)} tolkningsfel. {_name_issues(errors)}")

  targets = {mapping["sourceAccount"]: mapping["targetAccount"] for mapping in mappings}
  transactions, opening_balances = bool(options["importTransactions"]), bool(options["importOpeningBalances"])
  validate_sie_accounting_amounts(parsed, targets, import_transactions=transactions, import_opening_balances=opening_balances)
  validate_sie_reporting_mappings(parsed, targets, import_transactions=transactions, import_opening_balances=opening_balances)
  if len(parsed["vouchers"]) > FILE_VOUCHERS:
    raise SIEJobValidationError(
      f"SIE-filen har {intl_decimal(len(parsed['vouchers']))} verifikationer, fler än de {intl_decimal(FILE_VOUCHERS)} som en import tar emot. "
      + "Hör av dig till supporten, så hjälper vi dig att få in räkenskapsåret."
    )
  if not parsed["stats"]["fiscalYearStart"] or not parsed["stats"]["fiscalYearEnd"]:
    raise SIEJobValidationError("SIE-filen saknar räkenskapsår.")
  if not opening_balances and not transactions:
    raise SIEJobValidationError("Välj vad som ska importeras.")

  mapped = {mapping["sourceAccount"] for mapping in mappings if is_account_number(mapping["targetAccount"])}
  required = _booked_voucher_accounts(parsed) if transactions else set[str]()
  if opening_balances:
    required.update(balance["account"] for balance in get_effective_opening_balances(parsed)["balances"])
  if required and not required & mapped:
    raise SIEJobValidationError("Kontomappningarna täcker inga konton i SIE-filen.")
  if any(mapping["targetAccount"] and not is_account_number(mapping["targetAccount"]) for mapping in mappings):
    raise SIEJobValidationError("Alla målkonton måste vara giltiga kontonummer.")
  without_target = find_sie_amounts_without_target(parsed, mapped, import_transactions=transactions, import_opening_balances=opening_balances)
  if without_target:
    code = "SIE_IMPORT_UNMAPPED_ACCOUNTS"
    # Not under `unmappedAccounts`, which the wizard lists per account below the sentence: the sentence names them already.
    named = [
      {
        "account": row.account,
        "name": row.name,
        "vouchers": row.amounts.vouchers,
        "first_voucher": row.amounts.first_voucher,
        "opening_balance": row.amounts.opening_balance,
      }
      for row in without_target[:200]
    ]
    details = {"accounts_without_target": named, "accounts_without_target_count": len(without_target)}
    raise user_facing(SIEJobValidationError(sie_amounts_without_target_sentence(without_target), code, details), code)
  if not parsed["vouchers"] and _VOUCHER_RECORD.search(content):
    raise SIEJobValidationError("Filens verifikationer kunde inte tolkas.")
