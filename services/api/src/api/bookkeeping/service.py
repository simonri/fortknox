"""Bookkeeping services. Stubs for the parts other modules need before bookkeeping is ported (PLAN 4.10)."""

import math
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, ClassVar, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.accruals_compute import count_calendar_months as count_calendar_months
from api.bookkeeping.booking_template_schemas import BookingTemplateCategory as BookingTemplateCategory
from api.bookkeeping.booking_template_schemas import BookingTemplateEntityType as BookingTemplateEntityType
from api.bookkeeping.booking_template_schemas import BookingTemplateLineSchema as BookingTemplateLineSchema
from api.bookkeeping.booking_template_schemas import BookingTemplateLineType as BookingTemplateLineType
from api.bookkeeping.fiscal_year_reset_rpc import fiscal_year_reset_snapshot as fiscal_year_reset_snapshot
from api.bookkeeping.fiscal_year_reset_rpc import get_fiscal_year_reset_eligibility as get_fiscal_year_reset_eligibility
from api.bookkeeping.fiscal_year_reset_rpc import reset_fiscal_year as reset_fiscal_year

# The verifikat list's period query (db_objects python_service, ported by bookkeeping.api.02).
from api.bookkeeping.journal_list_rpc import list_fiscal_period_entries_with_related as list_fiscal_period_entries_with_related

# The engine's journal RPCs and the fiscal-year reset RPCs (db_objects python_service, ported early by
# bookkeeping.api.01).
from api.bookkeeping.journal_rpc import cancel_orphaned_entry as cancel_orphaned_entry
from api.bookkeeping.journal_rpc import commit_journal_entry as commit_journal_entry
from api.bookkeeping.journal_rpc import next_voucher_number as next_voucher_number
from api.bookkeeping.validate_period_duration import parse_date_parts as parse_date_parts
from api.bookkeeping.validate_period_duration import validate_period_duration as validate_period_duration
from api.common.js_error import UNDEFINED
from api.common.js_json import js_number, js_to_number, utf16_sort_key
from api.common.port_stub import PortStub
from api.common.structured_errors import conflict_code


@dataclass(frozen=True, slots=True)
class AuditLogFilters:
  action: str | None = None
  table_name: str | None = None
  record_id: str | None = None
  from_date: str | None = None
  to_date: str | None = None
  page: int | None = None
  page_size: int | None = None
  # Full exports can skip the expensive exact count and stop on a short page.
  include_count: bool | None = None


async def get_audit_log(session: AsyncSession, company_id: UUID, filters: AuditLogFilters) -> tuple[list[dict[str, Any]], int]:
  """Paginated audit log entries for a company, newest first: (rows, exact count)."""
  raise PortStub("src/lib/core/audit/audit-service.ts:getAuditLog")


# Same-origin storage proxy (lib/core/documents/storage-proxy.ts): bookkeeping's to port (the S3 form of Supabase's
# signed object URLs is decided there).


@dataclass(frozen=True, slots=True)
class StorageProxyResolution:
  ok: bool
  url: str | None = None
  reason: Literal["unsupported_path", "missing_token", "storage_unconfigured"] | None = None


def opaque_document_csp() -> str:
  """OPAQUE_DOCUMENT_CSP: the CSP every document served as an opaque attachment carries."""
  raise PortStub("src/lib/core/documents/storage-proxy.ts:OPAQUE_DOCUMENT_CSP")


def inline_safe_mime_type(mime_type: str | None) -> str | None:
  """Canonical form of `mime_type` when it is natively inline-safe (PDF, raster images), else None."""
  raise PortStub("src/lib/core/documents/storage-proxy.ts:inlineSafeMimeType")


def document_key_from_proxy_path(object_path: str) -> str | None:
  """The documents-bucket object key behind a proxied download path, decoded; None for anything else."""
  raise PortStub("src/lib/core/documents/storage-proxy.ts:documentKeyFromProxyPath")


def resolve_upstream_storage_url(object_path: str, query: list[tuple[str, str]]) -> StorageProxyResolution:
  """The upstream object URL for a proxied (still percent-encoded) path and its query. Fails closed."""
  raise PortStub("src/lib/core/documents/storage-proxy.ts:resolveUpstreamStorageUrl")


async def read_body_with_cap(chunks: Any, max_bytes: int) -> bytes | None:
  """Read an async iterator of body chunks, None as soon as it exceeds max_bytes."""
  raise PortStub("src/lib/core/documents/storage-proxy.ts:readBodyWithCap")


