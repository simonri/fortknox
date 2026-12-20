"""Bookkeeping services. Stubs for the parts other modules need before bookkeeping is ported (PLAN 4.10)."""

import math
import re
from dataclasses import dataclass
from decimal import Decimal
from collections.abc import Mapping
from typing import Any, ClassVar, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.account_roles import PINNED_JURISDICTION, resolve_account_role
from api.bookkeeping.accruals_compute import count_calendar_months as count_calendar_months

# The audit log reader (src/lib/core/audit/audit-service.ts, ported by bookkeeping.api.09).
from api.bookkeeping.audit_service import AuditLogFilters as AuditLogFilters
from api.bookkeeping.audit_service import get_audit_log as get_audit_log
from api.bookkeeping.booking_template_schemas import BookingTemplateCategory as BookingTemplateCategory
from api.bookkeeping.booking_template_schemas import BookingTemplateEntityType as BookingTemplateEntityType
from api.bookkeeping.booking_template_schemas import BookingTemplateLineSchema as BookingTemplateLineSchema
from api.bookkeeping.booking_template_schemas import BookingTemplateLineType as BookingTemplateLineType

# The same-origin storage proxy, the document service and the documents bucket (src/lib/core/documents/storage-proxy.ts
# and document-service.ts), the floating-underlag sweep (supplier-invoice-underlag.ts) and the pack sync
# (src/lib/packs/sync.ts), ported by bookkeeping.api.12.
from api.bookkeeping.document_content import detect_file_magic as detect_file_magic
from api.bookkeeping.document_content import is_archived_for_own_journal_entry as is_archived_for_own_journal_entry
from api.bookkeeping.document_content import validate_document_file as validate_document_file
from api.bookkeeping.document_content import validate_document_magic_bytes as validate_document_magic_bytes
from api.bookkeeping.document_service import StoredObject as StoredObject
from api.bookkeeping.document_service import complete_pending_document_upload as complete_pending_document_upload
from api.bookkeeping.document_service import create_document_signed_url as create_document_signed_url
from api.bookkeeping.document_service import create_new_version as create_new_version
from api.bookkeeping.document_service import create_pending_document_upload as create_pending_document_upload
from api.bookkeeping.document_service import delete_document as delete_document
from api.bookkeeping.document_service import download_document_object as download_document_object
from api.bookkeeping.document_service import download_documents_bucket_object as download_documents_bucket_object
from api.bookkeeping.document_service import link_to_journal_entry as link_to_journal_entry
from api.bookkeeping.document_service import sign_documents_bucket_url as sign_documents_bucket_url
from api.bookkeeping.document_service import upload_document as upload_document
from api.bookkeeping.document_service import upload_documents_bucket_object as upload_documents_bucket_object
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
from api.bookkeeping.packs import PackSyncResult as PackSyncResult
from api.bookkeeping.packs import sync_system_packs as sync_system_packs
from api.bookkeeping.storage_proxy import StorageProxyResolution as StorageProxyResolution
from api.bookkeeping.storage_proxy import document_key_from_proxy_path as document_key_from_proxy_path
from api.bookkeeping.storage_proxy import inline_safe_mime_type as inline_safe_mime_type
from api.bookkeeping.storage_proxy import opaque_document_csp as opaque_document_csp
from api.bookkeeping.storage_proxy import read_body_with_cap as read_body_with_cap
from api.bookkeeping.storage_proxy import resolve_upstream_storage_url as resolve_upstream_storage_url
from api.bookkeeping.storage_proxy import resolve_upstream_storage_url_with_token as resolve_upstream_storage_url_with_token
from api.bookkeeping.storage_proxy import storage_token_from_authorization as storage_token_from_authorization
from api.bookkeeping.supplier_invoice_underlag import sweep_floating_supplier_invoice_documents as sweep_floating_supplier_invoice_documents
from api.bookkeeping.validate_period_duration import parse_date_parts as parse_date_parts
from api.bookkeeping.validate_period_duration import validate_period_duration as validate_period_duration
from api.common.js_error import UNDEFINED
from api.common.js_json import js_number, js_to_number, utf16_sort_key
from api.common.port_stub import PortStub
from api.common.structured_errors import conflict_code


