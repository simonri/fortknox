"""Bookkeeping services. Stubs for the parts other modules need before bookkeeping is ported (PLAN 4.10)."""

import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, ClassVar, Literal, TypedDict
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
from api.common.database_refusal import database_refusal
from api.common.js_error import UNDEFINED
from api.common.js_json import js_number, js_to_number, utf16_sort_key
from api.common.port_stub import PortStub
from api.common.structured_errors import conflict_code, get_error_entry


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
# conflict_code(cause) for a PT409, BANK_BOOKING_CONTEXT_REQUIRED for the bank-booking guard, a lock refusal's
# registry code, else BOOKKEEPING_DATABASE_ERROR) and `name`, and the public fields as instance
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
CANNOT_REVERSE_COLLECTED_PAYMENT = "CANNOT_REVERSE_COLLECTED_PAYMENT"
CANNOT_CORRECT_NON_POSTED = "CANNOT_CORRECT_NON_POSTED"
CANNOT_EDIT_NON_DRAFT = "CANNOT_EDIT_NON_DRAFT"
CANNOT_CANCEL_NON_DRAFT = "CANNOT_CANCEL_NON_DRAFT"
ENTRY_ALREADY_REVERSED = "ENTRY_ALREADY_REVERSED"
MIGRATED_DEDUCTION_HELD_BY_REQUEST = "MIGRATED_DEDUCTION_HELD_BY_REQUEST"
REVERSAL_HOOK_MISSING = "REVERSAL_HOOK_MISSING"
SI_REGISTRATION_STORNO_HAS_PAYMENTS = "SI_REGISTRATION_STORNO_HAS_PAYMENTS"
INVOICE_STORNO_ISSUED = "INVOICE_STORNO_ISSUED"
SALARY_RUN_STORNO_BOOKED = "SALARY_RUN_STORNO_BOOKED"
INVOICE_STORNO_WITHDRAWN = "INVOICE_STORNO_WITHDRAWN"
SI_REGISTRATION_STORNO_CREDITED = "SI_REGISTRATION_STORNO_CREDITED"
EXPENSE_CLAIM_STORNO_REGISTERED = "EXPENSE_CLAIM_STORNO_REGISTERED"
EXPENSE_CLAIM_STORNO_PAID = "EXPENSE_CLAIM_STORNO_PAID"
CURRENCY_REVALUATION_ALREADY_EXISTS = "CURRENCY_REVALUATION_ALREADY_EXISTS"
ASSET_DEPRECIATION_REFUSED = "ASSET_DEPRECIATION_REFUSED"
INVALID_MAPPING_RESULT = "INVALID_MAPPING_RESULT"
TX_MISSING_SEK_VALUE = "TX_MISSING_SEK_VALUE"
TX_LINES_NOT_BALANCED = "TX_LINES_NOT_BALANCED"
BOOKKEEPING_DATABASE_ERROR = "BOOKKEEPING_DATABASE_ERROR"
# guard_bank_booking_context's refusal of a bank row's verifikat that does not name its row (23514).
BANK_BOOKING_CONTEXT_REQUIRED = "BANK_BOOKING_CONTEXT_REQUIRED"
MEANINGLESS_CORRECTION = "MEANINGLESS_CORRECTION"
CORRECTION_CHAIN_TOO_DEEP = "CORRECTION_CHAIN_TOO_DEEP"
NO_OPEN_PERIOD_FOR_DATE = "NO_OPEN_PERIOD_FOR_DATE"
TARGET_PERIOD_CLOSED = "TARGET_PERIOD_CLOSED"
TARGET_PERIOD_LOCKED = "TARGET_PERIOD_LOCKED"
SI_ACCRUED_COST_PERIOD_INVALID = "SI_ACCRUED_COST_PERIOD_INVALID"
SI_ACCRUED_COST_PERIOD_LOCKED = "SI_ACCRUED_COST_PERIOD_LOCKED"
INVOICE_ACCRUED_INCOME_PERIOD_INVALID = "INVOICE_ACCRUED_INCOME_PERIOD_INVALID"
INVOICE_ACCRUED_INCOME_PERIOD_LOCKED = "INVOICE_ACCRUED_INCOME_PERIOD_LOCKED"
SI_PREPAID_COST_PERIOD_PAST = "SI_PREPAID_COST_PERIOD_PAST"
INVOICE_DEFERRED_INCOME_PERIOD_PAST = "INVOICE_DEFERRED_INCOME_PERIOD_PAST"
CUTOFF_CARRY_REVERSAL_DATE = "CUTOFF_CARRY_REVERSAL_DATE"
KONTANTMETOD_CARRY_HAS_SETTLEMENTS = "KONTANTMETOD_CARRY_HAS_SETTLEMENTS"
CUTOFF_CARRY_CORRECTION_REFUSED = "CUTOFF_CARRY_CORRECTION_REFUSED"
OPENING_BALANCE_CORRECTION_OWN_FLOW = "OPENING_BALANCE_CORRECTION_OWN_FLOW"
SALARY_RUN_CORRECTION_OWN_FLOW = "SALARY_RUN_CORRECTION_OWN_FLOW"
DEPRECIATION_CORRECTION_OWN_FLOW = "DEPRECIATION_CORRECTION_OWN_FLOW"
IMPORT_VAT_WITHOUT_BASE = "IMPORT_VAT_WITHOUT_BASE"
CORRECTION_BANK_ACCOUNT_CHANGED = "CORRECTION_BANK_ACCOUNT_CHANGED"
UNATTENDED_COMMIT_LIMIT_EXCEEDED = "UNATTENDED_COMMIT_LIMIT_EXCEEDED"
BOOKING_REVIEW_REQUIRED = "BOOKING_REVIEW_REQUIRED"
ACCRUAL_DRAFT_POSTED_BY_SCHEDULE = "ACCRUAL_DRAFT_POSTED_BY_SCHEDULE"
BOOKING_REVIEW_LIMIT = "BOOKING_REVIEW_LIMIT"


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


type MeaninglessCorrectionReason = Literal["net_zero_per_account", "identical_to_original", "no_date_change", "negates_original", "currency_incomplete"]

