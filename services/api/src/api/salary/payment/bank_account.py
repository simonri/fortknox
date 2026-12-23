"""Swedish domestic bank accounts (clearing + kontonummer): the ONE definition of "an account we can pay" (port of
src/lib/salary/payment/bank-account.ts, ported early by salary.api.01; checkEmployeeAccountChecksum calls
purchasing's stub api.payment_files.service.validate_swedish_account_checksum).

`resolve_domestic_bank_account` is the single source of truth: the employee forms and routes
(`validate_employee_bank_account`), the supplier payee resolver and every payment-file generator derive from it.

What resolves: a 4-digit clearing, or 5 digits starting with 8 (Swedbank/Sparbanken); an account of 5-10 digits, or
the 11-digit form that repeats a 4-digit clearing as its prefix (the prefix is stripped). Both fields are optional
together, but one without the other cannot be paid.
"""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from api.common.zod import js_trim
from api.payment_files import service as payment_files

type BankIssueCode = Literal["clearing_format", "account_format", "account_required", "clearing_required"]
type DomesticAccountProblem = Literal["clearing_format", "account_format"]
type PayeeAccountProblem = DomesticAccountProblem

_SPACE_OR_HYPHEN = re.compile(r"[\t\n\v\f\r    -     　﻿-]")
_CLEARING = re.compile(r"[0-9]{4}|8[0-9]{4}")
_ACCOUNT_5_10 = re.compile(r"[0-9]{5,10}")
_ACCOUNT_11 = re.compile(r"[0-9]{11}")


def normalize_bank_number(value: str | None) -> str:
  """Spaces and hyphens stripped, so "8327-9" / "1234 5678" become plain digits."""
  return _SPACE_OR_HYPHEN.sub("", value or "")


def mask_payee_account(clearing: str | None, account: str | None) -> str:
  """The payslip form of an account: clearing, then the last four account digits ("8327-****1234")."""
  return f"{normalize_bank_number(clearing)}-****{normalize_bank_number(account)[-4:]}"


def check_employee_account_checksum(clearing: str | None, account: str | None) -> str:
  """Non-blocking check-digit result ('valid' | 'invalid' | 'unknown') for a clearing/account pair: 'invalid' is an
  advisory warning, never a refusal (the check digit catches typos, it does not prove the account exists)."""
  return payment_files.validate_swedish_account_checksum(clearing, account)


BANK_CHECKSUM_WARNING_SV = "Kontrollsiffran verkar inte stämma. Dubbelkolla numret, du kan spara ändå."


def is_valid_clearing(clearing: str) -> bool:
  """4-digit clearing, or a 5-digit Swedbank/Sparbanken clearing starting with 8."""
  return _CLEARING.fullmatch(clearing) is not None


@dataclass(frozen=True, slots=True)
class BankIssue:
  field: Literal["clearing_number", "bank_account_number"]
  code: BankIssueCode
  message: str


BANK_ISSUE_MESSAGES_SV: dict[str, str] = {
  "clearing_format": "Clearingnummer måste vara 4 siffror (eller 5 siffror som börjar med 8 för Swedbank)",
  "account_format": "Kontonummer måste vara 5-10 siffror, utan clearingnummer",
  "account_required": "Kontonummer krävs när clearingnummer har angetts",
  "clearing_required": "Clearingnummer krävs när kontonummer har angetts",
}


def _issue(field: Literal["clearing_number", "bank_account_number"], code: BankIssueCode) -> BankIssue:
  return BankIssue(field=field, code=code, message=BANK_ISSUE_MESSAGES_SV[code])


def validate_employee_bank_account(clearing_raw: str | None, account_raw: str | None) -> list[BankIssue]:
  """Every issue of a clearing/account pair; empty when valid (both fields empty included)."""
  clearing = normalize_bank_number(clearing_raw)
  account = normalize_bank_number(account_raw)
  if not clearing and not account:
    return []
  issues: list[BankIssue] = []
  if clearing and not is_valid_clearing(clearing):
    issues.append(_issue("clearing_number", "clearing_format"))
  if account and not _is_payable_account_for(clearing, account):
    issues.append(_issue("bank_account_number", "account_format"))
  if clearing and not account:
    issues.append(_issue("bank_account_number", "account_required"))
  if account and not clearing:
    issues.append(_issue("clearing_number", "clearing_required"))
  return issues