def get_revenue_account(vat_treatment: str, entity_type: str = "enskild_firma", options: Mapping[str, bool] | None = None) -> str:
  """src/lib/bookkeeping/invoice-accounts.ts getRevenueAccount (ported early by bookkeeping.api.01 for the kontantmetoden
  cut-off): the revenue account for a VAT treatment and form. `options` is the TS's `{ goods }` object: a sale of goods
  (an invoice that stated a goods delivery abroad, a bank row on the income_products category) books the goods accounts
  3108/3105 instead of the service accounts 3308/3305."""
  from api.companies.entity_type import template_account_for_form

  goods = bool((options or {}).get("goods", False))

  match vat_treatment:
    case "standard_25":
      return "3001"
    case "reduced_12":
      return "3002"
    case "reduced_6":
      return "3003"
    case "reverse_charge":
      return "3108" if goods else "3308"
    case "reverse_charge_domestic":
      # Försäljning inom byggsektorn, omvänd betalningsskyldighet (ruta 41)
      return "3231"
    case "export":
      return "3105" if goods else "3305"
    case "exempt":
      # 3004 for a form that books like an aktiebolag (template column 'ab'), 3100 for the others.
      return template_account_for_form(entity_type, "3100", "3004") or "3100"  # type: ignore[arg-type]
    case "outside_scope":
      # Not a supply made in Sweden, so no ruta: today dröjsmålsränta on a räntefaktura. Its lines carry their own
      # account; this is the fallback for a line read without it.
      return resolve_account_role(PINNED_JURISDICTION, "late_payment_interest_income")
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


class CutoffCarryReversalDateError(_BookkeepingError):
  code = "CUTOFF_CARRY_REVERSAL_DATE"
  FIELDS: ClassVar[tuple[str, ...]] = ("carryDate", "reversalDate")

  def __init__(self, carry_date: str, reversal_date: str) -> None:
    self._init(
      f"A kontantmetod year-end carry dated {carry_date} can only be reversed on that date, not {reversal_date}",
      carryDate=carry_date,
      reversalDate=reversal_date,
    )


class KontantmetodCarryHasSettlementsError(_BookkeepingError):
  code = "KONTANTMETOD_CARRY_HAS_SETTLEMENTS"
  FIELDS: ClassVar[tuple[str, ...]] = ("invoiceId",)

  def __init__(self, invoice_id: str) -> None:
    self._init("The carried invoice has payments or a booked credit note: undo them before reversing the carry", invoiceId=invoice_id)


def is_bank_booking_context_refusal(pg_code: Any, message: Any) -> bool:
  """isBankBookingContextRefusal: guard_bank_booking_context's refusal as the database raises it (23514, named
  BANK_BOOKING_CONTEXT_REQUIRED). An answer, not a failure: the doors reply 409 with where to book the bank row."""
  return pg_code == "23514" and message == "BANK_BOOKING_CONTEXT_REQUIRED"


class _BookkeepingErrorStub(_BookkeepingError):
  """A typed bookkeeping error the f55bc8614 pin adds (src/lib/bookkeeping/errors.ts, bookkeeping.delta.20), stubbed
  so get-structured-error's dispatch can name it (stubs/platform.csv, platform.delta.05; RULINGS 1). Constructing one
  raises PortStub; bookkeeping replaces each class with its port and adds it to is_bookkeeping_error."""

  def __init__(self, *args: Any, **kwargs: Any) -> None:
    del args, kwargs
    raise PortStub(f"src/lib/bookkeeping/errors.ts:{type(self).__name__}")


class CannotReverseCollectedPaymentError(_BookkeepingError):
  code = "CANNOT_REVERSE_COLLECTED_PAYMENT"
  FIELDS: ClassVar[tuple[str, ...]] = ()

  def __init__(self) -> None:
    self._init("A payment collected by the collections provider cannot be reversed through the generic storno")


class MigratedDeductionHeldByRequestError(_BookkeepingError):
  code = "MIGRATED_DEDUCTION_HELD_BY_REQUEST"
  FIELDS: ClassVar[tuple[str, ...]] = ("invoiceId",)

  def __init__(self, invoice_id: str) -> None:
    self._init("The invoice is held by a ROT/RUT request; cancel the request before reversing", invoiceId=invoice_id)


class ReversalHookMissingError(_BookkeepingError):
  code = "REVERSAL_HOOK_MISSING"
  FIELDS: ClassVar[tuple[str, ...]] = ("sourceType",)

  def __init__(self, source_type: str) -> None:
    self._init(f"No reversal hook is registered for source type {source_type}; the storno was refused before anything was written", sourceType=source_type)


class TransactionMissingSekValueError(_BookkeepingErrorStub):
  code = "TX_MISSING_SEK_VALUE"
  FIELDS: ClassVar[tuple[str, ...]] = ("transactionId", "currency", "date")


class TransactionLinesNotBalancedError(_BookkeepingErrorStub):
  code = "TX_LINES_NOT_BALANCED"
  FIELDS: ClassVar[tuple[str, ...]] = ("transactionId", "totalDebit", "totalCredit", "fromLinePattern")