_MEANINGLESS = {
  "net_zero_per_account": "Correction lines net to zero on every account: no economic event represented (BFL 5 kap. 5 §).",
  "no_date_change": "New date equals the current date: nothing to move.",
  "negates_original": (
    "Correction lines are the original with debit and credit swapped: the storno already reverses the original, so this "
    + "would reverse it a second time. To only cancel the entry, reverse it (storno). Pass sides_swapped=true only when the original itself was "
    + "booked with debit and credit swapped."
  ),
  "currency_incomplete": (
    "Correction changes only currency, and a line's currency is incomplete: a line whose original is in a foreign "
    + "currency would post in kronor without it, and a foreign-currency line needs its amount in currency and rate. State currency, "
    + "amount_in_currency and exchange_rate on every such line, or currency 'SEK' to post it in kronor."
  ),
}


class MeaninglessCorrectionError(_BookkeepingError):
  code = MEANINGLESS_CORRECTION
  FIELDS: ClassVar[tuple[str, ...]] = ("reason",)

  def __init__(self, reason: MeaninglessCorrectionReason) -> None:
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


# BookkeepingOperation: the `operation` tags BookkeepingDatabaseError carries, kept for logs. The constructor is typed
# `str` because some call sites pass a tag held in a variable.
type BookkeepingOperation = Literal[
  "import_sie_chunk",
  "undo_sie_import_chunk",
  "undo_sie_duplicate_repair_chunk",
  "get_next_voucher_number",
  "peek_next_voucher_number",
  "resolve_account_ids",
  "create_draft_entry",
  "create_entry_lines",
  "cancel_draft_entry",
  "commit_entry",
  "commit_asset_disposal",
  "fetch_asset_disposal_entry",
  "commit_asset_depreciation",
  "fetch_asset_depreciation_entry",
  "commit_asset_component_replacement",
  "fetch_asset_component_replacement_entry",
  "commit_asset_value_adjustment",
  "fetch_asset_value_adjustment_entry",
  "commit_accrual_installment",
  "fetch_accrual_installment_entry",
  "commit_accrual_dissolution",
  "fetch_accrual_dissolution_entry",
  "commit_deferred_tax",
  "fetch_deferred_tax_entry",
  "commit_contract_revenue",
  "fetch_contract_revenue_entry",
  "commit_k3_transition",
  "fetch_k3_transition_entry",
  "load_collected_payment_rows",
  "load_collections_rebook",
  "create_reversal_entry",
  "create_reversal_lines",
  "post_reversal_entry",
  "load_stornos_of_original",
  "load_open_periods",
  "load_correction_register",
  "replace_opening_balance",
  "create_corrected_entry",
  "create_corrected_lines",
  "post_corrected_entry",
  "fetch_currency_receivables",
  "fetch_currency_payables",
  "check_existing_revaluation",
  "resolve_settlement_account",
  "resolve_paying_account",
  "record_business_event",
  "link_business_event",
]


class BookkeepingDatabaseError(_BookkeepingError):
  code = BOOKKEEPING_DATABASE_ERROR
  FIELDS: ClassVar[tuple[str, ...]] = ("operation", "cause", "pgCode")

  def __init__(self, operation: str, cause: str | None, pg_code: str | None = None) -> None:
    Exception.__init__(self, f'Database operation "{operation}" failed: {cause}' if cause else f'Database operation "{operation}" failed')
    self.operation = operation
    self.cause = cause if cause is not None else UNDEFINED
    self.pgCode = pg_code if pg_code is not None else UNDEFINED
    self.name = "BookkeepingDatabaseError"
    # A PT409 refusal keeps the name the database raised it with, so the user reads what was refused rather than a
    # generic conflict. So does the bank-booking guard's 23514 for a bank row's verifikat that does not name its row
    # (no retry posts it), and a write behind a period lock, a closed year or the lock date: the lock holds, so it is
    # PERIOD_LOCKED, not a retryable 500.
    refusal = database_refusal(cause) if cause else None
    if pg_code == "PT409":
      code = conflict_code(cause)
    elif is_bank_booking_context_refusal(pg_code, cause):
      code = BANK_BOOKING_CONTEXT_REQUIRED
    elif refusal is not None:
      code = refusal.code
    else:
      code = BOOKKEEPING_DATABASE_ERROR
    self.code = code  # type: ignore[misc]


def is_bank_booking_context_refusal(pg_code: Any, message: Any) -> bool:
  """isBankBookingContextRefusal: guard_bank_booking_context's refusal as the database raises it (23514, named
  BANK_BOOKING_CONTEXT_REQUIRED). An answer, not a failure: the doors reply 409 with where to book the bank row."""
  return pg_code == "23514" and message == BANK_BOOKING_CONTEXT_REQUIRED


class SIESourceVoucherTakenError(BookkeepingDatabaseError):
  """An SIE voucher chunk refused by journal_import_source_owned_idx: one of its vouchers has the source series and
  number of a posted imported verifikat of the same fiscal year. The chunk is refused the same way on every try, so the
  SIE worker stops the job instead of retrying it. `voucherRef` names the voucher ("A762") when the refusal's key does."""

  FIELDS: ClassVar[tuple[str, ...]] = ("operation", "cause", "pgCode", "voucherRef")

  def __init__(self, cause: str, voucher_ref: str | None) -> None:
    super().__init__("import_sie_chunk", cause, "23505")
    self.voucherRef = voucher_ref
    self.name = "SIESourceVoucherTakenError"


_SIE_SOURCE_VOUCHER_KEY = re.compile(r"=\([0-9a-f-]{36}, [0-9a-f-]{36}, (.*), (-?\d+)\) already exists")


def sie_source_voucher_taken(error: Mapping[str, Any]) -> SIESourceVoucherTakenError | None:
  """sieSourceVoucherTaken: the journal_import_source_owned_idx refusal in an import_sie_chunk error ({code, message,
  details}), or None for any other failure. The unique violation's detail names the key: "Key (company_id,
  fiscal_period_id, source_voucher_series, source_voucher_number)=(<uuid>, <uuid>, A, 762) already exists." """
  message = error.get("message") or ""
  if error.get("code") != "23505" or '"journal_import_source_owned_idx"' not in message:
    return None
  key = _SIE_SOURCE_VOUCHER_KEY.search(error.get("details") or "")
  return SIESourceVoucherTakenError(message, f"{key.group(1).strip()}{key.group(2)}" if key else None)


