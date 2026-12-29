"""The durable worker of a provider migration job (port of
src/extensions/general/arcim-migration/lib/migration-job-worker.ts), with the deadline and failure_code its siblings share.

A job moves through discover (the provider's registers saved as sealed chunks), import, link, reconcile and settle, one
batch at a time under a lease (api.migration_providers.migration_job_rpc). A run lasts at most 210 s and leaves the job where
it stands; every step can be replayed. Each read and each RPC is a transaction of its own, as in Accounted: no lock and no
snapshot is held while the provider is asked. Times are epoch ms, as Date.now()."""

import asyncio
import hashlib
import re
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Final, Literal, NoReturn
from uuid import UUID, uuid4

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.account_validation import find_missing_active_accounts
from api.accounts.ops import DbResult, attempt, sqlstate
from api.bookkeeping.rows import pg_error_code
from api.bookkeeping.sie_import_in_place import SIE_IMPORT_IN_PLACE_SQL
from api.common.execution_budget import ExecutionBudgetExceeded, with_execution_deadline
from api.common.js_json import js_number, js_stringify, to_js_value
from api.common.zod import js_trim
from api.invoices.bulk_reconcile_supplier_vouchers import reconcile_supplier_invoice_vouchers
from api.invoices.link_migrated_registration_vouchers import link_migrated_registration_vouchers
from api.migration_providers import migration_job_rpc as rpc
from api.migration_providers import provider_client, provider_data_fetcher
from api.migration_providers.bokio_supplier_source import bokio_supplier_source
from api.migration_providers.customer_match import PartyCandidate, adopt_existing_customers, customer_register_facts, sales_invoice_party_facts
from api.migration_providers.customer_metadata import (
  build_customer_metadata_enrichment,
  build_supplier_enrichment,
  write_customer_enrichment,
  write_supplier_enrichment,
)
from api.migration_providers.entity_mapper import (
  build_fx_rate_index,
  map_customer,
  map_sales_invoice,
  map_supplier,
  map_supplier_invoice,
  proposed_expense_account,
)
from api.migration_providers.invoice_scope import MigrationJobScope, fiscal_year_scope_from_imports, invoice_scope_now, invoice_within_scope
from api.migration_providers.migration_contract import migration_retry_seconds
from api.migration_providers.migration_payload import open_migration_payload, seal_migration_payload
from api.migration_providers.provider_client import ConsentNotFoundError, ResolvedConsent
from api.migration_providers.provider_data_fetcher import HydratedInvoices, HydratedParties
from api.migration_providers.provider_dto import nested
from api.migration_providers.provider_errors import (
  ConsentResolutionError,
  FortnoxApiError,
  classify_provider_error,
  fortnox_api_error_code,
  provider_refusal_reason,
)
from api.migration_providers.provider_refusals import read_provider_refusal
from api.money import ORE_TOLERANCE, to_double
from api.supplier_invoices.credit_note import supplier_payable_effect_sek

log = structlog.get_logger("provider-migration-worker")

BATCH_SIZE: Final = 10
MAX_BATCH_BYTES: Final = 750_000
MAX_SEGMENT_RECORDS: Final = 250
MAX_INVOICE_LINES: Final = 2000
MAX_DETAIL_BUDGET_MS: Final = 15_000
MAX_RUN_MS: Final = 210_000
WRITE_RESERVE_MS: Final = 5_000
"""What a step leaves of the run's budget for its commit and the release."""
STEP_RESERVE_MS: Final = 10_000
"""A step starts only with this much of the budget left."""

type Job = dict[str, Any]
"""The claimed migration_jobs row, its ids as text."""
type Chunk = dict[str, Any]
"""A migration_job_chunks row: id, resource, source_id, payload, target_id, receipt. `receipt.link` is what the import stored
for the link phase, the provider's `creditedInvoiceRef` included."""
type Record = dict[str, Any]
"""One prepared chunk, under the keys the commit RPCs read."""


class MigrationDeadlineError(Exception):
  """The clock of a phase ran out: a deferral, not a failure."""

  def __init__(self) -> None:
    super().__init__("MIGRATION_DEADLINE")


async def within_migration_deadline[T](work: Awaitable[T], deadline: float) -> T:
  """withinMigrationDeadline: `work` bounded by `deadline` (epoch ms) and cancelled when it runs out. An uncertain
  transaction is safe to replay."""
  try:
    async with asyncio.timeout(max(0.0, deadline / 1000 - time.time())) as clock:
      return await work
  except TimeoutError:
    if clock.expired():
      raise MigrationDeadlineError from None
    raise


def failure_code(error: BaseException) -> str:
  """failureCode: the code a failed run or record is stored with. The worker's own deadline is a deferral, never a provider
  failure."""
  if isinstance(error, ExecutionBudgetExceeded | MigrationDeadlineError):
    return "MIGRATION_DEADLINE"
  # A connection that is gone or has no usable token asks for a reconnect; a retry would meet the same answer.
  if isinstance(error, ConsentNotFoundError) or (isinstance(error, ConsentResolutionError) and error.status in (401, 403, 404)):
    return "PROVIDER_AUTH_EXPIRED"
  classified = classify_provider_error(error)
  if classified:
    return classified
  known = re.search(r"(?:MIGRATION|PROVIDER|PERSONNUMMER)_[A-Z_]+", str(error))
  return known.group() if known else "MIGRATION_RETRY"


def _now_ms() -> float:
  return time.time() * 1000


def _bytes(value: Any) -> int:
  return len(js_stringify(to_js_value(value)).encode())


def _row(row: Mapping[str, Any]) -> dict[str, Any]:
  return {key: str(value) if isinstance(value, UUID) else value for key, value in row.items()}


async def _step[T](session: AsyncSession, work: Awaitable[T], deadline: float) -> T:
  """One read or write inside `deadline`, in a transaction of its own. One that failed or was cut short is rolled back."""
  try:
    done = await within_migration_deadline(work, deadline)
    await session.commit()
  except BaseException:
    await session.rollback()
    raise
  return done


async def _read(session: AsyncSession, deadline: float, sql: str, **params: Any) -> list[dict[str, Any]]:
  result = await _step(session, session.execute(text(sql), params), deadline)
  return [_row(row) for row in result.mappings()]


