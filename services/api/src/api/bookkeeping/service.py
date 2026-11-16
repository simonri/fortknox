"""Bookkeeping services. Stubs for the parts other modules need before bookkeeping is ported (PLAN 4.10)."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Annotated, Any, ClassVar, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.common.zod import OMIT, ZNumber, ZodModel, ZString, gte, lte, min_len, regex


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


def count_calendar_months(period_start: str, period_end: str) -> int:
  """Calendar months a period touches, both ends inclusive."""
  raise PortStub("src/lib/bookkeeping/accruals/compute.ts:countCalendarMonths")


def get_revenue_account(vat_treatment: str, entity_type: str = "enskild_firma", goods_delivery_country: str | None = None) -> str:
  """src/lib/bookkeeping/invoice-accounts.ts getRevenueAccount: the revenue account for a VAT treatment and form."""
  raise PortStub("src/lib/bookkeeping/invoice-accounts.ts:getRevenueAccount")


def get_default_account_for_category(category: str, entity_type: str) -> str:
  """src/lib/bookkeeping/category-mapping.ts getDefaultAccountForCategory: a transaction category's default account."""
  raise PortStub("src/lib/bookkeeping/category-mapping.ts:getDefaultAccountForCategory")


def parse_date_parts(date_str: str) -> tuple[int, int, int]:
  """src/lib/bookkeeping/validate-period-duration.ts parseDateParts: (year, month, day) of a YYYY-MM-DD string."""
  raise PortStub("src/lib/bookkeeping/validate-period-duration.ts:parseDateParts")


def validate_period_duration(start: str, end: str, *, is_first_period: bool = False) -> str | None:
  """src/lib/bookkeeping/validate-period-duration.ts validatePeriodDuration: None for a valid fiscal period (BFL 3
  kap.), else the English sentence naming the broken rule (end not after start, start not the 1st outside the first
  period, end not a month end, more than 18 months)."""
  raise PortStub("src/lib/bookkeeping/validate-period-duration.ts:validatePeriodDuration")


def standard_voucher_series_map() -> dict[str, str]:
  """STANDARD_VOUCHER_SERIES_MAP: the preset voucher series per journal_entries.source_type."""
  raise PortStub("src/lib/bookkeeping/voucher-series-resolver.ts:STANDARD_VOUCHER_SERIES_MAP")


# ── Typed bookkeeping errors (lib/bookkeeping/errors.ts) ─────────────────────────────────────────────────────
#
# Stub classes with the original constructors, for the error dispatch in api.common.errors and
# api.common.error_messages (platform.api.04), which checks isinstance against them. Constructing one raises PortStub
# until bookkeeping ports them. The contract the dispatch reads, which the port must keep:
#   - `code`: the class's code (BookkeepingDatabaseError: conflict_code(cause) for a PT409, else
#     BOOKKEEPING_DATABASE_ERROR), and `name`, set as in the TS.
#   - The public fields as INSTANCE attributes named as in the TS (camelCase): accountNumbers, totalDebit,
#     totalCredit, kind, accountNumber, debitAmount, creditAmount, entryDate, periodName, periodStart, periodEnd,
#     currentStatus, sourceType, debitAccount, creditAccount, reason, depth, chainRootVoucher, date, lockDate,
#     operation, cause, pgCode. getErrorMessage spreads `{...err}` (own_props) into details and reads those keys.
#     `FIELDS` lists them per class in the TS order of Object.keys (without code and name).
#   Ruling 1 (RULINGS 2026-11-15) pin: tests/parity/platform/test_parity_stub_error_classes.py checks code, FIELDS,
#   the constructor parameters and is_bookkeeping_error membership against Node (stub_error_classes.expected.json.gz).


def _bookkeeping_error_stub(name: str) -> PortStub:
  return PortStub(f"src/lib/bookkeeping/errors.ts:{name}")


class AccountsNotInChartError(Exception):
  code = "ACCOUNTS_NOT_IN_CHART"
  FIELDS: ClassVar[tuple[str, ...]] = ("accountNumbers",)

  def __init__(self, account_numbers: list[str]) -> None:
    raise _bookkeeping_error_stub("AccountsNotInChartError")