class CannotReverseCollectedPaymentError(_BookkeepingError):
  """A payment the collections provider collected (invoice_payments.source 'collections') is corrected only through the
  collections rebook, never a generic storno: the payment row cannot be removed (block_delete_collected_payment), so a
  storno would reopen the receivable in the ledger while the invoice stays paid."""

  code = CANNOT_REVERSE_COLLECTED_PAYMENT
  FIELDS: ClassVar[tuple[str, ...]] = ()

  def __init__(self) -> None:
    self._init("A payment collected by the collections provider cannot be reversed through the generic storno")


class MigratedDeductionHeldByRequestError(_BookkeepingError):
  """The reclassification voucher of a migrated invoice's household deduction would be reversed while a begäran made
  here holds that invoice: the begäran must be cancelled first."""

  code = MIGRATED_DEDUCTION_HELD_BY_REQUEST
  FIELDS: ClassVar[tuple[str, ...]] = ("invoiceId",)

  def __init__(self, invoice_id: str) -> None:
    self._init("The invoice is held by a ROT/RUT request; cancel the request before reversing", invoiceId=invoice_id)


class ReversalHookMissingError(_BookkeepingError):
  """reverse_entry refuses before anything is written when the entry's source type needs a business-state mirror on
  storno and no reversal hook for it is registered."""

  code = REVERSAL_HOOK_MISSING
  FIELDS: ClassVar[tuple[str, ...]] = ("sourceType",)

  def __init__(self, source_type: str) -> None:
    self._init(f"No reversal hook is registered for source type {source_type}; the storno was refused before anything was written", sourceType=source_type)


class SupplierInvoiceRegistrationHasPaymentsError(_BookkeepingError):
  """The registration verifikat of a supplier invoice would be reversed while the invoice has payments: they clear 2440
  against the registration, so they are undone first (lib/supplier-invoices/registration-reversal.ts)."""

  code = SI_REGISTRATION_STORNO_HAS_PAYMENTS
  FIELDS: ClassVar[tuple[str, ...]] = ("supplierInvoiceId",)

  def __init__(self, supplier_invoice_id: str) -> None:
    self._init(
      "The supplier invoice this voucher registers has payments. Undo the payments first, then reverse the voucher.",
      supplierInvoiceId=supplier_invoice_id,
    )


class IssuedInvoiceStornoError(_BookkeepingError):
  """The verifikat of a customer invoice would be reversed after the invoice was sent or paid: such an invoice is
  withdrawn with Kreditera (lib/invoices/invoice-verifikat-reversal.ts)."""

  code = INVOICE_STORNO_ISSUED
  FIELDS: ClassVar[tuple[str, ...]] = ("invoiceId",)

  def __init__(self, invoice_id: str) -> None:
    self._init("The voucher books a customer invoice that has been sent or paid. Credit the invoice instead.", invoiceId=invoice_id)


class BookedSalaryRunStornoError(_BookkeepingError):
  """A verifikat of a booked salary run would be reversed on its own: Korrigera lönekörning reverses all of the run's
  verifikat together (lib/salary/run-verifikat-reversal.ts)."""

  code = SALARY_RUN_STORNO_BOOKED
  FIELDS: ClassVar[tuple[str, ...]] = ("salaryRunId",)

  def __init__(self, salary_run_id: str) -> None:
    self._init("The voucher belongs to a booked payroll run. Correct the payroll run instead.", salaryRunId=salary_run_id)


class WithdrawnInvoiceStornoError(_BookkeepingError):
  """The verifikat of a customer invoice would be reversed after the invoice was credited or written off as a
  kundförlust: the sale is already out of the ledger (lib/invoices/invoice-verifikat-reversal.ts)."""

  code = INVOICE_STORNO_WITHDRAWN
  FIELDS: ClassVar[tuple[str, ...]] = ("invoiceId", "invoiceStatus")

  def __init__(self, invoice_id: str, invoice_status: str) -> None:
    self._init(
      "The voucher books a customer invoice that is already credited or written off. Its voucher is not reversed again.",
      invoiceId=invoice_id,
      invoiceStatus=invoice_status,
    )


class SupplierInvoiceRegistrationCreditedError(_BookkeepingError):
  """The registration verifikat of a supplier invoice would be reversed while the invoice is credited: the crediting is
  undone first (lib/supplier-invoices/registration-reversal.ts)."""

  code = SI_REGISTRATION_STORNO_CREDITED
  FIELDS: ClassVar[tuple[str, ...]] = ("supplierInvoiceId",)

  def __init__(self, supplier_invoice_id: str) -> None:
    self._init(
      "The supplier invoice this voucher registers is credited. Undo the credit first, then reverse the voucher.",
      supplierInvoiceId=supplier_invoice_id,
    )


class RegisteredExpenseClaimStornoError(_BookkeepingError):
  """The verifikat of an expense claim would be reversed while the claim stands and is not yet repaid: Ta bort on the
  claim reverses the verifikat and removes the claim together (lib/expenses/claim-verifikat-reversal.ts)."""

  code = EXPENSE_CLAIM_STORNO_REGISTERED
  FIELDS: ClassVar[tuple[str, ...]] = ("expenseClaimId",)

  def __init__(self, expense_claim_id: str) -> None:
    self._init("The voucher books an expense claim. Delete the claim instead, which reverses the voucher with it.", expenseClaimId=expense_claim_id)


class PaidExpenseClaimStornoError(_BookkeepingError):
  """The verifikat of an expense claim would be reversed after the claim was paid out or put on a payslip past draft:
  the verifikat is corrected instead (lib/expenses/claim-verifikat-reversal.ts)."""

  code = EXPENSE_CLAIM_STORNO_PAID
  FIELDS: ClassVar[tuple[str, ...]] = ("expenseClaimId",)

  def __init__(self, expense_claim_id: str) -> None:
    self._init("The voucher books an expense claim that is paid out or repaid with salary. Correct the voucher instead.", expenseClaimId=expense_claim_id)


class AssetComponentsChangedError(_BookkeepingError):
  """The K3 component split a posting was computed with no longer matches the register: recalculate the proposal."""

  code = "ASSET_COMPONENTS_CHANGED"
  FIELDS: ClassVar[tuple[str, ...]] = ()

  def __init__(self) -> None:
    self._init("Asset components changed: recalculate the proposal before posting")