async def _call[T](session: AsyncSession, call: Callable[[], Awaitable[T]], deadline: float) -> T:
  """migrationRpc: a fenced write of the job, not started past the deadline."""
  if _now_ms() >= deadline:
    raise MigrationDeadlineError
  return await _step(session, call(), deadline)


def _claim_of(job: Job) -> tuple[str, str, int]:
  return job["id"], job["worker_id"], job["attempt"]


# ── Preparing a record ───────────────────────────────────────────────────────────────────────────────────────────

_EXPLICIT_PARTY: Final = {
  "visma": ("CustomerId", "SupplierId"),
  "fortnox": ("CustomerNumber", "SupplierNumber"),
  "briox": ("customernumber", "suppliernumber"),
}


def _invoice_party(resource: str, dto: Mapping[str, Any]) -> dict[str, Any]:
  return dto["customer"] if resource == "salesInvoices" else dto["supplier"]


def invoice_party_source_id(provider: str, resource: str, dto: Mapping[str, Any]) -> str:
  """The provider's id of the invoice's party; an unidentified party is scoped to its org number, else to its invoice."""
  sales = resource == "salesInvoices"
  raw = dto.get("_raw") or {}
  explicit: Any = None
  if provider in _EXPLICIT_PARTY:
    explicit = raw.get(_EXPLICIT_PARTY[provider][0 if sales else 1])
  elif provider == "bokio":
    explicit = nested(raw, "customerRef" if sales else "supplierRef").get("id")
  if isinstance(explicit, int | float | Decimal) and not isinstance(explicit, bool):
    explicit = js_number(to_double(explicit))
  if isinstance(explicit, str) and js_trim(explicit):
    return explicit
  numbers = (i["id"] for i in _invoice_party(resource, dto)["identifications"] if i.get("schemeId") == "SE:ORGNR")
  org_number = re.sub(r"[^A-Za-z0-9]", "", next(numbers, None) or "")
  if not org_number and not dto.get("id"):
    raise RuntimeError("MIGRATION_PARTY_ID_MISSING")
  identity = f"org:{org_number}" if org_number else f"invoice:{dto['id']}"
  return "invoice-party:" + hashlib.sha256(identity.encode()).hexdigest()


def _mapped_party(job: Job, resource: str, dto: Mapping[str, Any]) -> dict[str, Any]:
  # No `type`: the invoice does not say private or company, so a personnummer-shaped number makes the stub a privatperson
  # with the number encrypted, never plaintext in org_number (is_untyped_private_person).
  party = {"id": "", "active": True, "party": _invoice_party(resource, dto)}
  if resource == "salesInvoices":
    return map_customer({**party, "customerNumber": ""}, job["user_id"], job["company_id"])
  return map_supplier({**party, "supplierNumber": ""}, job["user_id"], job["company_id"])


@dataclass
class _Batch:
  """What one import batch shares between its records."""

  session: AsyncSession
  job: Job
  connection: ResolvedConsent
  deadline: float
  scope: MigrationJobScope | None
  """The scope an invoice is judged by (_imported_invoice_scope)."""
  parties: dict[str, PartyCandidate] = field(default_factory=dict)
  """The source customer behind each prepared record, by chunk id, matched before the commit."""
  accounts: dict[str, bool] = field(default_factory=dict)
  """The accounts read so far: whether the company's chart holds each active."""

  def detail_budget(self) -> float:
    return min(MAX_DETAIL_BUDGET_MS, max(0, self.deadline - _now_ms() - WRITE_RESERVE_MS))

  async def active_accounts(self, numbers: Sequence[str]) -> set[str]:
    """The accounts among `numbers` the chart holds active, by the engine's own rule, each read once: a supplier's proposed
    default account is kept only when it is (crm#1744). A failed read fails the record for a retry."""
    unread = [number for number in dict.fromkeys(numbers) if number not in self.accounts]
    if unread:
      missing = set(await _step(self.session, find_missing_active_accounts(self.session, UUID(self.job["company_id"]), unread), self.deadline))
      self.accounts |= {number: number not in missing for number in unread}
    return {number for number in numbers if self.accounts[number]}


async def _without_detail(batch: _Batch, hydrated: HydratedParties | HydratedInvoices, budget: float) -> NoReturn:
  """A record the detail pass did not reach: left pending when only this run ran out of time, the provider's refusal when it
  refused the token (which says so with a code the user can act on), and otherwise a record to retry, never its list form.
  The provider client already retries transient errors."""
  aborted_by = hydrated.hydration.get("abortedBy")
  if aborted_by == "budget" and budget < MAX_DETAIL_BUDGET_MS:
    raise MigrationDeadlineError
  if aborted_by == "auth":
    raise await _read_migration_refusal(hydrated.auth_error or RuntimeError("PROVIDER_AUTH_EXPIRED"), batch.job, batch.connection, batch.deadline)
  raise RuntimeError("MIGRATION_DETAIL_RETRY")


async def _party_with_detail(batch: _Batch, resource: Literal["customers", "suppliers"], listed: dict[str, Any]) -> dict[str, Any]:
  """The listed customer or supplier in its detail form where the provider lists a short one (Fortnox, crm#1245). A party is
  never saved from the short list, which has no type, active flag, VAT number, country or terms: a privatperson saved from it
  became a company with its personnummer as org number (crm#1436)."""
  hydrate = provider_data_fetcher.hydrate_customers if resource == "customers" else provider_data_fetcher.hydrate_suppliers
  budget = batch.detail_budget()
  hydrated = await hydrate(batch.job["provider"], batch.connection["accessToken"], batch.connection.get("providerCompanyId"), [listed], budget)
  if listed["id"] in hydrated.unhydrated_ids:
    await _without_detail(batch, hydrated, budget)
  return hydrated.parties[0]


async def _prepare_party(batch: _Batch, chunk: Chunk, listed: dict[str, Any]) -> Record:
  # Asked twice: on the list form, to spare an inactive record its detail request, and on the detail form, because Fortnox's
  # customer list carries no Active at all and every listed customer read as active (crm#1436).
  inactive = {"id": chunk["id"], "skip": "inactive"}
  if not listed.get("active"):
    return inactive
  party = await _party_with_detail(batch, chunk["resource"], listed)
  if not party.get("active"):
    return inactive
  job = batch.job
  if chunk["resource"] == "customers":
    batch.parties[chunk["id"]] = PartyCandidate(chunk["source_id"], customer_register_facts(job["provider"], party))
    return {"id": chunk["id"], "row": map_customer(party, job["user_id"], job["company_id"], job["provider"])}
  proposed = proposed_expense_account(party)
  active = await batch.active_accounts([proposed]) if proposed else set()
  return {"id": chunk["id"], "row": map_supplier(party, job["user_id"], job["company_id"], active)}