def get_revenue_account(vat_treatment: str, entity_type: str = "enskild_firma", goods_delivery_country: str | None = None) -> str:
  """src/lib/bookkeeping/invoice-accounts.ts getRevenueAccount (ported early by bookkeeping.api.01 for the kontantmetoden
  cut-off): the revenue account for a VAT treatment and form; goods delivered abroad (`goods_delivery_country`) book
  the goods accounts 3108/3105 instead of the service accounts 3308/3305."""
  from api.companies.entity_type import by_entity_type

  match vat_treatment:
    case "standard_25":
      return "3001"
    case "reduced_12":
      return "3002"
    case "reduced_6":
      return "3003"
    case "reverse_charge":
      return "3108" if goods_delivery_country else "3308"
    case "export":
      return "3105" if goods_delivery_country else "3305"
    case "exempt":
      return by_entity_type(entity_type, {"aktiebolag": "3004", "enskild_firma": "3100", "ideell_forening": "3100", "ekonomisk_forening": "3004"})
    case _:
      return "3001"


def get_output_vat_account(vat_treatment: str) -> str:
  """src/lib/bookkeeping/invoice-accounts.ts getOutputVatAccount (bookkeeping.api.06): the output VAT account of a
  treatment, 2611 for anything but the reduced rates."""
  match vat_treatment:
    case "reduced_12":
      return "2621"
    case "reduced_6":
      return "2631"
    case _:
      return "2611"


def get_default_account_for_category(category: str, entity_type: str) -> str:
  """src/lib/bookkeeping/category-mapping.ts getDefaultAccountForCategory: a transaction category's default account
  (ported by bookkeeping.api.04 in api.bookkeeping.category_mapping; imported at call time, as that module reaches
  api.vat)."""
  from api.bookkeeping.category_mapping import get_default_account_for_category as port

  return port(category, entity_type)  # type: ignore[arg-type]


# parse_date_parts and validate_period_duration: ported by bookkeeping.api.01 (api.bookkeeping.validate_period_duration),
# re-exported (imported at the top) for the callers that imported the stubs.


def standard_voucher_series_map() -> dict[str, str]:
  """STANDARD_VOUCHER_SERIES_MAP: the preset voucher series per journal_entries.source_type (a copy)."""
  from api.bookkeeping.voucher_series_resolver import STANDARD_VOUCHER_SERIES_MAP

  return dict(STANDARD_VOUCHER_SERIES_MAP)


# ── Typed bookkeeping errors (lib/bookkeeping/errors.ts, ported early by bookkeeping.api.01) ─────────────────
#
# The contract the error dispatch (api.common.errors, api.common.error_messages) reads: `code` (BookkeepingDatabaseError:
# conflict_code(cause) for a PT409, else BOOKKEEPING_DATABASE_ERROR) and `name`, and the public fields as instance
# attributes named as in the TS (camelCase), listed per class in FIELDS in the order of Object.keys.
# tests/parity/platform/test_parity_stub_error_classes.py pins code, FIELDS, the constructor parameters and
# is_bookkeeping_error membership against Node.