# The refusals of a component replacement that leave nothing posted.
type AssetComponentRefusal = Literal[
  "ASSET_COMPONENT_NOT_FOUND", "ASSET_COMPONENT_NOT_ACTIVE", "ASSET_LAST_COMPONENT", "ASSET_COMPONENT_STATE_CHANGED", "ASSET_COMPONENT_IMPAIRED"
]
_ASSET_COMPONENT_REFUSALS: tuple[str, ...] = (
  "ASSET_COMPONENT_NOT_FOUND",
  "ASSET_COMPONENT_NOT_ACTIVE",
  "ASSET_LAST_COMPONENT",
  "ASSET_COMPONENT_STATE_CHANGED",
  "ASSET_COMPONENT_IMPAIRED",
)


class AssetComponentRefusedError(_BookkeepingError):
  """A component replacement refused (its code per instance: a known reason, else ASSET_COMPONENT_STATE_CHANGED)."""

  FIELDS: ClassVar[tuple[str, ...]] = ()

  def __init__(self, reason: str) -> None:
    code = reason if reason in _ASSET_COMPONENT_REFUSALS else "ASSET_COMPONENT_STATE_CHANGED"
    Exception.__init__(self, code)
    self.code: AssetComponentRefusal = code  # type: ignore[assignment]
    self.name = "AssetComponentRefusedError"


# Why a nedskrivning or its reversal (ÅRL 4:5, K3 27) cannot be posted.
type AssetValueAdjustmentBlock = Literal[
  "disposed",
  "period_locked",
  "before_acquisition",
  "not_at_balance_sheet_date",
  "later_depreciation_posted",
  "later_adjustment",
  "year_not_depreciated",
  "history_incomplete",
  "no_write_down",
  "nothing_to_reverse",
  "goodwill_reversal",
  "components_changed",
  "exceeds_carrying_amount",
  "exceeds_write_down",
]

VALUE_ADJUSTMENT_BLOCK_SV: dict[str, str] = {
  "disposed": "Tillgången är avyttrad och kan inte skrivas ned.",
  "period_locked": "Räkenskapsåret är låst eller stängt.",
  "before_acquisition": "Räkenskapsåret slutar före tillgångens anskaffningsdatum.",
  "not_at_balance_sheet_date": "En nedskrivning bokförs per balansdagen, räkenskapsårets sista dag.",
  "later_depreciation_posted": "Avskrivning för ett senare räkenskapsår är redan bokförd. Återför den med storno först.",
  "later_adjustment": "En senare nedskrivning eller återföring är redan bokförd. Återför den med storno först.",
  "year_not_depreciated": "Bokför årets avskrivning för tillgången först: nedskrivningen prövas mot det redovisade värdet efter avskrivning.",
  "history_incomplete": (
    "Avskrivningen för tidigare år finns inte i anläggningsregistret, så det redovisade värdet är inte känt. Bokför de "
    + "åren eller ange redan avskrivet belopp först."
  ),
  "no_write_down": "Återvinningsvärdet är inte lägre än det redovisade värdet: ingen nedskrivning behövs (K3 27.2).",
  "nothing_to_reverse": (
    "Det finns ingen nedskrivning att återföra: ingen är bokförd, eller återvinningsvärdet ryms inte över det redovisade " + "värdet (K3 27.15)."
  ),
  "goodwill_reversal": "En nedskrivning av goodwill får inte återföras (ÅRL 4 kap. 5 §).",
  "components_changed": "Komponenterna har ändrats sedan beräkningen. Räkna om och försök igen.",
  "exceeds_carrying_amount": "Nedskrivningen är större än det redovisade värdet. Räkna om och försök igen.",
  "exceeds_write_down": "Återföringen är större än nedskrivningen som återstår. Räkna om och försök igen.",
}

# The refusals commit_asset_value_adjustment raises (PT409 message) by reason.
_VALUE_ADJUSTMENT_RPC_REFUSALS: dict[str, AssetValueAdjustmentBlock] = {
  "ASSET_DISPOSED": "disposed",
  "NOT_AT_BALANCE_SHEET_DATE": "not_at_balance_sheet_date",
  "LATER_DEPRECIATION_POSTED": "later_depreciation_posted",
  "LATER_ADJUSTMENT_POSTED": "later_adjustment",
  "EXCEEDS_CARRYING_AMOUNT": "exceeds_carrying_amount",
  "EXCEEDS_WRITE_DOWN": "exceeds_write_down",
  "GOODWILL_REVERSAL_FORBIDDEN": "goodwill_reversal",
  "ASSET_COMPONENTS_CHANGED": "components_changed",
}


def value_adjustment_block_from_rpc(message: str) -> AssetValueAdjustmentBlock | None:
  """valueAdjustmentBlockFromRpc: the block a commit_asset_value_adjustment refusal names, or None."""
  return _VALUE_ADJUSTMENT_RPC_REFUSALS.get(message)


class AssetValueAdjustmentBlockedError(_BookkeepingError):
  """A nedskrivning or reversal that cannot be posted, before or by commit_asset_value_adjustment; nothing was posted.
  The message is the Swedish reason (409 ASSET_VALUE_ADJUSTMENT_BLOCKED)."""

  code = "ASSET_VALUE_ADJUSTMENT_BLOCKED"
  FIELDS: ClassVar[tuple[str, ...]] = ("reason",)

  def __init__(self, reason: AssetValueAdjustmentBlock) -> None:
    # `new Error(undefined)` for a reason outside the map: an empty message.
    self._init(VALUE_ADJUSTMENT_BLOCK_SV.get(reason, ""), reason=reason)


# Why the transition to K3 (BFNAR 2012:1 kap. 35), or a split at it, cannot proceed.
type K3TransitionBlock = Literal[
  "not_k3",
  "already_started",
  "not_started",
  "committed",
  "has_splits",
  "period_locked",
  "asset_disposed",
  "asset_not_splittable",
  "asset_acquired_under_k3",
  "later_depreciation_posted",
  "asset_impaired",
  "asset_has_components",
  "split_in_use",
  "asset_changed",
]