def _is_payable_account_for(clearing: str, account: str) -> bool:
  if _ACCOUNT_5_10.fullmatch(account):
    return True
  return _ACCOUNT_11.fullmatch(account) is not None and len(clearing) == 4 and account.startswith(clearing)


def resolve_domestic_bank_account(clearing_input: str | None, account_input: str | None) -> dict[str, Any]:
  """`{"ok": True, "clearing4", "account_digits"}` for a payable pair, else `{"ok": False, "problem"}`. A 5-digit
  Swedbank clearing carries its 5th digit as the account's leading digit; an 11-digit account repeating the clearing
  has the prefix stripped."""
  clearing = normalize_bank_number(clearing_input)
  account = normalize_bank_number(account_input)
  if not is_valid_clearing(clearing):
    return {"ok": False, "problem": "clearing_format"}
  if not _is_payable_account_for(clearing, account):
    return {"ok": False, "problem": "account_format"}
  clearing4 = clearing[:4]
  account_digits = account
  if len(clearing) == 5:
    account_digits = clearing[4:] + account
  elif len(account) == 11:
    account_digits = account[4:]
  return {"ok": True, "clearing4": clearing4, "account_digits": account_digits}


PAYEE_ACCOUNT_PROBLEM_SV: dict[str, str] = {
  "clearing_format": "clearingnumret är ogiltigt (4 siffror, eller 5 siffror som börjar med 8 för Swedbank). Rätta bankuppgifterna.",
  "account_format": "kontonumret är ogiltigt (5-10 siffror, utan clearingnummer). Rätta bankuppgifterna.",
}


def payee_account_problem(clearing_input: str | None, account_input: str | None) -> PayeeAccountProblem | None:
  """The problem that keeps a pair out of a payment file, or None when every generator carries it."""
  resolved = resolve_domestic_bank_account(clearing_input, account_input)
  return None if resolved["ok"] else resolved["problem"]


def describe_payee_account_problems(payees: Iterable[dict[str, str]]) -> str:
  """One Swedish message for payees a file cannot carry, grouped by problem ("Anna Ek, Bo Ek: ..."). Names only."""
  names_by_problem: dict[str, list[str]] = {}
  for payee in payees:
    names_by_problem.setdefault(payee["problem"], []).append(payee["name"])
  return " ".join(f"{', '.join(names)}: {PAYEE_ACCOUNT_PROBLEM_SV[problem]}" for problem, names in names_by_problem.items())


class PayeeAccountError(Exception):
  """A payee a payment-file generator cannot carry. Names the payee and the fix; never the account number."""

  def __init__(self, payee_name: str, problem: PayeeAccountProblem) -> None:
    super().__init__(describe_payee_account_problems([{"name": payee_name, "problem": problem}]))
    self.payee_name = payee_name
    self.problem = problem
    self.name = "PayeeAccountError"


def employee_bank_details_remark(name: str, clearing: str | None, account: str | None) -> str | None:
  """The remark a salary run shows for one employee's bank details before the payment step, or None."""
  if not clearing or not account:
    return f"{name}: Bankuppgifter saknas (clearingnummer och/eller kontonummer)"
  resolved = resolve_domestic_bank_account(clearing, account)
  return None if resolved["ok"] else describe_payee_account_problems([{"name": name, "problem": resolved["problem"]}])


def payee_account_parts(payee_name: str, clearing_input: str | None, account_input: str | None) -> dict[str, str]:
  """`{"clearing4", "account_digits"}` for one payee, or PayeeAccountError naming the payee."""
  resolved = resolve_domestic_bank_account(clearing_input, account_input)
  if not resolved["ok"]:
    raise PayeeAccountError(payee_name, resolved["problem"])
  return {"clearing4": resolved["clearing4"], "account_digits": resolved["account_digits"]}