# The error codes errors.ts exports as constants, in its order: the classes' `code` and callers' comparisons read these.
ACCOUNTS_NOT_IN_CHART = "ACCOUNTS_NOT_IN_CHART"
JOURNAL_ENTRY_NOT_BALANCED = "JOURNAL_ENTRY_NOT_BALANCED"
JOURNAL_LINE_NEGATIVE_AMOUNT = "JOURNAL_LINE_NEGATIVE_AMOUNT"
JOURNAL_LINE_BOTH_SIDES_NONZERO = "JOURNAL_LINE_BOTH_SIDES_NONZERO"
FISCAL_PERIOD_NOT_FOUND = "FISCAL_PERIOD_NOT_FOUND"
ENTRY_DATE_OUTSIDE_FISCAL_PERIOD = "ENTRY_DATE_OUTSIDE_FISCAL_PERIOD"
JOURNAL_ENTRY_NOT_FOUND = "JOURNAL_ENTRY_NOT_FOUND"
CANNOT_REVERSE_NON_POSTED = "CANNOT_REVERSE_NON_POSTED"
CANNOT_REVERSE_STORNO = "CANNOT_REVERSE_STORNO"
CANNOT_CORRECT_NON_POSTED = "CANNOT_CORRECT_NON_POSTED"
CANNOT_EDIT_NON_DRAFT = "CANNOT_EDIT_NON_DRAFT"
CANNOT_CANCEL_NON_DRAFT = "CANNOT_CANCEL_NON_DRAFT"
ENTRY_ALREADY_REVERSED = "ENTRY_ALREADY_REVERSED"
CURRENCY_REVALUATION_ALREADY_EXISTS = "CURRENCY_REVALUATION_ALREADY_EXISTS"
ASSET_DEPRECIATION_REFUSED = "ASSET_DEPRECIATION_REFUSED"
INVALID_MAPPING_RESULT = "INVALID_MAPPING_RESULT"
BOOKKEEPING_DATABASE_ERROR = "BOOKKEEPING_DATABASE_ERROR"
MEANINGLESS_CORRECTION = "MEANINGLESS_CORRECTION"
CORRECTION_CHAIN_TOO_DEEP = "CORRECTION_CHAIN_TOO_DEEP"
NO_OPEN_PERIOD_FOR_DATE = "NO_OPEN_PERIOD_FOR_DATE"
TARGET_PERIOD_CLOSED = "TARGET_PERIOD_CLOSED"
TARGET_PERIOD_LOCKED = "TARGET_PERIOD_LOCKED"


def _js(value: Any) -> str:
  """`${value}` in a TS template literal: numbers in JS's shortest form, null/undefined spelled out."""
  if value is None:
    return "null"
  if value is UNDEFINED:
    return "undefined"
  if isinstance(value, bool):
    return "true" if value else "false"
  if isinstance(value, int | float | Decimal):
    return js_number(float(value))
  return str(value)


def _account_sort_key(value: str) -> tuple[int, float, bytes]:
  """compareAccountNumbers: numeric tokens first by value (ties by string), then the rest by string."""
  number = js_to_number(value)
  if math.isfinite(number):
    return (0, number, utf16_sort_key(value))
  return (1, 0.0, utf16_sort_key(value))


class _BookkeepingError(Exception):
  """The TS's `class X extends Error` with `readonly code` and public constructor fields. The fields are set first,
  then `code` and `name`, in the order Object.keys reads them, so `{...err}` spreads as in the TS."""

  code: ClassVar[str]
  FIELDS: ClassVar[tuple[str, ...]] = ()

  def _init(self, message: str, **fields: Any) -> None:
    Exception.__init__(self, message)
    for key, value in fields.items():
      setattr(self, key, value)
    self.code = type(self).code  # type: ignore[misc]
    self.name = type(self).__name__


class AccountsNotInChartError(_BookkeepingError):
  code = ACCOUNTS_NOT_IN_CHART
  FIELDS: ClassVar[tuple[str, ...]] = ("accountNumbers",)

  def __init__(self, account_numbers: list[str]) -> None:
    # Numeric-first, so mixed-length BAS codes order by value; a stable string order for the rest.
    ordered = sorted(dict.fromkeys(account_numbers), key=_account_sort_key)
    Exception.__init__(self, f"Accounts not enabled in chart of accounts: {', '.join(ordered)}")
    self.code = type(self).code  # type: ignore[misc]
    self.name = type(self).__name__
    self.accountNumbers = ordered


def is_accounts_not_in_chart_error(err: Any) -> bool:
  """isAccountsNotInChartError (bookkeeping.api.05)."""
  return isinstance(err, AccountsNotInChartError)


class JournalEntryNotBalancedError(_BookkeepingError):
  code = JOURNAL_ENTRY_NOT_BALANCED
  FIELDS: ClassVar[tuple[str, ...]] = ("totalDebit", "totalCredit", "kind")

  def __init__(self, total_debit: Any, total_credit: Any, kind: Literal["draft", "correction"] = "draft") -> None:
    self._init(
      f"Journal entry is not balanced: debits ({_js(total_debit)}) != credits ({_js(total_credit)})",
      totalDebit=total_debit,
      totalCredit=total_credit,
      kind=kind,
    )


class JournalLineNegativeAmountError(_BookkeepingError):
  code = JOURNAL_LINE_NEGATIVE_AMOUNT
  FIELDS: ClassVar[tuple[str, ...]] = ("accountNumber", "debitAmount", "creditAmount")

  def __init__(self, account_number: str, debit_amount: Any, credit_amount: Any) -> None:
    self._init(
      f"Journal line on {account_number} has a negative amount (debit {_js(debit_amount)}, credit {_js(credit_amount)}); "
      + "book it on the opposite side instead",
      accountNumber=account_number,
      debitAmount=debit_amount,
      creditAmount=credit_amount,
    )