_PLACEHOLDER: Final = "00000000-0000-0000-0000-000000000000"
"""Stands in for the party until the commit resolves it and stamps its id atomically."""


def _total(items: Sequence[Mapping[str, Any]], column: str) -> Decimal:
  return sum((item.get(column) or Decimal(0) for item in items), Decimal(0))


async def _prepare_invoice(batch: _Batch, chunk: Chunk, listed: dict[str, Any]) -> Record:
  session, job, deadline, chunk_id = batch.session, batch.job, batch.deadline, chunk["id"]
  provider, sales = job["provider"], chunk["resource"] == "salesInvoices"
  # A supplier invoice cancelled (makulerad) in Fortnox was never a payable, and the register has no cancelled state: it
  # would land as credited. The whole register, listed on request (crm#1114), keeps it.
  if not sales and provider == "fortnox" and listed.get("status") == "cancelled":
    return {"id": chunk_id, "skip": "cancelled"}
  if not invoice_within_scope(listed, batch.scope):
    return {"id": chunk_id, "skip": "outsideFiscalYears"}
  budget = batch.detail_budget()
  if budget < 1000:
    raise MigrationDeadlineError
  hydrate = provider_data_fetcher.hydrate_sales_invoices if sales else provider_data_fetcher.hydrate_supplier_invoices
  hydrated = await hydrate(provider, batch.connection["accessToken"], batch.connection.get("providerCompanyId"), [listed], budget)
  if listed["id"] in hydrated.unhydrated_ids:
    await _without_detail(batch, hydrated, budget)
  invoice = hydrated.invoices[0]
  if invoice.get("id") != listed["id"]:
    raise RuntimeError("MIGRATION_SOURCE_ID_CHANGED")
  if len(invoice["lines"]) > MAX_INVOICE_LINES:
    return {"id": chunk_id, "error": "MIGRATION_INVOICE_TOO_LARGE"}
  # No total in the invoice's own currency: refused before anything is looked up or written. Its base-currency total under
  # the foreign code, or a total read off its rows, would be a guess.
  if sales and invoice.get("totalUnresolved"):
    return {"id": chunk_id, "error": "MIGRATION_CURRENCY_TOTAL_MISSING"}
  fx = await _step(session, build_fx_rate_index(session, [invoice]), deadline)
  map_invoice = map_sales_invoice if sales else map_supplier_invoice
  mapped = map_invoice(invoice, job["user_id"], job["company_id"], _PLACEHOLDER, fx)
  row = mapped.invoice
  if not sales and not invoice["legalMonetaryTotal"]["payableAmount"]["value"] and not invoice["lines"]:
    return {"id": chunk_id, "skip": "zeroTotal"}
  # Keep the legacy stand-in number on the row, so the commit adopts the stored invoice by it (and checks its header)
  # instead of inserting it again.
  if sales and not row["invoice_number"] and invoice["id"] and await _stored_under_source_id(session, job, invoice["id"], deadline):
    row["invoice_number"] = invoice["id"]
  if not sales and row["is_credit_note"] and await _has_pre_normalisation_credit_note(session, job, row, deadline):
    return {"id": chunk_id, "skip": "creditNoteInOldShape"}
  # The supplier mapper holds its rows to the header whether or not VAT was established, and hands back none when they
  # disagree.
  if mapped.rows_mismatch:
    return {"id": chunk_id, "error": "MIGRATION_ROWS_MISMATCH"}
  # A sales invoice that arrives with no rows at all is imported as its header: nothing is fabricated, and the hourly
  # completion pass fills rows the provider can still serve (PH 145). Bokio's preview rows may be absent, carry no account or
  # lack a defensible VAT allocation: the invoice is kept for that pass too. Any other row set the mapper dropped is refused.
  rowless_at_source = sales and not invoice["lines"]
  if not mapped.items and not rowless_at_source and not (not sales and invoice.get("supplierEvidence")):
    return {"id": chunk_id, "error": "MIGRATION_SOURCE_LINES_MISSING"}
  # The completion pass's tolerance. No row set is stored that contradicts the header of that exact detail payload.
  if (
    not mapped.vat_unresolved
    and mapped.items
    and (abs(_total(mapped.items, "line_total") - (row["subtotal"] or 0)) > 1 or abs(_total(mapped.items, "vat_amount") - (row["vat_amount"] or 0)) > 1)
  ):
    return {"id": chunk_id, "error": "MIGRATION_ROWS_MISMATCH"}
  party_source_id = invoice_party_source_id(provider, chunk["resource"], invoice)
  if sales:
    batch.parties[chunk_id] = PartyCandidate(party_source_id, sales_invoice_party_facts(provider, invoice))

  link: dict[str, Any] = {
    "kind": "customer" if sales else "supplier",
    "sourceVoucher": invoice.get("sourceVoucher"),
    "invoiceDate": invoice["issueDate"],
    "currencyCode": invoice["currencyCode"],
    # What the registration voucher must show: a supplier credit note is stored in magnitudes but DEBITS 2440.
    "totalSek": row["total_sek"] if sales else supplier_payable_effect_sek(row["total_sek"], row["is_credit_note"]),
    "invoiceNumber": invoice.get("invoiceNumber"),
    "creditedInvoiceRef": mapped.credited_invoice_ref,
  }
  if provider == "bokio" and not sales:
    link["bokioSource"] = bokio_supplier_source(invoice, _PLACEHOLDER)
  if (invoice.get("supplierEvidence") or {}).get("voucherKind") == "cash_purchase":
    link["settlement"] = {"sourcePaid": invoice["paymentStatus"]["paid"], "userId": job["user_id"]}
  return {
    "id": chunk_id,
    "row": row,
    "items": mapped.items,
    "party_source_id": party_source_id,
    "party": _mapped_party(job, chunk["resource"], invoice),
    "link": link,
    # A credit note whose provider named the credited invoice is paired in the link phase, so only one with no reference at
    # all is flagged here. One whose reference cannot be resolved is counted by provider_migration_counts from the row.
    "warnings": {
      "fxUnresolved": mapped.fx_unresolved is not None,
      "vatUnresolved": mapped.vat_unresolved,
      "creditNoteUnlinked": mapped.credit_note_unlinked and not mapped.credited_invoice_ref,
      **({"linesMissing": True} if rowless_at_source else {}),
    },
  }


