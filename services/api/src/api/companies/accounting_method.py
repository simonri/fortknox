"""The one rule for how a booking path gets the company's accounting method (port of
src/lib/company/accounting-method.ts).

The method (bokföringsmetod: faktureringsmetoden 'accrual' or kontantmetoden 'cash') decides the shape of a verifikat:
under kontantmetoden an invoice that was never booked is booked in full when it is paid (revenue or cost plus moms
against the bank), under faktureringsmetoden the payment only clears 1510 or 2440. Before this module ~20 write paths
read the setting, ignored the read's error and fell back to 'accrual' when the value was absent, so a transient read
failure booked a kontantmetod invoice's payment as Dr 1930 / Cr 1510: its revenue and utgående moms were never booked
(accounted#58, "Fail-open guards").

company_settings.accounting_method is NOT NULL with a CHECK on the two values, so a readable row always carries one.
Anything else is a failed read, a missing row or a column the caller forgot to select, and every one of those refuses
here instead of defaulting. The rule takes the read result rather than issuing its own query because most callers read
the method in the same row as the other settings they need (vat_registered, defer_invoice_booking, the last payment
account).
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, get_args

from sqlalchemy.exc import NoResultFound

from api.common.js_error import database_error_fields

type AccountingMethod = Literal["accrual", "cash"]

ACCOUNTING_METHODS: tuple[AccountingMethod, ...] = get_args(AccountingMethod.__value__)

# The registry codes (lib/errors/structured-errors.ts) a refusal carries.
ACCOUNTING_METHOD_UNREADABLE = "SETTINGS_ACCOUNTING_METHOD_UNREADABLE"
ACCOUNTING_METHOD_MISSING = "SETTINGS_ACCOUNTING_METHOD_MISSING"

type AccountingMethodUnavailableCode = Literal["SETTINGS_ACCOUNTING_METHOD_UNREADABLE", "SETTINGS_ACCOUNTING_METHOD_MISSING"]

# - 'read_failed': the database answered with an error (transient: retry).
# - 'missing': no settings row, or the value was not in the row read.
# - 'invalid': a value outside the two methods.
type AccountingMethodUnavailableReason = Literal["read_failed", "missing", "invalid"]


class AccountingMethodUnavailableError(Exception):
  """The company's accounting method could not be determined; nothing was booked. `code` is the registry code a
  refusal envelope carries, `details` its details."""

  code: AccountingMethodUnavailableCode
  reason: AccountingMethodUnavailableReason

  def __init__(self, reason: AccountingMethodUnavailableReason, detail: str | None = None) -> None:
    super().__init__(f"The company's accounting method could not be determined ({reason})" + (f": {detail}" if detail else "") + ". Nothing was booked.")
    self.reason = reason
    self.code = ACCOUNTING_METHOD_UNREADABLE if reason == "read_failed" else ACCOUNTING_METHOD_MISSING

  @property
  def message(self) -> str:
    return str(self)

  @property
  def details(self) -> dict[str, AccountingMethodUnavailableReason]:
    return {"reason": self.reason}


def is_accounting_method(value: Any) -> bool:
  return isinstance(value, str) and value in ACCOUNTING_METHODS


def parse_accounting_method(value: Any) -> AccountingMethod:
  """Narrow a stored value; raises instead of defaulting."""
  if is_accounting_method(value):
    return value
  if value is None:
    raise AccountingMethodUnavailableError("missing")
  raise AccountingMethodUnavailableError("invalid", json.dumps(value, ensure_ascii=False))


@dataclass(frozen=True, slots=True)
class SettingsRead:
  """A company_settings read as the caller got it: the row (a mapping, or None for no row) or the read's error."""

  data: Any
  error: Any = None


def _field(value: Any, name: str) -> Any:
  return value.get(name) if isinstance(value, Mapping) else getattr(value, name, None)


def require_accounting_method(read: SettingsRead) -> AccountingMethod:
  """The method from a company_settings read that selected `accounting_method`, or a raise: a failed read, no row
  (`.one()`'s NoResultFound, PostgREST's PGRST116 in the TS) and an unusable value never become 'accrual'."""
  if read.error:
    if isinstance(read.error, NoResultFound) or _field(read.error, "code") == "PGRST116":
      raise AccountingMethodUnavailableError("missing")
    fields = database_error_fields(read.error) if isinstance(read.error, BaseException) else None
    message = fields["message"] if fields is not None else _field(read.error, "message")
    if message is None and isinstance(read.error, BaseException):
      message = str(read.error)
    raise AccountingMethodUnavailableError("read_failed", message if isinstance(message, str) else None)
  if not read.data or not isinstance(read.data, Mapping):
    raise AccountingMethodUnavailableError("missing")
  return parse_accounting_method(read.data.get("accounting_method"))


@dataclass(frozen=True, slots=True)
class AccountingMethodCheck:
  """checkAccountingMethod's result: ok with the method, or the refusal's code, details and error."""

  ok: bool
  accounting_method: AccountingMethod | None = None
  code: AccountingMethodUnavailableCode | None = None
  details: dict[str, AccountingMethodUnavailableReason] | None = None
  error: AccountingMethodUnavailableError | None = None


def check_accounting_method(read: SettingsRead) -> AccountingMethodCheck:
  """require_accounting_method for the paths that answer with a result instead of raising."""
  try:
    return AccountingMethodCheck(ok=True, accounting_method=require_accounting_method(read))
  except AccountingMethodUnavailableError as err:
    return AccountingMethodCheck(ok=False, code=err.code, details=err.details, error=err)