class JournalEntryNotBalancedError(Exception):
  code = "JOURNAL_ENTRY_NOT_BALANCED"
  FIELDS: ClassVar[tuple[str, ...]] = ("totalDebit", "totalCredit", "kind")

  def __init__(self, total_debit: Any, total_credit: Any, kind: Literal["draft", "correction"] = "draft") -> None:
    raise _bookkeeping_error_stub("JournalEntryNotBalancedError")


class JournalLineNegativeAmountError(Exception):
  code = "JOURNAL_LINE_NEGATIVE_AMOUNT"
  FIELDS: ClassVar[tuple[str, ...]] = ("accountNumber", "debitAmount", "creditAmount")

  def __init__(self, account_number: str, debit_amount: Any, credit_amount: Any) -> None:
    raise _bookkeeping_error_stub("JournalLineNegativeAmountError")


class JournalLineBothSidesNonZeroError(Exception):
  code = "JOURNAL_LINE_BOTH_SIDES_NONZERO"
  FIELDS: ClassVar[tuple[str, ...]] = ("accountNumber", "debitAmount", "creditAmount")

  def __init__(self, account_number: str, debit_amount: Any, credit_amount: Any) -> None:
    raise _bookkeeping_error_stub("JournalLineBothSidesNonZeroError")


class FiscalPeriodNotFoundError(Exception):
  code = "FISCAL_PERIOD_NOT_FOUND"
  FIELDS: ClassVar[tuple[str, ...]] = ()

  def __init__(self) -> None:
    raise _bookkeeping_error_stub("FiscalPeriodNotFoundError")


class EntryDateOutsideFiscalPeriodError(Exception):
  code = "ENTRY_DATE_OUTSIDE_FISCAL_PERIOD"
  FIELDS: ClassVar[tuple[str, ...]] = ("entryDate", "periodName", "periodStart", "periodEnd")

  def __init__(self, entry_date: str, period_name: str, period_start: str, period_end: str) -> None:
    raise _bookkeeping_error_stub("EntryDateOutsideFiscalPeriodError")


class JournalEntryNotFoundError(Exception):
  code = "JOURNAL_ENTRY_NOT_FOUND"
  FIELDS: ClassVar[tuple[str, ...]] = ()

  def __init__(self) -> None:
    raise _bookkeeping_error_stub("JournalEntryNotFoundError")


class CannotReverseNonPostedError(Exception):
  code = "CANNOT_REVERSE_NON_POSTED"
  FIELDS: ClassVar[tuple[str, ...]] = ("currentStatus",)

  def __init__(self, current_status: str) -> None:
    raise _bookkeeping_error_stub("CannotReverseNonPostedError")


class CannotReverseStornoError(Exception):
  code = "CANNOT_REVERSE_STORNO"
  FIELDS: ClassVar[tuple[str, ...]] = ("sourceType",)

  def __init__(self, source_type: str) -> None:
    raise _bookkeeping_error_stub("CannotReverseStornoError")


class CannotCorrectNonPostedError(Exception):
  code = "CANNOT_CORRECT_NON_POSTED"
  FIELDS: ClassVar[tuple[str, ...]] = ("currentStatus",)

  def __init__(self, current_status: str) -> None:
    raise _bookkeeping_error_stub("CannotCorrectNonPostedError")


class CannotEditNonDraftError(Exception):
  code = "CANNOT_EDIT_NON_DRAFT"
  FIELDS: ClassVar[tuple[str, ...]] = ("currentStatus",)

  def __init__(self, current_status: str) -> None:
    raise _bookkeeping_error_stub("CannotEditNonDraftError")


class CannotCancelNonDraftError(Exception):
  code = "CANNOT_CANCEL_NON_DRAFT"
  FIELDS: ClassVar[tuple[str, ...]] = ("currentStatus",)

  def __init__(self, current_status: str) -> None:
    raise _bookkeeping_error_stub("CannotCancelNonDraftError")


class EntryAlreadyReversedError(Exception):
  code = "ENTRY_ALREADY_REVERSED"
  FIELDS: ClassVar[tuple[str, ...]] = ()

  def __init__(self) -> None:
    raise _bookkeeping_error_stub("EntryAlreadyReversedError")


class CurrencyRevaluationAlreadyExistsError(Exception):
  code = "CURRENCY_REVALUATION_ALREADY_EXISTS"
  FIELDS: ClassVar[tuple[str, ...]] = ()

  def __init__(self) -> None:
    raise _bookkeeping_error_stub("CurrencyRevaluationAlreadyExistsError")