async def _prepare_record(batch: _Batch, chunk: Chunk) -> Record:
  dto = open_migration_payload(chunk["payload"])
  if dto.get("migrationError"):
    return {"id": chunk["id"], "error": dto["migrationError"]}
  if not dto.get("id"):
    return {"id": chunk["id"], "error": "MIGRATION_SOURCE_ID_MISSING"}
  if chunk["resource"] in ("customers", "suppliers"):
    return await _prepare_party(batch, chunk, dto)
  return await _prepare_invoice(batch, chunk, dto)


async def _has_pre_normalisation_credit_note(session: AsyncSession, job: Job, row: Mapping[str, Any], deadline: float) -> bool:
  """Whether the company already holds this supplier credit note in the shape the importer wrote before #2838: the provider's
  negative total, on a row usually not flagged as a credit note. The commit adopts an earlier import on its total too, now
  the magnitude, so the note would be inserted a second time: its status, 'credited', is outside the unique index. The run
  leaves the old row alone and says why; once repaired it carries the magnitude and is adopted."""
  if not row["supplier_invoice_number"] or not row["total"] or row["total"] <= 0:
    return False
  stored = await _read(
    session,
    deadline,
    """SELECT id FROM supplier_invoices WHERE company_id = CAST(:c AS uuid) AND supplier_invoice_number = :number
         AND invoice_date = CAST(CAST(:date AS text) AS date) AND currency = :currency AND total = CAST(:total AS numeric) LIMIT 1""",
    c=job["company_id"],
    number=row["supplier_invoice_number"],
    date=str(row["invoice_date"]),
    currency=row["currency"],
    total=-row["total"],
  )
  if not stored:
    return False
  log.warning("supplier credit note already imported in the pre-normalisation shape: left as is", jobId=job["id"], targetId=stored[0]["id"])
  return True


async def _stored_under_source_id(session: AsyncSession, job: Job, source_id: str, deadline: float) -> bool:
  """Whether a number-less sales document is already stored under its source id. Imports before crm#1084 put Bokio's record id
  in invoice_number, and a number-less record is adopted only by its source map, which a wizard import did not have."""
  return bool(
    await _read(
      session, deadline, "SELECT id FROM invoices WHERE company_id = CAST(:c AS uuid) AND invoice_number = :s LIMIT 1", c=job["company_id"], s=source_id
    )
  )


# ── Pairing credit notes ─────────────────────────────────────────────────────────────────────────────────────────

_CREDIT_PAIRING: Final = {"salesInvoices": ("invoices", "invoice_number"), "supplierInvoices": ("supplier_invoices", "supplier_invoice_number")}
"""Where each register keeps a credit note's pointer at the invoice it credits."""


async def _supplier_pairing_facts(session: AsyncSession, job: Job, invoice_id: str, deadline: float) -> dict[str, Any] | None:
  found = await _read(
    session,
    deadline,
    "SELECT supplier_id, currency, total, is_credit_note FROM supplier_invoices WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
    id=invoice_id,
    c=job["company_id"],
  )
  return found[0] if found else None


async def _credited_invoice(
  session: AsyncSession, job: Job, chunk: Chunk, ref: Mapping[str, Any], own: Mapping[str, Any] | None, deadline: float
) -> str | None:
  """The invoice a credit note's reference names: the provider's id through this job's own chunks (Fortnox's löpnummer also
  through fortnox_number), then the number through the company's invoices, which covers an original an earlier run imported."""
  company = job["company_id"]
  fortnox_supplier = own is not None and job["provider"] == "fortnox"
  if ref.get("id"):
    imported = await _read(
      session,
      deadline,
      """SELECT target_id FROM migration_job_chunks
          WHERE job_id = CAST(:j AS uuid) AND resource = :r AND source_id = :s AND target_id IS NOT NULL""",
      j=job["id"],
      r=chunk["resource"],
      s=ref["id"],
    )
    if not imported and fortnox_supplier:
      imported = await _read(
        session,
        deadline,
        """SELECT id AS target_id FROM supplier_invoices
            WHERE company_id = CAST(:c AS uuid) AND fortnox_number = :s AND id <> CAST(:own AS uuid) LIMIT 1""",
        c=company,
        s=ref["id"],
        own=chunk["target_id"],
      )
    if imported:
      return imported[0]["target_id"]
  if not ref.get("invoiceNumber"):
    return None
  table, number = _CREDIT_PAIRING[chunk["resource"]]
  params = {"c": company, "n": ref["invoiceNumber"], "own": chunk["target_id"]}
  sql = f"SELECT id FROM {table} WHERE company_id = CAST(:c AS uuid) AND {number} = :n AND id <> CAST(:own AS uuid)"
  if own is not None:
    params["supplier"] = own["supplier_id"]
    sql += " AND supplier_id = CAST(:supplier AS uuid) AND NOT is_credit_note"
  if fortnox_supplier:
    # Only a row imported before fortnox_number holds the löpnummer as its supplier number (crm#1157).
    sql += " AND fortnox_number IS NULL"
  named = await _read(session, deadline, f"{sql} LIMIT 2", **params)
  return named[0]["id"] if len(named) == 1 else None


