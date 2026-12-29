"""Where the underlag sweep (import_documents) reads its files from, one source per provider (the source half of
src/extensions/general/arcim-migration/lib/import-documents.ts).

Bokio keeps underlag as uploads on a journal entry. Fortnox keeps it in two places: on the verifikat (voucher file
connections) and on the supplier invoice (supplier-invoice file connections). The second is where a scanned
leverantörsfaktura lives, so reading only the first left every supplier-invoice verifikat without its invoice (crm#1146).
A supplier-invoice file is linked to the verifikat that booked the invoice, which Fortnox names on it (series, number,
financial year). Under kontantmetoden Fortnox books the invoice only when it is paid, so that verifikat is its one
payment, taken only in a year Fortnox marks CASH and only once the invoice is paid in full (crm#2112).

A third Fortnox source, and Visma's only one, is the customer invoice itself (#165): each invoice the migration imported
from this account gets the provider's own PDF of it.

The supplier-invoice files and the customer invoice copies are additive: a refusal on one is reported in
`unreachable` and never stops the voucher files.
"""

import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Final, Literal, Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.db_error import db_error
from api.common.execution_budget import ExecutionBudgetExceeded, check_execution_budget, current_execution_budget, with_execution_deadline
from api.common.js_error import error_name, js_trim
from api.common.logger import create_logger
from api.documents import repository
from api.documents.voucher_ref_resolver import DatedSourceVoucherRef
from api.invoices import invoice_deliveries
from api.migration_providers import bokio_attachments, fortnox_attachments, visma_attachments
from api.migration_providers.bokio_client import BokioClient
from api.migration_providers.fortnox_attachments import FortnoxBookingVoucher, FortnoxFinancialYear, FortnoxSupplierInvoiceBooking
from api.migration_providers.fortnox_client import FortnoxClient
from api.migration_providers.provider_errors import FortnoxApiError, fortnox_api_error_code, fortnox_error_message, fortnox_refusal, provider_refusal_reason
from api.migration_providers.provider_http import BinaryResource
from api.migration_providers.visma_client import VismaApiError, VismaClient

log = create_logger("extensions/arcim-migration/import-documents")

type FortnoxDocumentScope = Literal["archive", "connectfile", "supplierinvoice", "invoice"]
type Unreachable = dict[str, Any]
"""UnreachableAttachmentSource: `source` (supplier_invoice_files or customer_invoice_files), the `scope` the refused call
needs, `reason` (license: the Fortnox company lacks the module; permission: the connection lacks the right; error: the
provider failed otherwise, a retry may help) and `providerMessage`."""


class FortnoxDocumentScopesRequiredError(Exception):
  """Fortnox refused the voucher files: a token without the archive/connectfile scopes, but also a company without the
  licence or a Fortnox user without the right, which a reconnect does not change. `refusal` is what Fortnox answered, for
  the log line of whoever catches it."""

  code = "PROVIDER_DOCUMENT_SCOPES_REQUIRED"

  def __init__(self, cause: object = None) -> None:
    super().__init__("Fortnox consent lacks archive/connectfile scope: reconnect required")
    self.refusal: dict[str, Any] = {}
    if isinstance(cause, FortnoxApiError):
      self.refusal = {
        "providerStatus": cause.status_code,
        "providerCode": fortnox_api_error_code(cause),
        "providerMessage": fortnox_error_message(cause),
        "reason": provider_refusal_reason(cause),
      }


@dataclass(frozen=True, slots=True)
class CustomerInvoiceCopy:
  """A customer invoice the migration imported from Fortnox or Visma."""

  invoice_id: str
  document_number: str
  """The printed invoice number. From Fortnox also the preview's key (DocumentNumber)."""
  provider_invoice_id: str
  """The provider's own key for the invoice: Visma's invoice Id, Fortnox's document number."""
  journal_entry_id: str | None
  """The registration verifikat the migration linked, when it did."""
  archived: bool
  """The invoice already holds its imported copy: skipped before any call."""


@dataclass(frozen=True, slots=True)
class Attachment:
  id: str
  """Unique per attachment: the sweep's sort key and resume cursor."""
  file_id: str
  file_name: str | None = None
  file_name_is_base_name: bool = False
  declared_content_type: str | None = None
  ref: DatedSourceVoucherRef | None = None
  ref_pending: bool = False
  """The ref needs one more provider read (resolve_ref) before it is known."""
  supplier_invoice_number: str | None = None
  """A Fortnox supplier-invoice file, linked through the invoice's booking voucher."""
  customer_invoice: CustomerInvoiceCopy | None = None


@dataclass(frozen=True, slots=True)
class Listing:
  attachments: list[Attachment]
  unreachable: list[Unreachable] = field(default_factory=list)


