"""Collects a company's Fortnox supplier invoice records and drives repair_fortnox_supplier_invoice_numbers, which corrects a
supplier number that still holds the Fortnox löpnummer (crm#1157, step 3a; port of
src/extensions/general/arcim-migration/lib/repair-fortnox-supplier-numbers.ts).

The records come from two places, in this order:

1. The background import's stored payloads (migration_job_chunks): every Fortnox supplier invoice that import listed, sealed
   with its raw Fortnox fields. It needs no Fortnox call, so it also covers a company whose connection has expired.
2. Fortnox itself, when invoices remain that no stored payload covers (imports from the older /migrate path). An expired
   connection is reported, not raised: that company is repaired when it reconnects.

The supplier's number is read from the raw Fortnox field (InvoiceNumber), never from the mapper's invoiceNumber, and a company
whose records carry none is never repaired: that is the field-name guard. The header is the one the import stores
(map_supplier_invoice), so the repair can match an import from before fortnox_number by it.

A company's records go to the repair in one call: it decides crm#1039's reused-number rule and every number one invoice frees
for another on the whole set, in invoice-date order, and writes all of it or nothing. The caller commits."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Literal, NotRequired, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import db_message
from api.common.js_error import js_str
from api.common.zod import js_trim
from api.migration_providers.consent_resolution import resolve_consent
from api.migration_providers.entity_mapper import map_supplier_invoice
from api.migration_providers.fortnox_mapper import map_fortnox_to_supplier_invoice
from api.migration_providers.migration_payload import open_migration_payload
from api.migration_providers.provider_data_fetcher import fetch_migration_page
from api.migration_providers.provider_errors import ConsentResolutionError, is_provider_refusal
from api.supplier_invoices import service as supplier_invoices

_NIL_UUID: Final = "00000000-0000-0000-0000-000000000000"
_MAX_FORTNOX_PAGES: Final = 1000

type RecordSource = Literal["stored_payload", "fortnox"]
type FortnoxFetchState = Literal["not_needed", "skipped", "fetched", "no_consent", "consent_expired", "failed"]
"""not_needed: a stored payload covers every invoice. skipped: the caller asked for stored payloads only. no_consent and
consent_expired: the company is repaired when it reconnects. failed: anything else, with the message."""


class FortnoxNumberRecord(TypedDict):
  given_number: str
  invoice_number: str | None
  invoice_date: str | None
  total: Any
  currency: str | None
  is_credit_note: bool
  source: RecordSource


class RepairActor(TypedDict):
  type: Literal["user", "system"]
  id: str
  label: NotRequired[str]


@dataclass(frozen=True)
class FortnoxRecordCollection:
  company_id: str
  records: list[FortnoxNumberRecord]
  stored: int
  fetched: int
  unreadable: int
  """Stored payloads that could not be opened or carried no löpnummer."""
  uncovered: int
  """Invoices with no fortnox_number, or a fortnox_number no record covers."""
  fortnox: FortnoxFetchState
  fortnox_error: str | None = None

  @property
  def invoice_number_seen(self) -> bool:
    """False when records exist but none carries an InvoiceNumber."""
    return any(js_trim(record["invoice_number"] or "") for record in self.records)


@dataclass(frozen=True)
class NumberChanges:
  """What the repair or its revert reports: the outcomes' counts and each record's or invoice's row."""

  counts: dict[str, int] = field(default_factory=dict)
  rows: list[dict[str, Any]] = field(default_factory=list)
  correlation_id: str | None = None

  @classmethod
  def of(cls, report: Mapping[str, Any]) -> "NumberChanges":
    return cls(report["counts"], report["rows"], report["correlation_id"])


@dataclass(frozen=True)
class CompanyRepairResult:
  company_id: str
  status: Literal["dry_run", "repaired", "frozen", "no_records", "field_missing"]
  collection: FortnoxRecordCollection | None
  changes: NumberChanges = field(default_factory=NumberChanges)