class JournalLineBothSidesNonZeroError(_BookkeepingError):
  code = JOURNAL_LINE_BOTH_SIDES_NONZERO
  FIELDS: ClassVar[tuple[str, ...]] = ("accountNumber", "debitAmount", "creditAmount")

  def __init__(self, account_number: str, debit_amount: Any, credit_amount: Any) -> None:
    self._init(
      f"Journal line on {account_number} carries both sides (debit {_js(debit_amount)}, credit {_js(credit_amount)}); " + "a line carries one side only",
      accountNumber=account_number,
      debitAmount=debit_amount,
      creditAmount=credit_amount,
    )


class FiscalPeriodNotFoundError(_BookkeepingError):
  code = FISCAL_PERIOD_NOT_FOUND
  FIELDS: ClassVar[tuple[str, ...]] = ()

  def __init__(self) -> None:
    self._init("Fiscal period not found")


class EntryDateOutsideFiscalPeriodError(_BookkeepingError):
  code = ENTRY_DATE_OUTSIDE_FISCAL_PERIOD
  FIELDS: ClassVar[tuple[str, ...]] = ("entryDate", "periodName", "periodStart", "periodEnd")

  def __init__(self, entry_date: str, period_name: str, period_start: str, period_end: str) -> None:
    self._init(
      f'Entry date {entry_date} is outside fiscal period "{period_name}" ({period_start} - {period_end})',
      entryDate=entry_date,
      periodName=period_name,
      periodStart=period_start,
      periodEnd=period_end,
    )


class JournalEntryNotFoundError(_BookkeepingError):
  code = JOURNAL_ENTRY_NOT_FOUND
  FIELDS: ClassVar[tuple[str, ...]] = ()

  def __init__(self) -> None:
    self._init("Journal entry not found")


class CannotReverseNonPostedError(_BookkeepingError):
  code = CANNOT_REVERSE_NON_POSTED
  FIELDS: ClassVar[tuple[str, ...]] = ("currentStatus",)

  def __init__(self, current_status: str) -> None:
    self._init("Can only reverse posted entries", currentStatus=current_status)


class CannotReverseStornoError(_BookkeepingError):
  code = CANNOT_REVERSE_STORNO
  FIELDS: ClassVar[tuple[str, ...]] = ("sourceType",)

  def __init__(self, source_type: str) -> None:
    self._init("Cannot reverse a storno entry", sourceType=source_type)


class CannotCorrectNonPostedError(_BookkeepingError):
  code = CANNOT_CORRECT_NON_POSTED
  FIELDS: ClassVar[tuple[str, ...]] = ("currentStatus",)

  def __init__(self, current_status: str) -> None:
    self._init("Can only correct posted entries", currentStatus=current_status)


class CannotEditNonDraftError(_BookkeepingError):
  code = CANNOT_EDIT_NON_DRAFT
  FIELDS: ClassVar[tuple[str, ...]] = ("currentStatus",)

  def __init__(self, current_status: str) -> None:
    self._init("Only draft entries can be edited", currentStatus=current_status)


class CannotCancelNonDraftError(_BookkeepingError):
  code = CANNOT_CANCEL_NON_DRAFT
  FIELDS: ClassVar[tuple[str, ...]] = ("currentStatus",)

  def __init__(self, current_status: str) -> None:
    self._init("Only draft entries can be cancelled", currentStatus=current_status)


class EntryAlreadyReversedError(_BookkeepingError):
  code = ENTRY_ALREADY_REVERSED
  FIELDS: ClassVar[tuple[str, ...]] = ()

  def __init__(self) -> None:
    self._init("Entry was already reversed by a concurrent operation")


# The two outcomes commit_asset_depreciation refuses without anything being wrong with the caller: the (asset, period)
# pair was posted by someone else first, or the asset was deleted while the posting waited on its row lock. No voucher
# is posted in either case, so a batch can skip the asset and carry on.
type AssetDepreciationRefusal = Literal["already_posted", "asset_not_found"]


class AssetOpeningChangedError(_BookkeepingError):
  """Recalculate the proposal instead of posting against an edited opening balance (bookkeeping.api.05)."""

  code = "ASSET_OPENING_CHANGED"
  FIELDS: ClassVar[tuple[str, ...]] = ()

  def __init__(self) -> None:
    self._init("Asset opening depreciation changed: recalculate the proposal before posting")