class AttachmentSource(Protocol):
  resolves_refs: bool
  """Whether the provider names a verifikat the import may trust on its own."""

  async def list(self) -> Listing: ...

  async def download(self, attachment: Attachment) -> BinaryResource: ...

  async def resolve_ref(self, attachment: Attachment) -> DatedSourceVoucherRef | None:
    """The verifikat of an attachment whose listing did not name it; None when the provider names none."""
    ...


def is_register_refused(error: object) -> bool:
  """The provider refuses the customer invoice register, not one invoice."""
  return fortnox_refusal(error) is not None or _visma_refused_register(error)


def _visma_refused_register(error: object) -> bool:
  return isinstance(error, VismaApiError) and error.status_code == 403


def unreachable_from(
  scope: FortnoxDocumentScope, error: object, source: Literal["supplier_invoice_files", "customer_invoice_files"] = "supplier_invoice_files"
) -> Unreachable:
  reason = provider_refusal_reason(error) if fortnox_refusal(error) else "permission" if _visma_refused_register(error) else "error"
  return {"source": source, "scope": scope, "reason": reason, "providerMessage": fortnox_error_message(error)}


def provider_status(error: object) -> int | None:
  return error.status_code if isinstance(error, FortnoxApiError | VismaApiError) else None


# ── Customer invoice copies ──────────────────────────────────────────────────────────────────────────────────────

_CUSTOMER_INVOICE_PREFIX: Final = "ci:"
"""A customer invoice copy's id: apart from file ids and supplier-invoice files."""
_SUPPLIER_INVOICE_PREFIX: Final = "si:"
"""Keeps a supplier-invoice attachment's id apart from the bare file id of a voucher attachment, and in practice sorts it
after Fortnox's file ids (UUIDs), so voucher files run first. Nothing relies on that order."""


async def _imported_customer_invoice_copies(
  session: AsyncSession, company_id: str, provider: Literal["fortnox", "visma"], account_key: str
) -> list[Attachment]:
  """One attachment per customer invoice this connection's migration imported. Read from the migration's source records,
  so a native invoice, or one from another connection, is never touched, and from the database alone; the invoices that
  already hold their imported copy are marked so the sweep skips them without a provider call. Drafts and cancelled
  invoices were never issued: there is nothing to keep a copy of.

  Fortnox keys an invoice by its DocumentNumber, the printed number. Visma keys it by its invoice Id: the printed number
  is read from the invoice, and the Id is the key the PDF is fetched by."""
  imported = await repository.fetch(
    session,
    """
      SELECT CAST(i.id AS text) AS id, CAST(i.journal_entry_id AS text) AS journal_entry_id, i.invoice_number, m.source_id
      FROM invoices i
      JOIN (
        SELECT DISTINCT ON (target_id) target_id, source_id FROM migration_source_records
        WHERE company_id = :c AND provider = :provider AND account_key = :account AND resource = 'salesInvoices'
        ORDER BY target_id, id DESC
      ) m ON m.target_id = i.id
      WHERE i.company_id = :c AND (i.status IS NULL OR i.status NOT IN ('draft', 'cancelled'))
      ORDER BY i.id
    """,
    {"c": company_id, "provider": provider, "account": account_key},
  )
  if imported.error is not None:
    raise db_error(imported.error, None)
  if not imported.rows:
    return []
  async with session.begin_nested():
    archived = await invoice_deliveries.fetch_invoices_with_imported_copy(session, company_id)

  attachments = []
  for invoice in imported.rows:
    source_id = js_trim(invoice["source_id"])
    document_number = source_id if provider == "fortnox" else js_trim(invoice["invoice_number"] or "")
    if not re.fullmatch(r"[0-9]+", document_number) if provider == "fortnox" else not document_number or not source_id:
      continue
    copy = CustomerInvoiceCopy(invoice["id"], document_number, source_id, invoice["journal_entry_id"], invoice["id"] in archived)
    attachments.append(
      Attachment(
        id=f"{_CUSTOMER_INVOICE_PREFIX}{document_number}",
        file_id=source_id,
        file_name=f"Faktura {document_number}.pdf",
        declared_content_type="application/pdf",
        customer_invoice=copy,
      )
    )
  return attachments


# ── Bokio ────────────────────────────────────────────────────────────────────────────────────────────────────────


