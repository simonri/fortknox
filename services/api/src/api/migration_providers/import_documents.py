"""The underlag sweep of a source connection: best effort, re-runnable (port of
src/extensions/general/arcim-migration/lib/import-documents.ts; its provider sources are in underlag_sources).

The migration imports the ledger via SIE and the registers via the provider API, but neither carries the receipts
attached to each verifikat. This closes that gap for Bokio, Fortnox and Visma: it resolves each file's verifikat from the
SIE-preserved provider voucher number and stores the file through the document service, linked to the journal entry.

Guarantees:
- Idempotent: a file already archived for this verifikat (same content AND same journal entry) is skipped. The pair
  matters: the same content can legitimately back several verifikat (one arrende contract, a verifikat each year). A file
  linked to a posted verifikat is räkenskapsinformation and undeletable (BFL 7 kap 2 §, WORM triggers).
- Never adds to a verifikat that already carries underlag from another path (the underlag wizard, an API client, a manual
  upload): those are skipped without a download. Only this import's own earlier files let a re-run continue.
- A file links only to the live (posted) copy of its verifikat, never to a reversed one. A ref that only reversed copies
  carry, or that several live ones carry, stays unmatched with its reason.
- A Bokio receipt links only when Bokio's entry date equals the verifikat's; a mismatch is unmatched.
- A file whose verifikat sits in a closed or locked fiscal year is reported as locked, without a download: the period-lock
  trigger would refuse the link. The exception is a verifikat an earlier run already put files on: there the content
  tells a file that is already on it (skipped) from one still missing (locked).
- Best effort: a failure on one file is counted and logged, never raised. A refusal of the connection itself is not about
  one file: it stops the sweep once (ProviderConnectionRefusedError).

A customer invoice copy (#165) is recorded as the invoice's archived copy (an `invoice_deliveries` row with channel
'import') and linked to the verifikat that booked it: the invoice's own link when the migration made one to a live
verifikat, otherwise the one Fortnox names on the invoice. When neither singles out one verifikat, or that verifikat
carries underlag from another path, the copy goes on the invoice only: a link to the wrong verifikat could never be
undone. The copy is stored unlinked, then held by its delivery, then anchored on the verifikat, so a failed delivery
leaves a deletable file that is removed again. A re-render is a new file every time, so idempotency is per invoice.

Resumable: one call works through the attachments, sorted by provider id, until `time_budget_ms` is spent, then answers
`partial` with `nextCursor` = the id of the last one it handled. An id, not an index, so a file the provider adds or
removes mid-sweep shifts nothing.

No AI extraction: every file here is linked to a posted verifikat on arrival, so the upload opts out.

Accounted ran each write as its own request. Here every handled file is committed, so a sweep that ends on a refused
connection keeps what it stored and no transaction is held open while a provider is asked.
"""

import re
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Final, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt, db_message
from api.bookkeeping.document_content import ALLOWED_DOCUMENT_TYPES, compute_sha256, detect_file_magic, is_archived_for_own_journal_entry
from api.bookkeeping.document_service import delete_document, upload_document
from api.bookkeeping.link_stamp import link_basis_columns
from api.common.bokio_uploads import BokioUploadError, record_bokio_upload
from api.common.db_error import db_error
from api.common.execution_budget import ExecutionBudgetExceeded
from api.common.js_error import error_message, js_slice, js_trim
from api.common.js_json import js_stringify, utf16_sort_key
from api.common.logger import create_logger
from api.documents import repository
from api.documents.arrivals import record_document_arrival
from api.documents.underlag_import import is_period_locked
from api.documents.voucher_ref_resolver import (
  DatedSourceVoucherRef,
  FiscalPeriodRow,
  VoucherRow,
  build_copy_indexes,
  fetch_fiscal_periods,
  fetch_source_ref_vouchers,
  is_live_copy,
  resolve_live_dated_ref,
)
from api.invoices.invoice_deliveries import record_imported_invoice_delivery
from api.migration_providers import provider_client
from api.migration_providers.customer_invoice_copy_refusals import (
  COPY_REFUSAL_RETRY_AFTER_MS,
  CopyRefusal,
  copy_refusal_causes,
  keep_copy_refusals,
  permanent_copy_refusal,
  read_copy_refusals,
)
from api.migration_providers.document_import_run import continuation_cursor
from api.migration_providers.provider_catalog import supports_underlag_import
from api.migration_providers.provider_errors import (
  BokioApiError,
  FortnoxApiError,
  ProviderCallError,
  fortnox_api_error_code,
  fortnox_error_message,
  fortnox_refusal,
)
from api.migration_providers.provider_oauth import fortnox_document_scopes_approved
from api.migration_providers.underlag_sources import (
  Attachment,
  AttachmentSource,
  BokioSource,
  CustomerInvoiceCopy,
  FortnoxDocumentScope,
  FortnoxDocumentScopesRequiredError,
  FortnoxSource,
  VismaSource,
  is_register_refused,
  provider_status,
  unreachable_from,
)
from api.migration_providers.visma_client import VismaApiError

log = create_logger("extensions/arcim-migration/import-documents")

DEFAULT_IMPORT_DOCUMENTS_TIME_BUDGET_MS: Final = 30_000
_SUPPLIER_INVOICE_INDEX_MAX_MS: Final = 60_000
"""The longest a call reads Fortnox's supplier-invoice list as its index of booking vouchers; with a sweep deadline, also
no more than half the time left to it. Every slice reads the list again, and one company's list outlasted the server's
whole slice on most tries (2026-11-22)."""
_EXISTING_ATTACHMENTS_PAGE: Final = 1000
_COPY_REFUSALS_BATCH: Final = 50