K3_TRANSITION_BLOCK_SV: dict[str, str] = {
  "not_k3": "Räkenskapsåret upprättas inte enligt K3. Välj K3 för året först.",
  "already_started": "Övergången till K3 är redan påbörjad. Kapitel 35 tillämpas en gång (K3 punkt 35.1).",
  "not_started": "Påbörja övergången till K3 först.",
  "committed": "Övergången till K3 är redan bokförd. Återför övergångsverifikationen med storno för att ändra den.",
  "has_splits": "Ångra komponentuppdelningarna som gjorts vid övergången först.",
  "period_locked": "Räkenskapsåret är låst eller stängt.",
  "asset_disposed": "Tillgången är avyttrad.",
  "asset_not_splittable": "Bara materiella anläggningstillgångar delas upp på komponenter (K3 punkt 17.4), och mark skrivs aldrig av.",
  "asset_acquired_under_k3": "Tillgången är anskaffad under ett K3-år: dela upp den på komponenter i anläggningsregistret i stället.",
  "later_depreciation_posted": "Avskrivning är redan bokförd för tillgången från övergångsdagen. Återför den med storno först.",
  "asset_impaired": "Tillgången har en nedskrivning. Återför den innan tillgången delas upp på komponenter.",
  "asset_has_components": "Tillgången är redan uppdelad på komponenter.",
  "split_in_use": "Uppdelningen kan inte ändras längre: en komponent har avskrivits, bytts ut eller tillkommit efter övergången.",
  "asset_changed": "Tillgången har ändrats sedan beräkningen. Räkna om och försök igen.",
}

# The refusals the K3 transition RPCs raise (PT409 message) by reason.
_K3_TRANSITION_RPC_REFUSALS: dict[str, K3TransitionBlock] = {
  "K3_TRANSITION_NOT_STARTED": "not_started",
  "K3_TRANSITION_NOT_K3": "not_k3",
  "K3_TRANSITION_COMMITTED": "committed",
  "K3_TRANSITION_HAS_SPLITS": "has_splits",
  "ASSET_DISPOSED": "asset_disposed",
  "ASSET_NOT_SPLITTABLE": "asset_not_splittable",
  "ASSET_ACQUIRED_UNDER_K3": "asset_acquired_under_k3",
  "LATER_DEPRECIATION_POSTED": "later_depreciation_posted",
  "ASSET_IMPAIRED": "asset_impaired",
  "ASSET_HAS_COMPONENTS": "asset_has_components",
  "TRANSITION_SPLIT_IN_USE": "split_in_use",
  "ASSET_COMPONENTS_CHANGED": "asset_changed",
}


def k3_transition_block_from_rpc(message: str) -> K3TransitionBlock | None:
  """k3TransitionBlockFromRpc: the block a K3 transition RPC refusal names, or None."""
  return _K3_TRANSITION_RPC_REFUSALS.get(message)


class K3TransitionBlockedError(_BookkeepingError):
  """The transition to K3, or a component split at it, refused before or by its RPC; nothing was written. The message is
  the Swedish reason (409 K3_TRANSITION_BLOCKED)."""

  code = "K3_TRANSITION_BLOCKED"
  FIELDS: ClassVar[tuple[str, ...]] = ("reason",)

  def __init__(self, reason: K3TransitionBlock) -> None:
    self._init(K3_TRANSITION_BLOCK_SV.get(reason, ""), reason=reason)


class K3TransitionInvalidError(_BookkeepingError):
  """Transition input that cannot be booked, with the Swedish rule (400 INVALID_K3_TRANSITION)."""

  code = "INVALID_K3_TRANSITION"
  FIELDS: ClassVar[tuple[str, ...]] = ()

  def __init__(self, message: str) -> None:
    self._init(message)


class DeferredTaxAlreadyPostedError(_BookkeepingError):
  """The year's deferred tax is already posted (commit_deferred_tax): a new calculation needs the earlier voucher
  reversed first (409)."""

  code = "DEFERRED_TAX_ALREADY_POSTED"
  FIELDS: ClassVar[tuple[str, ...]] = ()

  def __init__(self) -> None:
    self._init("DEFERRED_TAX_ALREADY_POSTED")


type ContractRevenueRefusal = Literal["not_k3", "stale", "later_year"]

_CONTRACT_REVENUE_REFUSALS: dict[str, str] = {
  "not_k3": "CONTRACT_REVENUE_NOT_K3",
  "stale": "CONTRACT_REVENUE_STALE",
  "later_year": "CONTRACT_REVENUE_LATER_YEAR_BOOKED",
}


def contract_revenue_refusal_from_rpc(message: str) -> ContractRevenueRefusal | None:
  """contractRevenueRefusalFromRpc: the refusal commit_contract_revenue raised (PT409 with this message), or None."""
  for reason, raised in _CONTRACT_REVENUE_REFUSALS.items():
    if raised == message:
      return reason  # type: ignore[return-value]
  return None


class ContractRevenueRefusedError(_BookkeepingError):
  """commit_contract_revenue refused the pågående-arbeten adjustment (409): the year is not reported under K3, the
  register changed since the adjustment was computed, or a later year's booking stands on this year's balance. Nothing
  was posted."""

  code = "CONTRACT_REVENUE_REFUSED"
  FIELDS: ClassVar[tuple[str, ...]] = ("reason",)

  def __init__(self, reason: ContractRevenueRefusal) -> None:
    self._init(_CONTRACT_REVENUE_REFUSALS.get(reason, ""), reason=reason)


class AccruedCostPeriodInvalidError(_BookkeepingError):
  """A supplier invoice line books an upplupen kostnad (29xx) for a period that does not end before the invoice month:
  the line has to be split instead."""

  code = SI_ACCRUED_COST_PERIOD_INVALID
  FIELDS: ClassVar[tuple[str, ...]] = ("periodStart", "periodEnd", "invoiceDate")

  def __init__(self, period_start: str, period_end: str, invoice_date: str) -> None:
    self._init(
      (
        f"An accrued cost (29xx) must cover months before the invoice month: the period {_js(period_start)} to {_js(period_end)} reaches the "
        + f"month of the invoice dated {_js(invoice_date)}. Split the line."
      ),
      periodStart=period_start,
      periodEnd=period_end,
      invoiceDate=invoice_date,
    )


# Why a month-end date cannot take an upplupen kostnad (checkPeriodLock's reasons).
type AccruedCostBlockReason = Literal["company_lock_date_covers", "period_locked_at_set", "period_is_closed", "no_fiscal_period", "lookup_failed"]