async def pair_migrated_credit_notes(session: AsyncSession, job: Job, chunks: Sequence[Chunk], deadline: float) -> None:
  """Pair each imported kreditfaktura with the invoice it credits, by the reference the provider sent
  (receipt.link.creditedInvoiceRef).

  Runs in the link phase, once every invoice of the job is imported: the original may come after its credit note. Nothing is
  guessed from amounts, and a number two invoices share pairs nothing. An already paired row is left alone, so a replay is
  harmless. What stays unpaired is counted from the row itself (provider_migration_counts).

  A supplier's invoice number is unique per supplier, so it resolves only among that supplier's invoices (#2838), and
  supplier_invoices has no credit cap trigger to vet the pair, so its checks are made here: the original is an ordinary
  invoice of the same supplier, in the same currency, and the credit note does not exceed it."""
  for chunk in chunks:
    ref = ((chunk["receipt"] or {}).get("link") or {}).get("creditedInvoiceRef")
    if chunk["resource"] not in _CREDIT_PAIRING or not ref or not chunk["target_id"]:
      continue
    own: dict[str, Any] | None = None
    if chunk["resource"] == "supplierInvoices":
      own = await _supplier_pairing_facts(session, job, chunk["target_id"], deadline)
      # Only a row that IS a credit note is ever pointed at an original.
      if own is None or not own["is_credit_note"]:
        continue
    target = await _credited_invoice(session, job, chunk, ref, own, deadline)
    if target is None or target == chunk["target_id"]:
      named = ref.get("invoiceNumber") if ref.get("invoiceNumber") is not None else ref.get("id")
      log.warning("credit note left unpaired: credited invoice not found", jobId=job["id"], chunkId=chunk["id"], creditedInvoice=named)
      continue
    if own is not None:
      original = await _supplier_pairing_facts(session, job, target, deadline)
      if (
        original is None
        or original["is_credit_note"]
        or original["supplier_id"] != own["supplier_id"]
        or original["currency"] != own["currency"]
        or abs(own["total"]) > abs(original["total"]) + ORE_TOLERANCE
      ):
        log.warning("supplier credit note left unpaired: the named invoice is not one this credit note can credit", jobId=job["id"], chunkId=chunk["id"])
        continue
    table, _ = _CREDIT_PAIRING[chunk["resource"]]
    paired = await _step(
      session,
      attempt(
        session,
        f"""UPDATE {table} SET credited_invoice_id = CAST(:target AS uuid)
             WHERE id = CAST(:own AS uuid) AND company_id = CAST(:c AS uuid) AND credited_invoice_id IS NULL""",
        {"target": target, "own": chunk["target_id"], "c": job["company_id"]},
      ),
      deadline,
    )
    if paired.error is None:
      continue
    # The schema refuses a pair that would over-credit the original or mix currencies
    # (enforce_credit_note_total_within_original). That is a verdict on this pair, not a fault to retry: replaying it would
    # wedge the whole job on one document.
    if sqlstate(paired.error) != "23514":
      raise paired.error
    log.warning("credit note left unpaired: the pair was refused by the credit cap", jobId=job["id"], chunkId=chunk["id"])


# ── The import batch ─────────────────────────────────────────────────────────────────────────────────────────────

_CARD_COLUMNS: Final = {
  "customers": """id, org_number, customer_type, customer_number, contact_person, invoice_email_cc_addresses, invoice_email_bcc_addresses, email, phone,
    address_line1, address_line2, postal_code, city, country, vat_number, notes""",
  "suppliers": """id, org_number, email, phone, address_line1, address_line2, postal_code, city, country, vat_number, bankgiro, plusgiro, bank_account,
    clearing_number, account_number, iban, bic, default_expense_account, notes""",
}


async def enrich_committed_parties(
  session: AsyncSession, job: Job, records: Sequence[Mapping[str, Any]], party_chunks: Mapping[str, str], deadline: float
) -> None:
  """Fill in what a register record knows and the card it was committed onto lacks (crm#1436). The commit resolves a record
  onto a card that already existed without writing the record to it, so such a card kept none of the phone, e-mail and
  address a new card gets. Only a NULL column is filled, so a re-run moves nothing. The records are committed already: a
  failure here is logged and leaves the cards as they were. `party_chunks`: chunk id to its register."""
  rows = {record["id"]: record["row"] for record in records if record.get("row") and record["id"] in party_chunks}
  if not rows:
    return
  filled = changed = 0
  try:
    done = await _read(
      session,
      deadline,
      """SELECT id, target_id FROM migration_job_chunks
          WHERE job_id = CAST(:j AS uuid) AND state = 'done' AND target_id IS NOT NULL AND id = ANY(CAST(:ids AS uuid[]))""",
      j=job["id"],
      ids=list(rows),
    )
    targets = {chunk["id"]: chunk["target_id"] for chunk in done}
    cards: dict[str, dict[str, Any]] = {}
    for table, columns in _CARD_COLUMNS.items():
      ids = list(dict.fromkeys(target for chunk_id, target in targets.items() if party_chunks[chunk_id] == table))
      if ids:
        found = await _read(
          session,
          deadline,
          f"SELECT {columns} FROM {table} WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[]))",
          c=job["company_id"],
          ids=ids,
        )
        cards |= {card["id"]: card for card in found}
    # Two records committed onto one card in a batch: the first one fills it.
    first: dict[str, str] = {}
    for chunk_id, target in targets.items():
      first.setdefault(target, chunk_id)
    for target, chunk_id in first.items():
      card = cards.get(target)
      if card is None:
        continue
      written: DbResult
      if party_chunks[chunk_id] == "customers":
        changes = build_customer_metadata_enrichment(card, rows[chunk_id])
        write = write_customer_enrichment
      else:
        changes = build_supplier_enrichment(card, rows[chunk_id])
        write = write_supplier_enrichment
      if not changes:
        continue
      written = await _step(session, write(session, job["company_id"], target, changes), deadline)
      if written.error is not None:
        raise written.error
      if written.first is not None:
        filled += 1
      else:
        changed += 1
  except Exception as error:
    log.warning(
      "matched cards left without the register details", jobId=job["id"], filled=filled, changed=changed, code=failure_code(error), **_failure_details(error)
    )
    return
  if filled or changed:
    log.info("matched cards filled from the register", jobId=job["id"], filled=filled, changed=changed)


async def _imported_invoice_scope(session: AsyncSession, job: Job, deadline: float) -> MigrationJobScope | None:
  """The scope this batch's invoices are judged by: the fiscal years the company has imported as they stand now. A job
  created after the first years of a migration declined the invoices of the years imported next (crm#2002)."""
  imports = await _read(
    session,
    deadline,
    f"SELECT fiscal_year_start, fiscal_year_end FROM sie_imports WHERE company_id = CAST(:c AS uuid) AND {SIE_IMPORT_IN_PLACE_SQL}",
    c=job["company_id"],
  )
  return invoice_scope_now(job["fiscal_year_scope"], fiscal_year_scope_from_imports(imports))