class InvalidMappingResultError(Exception):
  code = "INVALID_MAPPING_RESULT"
  FIELDS: ClassVar[tuple[str, ...]] = ("debitAccount", "creditAccount")

  def __init__(self, debit_account: str | None, credit_account: str | None) -> None:
    raise _bookkeeping_error_stub("InvalidMappingResultError")


class MeaninglessCorrectionError(Exception):
  code = "MEANINGLESS_CORRECTION"
  FIELDS: ClassVar[tuple[str, ...]] = ("reason",)

  def __init__(self, reason: Literal["net_zero_per_account", "identical_to_original", "no_date_change"]) -> None:
    raise _bookkeeping_error_stub("MeaninglessCorrectionError")


class CorrectionChainTooDeepError(Exception):
  code = "CORRECTION_CHAIN_TOO_DEEP"
  FIELDS: ClassVar[tuple[str, ...]] = ("depth", "chainRootVoucher")

  def __init__(self, depth: int, chain_root_voucher: str | None) -> None:
    raise _bookkeeping_error_stub("CorrectionChainTooDeepError")


class NoOpenPeriodForDateError(Exception):
  code = "NO_OPEN_PERIOD_FOR_DATE"
  FIELDS: ClassVar[tuple[str, ...]] = ("date",)

  def __init__(self, date: str) -> None:
    raise _bookkeeping_error_stub("NoOpenPeriodForDateError")


class TargetPeriodClosedError(Exception):
  code = "TARGET_PERIOD_CLOSED"
  FIELDS: ClassVar[tuple[str, ...]] = ("date",)

  def __init__(self, date: str) -> None:
    raise _bookkeeping_error_stub("TargetPeriodClosedError")


class TargetPeriodLockedError(Exception):
  code = "TARGET_PERIOD_LOCKED"
  FIELDS: ClassVar[tuple[str, ...]] = ("date", "lockDate")

  def __init__(self, date: str, lock_date: str | None) -> None:
    raise _bookkeeping_error_stub("TargetPeriodLockedError")


class BookkeepingDatabaseError(Exception):
  code = "BOOKKEEPING_DATABASE_ERROR"
  FIELDS: ClassVar[tuple[str, ...]] = ("operation", "cause", "pgCode")

  def __init__(self, operation: str, cause: str | None, pg_code: str | None = None) -> None:
    raise _bookkeeping_error_stub("BookkeepingDatabaseError")


def is_bookkeeping_error(err: Any) -> bool:
  """True if `err` is any typed bookkeeping error (isBookkeepingError). Stub with its real body: an isinstance over
  the stub classes above, which nothing can construct yet, so it is False for every error until bookkeeping lands."""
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


def bookkeeping_error_response(err: Any) -> Any:
  """The legacy structured response for a typed bookkeeping error (bookkeepingErrorResponse), None for any other."""
  raise PortStub("src/lib/bookkeeping/errors.ts:bookkeepingErrorResponse")


async def commit_journal_entry(session: AsyncSession, company_id: UUID, entry_id: UUID) -> dict[str, Any]:
  """The `commit_journal_entry(p_company_id, p_entry_id)` RPC (db_objects: bookkeeping, python_service; the engine's
  commit_entry, PLAN 4.3): posts a draft with the next voucher number of its series."""
  raise PortStub("function:commit_journal_entry")


async def next_voucher_number(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID, series: str = "A") -> int:
  """The `next_voucher_number(p_company_id, p_fiscal_period_id, p_series)` RPC (db_objects: bookkeeping,
  python_service): issue the series' next number from voucher_sequences. A caller without write access to the company
  (a viewer, 20260902093000) is refused with sqlstate 42501."""
  raise PortStub("function:next_voucher_number")


async def import_sie_journal_entries(
  session: AsyncSession, company_id: UUID, user_id: UUID, fiscal_period_id: UUID, entries: list[dict[str, Any]]
) -> dict[str, Any]:
  """The `import_sie_journal_entries(p_company_id, p_user_id, p_fiscal_period_id, p_entries)` RPC (db_objects:
  bookkeeping, python_service): post a batch of imported verifikat. A caller without write access to the company (a
  viewer) is refused with sqlstate 42501."""
  raise PortStub("function:import_sie_journal_entries")