class AccruedCostBlockedDate(TypedDict):
  date: str
  reason: AccruedCostBlockReason


def _blocked_dates(blocked: list[AccruedCostBlockedDate]) -> str:
  return ", ".join(f"{_js(b['date'])} ({_js(b['reason'])})" for b in blocked)


class AccruedCostPeriodLockedError(_BookkeepingError):
  """An upplupen kostnad (29xx) would book on a month-end that cannot take an entry: the whole registration is refused
  and nothing is written."""

  code = SI_ACCRUED_COST_PERIOD_LOCKED
  FIELDS: ClassVar[tuple[str, ...]] = ("blocked",)

  def __init__(self, blocked: list[AccruedCostBlockedDate]) -> None:
    self._init(f"An accrued cost (29xx) would post on {_blocked_dates(blocked)}, which cannot take entries. Nothing was booked.", blocked=blocked)


class AccruedIncomePeriodInvalidError(_BookkeepingError):
  """A customer invoice line books an upplupen intäkt (17xx) for a period that does not end before the invoice month
  (#62): the line has to be split instead."""

  code = INVOICE_ACCRUED_INCOME_PERIOD_INVALID
  FIELDS: ClassVar[tuple[str, ...]] = ("periodStart", "periodEnd", "invoiceDate")

  def __init__(self, period_start: str, period_end: str, invoice_date: str) -> None:
    self._init(
      (
        f"Accrued income (17xx) must cover months before the invoice month: the period {_js(period_start)} to {_js(period_end)} reaches the "
        + f"month of the invoice dated {_js(invoice_date)}. Split the line."
      ),
      periodStart=period_start,
      periodEnd=period_end,
      invoiceDate=invoice_date,
    )


class AccruedIncomePeriodLockedError(_BookkeepingError):
  """An upplupen intäkt (17xx) would book on a month-end that cannot take an entry: nothing is written."""

  code = INVOICE_ACCRUED_INCOME_PERIOD_LOCKED
  FIELDS: ClassVar[tuple[str, ...]] = ("blocked",)

  def __init__(self, blocked: list[AccruedCostBlockedDate]) -> None:
    self._init(f"Accrued income (17xx) would post on {_blocked_dates(blocked)}, which cannot take entries. Nothing was booked.", blocked=blocked)


class DeferralPeriodPastError(_BookkeepingError):
  """A line defers (förutbetald: a cost on 17xx, revenue on 29xx) a period that ends before the invoice month
  (accounted#113): the line needs the upplupen account instead (suggestedAccount). Its code is set per instance, by
  direction."""

  CODES: ClassVar[dict[str, str]] = {"expense": SI_PREPAID_COST_PERIOD_PAST, "revenue": INVOICE_DEFERRED_INCOME_PERIOD_PAST}
  FIELDS: ClassVar[tuple[str, ...]] = ("direction", "periodStart", "periodEnd", "invoiceDate", "balanceAccount", "suggestedAccount")

  def __init__(
    self,
    direction: Literal["expense", "revenue"],
    period_start: str,
    period_end: str,
    invoice_date: str,
    balance_account: str | None,
    suggested_account: str,
  ) -> None:
    Exception.__init__(
      self,
      f"The period {_js(period_start)} to {_js(period_end)} ends before the month of the invoice dated {_js(invoice_date)}, so it cannot be deferred on "
      + f"{_js(balance_account if balance_account is not None else 'the default account')}: book it as "
      + f"{'an accrued cost' if direction == 'expense' else 'accrued income'} on {_js(suggested_account)}.",
    )
    self.direction = direction
    self.periodStart = period_start
    self.periodEnd = period_end
    self.invoiceDate = invoice_date
    self.balanceAccount = balance_account
    self.suggestedAccount = suggested_account
    self.code = self.CODES["expense"] if direction == "expense" else self.CODES["revenue"]
    self.name = "DeferralPeriodPastError"


def deferral_period_past_details(err: DeferralPeriodPastError) -> dict[str, Any]:
  """deferralPeriodPastDetails: the details a DeferralPeriodPastError answers with, in every envelope."""
  return {
    "periodStart": err.periodStart,
    "periodEnd": err.periodEnd,
    "invoiceDate": err.invoiceDate,
    "balanceAccount": err.balanceAccount,
    "suggestedAccount": err.suggestedAccount,
  }


class CutoffCarryReversalDateError(_BookkeepingError):
  """A kontantmetod year-end carry (årsomföring, #3440) may only be stornoed on its own date (the database refuses the
  same thing, kontantmetod_carry_on_reversal); this is the readable refusal before any write."""

  code = CUTOFF_CARRY_REVERSAL_DATE
  FIELDS: ClassVar[tuple[str, ...]] = ("carryDate", "reversalDate")

  def __init__(self, carry_date: str, reversal_date: str) -> None:
    self._init(
      f"A kontantmetod year-end carry dated {carry_date} can only be reversed on that date, not {reversal_date}",
      carryDate=carry_date,
      reversalDate=reversal_date,
    )


class KontantmetodCarryHasSettlementsError(_BookkeepingError):
  """A kontantmetod year-end carry whose invoice has been paid or credited since cannot be stornoed."""

  code = KONTANTMETOD_CARRY_HAS_SETTLEMENTS
  FIELDS: ClassVar[tuple[str, ...]] = ("invoiceId",)

  def __init__(self, invoice_id: str) -> None:
    self._init("The carried invoice has payments or a booked credit note: undo them before reversing the carry", invoiceId=invoice_id)


class CutoffCarryCorrectionRefusedError(_BookkeepingError):
  """A kontantmetod year-end carry is never corrected in place: it is stornoed on its own date and the cut-off is run
  again, which rebuilds it from the invoice."""

  code = CUTOFF_CARRY_CORRECTION_REFUSED
  FIELDS: ClassVar[tuple[str, ...]] = ()

  def __init__(self) -> None:
    self._init("A kontantmetod year-end carry cannot be corrected: reverse it on its own date and run the cut-off again")