async def _import_batch(
  session: AsyncSession, job: Job, chunks: Sequence[Chunk], connection: ResolvedConsent, deadline: float, on_commit: Callable[[], None]
) -> None:
  invoices = any(chunk["resource"] in _CREDIT_PAIRING for chunk in chunks)
  scope = await _imported_invoice_scope(session, job, deadline) if invoices else job["fiscal_year_scope"]
  batch = _Batch(session, job, connection, deadline, scope)
  party_chunks = {chunk["id"]: chunk["resource"] for chunk in chunks if chunk["resource"] in _CARD_COLUMNS}
  prepared: list[Record] = []
  size = 0

  async def commit() -> None:
    nonlocal prepared, size
    if not prepared:
      return
    # A customer the company already has a card for is mapped onto that card first, so the commit reuses it (crm#1294).
    parties = [batch.parties[record["id"]] for record in prepared if record.get("row") and record["id"] in batch.parties]
    await adopt_existing_customers(session, job, parties, lambda work: _step(session, work, deadline))
    records = prepared
    await _call(session, lambda: rpc.commit_provider_migration_records(session, *_claim_of(job), records), deadline)
    on_commit()
    prepared, size = [], 0
    await enrich_committed_parties(session, job, records, party_chunks, deadline)

  try:
    for chunk in chunks:
      if _now_ms() >= deadline - WRITE_RESERVE_MS:
        break
      try:
        record = await _prepare_record(batch, chunk)
      except Exception as error:
        code = failure_code(error)
        if code == "MIGRATION_DEADLINE" or not code.startswith("MIGRATION_"):
          raise
        record = {"id": chunk["id"], "error": code}
      record_size = _bytes(record)
      if record_size > MAX_BATCH_BYTES:
        record = {"id": chunk["id"], "error": "MIGRATION_INVOICE_TOO_LARGE"}
      if size + record_size > MAX_BATCH_BYTES:
        await commit()
      prepared.append(record)
      size += record_size
  finally:
    # Prepared healthy records survive a later provider failure. Fencing rejects this call if the worker has lost ownership
    # in the meantime.
    await commit()


# ── Link, reconcile, settle ──────────────────────────────────────────────────────────────────────────────────────


def _link_record(chunk: Chunk, report: Mapping[str, Any] | None) -> Record:
  if report is None:
    return {"id": chunk["id"], "error": "MIGRATION_LINK_RESULT_MISSING"}
  record = {"id": chunk["id"], "report": report, "journal_entry_id": report.get("journalEntryId") if report["outcome"] == "linked" else None}
  if report["outcome"] in ("ambiguous", "amountMismatch"):
    # The review keeps what was found, so the wizard can say why the voucher was not linked.
    record["error"] = "MIGRATION_REGISTRATION_REVIEW"
    record["review"] = {
      "kind": "registration",
      "outcome": report["outcome"],
      "bookedSek": report.get("bookedSek"),
      "expectedSek": report.get("expectedSek"),
    }
  return record


async def _followup_batch(session: AsyncSession, job: Job, chunks: Sequence[Chunk], deadline: float) -> None:
  records: list[Record]
  if job["phase"] == "link":
    await pair_migrated_credit_notes(session, job, chunks, deadline)
    inputs = [{**((chunk["receipt"] or {}).get("link") or {}), "invoiceId": chunk["target_id"]} for chunk in chunks]
    linked = await _step(
      session, link_migrated_registration_vouchers(session, company_id=job["company_id"], invoices=inputs, dry_run=True, bounded=True), deadline
    )
    reports = {str(report["invoiceId"]): report for report in reversed(linked["reports"])}
    records = [_link_record(chunk, reports.get(chunk["target_id"])) for chunk in chunks]
  elif job["phase"] == "reconcile":
    result = await _step(
      session,
      reconcile_supplier_invoice_vouchers(
        session,
        company_id=job["company_id"],
        user_id=job["user_id"],
        dry_run=True,
        max_invoices=BATCH_SIZE,
        invoice_ids=[chunk["target_id"] for chunk in chunks],
      ),
      deadline,
    )
    links = {str(link["supplier_invoice_id"]): link for link in reversed(result["links"])}
    reviews = {str(item["supplier_invoice_id"]): item for item in reversed(result["review"])}
    records = [{"id": chunk["id"], "payment": links.get(chunk["target_id"])} for chunk in chunks]
    for record, chunk in zip(records, chunks, strict=True):
      if chunk["target_id"] in reviews:
        record |= {"error": "MIGRATION_PAYMENT_REVIEW", "review": {"kind": "payment", "reason": reviews[chunk["target_id"]]["reason"]}}
  else:
    records = [{"id": chunk["id"]} for chunk in chunks]
  # A link batch in which a foreign-currency invoice takes the SEK amount its verifikat books (report.sourceRate, crm#1039)
  # writes that amount in the same transaction.
  at_source_rate = job["phase"] == "link" and any((record.get("report") or {}).get("sourceRate") for record in records)
  commit = rpc.commit_provider_migration_source_rate_links if at_source_rate else rpc.commit_provider_migration_followup
  await _call(session, lambda: commit(session, *_claim_of(job), records), deadline)


# ── Failures ─────────────────────────────────────────────────────────────────────────────────────────────────────

_DB_CODE: Final = re.compile(r"(?:[0-9A-Z]{5}|PGRST[0-9]{3})")


def _failure_details(error: BaseException) -> dict[str, Any]:
  """Structured facts only. A raw message can quote the row a database error rejected, so it stays out of the log; the class,
  the SQLSTATE, the HTTP status and the provider's numeric code say which layer failed and how. The provider code tells a
  missing Fortnox licence (2001101) from a missing permission (2000663) apart."""
  code = pg_error_code(error) if isinstance(error, DBAPIError) else getattr(error, "code", None)
  status = getattr(error, "status_code", None)
  if not isinstance(status, int):
    status = getattr(error, "status", None)
  provider_code = fortnox_api_error_code(error)
  details: dict[str, Any] = {"errorName": type(error).__name__}
  if isinstance(code, str) and _DB_CODE.fullmatch(code):
    details["dbCode"] = code
  if isinstance(status, int) and not isinstance(status, bool) and 100 <= status <= 599:
    details["httpStatus"] = status
  if provider_code:
    details["providerCode"] = provider_code
  return details


async def _read_migration_refusal(error: Exception, job: Job, connection: ResolvedConsent, deadline: float) -> Exception:
  """Reads only a 403 that classify_provider_error would call a dead grant: a job spans runs and reconnects, so the token is
  asked instead of a run's history (crm#1081). Running out of time defers the step."""
  if failure_code(error) != "PROVIDER_AUTH_EXPIRED":
    return error
  return await within_migration_deadline(read_provider_refusal(error, job["provider"], connection, deadline), deadline)