class AssetDepreciationRefusedError(_BookkeepingError):
  """bookkeeping.api.05: the skip-not-fail refusals of commit_asset_depreciation (not an isBookkeepingError)."""

  code = ASSET_DEPRECIATION_REFUSED
  FIELDS: ClassVar[tuple[str, ...]] = ("reason",)

  def __init__(self, reason: AssetDepreciationRefusal) -> None:
    self._init(
      "Depreciation is already posted for this asset and fiscal period" if reason == "already_posted" else "Asset no longer exists: no depreciation was posted",
      reason=reason,
    )


class CurrencyRevaluationAlreadyExistsError(_BookkeepingError):
  code = CURRENCY_REVALUATION_ALREADY_EXISTS
  FIELDS: ClassVar[tuple[str, ...]] = ()

  def __init__(self) -> None:
    self._init("Currency revaluation already exists for this period")


class InvalidMappingResultError(_BookkeepingError):
  code = INVALID_MAPPING_RESULT
  FIELDS: ClassVar[tuple[str, ...]] = ("debitAccount", "creditAccount")

  def __init__(self, debit_account: str | None, credit_account: str | None) -> None:
    self._init(
      f'Invalid mapping result: debit_account="{_js(debit_account)}", credit_account="{_js(credit_account)}". Both must be non-empty.',
      debitAccount=debit_account,
      creditAccount=credit_account,
    )


_MEANINGLESS = {
  "net_zero_per_account": "Correction lines net to zero on every account: no economic event represented (BFL 5 kap. 5 §).",
  "no_date_change": "New date equals the current date: nothing to move.",
}


class MeaninglessCorrectionError(_BookkeepingError):
  code = MEANINGLESS_CORRECTION
  FIELDS: ClassVar[tuple[str, ...]] = ("reason",)

  def __init__(self, reason: Literal["net_zero_per_account", "identical_to_original", "no_date_change"]) -> None:
    self._init(_MEANINGLESS.get(reason, "Correction lines are identical to the original entry: nothing to correct."), reason=reason)


class CorrectionChainTooDeepError(_BookkeepingError):
  code = CORRECTION_CHAIN_TOO_DEEP
  FIELDS: ClassVar[tuple[str, ...]] = ("depth", "chainRootVoucher")

  def __init__(self, depth: int, chain_root_voucher: str | None) -> None:
    self._init(
      f"Correction chain is already {_js(depth)} levels deep"
      + (f" (chain root: {chain_root_voucher})" if chain_root_voucher else "")
      + ". Compute the net effect of the whole chain and book ONE correction instead, or pass allow_deep_chain=true to override.",
      depth=depth,
      chainRootVoucher=chain_root_voucher,
    )


class NoOpenPeriodForDateError(_BookkeepingError):
  code = NO_OPEN_PERIOD_FOR_DATE
  FIELDS: ClassVar[tuple[str, ...]] = ("date",)

  def __init__(self, date: str) -> None:
    self._init(f"No fiscal period covers {date}", date=date)


class TargetPeriodClosedError(_BookkeepingError):
  code = TARGET_PERIOD_CLOSED
  FIELDS: ClassVar[tuple[str, ...]] = ("date",)

  def __init__(self, date: str) -> None:
    self._init(f"The fiscal period covering {date} is closed", date=date)


class TargetPeriodLockedError(_BookkeepingError):
  code = TARGET_PERIOD_LOCKED
  FIELDS: ClassVar[tuple[str, ...]] = ("date", "lockDate")

  def __init__(self, date: str, lock_date: str | None) -> None:
    self._init(f"The fiscal period covering {date} is locked{f' (lock date {lock_date})' if lock_date else ''}", date=date, lockDate=lock_date)


class BookkeepingDatabaseError(_BookkeepingError):
  code = BOOKKEEPING_DATABASE_ERROR
  FIELDS: ClassVar[tuple[str, ...]] = ("operation", "cause", "pgCode")

  def __init__(self, operation: str, cause: str | None, pg_code: str | None = None) -> None:
    Exception.__init__(self, f'Database operation "{operation}" failed: {cause}' if cause else f'Database operation "{operation}" failed')
    self.operation = operation
    self.cause = cause if cause is not None else UNDEFINED
    self.pgCode = pg_code if pg_code is not None else UNDEFINED
    self.name = "BookkeepingDatabaseError"
    # A PT409 refusal keeps the name the database raised it with.
    self.code = conflict_code(cause) if pg_code == "PT409" else BOOKKEEPING_DATABASE_ERROR  # type: ignore[misc]