class OpeningBalanceCorrectionOwnFlowError(_BookkeepingError):
  """A rättelse of the verifikat the year's opening balance pointer names, while Korrigera ingående balanser can correct
  it (lib/core/bookkeeping/own-correction-flow.ts)."""

  code = OPENING_BALANCE_CORRECTION_OWN_FLOW
  FIELDS: ClassVar[tuple[str, ...]] = ("fiscalPeriodId",)

  def __init__(self, fiscal_period_id: str) -> None:
    self._init("The voucher is the year's opening balance: correct it with Correct opening balances", fiscalPeriodId=fiscal_period_id)


class SalaryRunCorrectionOwnFlowError(_BookkeepingError):
  """A rättelse of a verifikat a booked salary run names, while Korrigera lönekörning can correct the run."""

  code = SALARY_RUN_CORRECTION_OWN_FLOW
  FIELDS: ClassVar[tuple[str, ...]] = ("salaryRunId",)

  def __init__(self, salary_run_id: str) -> None:
    self._init("The voucher belongs to a booked payroll run: correct it with Correct payroll run", salaryRunId=salary_run_id)


class DepreciationCorrectionOwnFlowError(_BookkeepingError):
  """A rättelse of a planenlig avskrivning the asset register names, while its year is open: a storno releases the row
  and the register books the year again."""

  code = DEPRECIATION_CORRECTION_OWN_FLOW
  FIELDS: ClassVar[tuple[str, ...]] = ("assetId",)

  def __init__(self, asset_id: str) -> None:
    self._init("The voucher is a depreciation from the fixed asset register: reverse it and book the depreciation again", assetId=asset_id)


class ImportVatWithoutBaseError(_BookkeepingError):
  """A rättelse that would leave importmoms (rutor 60-62) with no beskattningsunderlag in ruta 50 (#94). The message is
  the Swedish sentence naming the accounts and what to change."""

  code = IMPORT_VAT_WITHOUT_BASE
  FIELDS: ClassVar[tuple[str, ...]] = ("importVatAccounts",)

  def __init__(self, import_vat_accounts: list[str], message_sv: str) -> None:
    self._init(message_sv, importVatAccounts=import_vat_accounts)


class CorrectionBankAccountChangedError(_BookkeepingError):
  """A storno + rättelse that moves the bank leg of a bank row the original anchors to another bank account
  (lib/core/bookkeeping/correction-bank-leg.ts). The message is the Swedish sentence naming both accounts."""

  code = CORRECTION_BANK_ACCOUNT_CHANGED
  FIELDS: ClassVar[tuple[str, ...]] = ("bankAccount", "movedTo")

  def __init__(self, bank_account: str, moved_to: list[str], message_sv: str) -> None:
    self._init(message_sv, bankAccount=bank_account, movedTo=moved_to)


class TransactionMissingSekValueError(_BookkeepingError):
  """A foreign-currency bank transaction has neither amount_sek nor an exchange_rate, so its SEK value is unknown:
  booking refuses (journal lines are always kronor, BFL 4 kap 6 §); the next step is refresh-exchange-rate."""

  code = TX_MISSING_SEK_VALUE
  FIELDS: ClassVar[tuple[str, ...]] = ("transactionId", "currency", "date")

  def __init__(self, transaction_id: str, currency: str, date: str) -> None:
    self._init(
      f"Transaction {_js(transaction_id)} is in {_js(currency)} but has neither amount_sek nor exchange_rate; it cannot be booked until its SEK value is known",
      transactionId=transaction_id,
      currency=currency,
      date=date,
    )


class TransactionLinesNotBalancedError(_BookkeepingError):
  """The lines a kontering builds for a bank row do not balance, so the booking is refused where the lines are built,
  before any draft. `fromLinePattern`: the lines came from a learned line pattern, not a single pair."""

  code = TX_LINES_NOT_BALANCED
  FIELDS: ClassVar[tuple[str, ...]] = ("transactionId", "totalDebit", "totalCredit", "fromLinePattern")

  def __init__(self, transaction_id: str, total_debit: Any, total_credit: Any, from_line_pattern: bool) -> None:
    self._init(
      f"The booking built for transaction {_js(transaction_id)} does not balance: debits ({_js(total_debit)}) != credits ({_js(total_credit)})",
      transactionId=transaction_id,
      totalDebit=total_debit,
      totalCredit=total_credit,
      fromLinePattern=from_line_pattern,
    )


class UnattendedCommitLimitExceededError(_BookkeepingError):
  code = UNATTENDED_COMMIT_LIMIT_EXCEEDED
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
  code = ACCRUAL_DRAFT_POSTED_BY_SCHEDULE
  FIELDS: ClassVar[tuple[str, ...]] = ("journalEntryId",)

  def __init__(self, journal_entry_id: str | None = None) -> None:
    self._init("A periodisering verifikat is posted by its schedule, together with the month it books", journalEntryId=journal_entry_id)


class BookingReviewRequiredError(_BookkeepingError):
  code = BOOKING_REVIEW_REQUIRED
  FIELDS: ClassVar[tuple[str, ...]] = ("journalEntryId",)

  def __init__(self, journal_entry_id: str | None = None) -> None:
    self._init("A booking review rule matches this booking, so a person books it from its review", journalEntryId=journal_entry_id)


class BookingReviewLimitError(_BookkeepingError):
  code = BOOKING_REVIEW_LIMIT
  FIELDS: ClassVar[tuple[str, ...]] = ("amountSek", "limitSek")

  def __init__(self, amount_sek: Any, limit_sek: Any) -> None:
    self._init(
      "Booking review limit: the reviewer has no booking_review limit, and the company has set them"
      if limit_sek is None
      else f"Booking review limit: {_js(amount_sek)} SEK is above the reviewer's limit of {_js(limit_sek)} SEK",
      amountSek=amount_sek,
      limitSek=limit_sek,
    )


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
    | SupplierInvoiceRegistrationHasPaymentsError
    | IssuedInvoiceStornoError
    | BookedSalaryRunStornoError
    | WithdrawnInvoiceStornoError
    | SupplierInvoiceRegistrationCreditedError
    | RegisteredExpenseClaimStornoError
    | PaidExpenseClaimStornoError
    | CurrencyRevaluationAlreadyExistsError
    | InvalidMappingResultError
    | TransactionMissingSekValueError
    | TransactionLinesNotBalancedError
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
    | AccruedCostPeriodInvalidError
    | AccruedCostPeriodLockedError
    | AccruedIncomePeriodInvalidError
    | AccruedIncomePeriodLockedError
    | DeferralPeriodPastError
    | CutoffCarryReversalDateError
    | KontantmetodCarryHasSettlementsError
    | CutoffCarryCorrectionRefusedError
    | OpeningBalanceCorrectionOwnFlowError
    | SalaryRunCorrectionOwnFlowError
    | DepreciationCorrectionOwnFlowError
    | ImportVatWithoutBaseError
    | CorrectionBankAccountChangedError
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