async def get_fiscal_year_reset_eligibility(session: AsyncSession, company_id: UUID, period_id: UUID, user_id: UUID | None = None) -> dict[str, Any]:
  """The `get_fiscal_year_reset_eligibility(p_company_id, p_period_id, p_user_id)` RPC and its helper
  `fiscal_year_reset_snapshot` (db_objects python_service, moved to bookkeeping with lib/core/bookkeeping/
  fiscal-year-reset.ts, DECISIONS 2026-11-15): {ok, eligible, blockers: [{code, count?, date?}], period, counts:
  {vouchers, documents_to_detach}, next_period: {id, name, has_opening_balances} | None}, or {ok: False, code:
  'FISCAL_YEAR_RESET_FORBIDDEN' | 'FISCAL_YEAR_RESET_NOT_FOUND'}. `user_id` is the acting user on the trusted
  server path (Accounted's service-role p_user_id); a signed-in caller acts as itself. Owner/admin only."""
  raise PortStub("function:get_fiscal_year_reset_eligibility")


async def reset_fiscal_year(
  session: AsyncSession, company_id: UUID, period_id: UUID, confirmed_name: str | None, user_id: UUID | None = None
) -> dict[str, Any]:
  """The `reset_fiscal_year(p_company_id, p_period_id, p_confirmed_name, p_user_id)` RPC (db_objects: bookkeeping
  after DECISIONS 2026-11-15, python_service; migrations 20260825150000, 20260904163000): delete every verifikat of
  an eligible open year (all statuses and source types), detach its documents, flip its SIE imports to undone, reset
  its voucher sequences, drop import-created dimensions nothing references, and archive each deleted verifikat as a
  RESET_SNAPSHOT audit row; all or nothing. Returns {ok: True, deleted, detached_documents, period_name} or {ok:
  False, code: 'FISCAL_YEAR_RESET_FORBIDDEN' | 'FISCAL_YEAR_RESET_NOT_FOUND' | 'FISCAL_YEAR_RESET_INELIGIBLE' (with
  blockers) | 'FISCAL_YEAR_RESET_CONFIRMATION_MISMATCH' | 'FISCAL_YEAR_RESET_LINKED_ENTRIES'}."""
  raise PortStub("function:reset_fiscal_year")


async def list_fiscal_period_entries_with_related(
  session: AsyncSession,
  company_id: UUID,
  period_id: UUID,
  *,
  include_related: bool = True,
  status: str | None = None,
  date_from: str | None = None,
  date_to: str | None = None,
  sort_date: Literal["asc", "desc"] = "desc",
  limit: int = 50,
  offset: int = 0,
  exclude_draft: bool = False,
  collapse_corrections: bool = False,
  series: str | None = None,
) -> list[tuple[dict[str, Any], int]]:
  """The `list_fiscal_period_entries_with_related(...)` RPC (db_objects: bookkeeping, python_service; migrations
  20260621130500, 20260629160000, 20260927201017): one page of the verifikat list as (entry json, total_count) rows,
  drafts excluded on request (an explicit status='draft' wins), a correction group collapsed to its live correction
  (a pure storno stays visible), the voucher-series filter applied before total_count, and same-date vouchers
  tiebroken in the date-sort direction."""
  raise PortStub("function:list_fiscal_period_entries_with_related")


async def correct_entry_lines_inline(
  session: AsyncSession,
  company_id: UUID,
  entry_id: UUID,
  strike_line_ids: list[UUID],
  new_lines: list[dict[str, Any]],
  user_id: UUID | None = None,
) -> dict[str, Any]:
  """The `correct_entry_lines_inline(p_company_id, p_entry_id, p_strike_line_ids, p_new_lines, p_user_id)` RPC
  (db_objects: bookkeeping, python_service; SECURITY DEFINER, migration 20260831150000): an inline rättelse that
  strikes lines of a posted verifikat and adds new ones with the same totals, logged to journal_entry_rattelse_log.
  Refused ('stängd eller låst') in a closed or locked period (PLAN 4.3)."""
  raise PortStub("function:correct_entry_lines_inline")