@dataclass(frozen=True, slots=True)
class UnusedVoucherAllocation:
  fiscalPeriodId: str
  voucherSeries: str
  voucherNumber: int


def with_unused_voucher_allocation[E](error: E, allocation: UnusedVoucherAllocation) -> E:
  """withUnusedVoucherAllocation: tag an error with the sequence allocation no journal-entry row used (hidden: not
  an own enumerable property, so `{...err}` does not carry it)."""
  if isinstance(error, BaseException):
    error._unused_voucher_allocation = allocation  # type: ignore[attr-defined]
  return error


def get_unused_voucher_allocation(error: Any) -> UnusedVoucherAllocation | None:
  return getattr(error, "_unused_voucher_allocation", None) if isinstance(error, BaseException) else None


def is_bookkeeping_error(err: Any) -> bool:
  """True if `err` is any typed bookkeeping error (isBookkeepingError)."""
  from api.dimensions.service import DimensionValidationError, MandatoryDimensionMissingError

  return isinstance(
    err,
    AccountsNotInChartError
    | JournalEntryNotBalancedError
    | JournalLineNegativeAmountError
    | JournalLineBothSidesNonZeroError
    | FiscalPeriodNotFoundError
    | EntryDateOutsideFiscalPeriodError
    | JournalEntryNotFoundError
    | CannotReverseNonPostedError
    | CannotReverseStornoError
    | CannotCorrectNonPostedError
    | CannotEditNonDraftError
    | CannotCancelNonDraftError
    | EntryAlreadyReversedError
    | CurrencyRevaluationAlreadyExistsError
    | InvalidMappingResultError
    | BookkeepingDatabaseError
    | MeaninglessCorrectionError
    | CorrectionChainTooDeepError
    | NoOpenPeriodForDateError
    | TargetPeriodClosedError
    | TargetPeriodLockedError
    | DimensionValidationError
    | MandatoryDimensionMissingError,
  )


def accounts_not_in_chart_response(err: AccountsNotInChartError) -> Any:
  """accountsNotInChartResponse: the structured 400, with account_numbers both top-level (legacy frontend callers)
  and under `details` (the v1 envelope shape)."""
  from fastapi.responses import JSONResponse

  numbers = list(err.accountNumbers)
  return JSONResponse(
    {
      "error": {
        "code": err.code,
        "message": f"Följande konton behöver aktiveras: {', '.join(numbers)}",
        "account_numbers": numbers,
        "details": {"account_numbers": numbers},
      }
    },
    status_code=400,
  )


def _error_response_table() -> list[tuple[type[BaseException], int, tuple[str, ...] | None]]:
  """bookkeepingErrorResponse's branches in order: the class, its HTTP status and the fields its `details` carries
  (None: no details)."""
  from api.dimensions.service import DimensionValidationError, MandatoryDimensionMissingError

  return [
    (JournalEntryNotBalancedError, 400, ("totalDebit", "totalCredit", "kind")),
    (JournalLineNegativeAmountError, 400, ("accountNumber", "debitAmount", "creditAmount")),
    (JournalLineBothSidesNonZeroError, 400, ("accountNumber", "debitAmount", "creditAmount")),
    (FiscalPeriodNotFoundError, 404, None),
    (EntryDateOutsideFiscalPeriodError, 400, ("entryDate", "periodName", "periodStart", "periodEnd")),
    (JournalEntryNotFoundError, 404, None),
    (CannotReverseNonPostedError, 400, ("currentStatus",)),
    (CannotReverseStornoError, 400, ("sourceType",)),
    (CannotCorrectNonPostedError, 400, ("currentStatus",)),
    (CannotEditNonDraftError, 409, ("currentStatus",)),
    (CannotCancelNonDraftError, 409, ("currentStatus",)),
    (EntryAlreadyReversedError, 409, None),
    (CurrencyRevaluationAlreadyExistsError, 409, None),
    (InvalidMappingResultError, 400, ("debitAccount", "creditAccount")),
    (MeaninglessCorrectionError, 400, ("reason",)),
    (CorrectionChainTooDeepError, 409, ("depth", "chainRootVoucher")),
    (NoOpenPeriodForDateError, 400, ("date",)),
    (TargetPeriodClosedError, 409, ("date",)),
    (TargetPeriodLockedError, 409, ("date", "lockDate")),
    (DimensionValidationError, 400, ("issues",)),
    (MandatoryDimensionMissingError, 400, ("violations",)),
  ]