def _same_source(job: Job, connection: ResolvedConsent) -> ResolvedConsent:
  """A connection the job may import through: its consent still names the job's provider and account."""
  consent = connection["consent"]
  account = re.sub(r"[^A-Za-z0-9]", "", str(consent.get("org_number") or "")) or connection.get("providerCompanyId")
  if consent["provider"] != job["provider"] or account != job["account_key"]:
    raise RuntimeError("MIGRATION_SOURCE_IDENTITY_CHANGED")
  return connection


def _fortnox_refused_token(error: BaseException) -> bool:
  """Whether Fortnox refused the access token itself: its 401 ends the token, which a refresh may cure. A refused register or
  licence, or a consent the database no longer accepts, is not the token's age."""
  return isinstance(error, FortnoxApiError) and error.status_code == 401 and failure_code(error) == "PROVIDER_AUTH_EXPIRED"


# ── The run ──────────────────────────────────────────────────────────────────────────────────────────────────────


def _resource_of(job: Job) -> str | None:
  index = job["resource_index"]
  return job["resources"][index - 1] if 1 <= index <= len(job["resources"]) else None


async def _fetch_register_page(session: AsyncSession, job: Job, connection: ResolvedConsent, resource: str, deadline: float) -> dict[str, Any] | None:
  """One page of a register, or None when the provider refused the register.

  A refusal is the provider's verdict on the register, not a fault: the company's plan lacks the module (2001101), or the user
  who connected lacks the right (2000663 or a 403). Every retry gets the same answer, so the job records the register with
  why and moves on: the others still import, and the wizard names the refused one with its remedy."""
  try:
    return await within_migration_deadline(
      with_execution_deadline(
        deadline,
        "migration-list",
        lambda: provider_data_fetcher.fetch_migration_page(
          job["provider"],
          connection["accessToken"],
          connection.get("providerCompanyId"),
          resource,
          job["next_page"],
          all_supplier_invoices=(job["fiscal_year_scope"] or {}).get("allSupplierInvoices") is True,
        ),
      ),
      deadline,
    )
  except Exception as error:
    if failure_code(await _read_migration_refusal(error, job, connection, deadline)) != "PROVIDER_RESOURCE_FORBIDDEN":
      raise
    reason = provider_refusal_reason(error)
    await _call(session, lambda: rpc.skip_provider_migration_resource(session, *_claim_of(job), resource, job["next_page"], reason), deadline)
    log.warning(
      "migration register refused by the provider: skipped",
      jobId=job["id"],
      resource=resource,
      page=job["next_page"],
      reason=reason,
      **_failure_details(error),
    )
    return None


async def _discover(session: AsyncSession, job: Job, connection: ResolvedConsent, deadline: float) -> None:
  resource, number = _resource_of(job), job["next_page"]
  assert resource is not None
  page = await _fetch_register_page(session, job, connection, resource, deadline)
  if page is None:
    return
  records = []
  for index, dto in enumerate(page["items"]):
    too_large = _bytes(dto) > MAX_BATCH_BYTES / 2
    sealed = seal_migration_payload({"id": dto.get("id"), "migrationError": "MIGRATION_INVOICE_TOO_LARGE"} if too_large else dto)
    records.append({"source_id": dto.get("id") or f"missing:{number}:{index}", **sealed})

  async def save(segment: list[dict[str, Any]], next_page: int | None) -> None:
    await _call(session, lambda: rpc.save_provider_migration_page(session, *_claim_of(job), resource, number, segment, next_page), deadline)

  # Persist bounded segments even when an unpaged upstream returns its entire register. Only the final segment advances the
  # page cursor.
  segment: list[dict[str, Any]] = []
  size = 0
  for record in records:
    record_size = _bytes(record)
    if len(segment) >= MAX_SEGMENT_RECORDS or size + record_size > MAX_BATCH_BYTES:
      await save(segment, 0)
      segment, size = [], 0
    segment.append(record)
    size += record_size
  await save(segment, page["nextPage"])
  declined = {"declined": page["declined"]} if page.get("declined") else {}
  log.info("migration page persisted", jobId=job["id"], resource=resource, page=number, rows=len(records), total=page.get("total"), **declined)


_WAITING_STATE: Final = {"import": "pending", "link": "imported", "reconcile": "linked", "settle": "planned", "completed": "done"}


async def _run_phase(session: AsyncSession, job: Job, connection: ResolvedConsent, deadline: float, on_commit: Callable[[], None]) -> None:
  if job["phase"] == "discover":
    await _discover(session, job, connection, deadline)
    return
  chunks = await _read(
    session,
    deadline,
    f"""SELECT id, resource, source_id, payload, target_id, receipt FROM migration_job_chunks
         WHERE company_id = CAST(:c AS uuid) AND job_id = CAST(:j AS uuid) AND state = :state ORDER BY resource_order, id LIMIT {BATCH_SIZE}""",
    c=job["company_id"],
    j=job["id"],
    state=_WAITING_STATE[job["phase"]],
  )
  if not chunks:
    await _call(session, lambda: rpc.advance_provider_migration_job(session, *_claim_of(job)), deadline)
  elif job["phase"] == "import":
    await _import_batch(session, job, chunks, connection, deadline, on_commit)
  else:
    await _followup_batch(session, job, chunks, deadline)


@dataclass
class _Run:
  session: AsyncSession
  deadline: float
  job: Job
  started: float = field(default_factory=_now_ms)
  batches: int = 0
  moved: bool = False
  """This claim moved the job: a checkpoint, or records an import batch committed before the deadline cut it short."""

  def committed(self) -> None:
    self.moved = True


async def _resolve(run: _Run, *, rejected_access_token: str | None = None) -> ResolvedConsent:
  job, deadline = run.job, run.deadline - WRITE_RESERVE_MS
  if not job["consent_id"]:
    raise RuntimeError("PROVIDER_AUTH_EXPIRED")
  if rejected_access_token is None:
    connection = await _step(run.session, provider_client.resolve_consent(run.session, job["company_id"], job["consent_id"]), deadline)
  else:
    connection = await _step(
      run.session,
      with_execution_deadline(
        deadline,
        "migration-credentials",
        lambda: provider_client.resolve_consent(run.session, job["company_id"], job["consent_id"], rejected_access_token=rejected_access_token),
      ),
      deadline,
    )
  return _same_source(job, connection)