class UnattendedCommitLimitExceededError(_BookkeepingError):
  code = "UNATTENDED_COMMIT_LIMIT_EXCEEDED"
  FIELDS: ClassVar[tuple[str, ...]] = ("attempted", "limit")

  def __init__(self, attempted: Any, limit: Any) -> None:
    self._init(
      f"Unattended commit limit: a key with a limit of {_js(limit)} SEK may not run this unattended"
      if attempted is None
      else f"Unattended commit limit exceeded: {_js(attempted)} SEK is above the key's limit of {_js(limit)} SEK",
      attempted=attempted,
      limit=limit,
    )


class AccrualDraftPostedByScheduleError(_BookkeepingError):
  code = "ACCRUAL_DRAFT_POSTED_BY_SCHEDULE"
  FIELDS: ClassVar[tuple[str, ...]] = ("journalEntryId",)

  def __init__(self, journal_entry_id: str | None = None) -> None:
    self._init("A periodisering verifikat is posted by its schedule, together with the month it books", journalEntryId=journal_entry_id)


class BookingReviewRequiredError(_BookkeepingError):
  code = "BOOKING_REVIEW_REQUIRED"
  FIELDS: ClassVar[tuple[str, ...]] = ("journalEntryId",)

  def __init__(self, journal_entry_id: str | None = None) -> None:
    self._init("A booking review rule matches this booking, so a person books it from its review", journalEntryId=journal_entry_id)


class BookingReviewLimitError(_BookkeepingError):
  code = "BOOKING_REVIEW_LIMIT"
  FIELDS: ClassVar[tuple[str, ...]] = ("amountSek", "limitSek")

  def __init__(self, amount_sek: Any, limit_sek: Any) -> None:
    self._init(
      "Booking review limit: the reviewer has no booking_review limit, and the company has set them"
      if limit_sek is None
      else f"Booking review limit: {_js(amount_sek)} SEK is above the reviewer's limit of {_js(limit_sek)} SEK",
      amountSek=amount_sek,
      limitSek=limit_sek,
    )


class ImportVatWithoutBaseError(_BookkeepingErrorStub):
  code = "IMPORT_VAT_WITHOUT_BASE"
  FIELDS: ClassVar[tuple[str, ...]] = ("importVatAccounts",)


class CorrectionBankAccountChangedError(_BookkeepingErrorStub):
  code = "CORRECTION_BANK_ACCOUNT_CHANGED"
  FIELDS: ClassVar[tuple[str, ...]] = ("bankAccount", "movedTo")


class OpeningBalanceCorrectionOwnFlowError(_BookkeepingErrorStub):
  code = "OPENING_BALANCE_CORRECTION_OWN_FLOW"
  FIELDS: ClassVar[tuple[str, ...]] = ("fiscalPeriodId",)


class SalaryRunCorrectionOwnFlowError(_BookkeepingErrorStub):
  code = "SALARY_RUN_CORRECTION_OWN_FLOW"
  FIELDS: ClassVar[tuple[str, ...]] = ("salaryRunId",)


class DepreciationCorrectionOwnFlowError(_BookkeepingErrorStub):
  code = "DEPRECIATION_CORRECTION_OWN_FLOW"
  FIELDS: ClassVar[tuple[str, ...]] = ("assetId",)


class AccruedCostPeriodInvalidError(_BookkeepingErrorStub):
  code = "SI_ACCRUED_COST_PERIOD_INVALID"
  FIELDS: ClassVar[tuple[str, ...]] = ("periodStart", "periodEnd", "invoiceDate")


class AccruedIncomePeriodInvalidError(_BookkeepingErrorStub):
  code = "INVOICE_ACCRUED_INCOME_PERIOD_INVALID"
  FIELDS: ClassVar[tuple[str, ...]] = ("periodStart", "periodEnd", "invoiceDate")


class AccruedCostPeriodLockedError(_BookkeepingErrorStub):
  code = "SI_ACCRUED_COST_PERIOD_LOCKED"
  FIELDS: ClassVar[tuple[str, ...]] = ("blocked",)


class AccruedIncomePeriodLockedError(_BookkeepingErrorStub):
  code = "INVOICE_ACCRUED_INCOME_PERIOD_LOCKED"
  FIELDS: ClassVar[tuple[str, ...]] = ("blocked",)