class BokioSource:
  resolves_refs = False

  def __init__(self, access_token: Callable[[], str], provider_company_id: str | None) -> None:
    if not provider_company_id:
      raise RuntimeError("Consent has no provider_company_id: cannot fetch Bokio uploads")
    self._client = BokioClient()
    self._access_token = access_token
    self._company_id = provider_company_id

  async def list(self) -> Listing:
    uploads = await bokio_attachments.fetch_bokio_uploads(self._client, self._access_token(), self._company_id)
    vouchers = await bokio_attachments.fetch_bokio_voucher_index(self._client, self._access_token(), self._company_id)
    attachments = []
    for upload in uploads:
      if upload.get("journalEntryId") is None:
        continue
      voucher = vouchers.get(upload["journalEntryId"])
      attachments.append(
        Attachment(
          id=upload["id"],
          file_id=upload["id"],
          # Bokio exposes a description rather than a real filename: the preferred basename.
          file_name=js_trim(upload.get("description") or "") or None,
          file_name_is_base_name=True,
          declared_content_type=upload.get("contentType"),
          # An undated voucher is in no fiscal year, so it stays unmatched.
          ref={"series": voucher.series, "number": voucher.number, "date": voucher.date or ""} if voucher else None,
        )
      )
    return Listing(attachments)

  async def download(self, attachment: Attachment) -> BinaryResource:
    return await bokio_attachments.download_bokio_upload(self._client, self._access_token(), self._company_id, attachment.file_id)

  async def resolve_ref(self, attachment: Attachment) -> DatedSourceVoucherRef | None:
    return None


# ── Visma ────────────────────────────────────────────────────────────────────────────────────────────────────────


class VismaSource:
  """The customer invoices' own PDFs and nothing else. Visma names an invoice's booking voucher by number alone, without a
  year or a date, and the migration already weighed that number against the amount when it linked the invoice: the copy
  goes on the verifikat of that link, or on the invoice only. A failed listing is a database read and fails the call,
  which is retried as a whole."""

  resolves_refs = False

  def __init__(self, access_token: Callable[[], str], session: AsyncSession, company_id: str, account_key: str) -> None:
    self._client = VismaClient()
    self._access_token = access_token
    self._session, self._company_id, self._account_key = session, company_id, account_key

  async def list(self) -> Listing:
    return Listing(await _imported_customer_invoice_copies(self._session, self._company_id, "visma", self._account_key))

  async def download(self, attachment: Attachment) -> BinaryResource:
    return await visma_attachments.fetch_visma_invoice_pdf(self._client, self._access_token(), attachment.file_id)

  async def resolve_ref(self, attachment: Attachment) -> DatedSourceVoucherRef | None:
    return None


# ── Fortnox ──────────────────────────────────────────────────────────────────────────────────────────────────────