# A details entry: a field read off the error under its own name, a (key, field) pair for a details key the TS names
# differently, or a function of the error.
type _Details = tuple[str | tuple[str, str], ...] | Callable[[Any], dict[str, Any]] | None


def _error_response_table() -> list[tuple[tuple[type[BaseException], ...], int, _Details]]:
  """bookkeepingErrorResponse's branches in order, BookkeepingDatabaseError aside: the classes, the HTTP status and what
  `details` carries (None: no details)."""
  from api.dimensions.service import DimensionValidationError, MandatoryDimensionMissingError

  return [
    ((JournalEntryNotBalancedError,), 400, ("totalDebit", "totalCredit", "kind")),
    ((JournalLineNegativeAmountError,), 400, ("accountNumber", "debitAmount", "creditAmount")),
    ((JournalLineBothSidesNonZeroError,), 400, ("accountNumber", "debitAmount", "creditAmount")),
    ((FiscalPeriodNotFoundError,), 404, None),
    ((EntryDateOutsideFiscalPeriodError,), 400, ("entryDate", "periodName", "periodStart", "periodEnd")),
    ((JournalEntryNotFoundError,), 404, None),
    ((CannotReverseNonPostedError,), 400, ("currentStatus",)),
    ((CannotReverseStornoError,), 400, ("sourceType",)),
    ((CannotCorrectNonPostedError,), 400, ("currentStatus",)),
    ((CannotEditNonDraftError,), 409, ("currentStatus",)),
    ((CannotCancelNonDraftError,), 409, ("currentStatus",)),
    ((EntryAlreadyReversedError,), 409, None),
    ((MigratedDeductionHeldByRequestError,), 409, ("invoiceId",)),
    ((ReversalHookMissingError,), 500, ("sourceType",)),
    ((SupplierInvoiceRegistrationHasPaymentsError,), 409, ("supplierInvoiceId",)),
    ((IssuedInvoiceStornoError,), 409, ("invoiceId",)),
    ((BookedSalaryRunStornoError,), 409, ("salaryRunId",)),
    ((WithdrawnInvoiceStornoError,), 409, ("invoiceId", "invoiceStatus")),
    ((SupplierInvoiceRegistrationCreditedError,), 409, ("supplierInvoiceId",)),
    ((RegisteredExpenseClaimStornoError, PaidExpenseClaimStornoError), 409, ("expenseClaimId",)),
    ((CurrencyRevaluationAlreadyExistsError,), 409, None),
    ((InvalidMappingResultError,), 400, ("debitAccount", "creditAccount")),
    ((TransactionMissingSekValueError,), 400, ("transactionId", "currency", "date")),
    ((TransactionLinesNotBalancedError,), 400, ("transactionId", "totalDebit", "totalCredit", "fromLinePattern")),
    ((MeaninglessCorrectionError,), 400, ("reason",)),
    ((CorrectionChainTooDeepError,), 409, ("depth", "chainRootVoucher")),
    ((NoOpenPeriodForDateError,), 400, ("date",)),
    ((TargetPeriodClosedError,), 409, ("date",)),
    ((TargetPeriodLockedError,), 409, ("date", "lockDate")),
    ((CutoffCarryReversalDateError,), 409, ("carryDate", "reversalDate")),
    ((KontantmetodCarryHasSettlementsError,), 409, ("invoiceId",)),
    ((CutoffCarryCorrectionRefusedError,), 409, None),
    ((OpeningBalanceCorrectionOwnFlowError,), 409, ("fiscalPeriodId",)),
    ((SalaryRunCorrectionOwnFlowError,), 409, ("salaryRunId",)),
    ((DepreciationCorrectionOwnFlowError,), 409, ("assetId",)),
    ((ImportVatWithoutBaseError,), 400, (("import_vat_accounts", "importVatAccounts"),)),
    ((CorrectionBankAccountChangedError,), 409, (("bank_account", "bankAccount"), ("moved_to", "movedTo"))),
    ((DimensionValidationError,), 400, ("issues",)),
    ((MandatoryDimensionMissingError,), 400, ("violations",)),
    ((AccruedCostPeriodInvalidError, AccruedIncomePeriodInvalidError), 400, ("periodStart", "periodEnd", "invoiceDate")),
    ((DeferralPeriodPastError,), 400, deferral_period_past_details),
    ((AccruedCostPeriodLockedError, AccruedIncomePeriodLockedError), 400, ("blocked",)),
  ]


def _details(err: Any, details: _Details) -> dict[str, Any]:
  if callable(details):
    return details(err)
  out: dict[str, Any] = {}
  for entry in details or ():
    key, field = entry if isinstance(entry, tuple) else (entry, entry)
    out[key] = getattr(err, field, UNDEFINED)
  return out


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
  for concurrent/duplicate conflicts, 500 for BOOKKEEPING_DATABASE_ERROR, 400 for a lock refusal and otherwise."""
  from fastapi.responses import JSONResponse

  if isinstance(err, AccountsNotInChartError):
    return accounts_not_in_chart_response(err)
  if isinstance(err, BookkeepingDatabaseError):
    # A refusal the database raised on purpose answers with its code's registry status: 409 for a conflict or the
    # bank-booking guard, 400 for a lock (PERIOD_LOCKED, as the doors that check the lock first answer).
    entry = get_error_entry(err.code)
    return JSONResponse(
      {"error": {"code": err.code, "message": str(err), "details": {"operation": err.operation}}},
      status_code=500 if err.code == BOOKKEEPING_DATABASE_ERROR else (entry.http_status if entry is not None else 409),
    )
  for classes, status, details in _error_response_table():
    if isinstance(err, classes):
      body: dict[str, Any] = {"code": getattr(err, "code", None), "message": str(err)}
      if details is not None:
        body["details"] = _json_value(_details(err, details))
      return JSONResponse({"error": body}, status_code=status)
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