def _json_value(value: Any) -> Any:
  """A field value as JSON.stringify writes it: a Decimal amount as a number, undefined object keys dropped."""
  if isinstance(value, Decimal):
    return float(value)
  if isinstance(value, list | tuple):
    return [_json_value(v) for v in value]
  if isinstance(value, dict):
    return {k: _json_value(v) for k, v in value.items() if v is not UNDEFINED}
  return value


def bookkeeping_error_response(err: Any) -> Any:
  """bookkeepingErrorResponse: the structured `{ error: { code, message, details? } }` response for any typed
  bookkeeping error, None for any other (callers fall through to their generic handling). 404 for *_NOT_FOUND, 409
  for concurrent/duplicate conflicts, 500 for BOOKKEEPING_DATABASE_ERROR, 400 otherwise."""
  from fastapi.responses import JSONResponse

  if isinstance(err, AccountsNotInChartError):
    return accounts_not_in_chart_response(err)
  for cls, status, fields in _error_response_table():
    if isinstance(err, cls):
      body: dict[str, Any] = {"code": getattr(err, "code", None), "message": str(err)}
      if fields is not None:
        body["details"] = _json_value({f: getattr(err, f, UNDEFINED) for f in fields})
      return JSONResponse({"error": body}, status_code=status)
  if isinstance(err, BookkeepingDatabaseError):
    return JSONResponse(
      {"error": {"code": err.code, "message": str(err), "details": {"operation": err.operation}}},
      status_code=500 if err.code == BOOKKEEPING_DATABASE_ERROR else 409,
    )
  return None


async def import_sie_journal_entries(
  session: AsyncSession, company_id: UUID, user_id: UUID, fiscal_period_id: UUID, entries: list[dict[str, Any]]
) -> dict[str, Any]:
  """The `import_sie_journal_entries(p_company_id, p_user_id, p_fiscal_period_id, p_entries)` RPC (db_objects:
  bookkeeping, python_service): post a batch of imported verifikat. A caller without write access to the company (a
  viewer) is refused with sqlstate 42501."""
  raise PortStub("function:import_sie_journal_entries")


async def correct_entry_lines_inline(
  session: AsyncSession,
  company_id: UUID,
  entry_id: UUID,
  strike_line_ids: list[UUID],
  new_lines: list[dict[str, Any]],
  user_id: UUID | None = None,
) -> dict[str, Any]:
  """The `correct_entry_lines_inline(p_company_id, p_entry_id, p_strike_line_ids, p_new_lines, p_user_id)` RPC
  (db_objects: bookkeeping, python_service; SECURITY DEFINER, migration 20260831150000 as patched by 20260921181008
  and 20260922081830): an inline rättelse that
  strikes lines of a posted verifikat and adds new ones with the same totals, logged to journal_entry_rattelse_log.
  Refused ('stängd eller låst') in a closed or locked period (PLAN 4.3). Ported in api.bookkeeping.journal_rpc
  (bookkeeping.api.02); this delegates through the engine, the only journal writer."""
  from api.bookkeeping import engine

  return await engine.correct_entry_lines_inline(session, company_id, str(entry_id), [str(i) for i in strike_line_ids], new_lines, user_id)


# ── Booking templates, counterparty matcher, entry lines, file magic, packs (stubs for tenancy.api.01) ─────────


@dataclass(frozen=True, slots=True)
class CounterpartyTemplateMatch:
  """src/lib/bookkeeping/counterparty-templates.ts CounterpartyTemplateMatch (api.bookkeeping.counterparty_templates
  builds and reads it; it lives here so this module need not import the matcher, which reaches api.common.errors)."""

  template: dict[str, Any]
  match_method: Literal["exact_alias", "exact_normalized", "token_subset", "fuzzy"]
  confidence: float


async def find_counterparty_template(session: AsyncSession, company_id: UUID, transaction: dict[str, Any]) -> CounterpartyTemplateMatch | None:
  """The tiered matcher (alias / normalized / token-subset / fuzzy) over the company's active categorization
  templates for one transaction (ported by bookkeeping.api.04 in api.bookkeeping.counterparty_templates; imported at
  call time)."""
  from api.bookkeeping.counterparty_templates import find_counterparty_template as port

  return await port(session, company_id, transaction)