class FortnoxSource:
  """One source per call: it keeps the financial years its listing read for resolve_ref, and reads the token on every
  request, so a refresh after a 401 reaches it."""

  resolves_refs = True

  def __init__(self, access_token: Callable[[], str], session: AsyncSession, company_id: str, account_key: str, index_budget_ms: Callable[[], float]) -> None:
    self._client = FortnoxClient()
    self._access_token = access_token
    self._session, self._company_id, self._account_key = session, company_id, account_key
    self._index_budget_ms = index_budget_ms
    self._years: dict[int, FortnoxFinancialYear] = {}

  def _ref(self, voucher: FortnoxBookingVoucher | None) -> DatedSourceVoucherRef | None:
    """A Fortnox voucher pinned to its financial year's window, never a calendar guess. An unknown year id is no ref."""
    year = self._years.get(voucher.financial_year_id) if voucher else None
    return {"series": voucher.series, "number": voucher.number, "date": year.from_date, "dateTo": year.to_date} if voucher and year else None

  async def list(self) -> Listing:
    attachments = []
    voucher_files = set()
    try:
      years = await fortnox_attachments.fetch_fortnox_financial_years(self._client, self._access_token())
      connections = await fortnox_attachments.fetch_fortnox_file_connections(self._client, self._access_token(), [year.id for year in years])
    except Exception as error:
      if fortnox_refusal(error):
        raise FortnoxDocumentScopesRequiredError(error) from error
      raise
    self._years = {year.id: year for year in years}
    for connection in connections:
      voucher_files.add(_file_voucher_key(connection.file_id, connection.voucher))
      attachments.append(Attachment(id=connection.file_id, file_id=connection.file_id, file_name=connection.name, ref=self._ref(connection.voucher)))

    supplier_files = await self._supplier_invoice_files(voucher_files)
    copies = await self._customer_invoice_copies()
    return Listing([*attachments, *supplier_files.attachments, *copies.attachments], [*supplier_files.unreachable, *copies.unreachable])

  async def _supplier_invoice_index(self) -> dict[str, FortnoxSupplierInvoiceBooking]:
    """The register's list form, read as an index of booking vouchers; empty when Fortnox did not answer it. The index only
    saves calls: an invoice it does not name is asked on its own detail form (resolve_ref). So a list that failed for a
    reason a retry may cure turns every file's booking into that question instead of dropping the files (crm#1642). A
    refusal still propagates: the detail form would be refused the same way, and the caller names the scope. So does the
    end of the slice's own time; a list that outlasts its share (index_budget_ms) is given up on like one that timed
    out."""
    share_end = time.time() * 1000 + self._index_budget_ms()
    budget = current_execution_budget()
    try:
      return await with_execution_deadline(
        share_end,
        "fortnox-supplier-invoice-index",
        lambda: fortnox_attachments.fetch_fortnox_supplier_invoice_bookings(self._client, self._access_token()),
      )
    except Exception as error:
      # Cut where the slice itself ends: the slice's time, not the list's share.
      slice_ended = isinstance(error, ExecutionBudgetExceeded) and budget is not None and budget.deadline <= share_end
      if fortnox_refusal(error) or slice_ended:
        raise
      check_execution_budget()
      log.warn(
        "fortnox supplier-invoice list not read: each file asks its invoice instead",
        {"providerStatus": provider_status(error), "providerMessage": fortnox_error_message(error), "reason": error_name(error)},
      )
      return {}

  async def _supplier_invoice_files(self, voucher_files: set[str]) -> Listing:
    """Files on supplier invoices, linked through each invoice's booking voucher. Any refusal or failure here is reported and
    the voucher files carry on. The end of the slice's time is neither: it ends the slice."""
    scope: FortnoxDocumentScope = "connectfile"
    try:
      connections = await fortnox_attachments.fetch_fortnox_supplier_invoice_file_connections(self._client, self._access_token())
      if not connections:
        return Listing([])
      scope = "supplierinvoice"
      bookings = await self._supplier_invoice_index()
    except ExecutionBudgetExceeded:
      raise
    except Exception as error:
      log.error(  # noqa: TRY400 - log.error, as the TS logged it
        "fortnox supplier-invoice files not listed",
        error,
        {"scope": scope, "providerStatus": provider_status(error), "providerMessage": fortnox_error_message(error)},
      )
      return Listing([], [unreachable_from(scope, error)])

    attachments = []
    for connection in connections:
      booking = bookings.get(connection.given_number) or FortnoxSupplierInvoiceBooking("unknown")
      # A file on an unbooked or cancelled invoice has no verifikat to sit on, so it is not an attachment linked to a
      # voucher.
      if booking.state == "unbooked" or (booking.voucher and _file_voucher_key(connection.file_id, booking.voucher) in voucher_files):
        continue
      attachments.append(
        Attachment(
          id=f"{_SUPPLIER_INVOICE_PREFIX}{connection.given_number}:{connection.file_id}",
          file_id=connection.file_id,
          file_name=connection.name,
          ref=self._ref(booking.voucher),
          ref_pending=booking.state == "unknown",
          supplier_invoice_number=connection.given_number,
        )
      )
    return Listing(attachments)

  async def _customer_invoice_copies(self) -> Listing:
    try:
      return Listing(await _imported_customer_invoice_copies(self._session, self._company_id, "fortnox", self._account_key))
    except ExecutionBudgetExceeded:
      raise
    except Exception as error:
      log.error("fortnox customer invoices not listed", error)  # noqa: TRY400 - log.error, as the TS logged it
      return Listing([], [unreachable_from("invoice", error, "customer_invoice_files")])

  async def download(self, attachment: Attachment) -> BinaryResource:
    if attachment.customer_invoice:
      return await fortnox_attachments.fetch_fortnox_invoice_preview(self._client, self._access_token(), attachment.customer_invoice.document_number)
    return await fortnox_attachments.download_fortnox_archive_file(self._client, self._access_token(), attachment.file_id)

  async def resolve_ref(self, attachment: Attachment) -> DatedSourceVoucherRef | None:
    if attachment.customer_invoice:
      # The verifikat Fortnox says booked the invoice: series, number and financial year, never the invoice number read
      # as a voucher number.
      number = attachment.customer_invoice.document_number
      return self._ref(await fortnox_attachments.fetch_fortnox_invoice_booking_voucher(self._client, self._access_token(), number))
    if not attachment.supplier_invoice_number:
      return None
    cash_years = {year.id for year in self._years.values() if year.accounting_method == "CASH"}
    return self._ref(
      await fortnox_attachments.fetch_fortnox_supplier_invoice_booking_voucher(
        self._client, self._access_token(), attachment.supplier_invoice_number, cash_years
      )
    )


def _file_voucher_key(file_id: str, voucher: FortnoxBookingVoucher) -> str:
  """Same voucher, same file: the key both Fortnox registers are deduplicated on."""
  return f"{file_id}|{voucher.financial_year_id}|{js_trim(voucher.series).upper()}|{voucher.number}"