class DeferralPeriodPastError(_BookkeepingErrorStub):
  """Its code is set per instance, by direction."""

  CODES: ClassVar[dict[str, str]] = {"expense": "SI_PREPAID_COST_PERIOD_PAST", "revenue": "INVOICE_DEFERRED_INCOME_PERIOD_PAST"}
  FIELDS: ClassVar[tuple[str, ...]] = ("direction", "periodStart", "periodEnd", "invoiceDate", "balanceAccount", "suggestedAccount")


def deferral_period_past_details(err: DeferralPeriodPastError) -> dict[str, Any]:
  """The details a DeferralPeriodPastError answers with, in every envelope."""
  del err
  raise PortStub("src/lib/bookkeeping/errors.ts:deferralPeriodPastDetails")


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
    | CannotReverseCollectedPaymentError
    | CannotCorrectNonPostedError
    | CannotEditNonDraftError
    | CannotCancelNonDraftError
    | EntryAlreadyReversedError
    | MigratedDeductionHeldByRequestError
    | ReversalHookMissingError
    | CutoffCarryReversalDateError
    | KontantmetodCarryHasSettlementsError
    | CurrencyRevaluationAlreadyExistsError
    | InvalidMappingResultError
    | UnattendedCommitLimitExceededError
    | BookingReviewRequiredError
    | AccrualDraftPostedByScheduleError
    | BookingReviewLimitError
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
  viewer) is refused with sqlstate 42501. Ported in api.bookkeeping.journal_rpc (the bookkeeping gate)."""
  from api.bookkeeping import journal_rpc

  return await journal_rpc.import_sie_journal_entries(session, company_id, user_id, fiscal_period_id, entries)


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


# What documents' inbox convert, document routes and pg tests call of bookkeeping (stubs/documents.csv, ported by
# bookkeeping). The imports are inside the functions, as above: these modules reach agent and documents, which import
# this one.


def is_slp_pension_account(account_number: str) -> bool:
  """src/lib/bookkeeping/slp-lines.ts isSlpPensionAccount: a 741x pension premium account."""
  from api.bookkeeping.slp_lines import is_slp_pension_account as port

  return port(account_number)


def suggest_balance_account(kind: Any, account_number: str) -> str:
  """src/lib/bookkeeping/accruals/account-suggestions.ts suggestBalanceAccount: the 17xx/29xx balance account a
  deferred line defaults to, from the cost (or revenue) account's BAS convention."""
  from api.bookkeeping.accruals_accounts import suggest_balance_account as port

  return port(kind, account_number)


def books_invoices_on_issue(settings: Any) -> bool:
  """src/lib/bookkeeping/booking-mode.ts booksInvoicesOnIssue: faktureringsmetoden without defer_invoice_booking."""
  from api.bookkeeping.booking_mode import books_invoices_on_issue as port

  return port(settings)


def seller_vat_is_cost(vat_registered: Any, reverse_charge: bool) -> bool:
  """src/lib/bookkeeping/vat-registration.ts sellerVatIsCost."""
  from api.bookkeeping.vat_registration import seller_vat_is_cost as port

  return port(vat_registered, reverse_charge)


def fold_seller_vat_into_cost(lines: Any) -> Any:
  """src/lib/bookkeeping/vat-registration.ts foldSellerVatIntoCost: `{lines, sellerVat}`."""
  from api.bookkeeping.vat_registration import fold_seller_vat_into_cost as port

  return port(lines)


def seller_vat_as_cost_note(seller_vat: Any, total: Any) -> str:
  """src/lib/bookkeeping/vat-registration.ts sellerVatAsCostNote."""
  from api.bookkeeping.vat_registration import seller_vat_as_cost_note as port

  return port(seller_vat, total)


async def create_supplier_invoice_registration_entry(
  session: AsyncSession, company_id: Any, user_id: Any, invoice: Any, items: Any, supplier_type: Any, supplier_name: str | None = None
) -> dict[str, Any] | None:
  """src/lib/bookkeeping/supplier-invoice-entries.ts createSupplierInvoiceRegistrationEntry."""
  from api.bookkeeping.supplier_invoice_entries import create_supplier_invoice_registration_entry as port

  return await port(session, company_id, user_id, invoice, items, supplier_type, supplier_name)


async def create_schedules_for_supplier_invoice(session: AsyncSession, company_id: Any, user_id: Any, invoice: Any, items: Any, journal_entry_id: Any) -> Any:
  """src/lib/bookkeeping/accruals/from-invoices.ts createSchedulesForSupplierInvoice (a ScheduleCreationResult)."""
  from api.bookkeeping.accruals_from_invoices import create_schedules_for_supplier_invoice as port

  return await port(session, company_id, user_id, invoice, items, journal_entry_id)