async def cancel_orphaned_entry(
  session: AsyncSession, company_id: UUID, entry_id: UUID, user_id: UUID | None = None, gap_explanation: str | None = None
) -> dict[str, Any]:
  """The `cancel_orphaned_entry(p_company_id, p_entry_id, p_user_id, p_gap_explanation)` RPC (db_objects: platform,
  python_service; SECURITY DEFINER; called by lib/bookkeeping/cancel-orphaned-entry.ts, engine.ts and
  storno-service.ts): the only path that moves a posted verifikat to cancelled (it sets the flag guard_posted_cancel
  reads). It writes journal_entries, so it is the engine's (PLAN 4.3, DECISIONS 2026-11-15)."""
  raise PortStub("function:cancel_orphaned_entry")


# ── Booking templates, counterparty matcher, entry lines, file magic, packs (stubs for tenancy.api.01) ─────────

# src/lib/packs/schema.ts PACK_CATEGORIES / PACK_ENTITY_TYPES / PACK_LINE_TYPES (stub values copied verbatim; the
# booking_template_library CHECK constraints mirror them).
type BookingTemplateCategory = Literal["eu_trade", "tax_account", "private_transfer", "salary", "representation", "year_end", "vat", "financial", "other"]
type BookingTemplateEntityType = Literal["all", "enskild_firma", "aktiebolag", "ideell_forening", "ekonomisk_forening"]
type BookingTemplateLineType = Literal["business", "vat", "settlement"]


class BookingTemplateLineSchema(ZodModel):
  """src/lib/bookkeeping/booking-template-schemas.ts BookingTemplateLineSchema (stub: copied verbatim so the tenancy
  booking-template routes validate; bookkeeping owns it)."""

  account: Annotated[ZString, regex(r"^\d{4}$")]
  label: Annotated[ZString, min_len(1)]
  side: Literal["debit", "credit"]
  type: BookingTemplateLineType
  ratio: Annotated[ZNumber, gte(0), lte(10)] = OMIT
  vat_rate: Annotated[ZNumber, gte(0), lte(1)] = OMIT


@dataclass(frozen=True, slots=True)
class CounterpartyTemplateMatch:
  """src/lib/bookkeeping/counterparty-templates.ts CounterpartyTemplateMatch."""

  template: dict[str, Any]
  match_method: Literal["exact_alias", "exact_normalized", "token_subset", "fuzzy"]
  confidence: float


async def find_counterparty_template(session: AsyncSession, company_id: UUID, transaction: dict[str, Any]) -> CounterpartyTemplateMatch | None:
  """The tiered matcher (alias / normalized / token-subset / fuzzy) over the company's active categorization
  templates for one transaction; it reads only `merchant_name or description` and `id`."""
  raise PortStub("src/lib/bookkeeping/counterparty-templates.ts:findCounterpartyTemplate")


async def fetch_entry_lines(
  session: AsyncSession,
  *,
  company_id: UUID,
  statuses: list[str],
  since: str | None = None,
  account_numbers: list[str] | None = None,
) -> list[dict[str, Any]]:
  """src/lib/bookkeeping/entry-lines.ts fetchEntryLines, as its callers use it: the lines (account_number at least)
  of the company's journal entries with a status in `statuses` and entry_date >= `since`, limited to
  `account_numbers`, paged past the row cap."""
  raise PortStub("src/lib/bookkeeping/entry-lines.ts:fetchEntryLines")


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


# The document service (src/lib/core/documents/document-service.ts, bookkeeping.api.12) and the documents bucket it
# reads and writes. Stubs (PLAN 4.10), needed by documents.api.01's routes and crons.


def validate_document_file(file: dict[str, Any]) -> str | None:
  """validateDocumentFile({size, type}): the Swedish refusal for an empty, oversized (over MAX_DOCUMENT_SIZE, 10 MB)
  or disallowed file, else None."""
  raise PortStub("src/lib/core/documents/document-service.ts:validateDocumentFile")


def validate_document_magic_bytes(header: bytes, declared_mime_type: str) -> str | None:
  """validateDocumentMagicBytes: the refusal when the leading bytes do not match the declared type, else None."""
  raise PortStub("src/lib/core/documents/document-service.ts:validateDocumentMagicBytes")