type UnmatchedReason = Literal["no_voucher_ref", "date_mismatch", "no_fiscal_year", "no_verifikat", "only_reversed", "several_posted"]
type InvoiceOnlyReason = Literal["no_voucher_ref", "no_fiscal_year", "no_verifikat", "only_reversed", "several_posted", "other_underlag", "anchor_failed"]
"""Why a customer invoice copy went on the invoice only (logged, not shown). other_underlag: the verifikat already carries
underlag from another path (crm#200). anchor_failed: the delivery holds the copy, but the verifikat link was refused."""


class ProviderConnectionRefusedError(Exception):
  """The provider refused the connection, not one file: a token a fresh refresh could not revive (PROVIDER_AUTH_EXPIRED)
  or one that lacks the right (PROVIDER_RESOURCE_FORBIDDEN). Every file left would be refused the same way."""

  def __init__(self, provider: str, code: Literal["PROVIDER_AUTH_EXPIRED", "PROVIDER_RESOURCE_FORBIDDEN"], provider_status: int) -> None:
    super().__init__(f"{provider} refused the connection ({provider_status}): reconnect required")
    self.provider = provider
    self.code = code
    self.provider_status = provider_status


def provider_reconnect_code(error: Exception) -> str | None:
  """The code of an error that refused the connection itself, one a reconnect heals: the token is dead, or the files need
  a permission it lacks. None for any other."""
  if isinstance(error, ProviderConnectionRefusedError):
    return error.code
  if isinstance(error, ProviderCallError) and error.code == "PROVIDER_AUTH_EXPIRED":
    return error.code
  if isinstance(error, FortnoxDocumentScopesRequiredError) and fortnox_document_scopes_approved():
    return error.code
  return None


# ── File names ───────────────────────────────────────────────────────────────────────────────────────────────────