async def get_invoice_references_for_journal_entries(session: AsyncSession, company_id: Any, journal_entry_ids: Any) -> dict[str, list[str]]:
  """src/lib/core/bookkeeping/journal-entry-references.ts getInvoiceReferencesForJournalEntries."""
  from api.bookkeeping.journal_entry_references import get_invoice_references_for_journal_entries as port

  return await port(session, company_id, journal_entry_ids)


def link_basis_columns(door: str) -> dict[str, Any]:
  """src/lib/links/stamp.ts linkBasisColumns without evidence (behaving stub until bookkeeping.api.18): the
  link_basis / link_evidence columns a writer spreads into the write that creates a link. A person's door becomes
  client_asserted on a machine credential and system_derived on cron or system, as resolveLinkBasis; the
  pending-operation scope (agent_proposed_user_approved) is the owner's to add with its commit scope."""
  from api.bookkeeping.actor_context import get_actor
  from api.common.link_basis import door_link_basis

  actor = get_actor()
  return {"link_basis": door_link_basis(door, actor.type if actor is not None else None), "link_evidence": None}


# underlag-counts.ts: ids per read, the size every caller has used since the counts route capped it there.
UNDERLAG_COUNTS_CHUNK = 50


async def _underlag_rows(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  """One read of countUnderlagForJournalEntries; a failed read raises (the TS threw the first read error)."""
  from sqlalchemy import text

  async with session.begin_nested():
    return [dict(r) for r in (await session.execute(text(sql), params)).mappings().all()]


async def count_underlag_for_journal_entries(session: AsyncSession, company_id: UUID | str, journal_entry_ids: list[str]) -> dict[str, dict[str, Any]]:
  """src/lib/core/documents/underlag-counts.ts countUnderlagForJournalEntries (behaving stub until bookkeeping.api.17):
  per requested entry, `counts` (distinct underlag documents: direct attachments plus the ANCHORED documents of
  supplier invoices that reference the entry, BFL 5 kap 7 §), `invoice_references` (customer invoices pointing at it)
  and `no_doc_required` (the "Inget underlag krävs" reason). Entries with none are absent. The ids must already be
  validated UUIDs."""
  out: dict[str, dict[str, Any]] = {"counts": {}, "invoice_references": {}, "no_doc_required": {}}
  for start in range(0, len(journal_entry_ids), UNDERLAG_COUNTS_CHUNK):
    ids = list(journal_entry_ids[start : start + UNDERLAG_COUNTS_CHUNK])
    values = {"c": str(company_id), "ids": ids}
    direct = await _underlag_rows(
      session,
      """
        SELECT id, journal_entry_id FROM document_attachments
        WHERE company_id = CAST(:c AS uuid) AND is_current_version = true AND journal_entry_id = ANY(CAST(:ids AS uuid[]))
      """,
      values,
    )
    si = await _underlag_rows(
      session,
      """
        SELECT si.document_id, si.registration_journal_entry_id, si.payment_journal_entry_id, d.journal_entry_id AS document_journal_entry_id
        FROM supplier_invoices si
        LEFT JOIN document_attachments d ON d.id = si.document_id
        WHERE si.company_id = CAST(:c AS uuid) AND si.document_id IS NOT NULL
          AND (si.registration_journal_entry_id = ANY(CAST(:ids AS uuid[])) OR si.payment_journal_entry_id = ANY(CAST(:ids AS uuid[])))
      """,
      values,
    )
    sip = await _underlag_rows(
      session,
      """
        SELECT p.journal_entry_id, si.document_id, d.journal_entry_id AS document_journal_entry_id
        FROM supplier_invoice_payments p
        LEFT JOIN supplier_invoices si ON si.id = p.supplier_invoice_id
        LEFT JOIN document_attachments d ON d.id = si.document_id
        WHERE p.company_id = CAST(:c AS uuid) AND p.journal_entry_id = ANY(CAST(:ids AS uuid[]))
      """,
      values,
    )
    exempt = await _underlag_rows(
      session,
      """
        SELECT journal_entry_id, reason FROM journal_entry_no_doc_required
        WHERE company_id = CAST(:c AS uuid) AND journal_entry_id = ANY(CAST(:ids AS uuid[]))
      """,
      values,
    )
    invoice_refs = await get_invoice_references_for_journal_entries(session, company_id, ids)

    # Distinct doc ids per entry: a supplier invoice's document referenced from both FK paths, or already directly
    # linked, must not double count.
    docs_by_entry: dict[str, set[str]] = {}

    def add(journal_entry_id: Any, document_id: Any, docs: dict[str, set[str]] = docs_by_entry) -> None:
      if journal_entry_id and document_id:
        docs.setdefault(str(journal_entry_id), set()).add(str(document_id))

    for row in direct:
      add(row["journal_entry_id"], row["id"])
    for row in si:
      if not row["document_journal_entry_id"]:
        continue  # unanchored: not underlag
      add(row["registration_journal_entry_id"], row["document_id"])
      add(row["payment_journal_entry_id"], row["document_id"])
    for row in sip:
      if not row["document_journal_entry_id"]:
        continue  # unanchored
      add(row["journal_entry_id"], row["document_id"])

    # Referenced entries outside the requested set (an SI FK can point at an entry the caller didn't ask about) must
    # not leak into the response.
    requested = set(ids)
    out["counts"].update({entry: len(docs) for entry, docs in docs_by_entry.items() if entry in requested})
    out["invoice_references"].update({entry: len(refs) for entry, refs in invoice_refs.items() if entry in requested})
    out["no_doc_required"].update({str(r["journal_entry_id"]): r["reason"] for r in exempt if str(r["journal_entry_id"]) in requested})
  return out


async def verifikat_without_documents(
  session: AsyncSession, company_id: Any, since: Any = None, min_amount: Any = 0, limit: int | None = 20, offset: int | None = 0
) -> Any:
  """The `verifikat_without_documents` RPC (api.bookkeeping.verifikat_without_documents)."""
  from api.bookkeeping.verifikat_without_documents import verifikat_without_documents as port

  return await port(session, company_id, since, min_amount, limit, offset)


def cost_account_reports_rc_basis(account: str, account_vat_treatment: Any = None) -> bool:
  """src/lib/bookkeeping/vat-entries.ts costAccountReportsRcBasis (api.bookkeeping.vat_entries), for ledger's account
  override: the chart row's treatment (None for a row without one) decides whether the cost account reports ruta 20-24."""
  from api.bookkeeping.vat_entries import cost_account_reports_rc_basis as port

  return port(account, account_vat_treatment)


def is_reverse_charge_basis_leg(account: str) -> bool:
  """src/lib/bookkeeping/vat-entries.ts isReverseChargeBasisLeg (api.bookkeeping.vat_entries)."""
  from api.bookkeeping.vat_entries import is_reverse_charge_basis_leg as port

  return port(account)


async def create_journal_entry(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, input_: dict[str, Any]) -> dict[str, Any]:
  """createJournalEntry (src/lib/bookkeeping/engine.ts, api.bookkeeping.engine): draft then commit one verifikat."""
  from api.bookkeeping.engine import create_journal_entry as port

  return await port(session, company_id, user_id, input_)  # type: ignore[return-value]


async def list_verifikat_missing_underlag(
  session: AsyncSession,
  company_id: UUID | str,
  *,
  period_id: UUID | str | None = None,
  series: str | None = None,
  date_from: str | None = None,
  date_to: str | None = None,
  search_pattern: str | None = None,
  search_voucher_series: str | None = None,
  search_voucher_number: int | None = None,
  order: list[str] | None = None,
  limit: int | None = 50,
  offset: int | None = 0,
) -> dict[str, Any]:
  """The `list_verifikat_missing_underlag(...)` RPC (crm#1390): the verifikat list's "saknar underlag" filter, the
  missing-document predicate narrowed by the list's filters; answers `{ok, total_count, ids, ...}`. Stub (PLAN 4.10),
  needed by documents.delta.03 (tests/pg/document-surfaces-unification)."""
  raise PortStub("function:list_verifikat_missing_underlag")


async def commit_k3_transition(
  session: AsyncSession,
  company_id: UUID | str,
  entry_id: UUID | str | None,
  equity_account: str,
  opening_deferred_tax: Decimal | int,
  deferred_tax_change: Decimal | int,
  deferred_tax_items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
  """The `commit_k3_transition(p_company_id, p_entry_id, p_equity_account, p_opening_deferred_tax,
  p_deferred_tax_change, p_deferred_tax_items)` RPC (20261031201101_k3_transition): commit the transition voucher
  (BFNAR 2012:1 kap. 35) through commit_journal_entry and mark the transition committed; returns its rows
  [{voucher_number}]. Refusals as RpcError with the SQL's SQLSTATE (23514, 22023, PT409 K3_TRANSITION_COMMITTED /
  K3_TRANSITION_NOT_K3). Stub (PLAN 4.10), needed by platform.tests.08 (tests/pg/k3-transition)."""
  raise PortStub("function:commit_k3_transition")


# What documents.delta.01's routes call of src/lib/core/documents/storage-key.ts and staged-upload.ts (bookkeeping.api.17,
# not ported yet): stubs that already behave as the TS does, built on the document service above, so the routes keep
# working until the owner replaces them with its port (stubs/documents.csv).

_UNSAFE_KEY_CHARACTER = re.compile(r"[\u0000-\u001f\u007f\\%?#]")


def is_plain_storage_key(storage_path: str | None) -> bool:
  """isPlainStorageKey: no empty, "." or ".." part and no control character, \\, %, ? or #."""
  if not storage_path or _UNSAFE_KEY_CHARACTER.search(storage_path):
    return False
  return not any(part in ("", ".", "..") for part in storage_path.split("/"))


def _document_key_parts(storage_path: str | None) -> list[str] | None:
  if not is_plain_storage_key(storage_path):
    return None
  parts = str(storage_path).split("/")
  return parts if parts[0] == "documents" else None


def _same_company(segment: str | None, company_id: str) -> bool:
  return segment is not None and segment.lower() == company_id.lower()


def is_company_folder_document_key(storage_path: str | None, company_id: UUID | str | None) -> bool:
  """isCompanyFolderDocumentKey: the key lies in the company's own folder, documents/{companyId}/..."""
  parts = _document_key_parts(storage_path)
  return parts is not None and bool(company_id) and _same_company(parts[1] if len(parts) > 1 else None, str(company_id)) and len(parts) >= 3


def is_document_key_of_company(storage_path: str | None, company_id: UUID | str | None) -> bool:
  """isDocumentKeyOfCompany: the service role follows this key for a document row of this company, its folder
  (documents/{companyId}/..., at least one level below) or a legacy key one folder deep (documents/{userId}/{file})."""
  parts = _document_key_parts(storage_path)
  if not parts or not company_id:
    return False
  return len(parts) >= 3 if _same_company(parts[1] if len(parts) > 1 else None, str(company_id)) else len(parts) == 3


# signDocumentObject's and downloadDocumentObject's answer for a key outside the company: a 403, never a not found.
KEY_OUTSIDE_COMPANY = "storage key is not inside the document company"


async def sign_document_object(storage_path: str, company_id: UUID | str, expires_in_seconds: int) -> tuple[str | None, str | None]:
  """signDocumentObject: a signed URL only for a key inside the company, else (None, the 403 refusal)."""
  if not is_document_key_of_company(storage_path, company_id):
    return None, KEY_OUTSIDE_COMPANY
  return await sign_documents_bucket_url(storage_path, expires_in_seconds)


@dataclass(frozen=True, slots=True)
class UploadedFile:
  name: str
  content: bytes
  type: str


@dataclass(frozen=True, slots=True)
class UploadedFileResult:
  ok: bool
  file: UploadedFile | None = None
  code: Literal["DOC_UPLOAD_NO_FILE", "DOCUMENT_UPLOAD_NOT_FOUND"] | None = None


async def read_uploaded_file(form: Any, company_id: UUID | str, user_id: UUID | str) -> UploadedFileResult:
  """readUploadedFile: the multipart `file`, or the object a large upload staged first (`upload_id`, `file_name`,
  `mime_type`), read back from the caller's own pending prefix and removed once read."""
  from starlette.datastructures import UploadFile

  from api.bookkeeping.document_content import build_pending_document_storage_path
  from api.bookkeeping.document_service import bucket
  from api.common.invariants.uuid import is_uuid
  from api.common.zod import js_trim

  inline = form.get("file")
  if isinstance(inline, UploadFile):
    return UploadedFileResult(ok=True, file=UploadedFile(inline.filename or "", await inline.read(), inline.content_type or ""))
  upload_id, file_name, mime_type = form.get("upload_id"), form.get("file_name"), form.get("mime_type")
  if mime_type is None:
    mime_type = ""
  if not is_uuid(upload_id) or not isinstance(file_name, str) or not isinstance(mime_type, str):
    return UploadedFileResult(ok=False, code="DOC_UPLOAD_NO_FILE")
  file_name, mime_type = js_trim(file_name), js_trim(mime_type)
  if not 1 <= len(file_name.encode("utf-16-le")) // 2 <= 255 or len(mime_type.encode("utf-16-le")) // 2 > 120:
    return UploadedFileResult(ok=False, code="DOC_UPLOAD_NO_FILE")

  store = bucket()
  pending_path = build_pending_document_storage_path(str(company_id), str(user_id), upload_id, file_name)
  blob, error = await store.download(pending_path)
  if error is not None or blob is None:
    return UploadedFileResult(ok=False, code="DOCUMENT_UPLOAD_NOT_FOUND")
  await store.remove([pending_path])
  return UploadedFileResult(ok=True, file=UploadedFile(file_name, blob.data, mime_type))


def document_storage_path_candidates_of_company(storage_path: str, company_id: UUID | str | None) -> list[str]:
  """storage-key.ts documentStoragePathCandidates: every key that could hold a document row's bytes, the stored pointer
  first; empty when the pointer is not the company's. A legacy pointer adds its company-scoped copy; no candidate is
  derived by taking a folder off a key."""
  if not company_id or not is_document_key_of_company(storage_path, company_id):
    return []
  parts = storage_path.split("/")
  if _same_company(parts[1], str(company_id)):
    return [storage_path]
  return [storage_path, "/".join(["documents", str(company_id).lower(), *parts[1:]])]


@dataclass(frozen=True, slots=True)
class DocumentObjectDownload(StoredObject):
  """StoredObject plus `errors`: every candidate key's storage error, in order, in storage-js's shape (`message`, and
  `status` / `statusCode` when storage answered). A caller that concludes the object is gone (the integrity check)
  needs every key to have answered "not found", not only the first."""

  errors: tuple[dict[str, Any], ...] = ()


# The S3 error codes the documents bucket reports ("An error occurred (<Code>) when calling ..."), as the HTTP status
# Supabase Storage answered them with; a code not here is no answer about the object (no status).
_S3_ERROR_CODE = re.compile(r"An error occurred \(([^)]+)\)")
_S3_STATUS_BY_CODE = {
  "NoSuchKey": 404,
  "NotFound": 404,
  "404": 404,
  "NoSuchBucket": 404,
  "InvalidKey": 400,
  "KeyTooLongError": 400,
  "AccessDenied": 403,
  "AllAccessDisabled": 403,
  "Forbidden": 403,
  "403": 403,
  "InvalidAccessKeyId": 401,
  "SignatureDoesNotMatch": 401,
  "ExpiredToken": 401,
  "RequestTimeout": 408,
  "SlowDown": 503,
  "ServiceUnavailable": 503,
  "503": 503,
  "InternalError": 500,
  "500": 500,
}


def storage_error_shape(message: str | None) -> dict[str, Any]:
  """The storage-js error a documents-bucket error message stands for: a StorageApiError (HTTP status, Storage's
  statusCode) when storage answered, a StorageUnknownError (no status) when it did not."""
  from api.bookkeeping.documents_bucket import NOT_FOUND_MESSAGE

  if not message:
    return {"message": "download returned no data"}
  if message == NOT_FOUND_MESSAGE:
    return {"message": message, "status": 400, "statusCode": "404"}
  if message == KEY_OUTSIDE_COMPANY:
    return {"message": message, "status": 403}
  code = _S3_ERROR_CODE.search(message)
  if code is None:
    return {"message": message}
  status = _S3_STATUS_BY_CODE.get(code.group(1))
  if status is None:
    return {"message": message, "statusCode": code.group(1)}
  return {"message": message, "status": status, "statusCode": "InvalidKey" if status == 400 else str(status)}


async def download_document_object_of_company(storage_path: str, company_id: UUID | str | None) -> DocumentObjectDownload:
  """storage-key.ts downloadDocumentObject: the object at the stored pointer, else at its company-scoped copy. When
  every candidate fails, the FIRST error, and `errors` holds every candidate's; a key outside the company is not
  fetched at all and answers the 403."""
  from api.bookkeeping.document_service import bucket

  candidates = document_storage_path_candidates_of_company(storage_path, company_id)
  if not candidates:
    return DocumentObjectDownload(None, KEY_OUTSIDE_COMPANY, errors=(storage_error_shape(KEY_OUTSIDE_COMPANY),))
  store = bucket()
  errors: list[str] = []
  for candidate in candidates:
    blob, error = await store.download(candidate)
    if error is None and blob is not None:
      return DocumentObjectDownload(blob.data, None, candidate, blob.type)
    errors.append(error or "download returned no data")
  return DocumentObjectDownload(None, errors[0], None, errors=tuple(storage_error_shape(e) for e in errors))


def to_same_origin_storage_request(signed_url: str, app_base_url: str | None = None) -> dict[str, Any]:
  """storage-proxy.ts toSameOriginStorageRequest ({url, headers}: the proxy URL without the token, the token as a Bearer
  header). Stub (PLAN 4.10) until bookkeeping.delta.28 ports it; document_actions hands it to a document-detail reader."""
  raise PortStub("src/lib/core/documents/storage-proxy.ts:toSameOriginStorageRequest")