async def upload_document(session: AsyncSession, user_id: UUID, company_id: UUID, file: dict[str, Any], options: dict[str, Any]) -> dict[str, Any]:
  """uploadDocument: archive `file` ({name, buffer, type}) in the WORM bucket and insert its document_attachments row
  (options: upload_source, journal_entry_id, journal_entry_line_id, deferUploadedEvent). Returns the row; raises with
  the trigger's or the content check's message on a refusal."""
  raise PortStub("src/lib/core/documents/document-service.ts:uploadDocument")


async def create_new_version(session: AsyncSession, user_id: UUID, company_id: UUID, document_id: str, file: dict[str, Any]) -> dict[str, Any]:
  """createNewVersion: a new current version of a document (documents' create_document_version), returning its row.
  The original is looked up on `company_id` (the active company), standing in for the TS's RLS-scoped read: a
  document of another company raises 'Failed to create new version: original document not found'."""
  raise PortStub("src/lib/core/documents/document-service.ts:createNewVersion")


async def link_to_journal_entry(
  session: AsyncSession, company_id: UUID, document_id: str, journal_entry_id: str, journal_entry_line_id: str | None = None
) -> dict[str, Any]:
  """linkToJournalEntry: anchor a document to a verifikat (and line). Raises 'Journal entry not found', '... already
  linked ...' or the period lock's message."""
  raise PortStub("src/lib/core/documents/document-service.ts:linkToJournalEntry")


async def delete_document(session: AsyncSession, company_id: UUID, document_id: str) -> dict[str, Any]:
  """deleteDocument: delete a document nothing holds. `{ok: True, document}` or `{ok: False, reason, status, message,
  ...}` (DeleteDocumentResult)."""
  raise PortStub("src/lib/core/documents/document-service.ts:deleteDocument")


# What documents.api.01's inbox convert (src/lib/documents/inbox-convert.ts) calls of bookkeeping's supplier-invoice
# rules (stubs/documents.csv).


def is_slp_pension_account(account_number: str) -> bool:
  """src/lib/bookkeeping/slp-lines.ts isSlpPensionAccount: a 741x pension premium account."""
  raise PortStub("src/lib/bookkeeping/slp-lines.ts:isSlpPensionAccount")


def suggest_balance_account(kind: str, account_number: str) -> str:
  """src/lib/bookkeeping/accruals/account-suggestions.ts suggestBalanceAccount: the 17xx/29xx balance account a
  deferred line defaults to, from the cost (or revenue) account's BAS convention."""
  raise PortStub("src/lib/bookkeeping/accruals/account-suggestions.ts:suggestBalanceAccount")


def books_invoices_on_issue(settings: dict[str, Any] | None) -> bool:
  """src/lib/bookkeeping/booking-mode.ts booksInvoicesOnIssue: faktureringsmetoden without defer_invoice_booking."""
  raise PortStub("src/lib/bookkeeping/booking-mode.ts:booksInvoicesOnIssue")


def seller_vat_is_cost(vat_registered: Any, reverse_charge: bool) -> bool:
  """src/lib/bookkeeping/vat-registration.ts sellerVatIsCost: a company that is not VAT-registered books the seller's
  VAT as cost (never under reverse charge)."""
  raise PortStub("src/lib/bookkeeping/vat-registration.ts:sellerVatIsCost")


def fold_seller_vat_into_cost(lines: list[dict[str, Any]]) -> dict[str, Any]:
  """src/lib/bookkeeping/vat-registration.ts foldSellerVatIntoCost: `{lines, sellerVat}`, each line's VAT added to its
  cost at 0 %."""
  raise PortStub("src/lib/bookkeeping/vat-registration.ts:foldSellerVatIntoCost")


def seller_vat_as_cost_note(seller_vat: Any, total: Any) -> str:
  """src/lib/bookkeeping/vat-registration.ts sellerVatAsCostNote: the Swedish note shown with a folded invoice."""
  raise PortStub("src/lib/bookkeeping/vat-registration.ts:sellerVatAsCostNote")


async def create_supplier_invoice_registration_entry(
  session: AsyncSession,
  company_id: UUID,
  user_id: UUID,
  invoice: dict[str, Any],
  items: list[dict[str, Any]],
  supplier_type: str | None,
  supplier_name: str | None,
) -> dict[str, Any] | None:
  """src/lib/bookkeeping/supplier-invoice-entries.ts createSupplierInvoiceRegistrationEntry: the 2440 registration
  verifikat through the engine; None when no fiscal period covers the invoice date, raises otherwise."""
  raise PortStub("src/lib/bookkeeping/supplier-invoice-entries.ts:createSupplierInvoiceRegistrationEntry")