_BANK_CLEARING_RANGES = (
  (1100, 1199, "Nordea", "NDEASESS"),
  (1200, 1399, "Danske Bank", "DABASESX"),
  (1400, 2099, "Nordea", "NDEASESS"),
  (2400, 2499, "Danske Bank", "DABASESX"),
  (3000, 3399, "Nordea", "NDEASESS"),
  (5000, 5999, "SEB", "ESSESESS"),
  (6000, 6999, "Handelsbanken", "HANDSESS"),
  (7000, 7999, "Swedbank", "SWEDSESS"),
  (8000, 8999, "Swedbank/Sparbanken", "SWEDSESS"),
  (9500, 9549, "Nordea (Plusgirot)", "NDEASESS"),
  (9960, 9969, "Nordea (Plusgirot)", "NDEASESS"),
)

_LEADING_INT = re.compile(r"[\t\n\v\f\r    -     　﻿]*([+-]?[0-9]+)")


def _range_for(clearing_raw: str | None) -> tuple[int, int, str, str] | None:
  clearing = normalize_bank_number(clearing_raw)
  if len(clearing) < 4:
    return None
  # Number.parseInt(first4, 10): the leading integer, NaN when there is none.
  match = _LEADING_INT.match(clearing[:4])
  if match is None:
    return None
  first4 = int(match.group(1))
  return next((r for r in _BANK_CLEARING_RANGES if r[0] <= first4 <= r[1]), None)


def lookup_bank_by_clearing(clearing_raw: str | None) -> str | None:
  """Bank name for a (partial) clearing number, or None when not confidently known."""
  hit = _range_for(clearing_raw)
  return hit[2] if hit else None


def lookup_bic_by_clearing(clearing_raw: str | None) -> str | None:
  """Bank BIC for a clearing number, or None when the clearing is not in the table (never a guessed BIC)."""
  hit = _range_for(clearing_raw)
  return hit[3] if hit else None


_BANK_NAME_BIC = (
  ("handelsbanken", "HANDSESS"),
  ("länsförsäkringar", "ELLFSESS"),
  ("lansforsakringar", "ELLFSESS"),
  ("skandia", "SKIASESS"),
  ("swedbank", "SWEDSESS"),
  ("sparbank", "SWEDSESS"),
  ("danske", "DABASESX"),
  ("nordea", "NDEASESS"),
  ("seb", "ESSESESS"),
)


def lookup_bic_by_bank_name(name_raw: str | None) -> str | None:
  """BIC of a free-text bank name (normalized substring match), or None."""
  name = (name_raw or "").strip().lower()
  if not name:
    return None
  return next((bic for match, bic in _BANK_NAME_BIC if match in name), None)


# Svea Bank by 8-character BIC: SVEASES1 is its SWIFT code, SVEASESS the one Open Payments addresses it by and stores on
# its connections. Companies have saved both. Not in the tables above: a BIC is never derived for it.
SVEA_BANK_BICS = frozenset({"SVEASES1", "SVEASESS"})


def is_svea_bank_iban(normalized_iban: str) -> bool:
  """Whether a normalized Swedish IBAN is a Svea Bank account, by its bank code 966 (clearing 9660-9669). For the
  connections that store no BIC (Enable Banking) and the accounts typed in by hand, where no Svea BIC is derived."""
  return normalized_iban.startswith("SE") and len(normalized_iban) == 24 and normalized_iban[4:7] == "966"


def settings_bank_bic(settings: Mapping[str, Any]) -> str | None:
  """The BIC of the bank company settings name, by the chain the payment files use: the saved BIC, else the clearing
  number, else the bank name. None when none of them names a bank."""
  return (
    js_trim(settings.get("bic") or "")
    or lookup_bic_by_clearing(normalize_bank_number(settings.get("clearing_number")))
    or lookup_bic_by_bank_name(settings.get("bank_name"))
  )