def fortnox_number_record(dto: Mapping[str, Any], company_id: str, source: RecordSource) -> FortnoxNumberRecord | None:
  """One Fortnox record as the repair reads it, or None without a löpnummer."""
  raw = dto.get("_raw") or {}
  given = _stated(raw.get("GivenNumber"))
  if given is None:
    return None
  record: FortnoxNumberRecord = {
    "given_number": given,
    # Trimmed, blank as none: the same value the import stores for it.
    "invoice_number": _stated(raw.get("InvoiceNumber")),
    "invoice_date": None,
    "total": None,
    "currency": None,
    "is_credit_note": False,
    "source": source,
  }
  try:
    # The header exactly as the import stores it: a credit note as magnitudes beside its flag, a missing currency as SEK.
    # Mapped again from the raw Fortnox fields: a stored payload keeps the DTO of its import day, and one sealed before the
    # list's string Total was parsed carries no numeric total (crm#1157).
    invoice = map_supplier_invoice(map_fortnox_to_supplier_invoice(raw), _NIL_UUID, company_id, _NIL_UUID).invoice
  except Exception:
    # No header: the repair then matches nothing on it and reports the record.
    return record
  record["invoice_date"] = invoice["invoice_date"] or None
  record["total"] = invoice["total"]
  record["currency"] = invoice["currency"]
  record["is_credit_note"] = invoice["is_credit_note"] is True
  return record


def _stated(value: Any) -> str | None:
  return None if value is None else js_trim(js_str(value)) or None


def consent_unusable(error: BaseException) -> bool:
  """Whether this error means the provider connection itself cannot be used, as opposed to one failed call."""
  if isinstance(error, ConsentResolutionError):
    return error.status in (401, 403, 404)
  return is_provider_refusal(error)


async def _rows(session: AsyncSession, sql: str, **params: Any) -> Sequence[Any]:
  return (await session.execute(text(sql), params)).all()


async def _stored_records(session: AsyncSession, company_id: str) -> tuple[list[FortnoxNumberRecord], int]:
  chunks = await _rows(
    session,
    """SELECT c.payload FROM migration_job_chunks c JOIN migration_jobs j ON j.id = c.job_id
        WHERE j.company_id = CAST(:c AS uuid) AND j.provider = 'fortnox'
          AND c.company_id = CAST(:c AS uuid) AND c.resource = 'supplierInvoices'
        ORDER BY c.id""",
    c=company_id,
  )
  records: list[FortnoxNumberRecord] = []
  unreadable = 0
  for chunk in chunks:
    try:
      dto = open_migration_payload(chunk.payload)
    except Exception:
      unreadable += 1
      continue
    if dto.get("migrationError"):
      continue
    record = fortnox_number_record(dto, company_id, "stored_payload")
    if record is None:
      unreadable += 1
    else:
      records.append(record)
  return records, unreadable


async def _uncovered_invoices(session: AsyncSession, company_id: str, covered: Sequence[str]) -> int:
  """Invoices no record covers: imports from before fortnox_number, or rows the stored payloads miss."""
  statement = """SELECT count(*) FROM supplier_invoices
                  WHERE company_id = CAST(:c AS uuid) AND (fortnox_number IS NULL OR fortnox_number <> ALL (CAST(:covered AS text[])))"""
  return (await session.execute(text(statement), {"c": company_id, "covered": list(covered)})).scalar_one()


async def live_consent_ids(session: AsyncSession, company_id: str, provider: str) -> list[str]:
  """The company's submitted or accepted consents for the provider, the most recently used first."""
  consents = await _rows(
    session,
    """SELECT id FROM provider_consents WHERE company_id = CAST(:c AS uuid) AND provider = :p AND status IN (0, 1)
        ORDER BY updated_at DESC""",
    c=company_id,
    p=provider,
  )
  return [str(consent.id) for consent in consents]


async def _listed_records(session: AsyncSession, company_id: str, consent_id: str) -> list[FortnoxNumberRecord]:
  # May refresh the access token and store the rotated pair, exactly as a sync does.
  connection = await resolve_consent(session, company_id, consent_id)
  records: list[FortnoxNumberRecord] = []
  page: int | None = 1
  for _ in range(_MAX_FORTNOX_PAGES):
    result = await fetch_migration_page(
      "fortnox", connection["accessToken"], connection.get("providerCompanyId"), "supplierInvoices", page, all_supplier_invoices=True
    )
    records += [record for dto in result["items"] if (record := fortnox_number_record(dto, company_id, "fortnox"))]
    page = result["nextPage"]
    if page is None:
      return records
  raise RuntimeError("FORTNOX_PAGE_LIMIT")


async def _fortnox_records(session: AsyncSession, company_id: str) -> tuple[FortnoxFetchState, list[FortnoxNumberRecord], str | None]:
  consents = await live_consent_ids(session, company_id, "fortnox")
  if not consents:
    return "no_consent", [], None
  last_error: str | None = None
  for consent_id in consents:
    try:
      return "fetched", await _listed_records(session, company_id, consent_id), None
    except Exception as error:
      last_error = db_message(error)
      if not consent_unusable(error):
        return "failed", [], last_error
  return "consent_expired", [], last_error