_EXTENSION_BY_TYPE: Final = {"application/pdf": "pdf", "image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}


def _sanitize_provider_file_name(file_name: str) -> str:
  """Remove path and control characters while retaining a readable archive name."""
  name = re.sub(r'[\x00-\x1f\x7f<>:"/\\|?*]', "_", js_trim(file_name))
  name = re.sub(r"_+", "_", name)
  return js_slice(name.lstrip("._ ").rstrip("._ "), 180) or "file"


def _file_name_for(attachment: Attachment, ref: DatedSourceVoucherRef, content_type: str | None) -> str:
  """Keep a provider filename when available, otherwise synthesize one."""
  extension = _EXTENSION_BY_TYPE.get(content_type or "", "bin")
  provider_name = js_trim(attachment.file_name or "")
  if not provider_name:
    return f"{ref['series']}{ref['number']}.{extension}"
  sanitized = _sanitize_provider_file_name(provider_name)
  if not attachment.file_name_is_base_name and re.search(r"\.[A-Za-z0-9]+\Z", sanitized):
    return sanitized
  return f"{sanitized}.{extension}"


def _normalized_content_type(content_type: str | None) -> str | None:
  return js_trim((content_type or "").split(";", 1)[0]).lower() or None


def _fiscal_year_label(period: FiscalPeriodRow) -> str:
  """ "2024" for a calendar year, "2022/2023" for a broken or extended one."""
  start_year, end_year = period["period_start"][:4], period["period_end"][:4]
  return start_year if start_year == end_year else f"{start_year}/{end_year}"


# ── The connection ───────────────────────────────────────────────────────────────────────────────────────────────


class _Connection:
  """The source connection of one call: its token, and what a refused token means."""

  def __init__(self, session: AsyncSession, company_id: str, consent_id: str, resolved: provider_client.ResolvedConsent) -> None:
    self._session, self._company_id, self._consent_id = session, company_id, consent_id
    self._resolved = resolved
    self.provider: str = resolved["consent"]["provider"]
    # The token a refresh after a 401 handed out. A 401 on that very token means the grant itself is gone, not that the
    # token aged out.
    self._token_from_refresh: str | None = None
    # Whatever stopped that refresh: a dead grant, a provider blink, a timeout. Every file left would meet the same dead
    # token.
    self._refresh_failure: Exception | None = None

  @property
  def provider_company_id(self) -> str | None:
    return self._resolved.get("providerCompanyId")

  @property
  def migration_account_key(self) -> str:
    """The account key the migration recorded its source records under: the connection's organisation number, else the
    provider's company id."""
    return re.sub(r"[^A-Za-z0-9]", "", str(self._resolved["consent"].get("org_number") or "")) or self.provider_company_id or ""

  def access_token(self) -> str:
    return self._resolved["accessToken"]

  def stops_the_sweep(self, error: Exception) -> bool:
    """Errors that end the sweep instead of counting one file as failed: a refused connection, or a refresh that failed
    (the route answers it, and the page retries a blink as a whole slice)."""
    return isinstance(error, ProviderConnectionRefusedError) or error is self._refresh_failure

  def _refusal(self, error: Exception) -> ProviderConnectionRefusedError | None:
    status = getattr(error, "status_code", None)
    own_error = {"fortnox": FortnoxApiError, "visma": VismaApiError, "bokio": BokioApiError}.get(self.provider)
    if own_error is None or not isinstance(error, own_error):
      return None
    if status == 401:
      return ProviderConnectionRefusedError(self.provider, "PROVIDER_AUTH_EXPIRED", 401)
    # Bokio tokens never expire and cannot be refreshed: a refusal is final.
    if status == 403 and self.provider == "bokio":
      return ProviderConnectionRefusedError(self.provider, "PROVIDER_RESOURCE_FORBIDDEN", 403)
    return None

  async def call[T](self, call: Callable[[], Awaitable[T]]) -> T:
    """Run a provider call; after a 401 refresh the token for real and run the call once more. Re-reading the consent alone
    handed the same dead token back, because Fortnox retires a token a moment before our clock does (B11). A 401 that a
    fresh token cannot outlive is a refused connection."""
    try:
      return await call()
    except Exception as error:
      refused = self._refusal(error)
      if refused is None:
        raise
      if self.provider == "bokio" or self._token_from_refresh == self.access_token():
        raise refused from error
    try:
      self._resolved = await provider_client.resolve_consent(self._session, self._company_id, self._consent_id, rejected_access_token=self.access_token())
    except Exception as error:
      self._refresh_failure = error
      raise
    await self._session.commit()
    self._token_from_refresh = self.access_token()
    try:
      return await call()
    except Exception as error:
      raise self._refusal(error) or error from error


# ── Reads ────────────────────────────────────────────────────────────────────────────────────────────────────────


async def _fetch_existing_attachments(session: AsyncSession, company_id: str) -> list[dict[str, Any]]:
  """Every document_attachments row of the company, in id order, for the dedup sets each slice builds. Keyset pages, each
  the next thousand ids after the last one read: a range of idx_document_attachments_company_id_id, short enough for a
  statement timeout on a cold cache."""
  rows: list[dict[str, Any]] = []
  after: str | None = None
  while True:
    fetched = await repository.fetch(
      session,
      f"""
        SELECT CAST(id AS text) AS id, sha256_hash, CAST(journal_entry_id AS text) AS journal_entry_id, upload_source
        FROM document_attachments WHERE company_id = :c {"" if after is None else "AND id > CAST(:after AS uuid)"}
        ORDER BY id ASC LIMIT {_EXISTING_ATTACHMENTS_PAGE}
      """,
      {"c": company_id, **({} if after is None else {"after": after})},
    )
    if fetched.error is not None:
      # db_error keeps the SQLSTATE: a statement timeout stays a 57014 for the continuation's retry.
      raise db_error(fetched.error, None)
    page = fetched.rows
    rows += page
    if len(page) < _EXISTING_ATTACHMENTS_PAGE:
      return rows
    # A full page that does not move past the last id would ask for the same page for ever.
    if page[-1]["id"] == after:
      raise RuntimeError("existing attachments: a full page gave no id to continue after")
    after = page[-1]["id"]


class _Books:
  """What the sweep reads of the company once: the migrated verifikat, their fiscal years and the documents on them."""

  def __init__(self, company_id: str, periods: list[FiscalPeriodRow], vouchers: list[VoucherRow], documents: list[dict[str, Any]]) -> None:
    self._periods = periods
    self._copies = build_copy_indexes(vouchers)
    self._entries = {voucher["id"]: voucher for voucher in vouchers}
    self._period_by_id = {period["id"]: period for period in periods}
    self._locked_period_ids: set[str] = set()
    # Verifikat that already carry underlag from another path. The import never adds to them: a linked file is permanent,
    # so the provider's copy of a receipt the user already attached in other bytes could never be removed again
    # (crm#200). This import's own earlier files do not count: they are upload_source 'api' with the verifikat-keyed id,
    # and a re-run must still reach the rest of a verifikat that has several provider files.
    self.with_other_underlag: set[str] = set()
    # Verifikat this import's earlier runs already put files on.
    self.with_own_underlag: set[str] = set()
    # (content, verifikat) to the document archived there. Not content alone: it may back several verifikat.
    self.archived: dict[tuple[str, str], str] = {}
    # Content an earlier run archived on a copy a re-run migration has since reversed (#51).
    self.content_on_reversed_copy: set[str] = set()
    for row in documents:
      entry_id = row["journal_entry_id"]
      if not entry_id:
        continue
      own = row["upload_source"] == "api" and is_archived_for_own_journal_entry(company_id, row)
      (self.with_own_underlag if own else self.with_other_underlag).add(entry_id)
      self.archived[(row["sha256_hash"], entry_id)] = row["id"]
      if entry_id in self._entries and not self.is_live(entry_id):
        self.content_on_reversed_copy.add(row["sha256_hash"])

  def is_live(self, entry_id: str) -> bool:
    entry = self._entries.get(entry_id)
    return entry is not None and is_live_copy(entry)

  def resolve(self, ref: DatedSourceVoucherRef) -> tuple[str | None, UnmatchedReason | None]:
    """The live verifikat of a ref, or why there is none."""
    resolution = resolve_live_dated_ref(self._copies, self._periods, ref)
    return (resolution["entryId"], None) if resolution["resolved"] else (None, resolution["reason"])

  def entry_date(self, entry_id: str) -> str:
    return self._entries[entry_id]["entry_date"][:10]

  def locked_period(self, entry_id: str) -> str | None:
    """The entry's fiscal period when it is closed or locked, the period-lock trigger's own predicate."""
    period_id = self._entries[entry_id]["fiscal_period_id"]
    return period_id if is_period_locked(self._period_by_id.get(period_id)) else None

  def report_locked(self, period_id: str) -> None:
    self._locked_period_ids.add(period_id)

  def locked_periods(self) -> list[str]:
    """The fiscal years behind `locked`, oldest first."""
    locked = [period for period in self._periods if period["id"] in self._locked_period_ids]
    return [_fiscal_year_label(period) for period in sorted(locked, key=lambda period: period["period_start"])]


# ── The sweep ────────────────────────────────────────────────────────────────────────────────────────────────────


class _Cut(Exception):
  """The hard stop cut the file in flight: the slice ends before it, and the next slice retries it with a full budget."""


@dataclass(slots=True)
class _CopyRefusals:
  """Copies Fortnox would not hand out: `known` from earlier runs, `new` from this call, `settled` for invoices that hold
  their copy by now. `kept` counts the new ones already stored."""

  known: dict[str, CopyRefusal] = field(default_factory=dict)
  new: dict[str, CopyRefusal] = field(default_factory=dict)
  settled: set[str] = field(default_factory=set)
  kept: int = 0


class _Sweep:
  def __init__(
    self,
    session: AsyncSession,
    *,
    company_id: str,
    user_id: str,
    consent_id: str,
    dry_run: bool,
    now: Callable[[], float],
    connection: _Connection,
    source: AttachmentSource,
    books: _Books,
    result: dict[str, Any],
  ) -> None:
    self.session, self.company_id, self.user_id, self.consent_id = session, company_id, user_id, consent_id
    self.dry_run, self.now = dry_run, now
    self.connection, self.source, self.books = connection, source, books
    self.provider = connection.provider
    self.result = result
    self.copies: dict[str, int] = result.get("customerInvoicePdfs") or {}
    self.unmatched_by_reason: Counter[UnmatchedReason] = Counter()
    self.invoice_only_by_reason: Counter[InvoiceOnlyReason] = Counter()
    # Scopes Fortnox refused for supplier-invoice files in this call: the rest of those files are not tried again, and the
    # refusal is reported once instead of failing the whole sweep.
    self.refused_scopes: set[FortnoxDocumentScope] = set()
    self.copies_refused = False
    self.refusals = _CopyRefusals()
    self.cut_error: Callable[[Exception], bool] = lambda _error: False

  async def run(
    self,
    attachments: list[Attachment],
    start_cursor: str | None,
    *,
    time_budget_ms: float,
    sweep_deadline: float | None,
    should_continue: Callable[[], Awaitable[bool]] | None,
  ) -> None:
    result, now = self.result, self.now
    start = next((i for i, a in enumerate(attachments) if a.id > start_cursor), len(attachments)) if start_cursor else 0
    # The listing is paid again by every slice; it must not eat the slice itself.
    started_at = now()
    # The listing ran up to the sweep deadline: the first file gets only the time to the hard stop, no sweep of its own.
    started_late = sweep_deadline is not None and started_at >= sweep_deadline

    def stop_before(index: int) -> None:
      result["partial"] = True
      result["nextCursor"] = attachments[index - 1].id if index > start else start_cursor

    for index in range(start, len(attachments)):
      if should_continue and not await should_continue():
        stop_before(index)
        break
      # Always make progress: at least one attachment per call, then stop at the budget.
      if index > start and (now() - started_at >= time_budget_ms or (sweep_deadline is not None and now() >= sweep_deadline)):
        stop_before(index)
        break
      result["scanned"] += 1
      try:
        await self._import(attachments[index], first=index == start, started_late=started_late)
      except _Cut:
        result["scanned"] -= 1
        stop_before(index)
        break
      await self._commit()

    # A source that failed for now (not refused: a timeout, a 5xx) left its files out of this listing, so the end of the
    # listing is not the end of the provider's list. The run stays open at the last handled file and the next slice lists
    # again (crm#1642). A slice that moved nothing reads as stalled to both drivers, which retry it, never as a finished
    # run.
    if not self.dry_run and not result["partial"] and any(entry["reason"] == "error" for entry in result["unreachableSources"]):
      stop_before(max(start, len(attachments)))

  async def _commit(self) -> None:
    if not self.dry_run:
      await self.session.commit()

  async def _import(self, attachment: Attachment, *, first: bool, started_late: bool) -> None:
    def cut_in_flight(error: Exception) -> None:
      """The hard stop is not a failure of the file. When this slice already moved past other files, stop before it. A file
      that a fresh slice could not finish either is counted failed and passed, so one slow file never holds the run. Not
      one whose slice began past its sweep deadline: it never had a sweep to fail in, so the slice ends out of time and
      the file stays next in line (counting it failed skipped 11 receipts on 2026-11-22)."""
      if isinstance(error, ExecutionBudgetExceeded):
        if not first:
          raise _Cut from error
        if started_late:
          raise error

    if attachment.customer_invoice:
      await self._import_customer_invoice_copy(attachment, attachment.customer_invoice, cut_in_flight)
    else:
      await self._import_file(attachment, cut_in_flight)

  # ── Files on verifikat ──

  def _unmatched(self, upload_id: str, voucher: str, date: str, reason: UnmatchedReason) -> None:
    self.result["unmatched"] += 1
    self.unmatched_by_reason[reason] += 1
    if len(self.result["unmatchedSamples"]) < 20:
      self.result["unmatchedSamples"].append({"uploadId": upload_id, "voucher": voucher, "date": date, "reason": reason})

  def _refuse_supplier_invoice_scope(self, scope: FortnoxDocumentScope, error: Exception) -> None:
    self.refused_scopes.add(scope)
    self.result["unreachableSources"].append(unreachable_from(scope, error))
    log.warn(
      "fortnox refused supplier-invoice files",
      {"scope": scope, "providerStatus": provider_status(error), "providerMessage": fortnox_error_message(error)},
    )

  async def _import_file(self, attachment: Attachment, cut_in_flight: Callable[[Exception], None]) -> None:
    result, books = self.result, self.books
    supplier_invoice = attachment.supplier_invoice_number
    if supplier_invoice is not None and "archive" in self.refused_scopes:
      return

    ref = attachment.ref
    if attachment.ref_pending:
      # The dry run spends no provider calls past the listing: it counts the file as found, and the real run resolves it.
      if self.dry_run or "supplierinvoice" in self.refused_scopes:
        return
      try:
        ref = await self.connection.call(lambda: self.source.resolve_ref(attachment))
      except Exception as error:
        cut_in_flight(error)
        if self.connection.stops_the_sweep(error):
          raise
        if fortnox_refusal(error):
          self._refuse_supplier_invoice_scope("supplierinvoice", error)
          return
        result["failed"] += 1
        log.error("failed to resolve a supplier invoice voucher", error, {"uploadId": attachment.id})  # noqa: TRY400
        return
    if ref is None:
      label = "(unresolved)" if supplier_invoice is None else f"(supplier invoice {supplier_invoice})"
      self._unmatched(attachment.id, label, "", "no_voucher_ref")
      return

    voucher = f"{ref['series']}{ref['number']}"
    entry_id, reason = books.resolve(ref)
    # A source that dates the entry itself (Bokio) must agree with the verifikat on that date: the number alone is unique
    # only within a fiscal year, and a wrong link can never be undone.
    if entry_id and not ref.get("dateTo") and books.entry_date(entry_id) != ref["date"][:10]:
      reason = "date_mismatch"
    if entry_id is None or reason is not None:
      self._unmatched(attachment.id, voucher, ref["date"], reason or "no_verifikat")
      return

    if entry_id in books.with_other_underlag:
      result["skipped"] += 1
      return
    # Checked before the download: a migration whose earlier years were closed first used to spend its whole time budget
    # downloading files the database then refused (crm#251).
    locked_period = books.locked_period(entry_id)
    if locked_period:
      # A year locked after an earlier run reached it: the files that run put there are on their verifikat (crm#1410). Only
      # such verifikat cost a download, to tell an archived file from a missing one by its hash; the dry run takes them as
      # already there.
      if entry_id in books.with_own_underlag and (self.dry_run or await self._is_archived_on_locked_verifikat(attachment, entry_id)):
        result["skipped"] += 1
        return
      result["locked"] += 1
      books.report_locked(locked_period)
      return
    if self.dry_run:
      # The target is resolved without a download: a would-link.
      result["linked"] += 1
      return

    try:
      await self.connection.call(lambda: self._archive_file(attachment, ref, entry_id))
    except Exception as error:
      cut_in_flight(error)
      if self.connection.stops_the_sweep(error):
        raise
      if fortnox_refusal(error):
        # A supplier-invoice file is an addition to the voucher files: a refused download stops those files only.
        if supplier_invoice is None:
          raise FortnoxDocumentScopesRequiredError(error) from error
        self._refuse_supplier_invoice_scope("archive", error)
        return
      result["failed"] += 1
      log.error("failed to import a receipt", error, {"uploadId": attachment.id, "voucher": voucher})  # noqa: TRY400

  async def _archive_file(self, attachment: Attachment, ref: DatedSourceVoucherRef, entry_id: str) -> None:
    content, content_type = await self.source.download(attachment)
    sha256 = compute_sha256(content)
    archived_id = self.books.archived.get((sha256, entry_id))
    if archived_id:
      await self._record_upload(attachment.id, archived_id, sha256)
      self.result["skipped"] += 1
      return

    # Trust the bytes over provider metadata: APIs occasionally declare the wrong content type, which would fail magic
    # validation. The declared type is used only when no signature is recognised; if neither yields an allowed type, store
    # without one so the upload skips magic validation rather than rejecting.
    declared = _normalized_content_type(content_type if attachment.declared_content_type is None else attachment.declared_content_type)
    effective = detect_file_magic(content) or (declared if declared in ALLOWED_DOCUMENT_TYPES else None)
    document = await upload_document(
      self.session,
      self.user_id,
      self.company_id,
      {"name": _file_name_for(attachment, ref, effective or declared), "buffer": content, "type": effective},
      {
        "upload_source": "api",
        "journal_entry_id": entry_id,
        # The old system attached this file to the verifikat migrated here.
        "linkBasis": link_basis_columns("import_carried_over", {"source_system": "provider_migration"}),
        "idempotency_key": entry_id,
        "extractionOwner": "none",
      },
    )
    self.books.archived[(sha256, entry_id)] = document["id"]
    await self._record_upload(attachment.id, document["id"], sha256)
    await self._record_arrival(document["id"], {"provider": self.provider, "provider_attachment_id": attachment.id, "journal_entry_id": entry_id})
    self.result["linked"] += 1

  async def _record_arrival(self, document_id: str, source_meta: dict[str, Any]) -> None:
    """How it came in: the provider's file, fetched by the migration. Best effort, never fails the sweep."""
    await record_document_arrival(
      self.session,
      company_id=self.company_id,
      source="migration",
      document_id=document_id,
      fetched_by={"type": "user", "user_id": self.user_id, "label": f"{self.provider}-migration"},
      source_meta=source_meta,
    )

  async def _record_upload(self, upload_id: str, document_id: str, sha256: str) -> None:
    if self.provider != "bokio":
      return
    try:
      await record_bokio_upload(self.session, UUID(self.company_id), UUID(self.consent_id), upload_id, UUID(document_id))
    except Exception as error:
      # The file is on its live verifikat already; the upload keeps naming the same content on the reversed copy
      # (record_bokio_upload keeps an upload's first document). Counting it failed would make every run after a re-run
      # report these files as missing.
      conflict = isinstance(error, BokioUploadError) and "BOKIO_UPLOAD_IDENTITY_CONFLICT" in str(error)
      if conflict and sha256 in self.books.content_on_reversed_copy:
        log.info("bokio upload keeps its document on the reversed copy", {"uploadId": upload_id, "documentId": document_id})
        return
      raise RuntimeError("BOKIO_UPLOAD_MAPPING_FAILED") from error

  async def _is_archived_on_locked_verifikat(self, attachment: Attachment, entry_id: str) -> bool:
    """Whether this file already sits on its verifikat in a locked year, by its content. A failed download answers no: the
    year refuses the link either way, so the file stays reported as locked."""
    try:
      sha256 = compute_sha256((await self.connection.call(lambda: self.source.download(attachment))).content)
      archived_id = self.books.archived.get((sha256, entry_id))
      if not archived_id:
        return False
      await self._record_upload(attachment.id, archived_id, sha256)
    except Exception as error:
      if self.connection.stops_the_sweep(error):
        raise
      log.warn("could not check a file on a locked verifikat", {"uploadId": attachment.id, "reason": error_message(error)})
      return False
    return True

  # ── Customer invoice copies ──

  def _count_copy(self, outcome: Literal["skipped", "locked", "failed"]) -> None:
    self.result[outcome] += 1
    self.copies[outcome] += 1

  def _archived_on_invoice_only(self, reason: InvoiceOnlyReason) -> None:
    self.result["linked"] += 1
    self.copies["invoiceOnly"] += 1
    self.invoice_only_by_reason[reason] += 1

  def _refuse_copies(self, error: Exception) -> None:
    """A refusal (scope or licence) of the invoice register: the rest of the copies are not tried, and it is reported
    once."""
    self.copies_refused = True
    self.result["unreachableSources"].append(unreachable_from("invoice", error, "customer_invoice_files"))
    log.warn(
      "provider refused customer invoice copies",
      {"provider": self.provider, "providerStatus": provider_status(error), "providerMessage": fortnox_error_message(error)},
    )

  async def read_copy_refusals(self, attachments: list[Attachment]) -> None:
    """The copies an earlier run was told Fortnox will not hand out. Best effort: without the memory every copy is asked."""
    if self.provider != "fortnox" or not any(a.customer_invoice and not a.customer_invoice.archived for a in attachments):
      return
    try:
      self.refusals.known = await read_copy_refusals(self.session, self.company_id, self.connection.migration_account_key, self.now())
    except Exception as error:
      log.warn("customer invoice copy refusals not read: every copy is asked", {"reason": error_message(error)})

  async def keep_new_copy_refusals(self) -> None:
    refusals = self.refusals
    if self.dry_run or len(refusals.new) == refusals.kept:
      return
    try:
      await keep_copy_refusals(
        self.session,
        company_id=self.company_id,
        user_id=self.user_id,
        account_key=self.connection.migration_account_key,
        added=refusals.new,
        settled=refusals.settled,
        now_ms=self.now(),
      )
      refusals.kept = len(refusals.new)
    except Exception as error:
      log.warn("customer invoice copy refusals not kept: the next run asks them again", {"reason": error_message(error)})

  async def _copy_failed(self, copy: CustomerInvoiceCopy, error: Exception, what: str, upload_id: str) -> None:
    """A failed copy: counted, and when Fortnox's answer is about this one invoice and final, remembered instead of logged.
    One line per call names the answers."""
    self._count_copy("failed")
    refused = permanent_copy_refusal(error, self.now())
    if refused is None:
      meta = {"uploadId": upload_id, "providerStatus": error.status_code if isinstance(error, FortnoxApiError) else None}
      log.error(what, error, {**meta, "providerCode": fortnox_api_error_code(error), "providerMessage": fortnox_error_message(error)})
      return
    self.copies["refused"] += 1
    self.refusals.new[copy.document_number] = refused
    # Kept in batches too, so a sweep that ends on a refused connection still leaves most of what it learned.
    if len(self.refusals.new) - self.refusals.kept >= _COPY_REFUSALS_BATCH:
      await self.keep_new_copy_refusals()

  async def _discard_unheld_copy(self, document_id: str) -> None:
    """Remove a copy this call stored before any delivery held it. It is unlinked, so deletable; best effort, because one
    left behind is only a stray file in the archive's unlinked documents, never on a verifikat."""
    try:
      outcome = await delete_document(self.session, self.company_id, document_id)
      reason = None if outcome["ok"] else outcome["reason"]
    except Exception as error:
      reason = error_message(error)
    if reason is not None:
      log.warn("unheld invoice copy not discarded", {"documentId": document_id, "reason": reason})

  async def _anchor_copy(self, document_id: str, entry_id: str) -> bool:
    """Link a held copy to its verifikat (NULL to the entry, which the document immutability trigger allows). False when the
    database refused: the copy then stays on the invoice only."""
    # The old system's own copy of the invoice this verifikat booked.
    basis = link_basis_columns("import_carried_over", {"source_system": "provider_migration"})
    anchored = await attempt(
      self.session,
      """
        UPDATE document_attachments SET journal_entry_id = CAST(:e AS uuid), link_basis = :basis, link_evidence = CAST(:evidence AS jsonb)
        WHERE id = CAST(:d AS uuid) AND company_id = CAST(:c AS uuid) AND journal_entry_id IS NULL RETURNING id
      """,
      {
        "e": entry_id,
        "basis": basis["link_basis"],
        "evidence": js_stringify(basis["link_evidence"]),
        "d": document_id,
        "c": self.company_id,
      },
    )
    if anchored.rows:
      return True
    reason = db_message(anchored.error) if anchored.error is not None else "no row updated"
    log.warn("invoice copy left on the invoice only: verifikat link refused", {"documentId": document_id, "journalEntryId": entry_id, "reason": reason})
    return False

  async def _import_customer_invoice_copy(self, attachment: Attachment, copy: CustomerInvoiceCopy, cut_in_flight: Callable[[Exception], None]) -> None:
    """One customer invoice's own PDF: onto the invoice as its archived copy, and onto the verifikat that booked it when
    exactly one can be named."""
    self.copies["scanned"] += 1
    try:
      await self._place_customer_invoice_copy(attachment, copy, cut_in_flight)
    except _Cut:
      self.copies["scanned"] -= 1
      raise

  async def _place_customer_invoice_copy(self, attachment: Attachment, copy: CustomerInvoiceCopy, cut_in_flight: Callable[[Exception], None]) -> None:
    # Idempotent per invoice, not per content: a new preview is a new rendering, so a re-run would otherwise add a second
    # copy that could never be removed. Decided before any provider call.
    if copy.archived:
      self._count_copy("skipped")
      if copy.document_number in self.refusals.known:
        self.refusals.settled.add(copy.document_number)
      return
    if self.copies_refused:
      return
    # Fortnox refused this very invoice lately: counted, not asked again.
    if copy.document_number in self.refusals.known:
      self._count_copy("failed")
      self.copies["refused"] += 1
      return

    # Which verifikat the copy may go on: the invoice's own link when the migration made it to a live migrated verifikat
    # (it corroborated the ref with the amount), else the one Fortnox names on the invoice. Nothing else, and no guess.
    entry_id: str | None = None
    invoice_only: InvoiceOnlyReason = "no_voucher_ref"
    if copy.journal_entry_id and self.books.is_live(copy.journal_entry_id):
      entry_id = copy.journal_entry_id
    elif self.source.resolves_refs:
      # The dry run spends no provider calls past the listing.
      if self.dry_run:
        return
      try:
        ref = await self.connection.call(lambda: self.source.resolve_ref(attachment))
      except Exception as error:
        await self._copy_error(attachment, copy, error, "failed to read a customer invoice voucher", cut_in_flight)
        return
      if ref:
        entry_id, reason = self.books.resolve(ref)
        invoice_only = reason if reason and reason != "date_mismatch" else invoice_only

    if entry_id:
      # A closed or locked year refuses the link, so the copy waits, undownloaded, until the year is reopened (a copy on the
      # invoice alone now would be skipped by every later run).
      locked_period = self.books.locked_period(entry_id)
      if locked_period:
        self._count_copy("locked")
        self.books.report_locked(locked_period)
        return
      # Never add to a verifikat that carries underlag from another path (crm#200): the copy goes on the invoice only.
      if entry_id in self.books.with_other_underlag:
        entry_id, invoice_only = None, "other_underlag"

    if self.dry_run:
      self.result["linked"] += 1
      self.copies["linked" if entry_id else "invoiceOnly"] += 1
      return
    try:
      await self._archive_copy(attachment, copy, entry_id, invoice_only)
    except Exception as error:
      await self._copy_error(attachment, copy, error, "failed to import a customer invoice copy", cut_in_flight)

  async def _copy_error(
    self, attachment: Attachment, copy: CustomerInvoiceCopy, error: Exception, what: str, cut_in_flight: Callable[[Exception], None]
  ) -> None:
    cut_in_flight(error)
    if self.connection.stops_the_sweep(error):
      raise error
    if is_register_refused(error):
      self._refuse_copies(error)
      return
    await self._copy_failed(copy, error, what, attachment.id)

  async def _archive_copy(self, attachment: Attachment, copy: CustomerInvoiceCopy, entry_id: str | None, invoice_only: InvoiceOnlyReason) -> None:
    content = (await self.connection.call(lambda: self.source.download(attachment))).content
    # Only a PDF is the invoice's copy: an error page or an empty body is not.
    if detect_file_magic(content) != "application/pdf":
      raise RuntimeError("CUSTOMER_INVOICE_PREVIEW_NOT_PDF")
    sha256 = compute_sha256(content)
    # The same bytes already on that verifikat are the copy: the delivery points at them, nothing is stored.
    document_id = self.books.archived.get((sha256, entry_id)) if entry_id else None
    stored_here = document_id is None
    if document_id is None:
      document = await upload_document(
        self.session,
        self.user_id,
        self.company_id,
        {"name": f"Faktura {copy.document_number}.pdf", "buffer": content, "type": "application/pdf"},
        {
          "upload_source": "api",
          # Unlinked until its delivery holds it. Keyed to the verifikat it is meant for, as this import keys every file,
          # so a later run knows it as its own once it is anchored there.
          **({"idempotency_key": entry_id} if entry_id else {}),
          "extractionOwner": "none",
        },
      )
      document_id = document["id"]

    try:
      delivery_id = await record_imported_invoice_delivery(
        self.session,
        company_id=self.company_id,
        user_id=self.user_id,
        invoice_id=copy.invoice_id,
        provider=self.provider,
        provider_message_id=f"invoice:{copy.document_number}:{copy.invoice_id}",
        document_id=document_id,
      )
    except Exception:
      if stored_here:
        await self._discard_unheld_copy(document_id)
      raise
    if not delivery_id:
      # Another run archived this invoice's copy in the meantime.
      if stored_here:
        await self._discard_unheld_copy(document_id)
      self._count_copy("skipped")
      return

    # Held by its delivery now (block_sent_invoice_document_deletion).
    on_entry = entry_id
    if entry_id is None:
      self._archived_on_invoice_only(invoice_only)
    elif not stored_here or await self._anchor_copy(document_id, entry_id):
      self.books.archived[(sha256, entry_id)] = document_id
      self.result["linked"] += 1
      self.copies["linked"] += 1
    else:
      on_entry = None
      self._archived_on_invoice_only("anchor_failed")
    if stored_here:
      meta = {"provider": self.provider, "provider_attachment_id": attachment.id, "invoice_id": copy.invoice_id}
      await self._record_arrival(document_id, {**meta, **({"journal_entry_id": on_entry} if on_entry else {})})

  def log_copy_refusals(self) -> None:
    """Once per call, with Fortnox's own code and sentence. No invoice is named."""
    if self.refusals.new:
      log.warn(
        "fortnox would not hand out customer invoice copies: kept, not asked again for a while",
        {
          "companyId": self.company_id,
          "refused": len(self.refusals.new),
          "retryAfterDays": COPY_REFUSAL_RETRY_AFTER_MS // 86_400_000,
          "causes": copy_refusal_causes(self.refusals.new.values()),
        },
      )


def _source_for(connection: _Connection, session: AsyncSession, company_id: str, index_budget_ms: Callable[[], float]) -> AttachmentSource:
  if connection.provider == "bokio":
    return BokioSource(connection.access_token, connection.provider_company_id)
  if connection.provider == "visma":
    return VismaSource(connection.access_token, session, company_id, connection.migration_account_key)
  return FortnoxSource(connection.access_token, session, company_id, connection.migration_account_key, index_budget_ms)


async def import_provider_documents(
  session: AsyncSession,
  *,
  company_id: str,
  user_id: str,
  consent_id: str,
  dry_run: bool = False,
  cursor: str | None = None,
  saved_run: dict[str, Any] | None = None,
  time_budget_ms: float = DEFAULT_IMPORT_DOCUMENTS_TIME_BUDGET_MS,
  sweep_deadline: float | None = None,
  should_continue: Callable[[], Awaitable[bool]] | None = None,
  now: Callable[[], float] = lambda: time.time() * 1000,
) -> dict[str, Any]:
  """One time-budgeted slice of the sweep: the ImportDocumentsResult under its TS keys.

  `dry_run` resolves and reports what would be attached without downloading or writing. `cursor` resumes after that
  provider attachment id; a continuation starts no earlier than the point `saved_run` reached. `time_budget_ms` is the
  wall clock of the sweep, counted after the listing; `sweep_deadline` also stops it at a moment on `now`'s clock,
  whichever comes first (a server continuation sweeps to its function's deadline). `should_continue` is asked between
  files."""
  started_at = now()
  resolved = await provider_client.resolve_consent(session, company_id, consent_id)
  # A refreshed token is stored before the provider is asked.
  await session.commit()
  connection = _Connection(session, company_id, consent_id, resolved)
  provider = connection.provider
  start_cursor = continuation_cursor(saved_run, provider, cursor)

  result: dict[str, Any] = {
    "provider": provider,
    "scanned": 0,
    "linked": 0,
    "skipped": 0,
    "unmatched": 0,
    "failed": 0,
    "locked": 0,
    "lockedPeriods": [],
    "dryRun": dry_run,
    "unmatchedSamples": [],
    "total": 0,
    "partial": False,
    "nextCursor": None,
    "unreachableSources": [],
  }
  if provider in ("fortnox", "visma"):
    result["customerInvoicePdfs"] = {"scanned": 0, "linked": 0, "invoiceOnly": 0, "skipped": 0, "locked": 0, "failed": 0, "refused": 0}

  # Unsupported providers are a no-op rather than an error, so a mixed-provider caller can invoke this unconditionally.
  if not supports_underlag_import(provider):
    log.info("document import skipped: provider not supported", {"provider": provider})
    return result

  def index_budget_ms() -> float:
    if sweep_deadline is None:
      return _SUPPLIER_INVOICE_INDEX_MAX_MS
    return min(_SUPPLIER_INVOICE_INDEX_MAX_MS, (sweep_deadline - now()) / 2)

  source = _source_for(connection, session, company_id, index_budget_ms)
  listing = await connection.call(source.list)
  books = _Books(
    company_id,
    await fetch_fiscal_periods(session, company_id),
    await fetch_source_ref_vouchers(session, company_id),
    await _fetch_existing_attachments(session, company_id),
  )
  # Stable order across calls: a provider may page its listing differently from one call to the next, and the cursor is
  # "continue after this id".
  attachments = sorted(listing.attachments, key=lambda attachment: utf16_sort_key(attachment.id))
  result["total"] = len(attachments)
  result["unreachableSources"] = [*listing.unreachable]

  sweep = _Sweep(
    session,
    company_id=company_id,
    user_id=user_id,
    consent_id=consent_id,
    dry_run=dry_run,
    now=now,
    connection=connection,
    source=source,
    books=books,
    result=result,
  )
  await sweep.read_copy_refusals(attachments)
  await session.commit()
  await sweep.run(attachments, start_cursor, time_budget_ms=time_budget_ms, sweep_deadline=sweep_deadline, should_continue=should_continue)
  await sweep.keep_new_copy_refusals()
  sweep.log_copy_refusals()
  result["lockedPeriods"] = books.locked_periods()

  counted = ("total", "scanned", "linked", "skipped", "unmatched", "failed", "locked", "partial", "nextCursor")
  log.info(
    "document import complete",
    {
      "companyId": company_id,
      "dryRun": dry_run,
      "cursor": cursor,
      "startCursor": start_cursor,
      **{key: result[key] for key in counted},
      "unmatchedByReason": dict(sweep.unmatched_by_reason),
      "customerInvoicePdfs": result.get("customerInvoicePdfs"),
      "invoiceOnlyByReason": dict(sweep.invoice_only_by_reason),
      "unreachableScopes": [f"{entry['scope']}:{entry['reason']}" for entry in result["unreachableSources"]],
      "elapsedMs": now() - started_at,
    },
  )
  return result