async def fetch_entry_lines(
  session: AsyncSession,
  *,
  company_id: UUID,
  statuses: list[str],
  since: str | None = None,
  account_numbers: list[str] | None = None,
) -> list[dict[str, Any]]:
  """src/lib/bookkeeping/entry-lines.ts fetchEntryLines, as the settings signals call it (lineColumns
  'account_number'): the lines of the company's journal entries with a status in `statuses` and entry_date >= `since`,
  limited to `account_numbers`. The general form is api.bookkeeping.entry_lines.fetch_entry_lines (bookkeeping.api.05)."""
  from api.bookkeeping.entry_lines import EntryLinesQuery
  from api.bookkeeping.entry_lines import fetch_entry_lines as port

  def entries(q: EntryLinesQuery) -> EntryLinesQuery:
    q = q.eq("company_id", company_id).in_("status", statuses)
    return q.gte("entry_date", since) if since is not None else q

  def lines(q: EntryLinesQuery) -> EntryLinesQuery:
    return q.in_("account_number", account_numbers) if account_numbers is not None else q

  return await port(session, line_columns="account_number", filter_entries=entries, filter_lines=lines)


def detect_file_magic(content: bytes) -> str | None:
  """The file's type by its magic bytes (PNG, ZIP, OLE, RTF, JPEG, WebP, HEIC/HEIF, PDF with preamble), or None.
  Never the client-declared Content-Type."""
  raise PortStub("src/lib/core/documents/document-service.ts:detectFileMagic")


@dataclass(frozen=True, slots=True)
class PackSyncResult:
  """src/lib/packs/sync.ts PackSyncResult: slugs per outcome; non-empty `errors` means nothing was written."""

  inserted: list[str]
  updated: list[str]
  unchanged: list[str]
  retired: list[str]
  errors: list[str]
  dry_run: bool = False


async def sync_system_packs(session: AsyncSession, *, dry_run: bool = False) -> PackSyncResult:
  """Reconcile the system booking templates with `packs/*.yaml`; idempotent (a matching database writes nothing)."""
  raise PortStub("src/lib/packs/sync.ts:syncSystemPacks")


# ── Same-module stubs for bookkeeping.api.07 (needed by bookkeeping.api.06's gron-teknik-entries cases) ──────────


def propose_send_lines(input_: dict[str, Any]) -> list[dict[str, Any]]:
  """src/lib/bookkeeping/propose-send-lines.ts proposeSendLines: the send dialog's proposed registration / credit-note
  rows ({invoice, entityType}) as form lines (amounts as strings). Stub until bookkeeping.api.07."""
  raise PortStub("src/lib/bookkeeping/propose-send-lines.ts:proposeSendLines")


def propose_payment_lines(input_: dict[str, Any]) -> list[dict[str, Any]]:
  """src/lib/bookkeeping/propose-payment-lines.ts proposePaymentLines: the payment dialog's proposed rows ({invoice,
  accountingMethod, entityType, paymentAccount?, exchangeRateDifference?}) as form lines. Stub until bookkeeping.api.07."""
  raise PortStub("src/lib/bookkeeping/propose-payment-lines.ts:proposePaymentLines")


async def create_rot_rut_payout_entry(session: AsyncSession, company_id: Any, user_id: Any, params: dict[str, Any]) -> dict[str, Any] | None:
  """src/lib/bookkeeping/rot-rut-entries.ts createRotRutPayoutEntry: Skatteverket's payout of a ROT/RUT/grön teknik
  request (Dr 1930 / Cr 1513, öresavrundning on 3740). Stub until bookkeeping.api.07."""
  raise PortStub("src/lib/bookkeeping/rot-rut-entries.ts:createRotRutPayoutEntry")


async def create_rot_rut_reclaim_entry(session: AsyncSession, company_id: Any, user_id: Any, params: dict[str, Any]) -> dict[str, Any] | None:
  """src/lib/bookkeeping/rot-rut-entries.ts createRotRutReclaimEntry: a refused deduction moved back to the customer
  (Dr 1510 / Cr 1513 per invoice leg). Stub until bookkeeping.api.07."""
  raise PortStub("src/lib/bookkeeping/rot-rut-entries.ts:createRotRutReclaimEntry")