async def collect_fortnox_records(session: AsyncSession, company_id: str, *, fetch_from_fortnox: bool) -> FortnoxRecordCollection:
  stored, unreadable = await _stored_records(session, company_id)
  by_given: dict[str, FortnoxNumberRecord] = {}
  for record in stored:
    by_given.setdefault(record["given_number"], record)

  uncovered = await _uncovered_invoices(session, company_id, list(by_given))
  fortnox: FortnoxFetchState = "not_needed" if uncovered == 0 else "skipped"
  fortnox_error: str | None = None
  fetched: list[FortnoxNumberRecord] = []
  if uncovered > 0 and fetch_from_fortnox:
    fortnox, fetched, fortnox_error = await _fortnox_records(session, company_id)
    # Fortnox today wins over the stored payload: its number is the current one.
    by_given |= {record["given_number"]: record for record in fetched}
    if fetched:
      uncovered = await _uncovered_invoices(session, company_id, list(by_given))

  return FortnoxRecordCollection(
    company_id=company_id,
    records=list(by_given.values()),
    stored=len(stored),
    fetched=len(fetched),
    unreadable=unreadable,
    uncovered=uncovered,
    fortnox=fortnox,
    fortnox_error=fortnox_error,
  )


def repair_blocker(collection: FortnoxRecordCollection) -> Literal["no_records", "field_missing"] | None:
  """Why a collection must not reach the repair, or None when it may."""
  if not collection.records:
    return "no_records"
  return None if collection.invoice_number_seen else "field_missing"


async def is_migration_reset_source(session: AsyncSession, company_id: str) -> bool:
  return bool(await _rows(session, "SELECT 1 FROM company_migration_resets WHERE source_company_id = CAST(:c AS uuid) LIMIT 1", c=company_id))


def _writing_actor(dry_run: bool, actor: RepairActor | None) -> dict[str, Any] | None:
  if dry_run:
    return None
  if actor is None:
    raise ValueError("A write needs an actor")
  return {**actor}


async def apply_fortnox_number_repair(
  session: AsyncSession,
  company_id: str,
  records: Sequence[FortnoxNumberRecord],
  *,
  dry_run: bool,
  actor: RepairActor | None = None,
  correlation_id: UUID | None = None,
) -> NumberChanges:
  report = await supplier_invoices.repair_fortnox_supplier_invoice_numbers(
    session, UUID(company_id), list(records), _writing_actor(dry_run, actor), dry_run, correlation_id
  )
  return NumberChanges.of(report)


async def repair_fortnox_supplier_numbers(
  session: AsyncSession,
  company_id: str,
  *,
  dry_run: bool,
  fetch_from_fortnox: bool,
  actor: RepairActor | None = None,
  correlation_id: UUID | None = None,
) -> CompanyRepairResult:
  """The whole repair for one company: frozen check, collection, field-name guard, then the repair."""
  if await is_migration_reset_source(session, company_id):
    return CompanyRepairResult(company_id, "frozen", None)
  collection = await collect_fortnox_records(session, company_id, fetch_from_fortnox=fetch_from_fortnox)
  blocker = repair_blocker(collection)
  if blocker is not None:
    return CompanyRepairResult(company_id, blocker, collection)
  changes = await apply_fortnox_number_repair(session, company_id, collection.records, dry_run=dry_run, actor=actor, correlation_id=correlation_id)
  return CompanyRepairResult(company_id, "dry_run" if dry_run else "repaired", collection, changes)


async def corrected_companies(session: AsyncSession, repair_correlation_id: UUID) -> list[str]:
  """The companies one repair run changed, by its correlation id."""
  changed = await _rows(
    session,
    """SELECT company_id FROM processing_history WHERE correlation_id = :run AND event_type = 'SupplierInvoiceNumberCorrected'
        GROUP BY company_id ORDER BY min(seq)""",
    run=repair_correlation_id,
  )
  return [str(row.company_id) for row in changed]


async def revert_fortnox_number_repair(
  session: AsyncSession, company_id: str, repair_correlation_id: UUID, *, dry_run: bool, actor: RepairActor | None = None
) -> NumberChanges:
  """Undoes one repair run for one company: every invoice still holding what the run wrote gets its number and payment
  reference from before the run back, in reverse write order. A dry run reports the same, writing nothing."""
  report = await supplier_invoices.revert_fortnox_supplier_invoice_numbers(
    session, UUID(company_id), repair_correlation_id, _writing_actor(dry_run, actor), dry_run
  )
  return NumberChanges.of(report)