async def _run_job(run: _Run) -> bool:
  """Step the claimed job until the budget is spent or it leaves 'running'. False when the claim is no longer this worker's,
  which a completed job's is not either."""
  session, deadline = run.session, run.deadline - WRITE_RESERVE_MS
  connection = await _resolve(run)
  token_replaced = False
  while _now_ms() < run.deadline - STEP_RESERVE_MS and run.job["state"] == "running":
    job = run.job
    run.started = _now_ms()
    log.info("migration phase started", jobId=job["id"], phase=job["phase"], resource=_resource_of(job), page=job["next_page"])
    try:
      await _run_phase(session, job, connection, deadline, run.committed)
    except Exception as error:
      # A Fortnox access token lasts an hour and is read once per run. A run that starts near the end of the hour meets
      # Fortnox's 401 midway: the token has ended, not the grant. So the run asks once for a token in place of the refused
      # one and repeats the step, which every phase can replay. A refresh starts only with time left to save the pair
      # Fortnox rotates. A refresh Fortnox refuses, or a refusal of the new token, is the connection's answer.
      if token_replaced or not _fortnox_refused_token(error):
        raise
      replacement = await _resolve(run, rejected_access_token=connection["accessToken"])
      if replacement["accessToken"] == connection["accessToken"]:
        raise
      connection = replacement
      token_replaced = True
      log.info("migration token replaced after a refusal", jobId=job["id"], phase=job["phase"])
      continue
    run.batches += 1
    run.moved = True
    log.info("migration phase checkpointed", jobId=job["id"], phase=job["phase"], elapsedMs=round(_now_ms() - run.started))
    current = await _read(
      session,
      deadline,
      """SELECT * FROM migration_jobs WHERE id = CAST(:j AS uuid) AND company_id = CAST(:c AS uuid) AND worker_id = CAST(:w AS uuid)
           AND attempt = :attempt""",
      j=job["id"],
      c=job["company_id"],
      w=job["worker_id"],
      attempt=job["attempt"],
    )
    if not current:
      return False
    run.job = current[0]
  if run.job["state"] == "running":
    if not run.moved:
      raise RuntimeError("MIGRATION_STALLED")
    await _call(session, lambda: rpc.release_provider_migration_job(session, *_claim_of(run.job)), run.deadline)
  return True


_ATTENTION_CODES: Final = frozenset(
  {
    "PROVIDER_AUTH_EXPIRED",
    "PROVIDER_RESOURCE_FORBIDDEN",
    "PROVIDER_LICENSE_MISSING",
    "PROVIDER_API_MODULE_INACTIVE",
    "BOKIO_PLAN_NO_API",
    "MIGRATION_WRITE_FORBIDDEN",
    "MIGRATION_SOURCE_IDENTITY_CHANGED",
    "PERSONNUMMER_ENCRYPTION_NOT_CONFIGURED",
  }
)
"""Failures no retry cures: the job stops for the user at once."""


async def _yield_job(run: _Run, error: Exception) -> None:
  """Hand back a job whose step failed or ran out of time.

  Out of time after moving the job is a deferral: the next claim resumes where this one stopped. Out of time with nothing
  moved is a stall and counts like a failure. A release without a code resets the streak, so a step that always overran the
  budget looped as "running" every minute and never asked the user to act (#115)."""
  job, failed_at = run.job, _now_ms()
  code = failure_code(error)
  if code == "MIGRATION_DEADLINE" and not run.moved:
    code = "MIGRATION_STALLED"
  deferred = code == "MIGRATION_DEADLINE"
  attention = not deferred and (code in _ATTENTION_CODES or job["failures"] >= 4)
  retry_seconds = 0 if deferred else -1 if attention else migration_retry_seconds(job["failures"] + 1)
  try:
    await _call(
      run.session,
      lambda: rpc.release_provider_migration_job(run.session, *_claim_of(job), error_code=None if deferred else code, retry_seconds=retry_seconds),
      run.deadline,
    )
  except Exception as release_error:
    # An unreachable database must not hold the run open. The lease expires and the next worker replays any uncertain commit.
    log.warning("migration release deferred to lease expiry", jobId=job["id"], code=failure_code(release_error))
  # A stall that parks the job reaches error tracking; the user sees the retry card.
  report = log.error if code == "MIGRATION_STALLED" and attention else log.warning
  report(
    "migration yielded",
    jobId=job["id"],
    code=code,
    needsAttention=attention,
    phase=job["phase"],
    resource=_resource_of(job),
    page=job["next_page"],
    elapsedMs=round(failed_at - run.started),
    **_failure_details(error),
  )


async def run_provider_migration_worker(session: AsyncSession, *, job_id: str | None = None, budget_ms: float = MAX_RUN_MS) -> dict[str, int]:
  """runProviderMigrationWorker: `{jobs, batches}` of one run, over the due jobs or `job_id` alone. The minute cron owns
  recovery; a nudge only reduces latency. `session` is the run's own: every step commits on it."""
  deadline = _now_ms() + min(budget_ms, MAX_RUN_MS)
  worker = str(uuid4())
  jobs = batches = 0
  while _now_ms() < deadline - STEP_RESERVE_MS:
    claimed = None
    with suppress(MigrationDeadlineError):
      claimed = await _step(session, rpc.claim_provider_migration_job(session, worker, job_id), deadline - WRITE_RESERVE_MS)
    if claimed is None:
      break
    job = _row(claimed)
    if job["state"] != "running":
      # The claim found the job's lease lapsed for the fifth run in a row with nothing moved, and parked it instead of handing
      # it out: its worker is ended every time, which no release ever recorded. Reported here, once, because the runs that
      # died could not.
      log.error(
        "migration job parked: its worker was ended five runs in a row without moving it",
        jobId=job["id"],
        companyId=job["company_id"],
        provider=job["provider"],
        phase=job["phase"],
        resource=_resource_of(job),
        page=job["next_page"],
        failures=job["failures"],
        code=job["error_code"],
      )
      if job_id:
        break
      continue
    jobs += 1
    run = _Run(session, deadline, job)
    try:
      held = await _run_job(run)
    except Exception as error:
      await _yield_job(run, error)
      batches += run.batches
      break
    batches += run.batches
    if not held or job_id:
      break
  return {"jobs": jobs, "batches": batches}