async def create_schedules_for_supplier_invoice(
  session: AsyncSession, company_id: UUID, user_id: UUID, invoice: dict[str, Any], items: list[dict[str, Any]], journal_entry_id: Any
) -> dict[str, Any]:
  """src/lib/bookkeeping/accruals/from-invoices.ts createSchedulesForSupplierInvoice: periodisering schedules for the
  deferred lines (`{created, failed}`)."""
  raise PortStub("src/lib/bookkeeping/accruals/from-invoices.ts:createSchedulesForSupplierInvoice")


@dataclass(frozen=True, slots=True)
class StoredObject:
  """A documents-bucket read: the bytes, or the storage error's message."""

  data: bytes | None
  error: str | None = None
  resolved_path: str | None = None


async def download_document_object(storage_path: str, company_id: str | UUID | None) -> StoredObject:
  """downloadDocumentObject: the object at the stored pointer, else at the alternate (company-scoped or legacy) key;
  the first error when every candidate fails."""
  raise PortStub("src/lib/core/documents/document-service.ts:downloadDocumentObject")


async def download_documents_bucket_object(storage_path: str) -> StoredObject:
  """`storage.from('documents').download(path)`: the object at exactly this key (no layout fallback)."""
  raise PortStub("supabase storage: documents bucket download (its S3 form is decided with document-service.ts)")


async def upload_documents_bucket_object(storage_path: str, data: bytes, content_type: str, *, upsert: bool) -> str | None:
  """`storage.from('documents').upload(path, data, { contentType, upsert })`: None, or the storage error's message."""
  raise PortStub("supabase storage: documents bucket upload (its S3 form is decided with document-service.ts)")


async def sign_documents_bucket_url(storage_path: str, expires_in_seconds: int) -> tuple[str | None, str | None]:
  """`storage.from('documents').createSignedUrl(path, ttl)`: (signed URL, None) or (None, the storage error)."""
  raise PortStub("supabase storage: documents bucket createSignedUrl (its S3 form is decided with document-service.ts)")


async def get_invoice_references_for_journal_entries(session: AsyncSession, company_id: UUID, journal_entry_ids: list[str]) -> dict[str, list[str]]:
  """src/lib/core/bookkeeping/journal-entry-references.ts getInvoiceReferencesForJournalEntries: per entry id, the
  customer invoices that reference it (invoices.journal_entry_id or an invoice_payments row)."""
  raise PortStub("src/lib/core/bookkeeping/journal-entry-references.ts:getInvoiceReferencesForJournalEntries")


async def sweep_floating_supplier_invoice_documents(session: AsyncSession, *, limit: int = 200) -> dict[str, Any]:
  """src/lib/core/documents/supplier-invoice-underlag.ts sweepFloatingSupplierInvoiceDocuments: re-anchor
  supplier-invoice documents left floating although the invoice has a posted verifikat (FloatingDocumentSweepResult).
  Cross-company: runs from the reanchor cron."""
  raise PortStub("src/lib/core/documents/supplier-invoice-underlag.ts:sweepFloatingSupplierInvoiceDocuments")


async def verifikat_without_documents(
  session: AsyncSession, company_id: UUID | None, since: date | None = None, min_amount: Decimal | int = 0, limit: int = 20, offset: int = 0
) -> dict[str, Any]:
  """The `verifikat_without_documents(p_company_id, p_since, p_min_amount, p_limit, p_offset)` RPC (db_objects: bookkeeping,
  python_service): posted entries of a needs-doc source type (agent's NEEDS_DOC_SOURCE_TYPES) with no current-version
  document_attachments row, no journal_entry_no_doc_required waiver and no supplier-invoice reference (registration
  or payment FK, or a supplier_invoice_payments row) whose retained document is anchored to an entry (BFL 5 kap 7 §
  hänvisning): `{ok, total_count, verifikat: [{journal_entry_id, source_type, ...}]}`."""
  raise PortStub("function:verifikat_without_documents")
