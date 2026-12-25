"""Ports of two purchasing RPCs (db_objects: purchasing, python_service), from accounted_public_schema.sql:

- `repair_fortnox_supplier_invoice_numbers(p_company_id, p_rows, p_actor, p_dry_run, p_correlation_id)`
  (20261013133930, crm#1157): puts the supplier's own number on invoices the Fortnox import stored under their
  löpnummer, by crm#1039's rule: one live invoice per supplier holds a number, a later one keeps it as its payment
  reference.
- `revert_fortnox_supplier_invoice_numbers(p_company_id, p_correlation_id, p_actor, p_dry_run)`: undoes one repair run
  from its processing_history events, in reverse write order.

The SQL kept its plan in a temporary table; here the company's invoices are read once and the plan is a list. Postgres
still parses the caller's records and sorts their numbers, so its casts, errors and collation decide.
"""

import json
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from api.supplier_invoices.rpc_common import RpcRaise

_NOT_LIVE = ("credited", "reversed")
_MOVED = ("corrected", "reused_number")

_RECORDS = text("""
  SELECT r.*, rank() OVER (ORDER BY r.given) AS given_rank
    FROM (
      SELECT e.ord::integer AS ord,
             NULLIF(btrim(e.value->>'given_number'), '') AS given,
             CASE WHEN btrim(e.value->>'given_number') ~ '^[0-9]{1,30}$' THEN btrim(e.value->>'given_number')::numeric END AS given_num,
             NULLIF(e.value->>'invoice_date', '')::date AS rec_date,
             NULLIF(e.value->>'total', '')::numeric AS rec_total,
             NULLIF(btrim(e.value->>'currency'), '') AS rec_currency,
             COALESCE((e.value->>'is_credit_note')::boolean, false) AS rec_credit,
             CASE WHEN COALESCE(e.value->>'invoice_number', '') ~ '[^[:space:]]' THEN e.value->>'invoice_number' END AS new_number,
             e.value->>'source' AS source
        FROM jsonb_array_elements(CAST(:rows AS jsonb)) WITH ORDINALITY AS e(value, ord)
    ) r
   ORDER BY r.ord
""")

_INVOICES = """
  SELECT id, supplier_id, status, invoice_date, total, currency, is_credit_note, supplier_invoice_number, payment_reference, fortnox_number
    FROM supplier_invoices
   WHERE company_id = :company_id
   ORDER BY id
"""

_REFERENCES_USED = text("""
  SELECT x.invoice_id, x.source, x.status, x.date
    FROM (
      SELECT i.supplier_invoice_id AS invoice_id, 'payment_file' AS source, b.status, i.payment_date::text AS date, btrim(i.reference) AS reference
        FROM supplier_payment_batch_items i
        JOIN supplier_payment_batches b ON b.id = i.batch_id
       WHERE i.company_id = :company_id AND i.reference_type = 'invoice_number' AND i.supplier_invoice_id = ANY(:ids)
      UNION ALL
      SELECT o.supplier_invoice_id, 'payment_order', o.status, o.requested_execution_date::text, btrim(o.reference)
        FROM payment_orders o
       WHERE o.company_id = :company_id AND o.reference_type = 'message' AND o.supplier_invoice_id = ANY(:ids)
    ) x
    JOIN unnest(CAST(:ids AS uuid[]), CAST(:givens AS text[])) AS t(id, given) ON t.id = x.invoice_id AND t.given = x.reference
   ORDER BY x.date, x.source
""")

_LOG_EVENT = text("""
  INSERT INTO processing_history (company_id, correlation_id, causation_id, aggregate_type, aggregate_id, event_type, payload, actor, occurred_at)
  VALUES (:company_id, :correlation_id, :causation_id, 'SupplierInvoice', :invoice_id, :event_type, CAST(:payload AS jsonb), CAST(:actor AS jsonb), now())
""")


@dataclass(frozen=True)
class _Invoice:
  id: UUID
  supplier_id: UUID | None
  status: str
  invoice_date: date | None
  total: Decimal | None
  currency: str | None
  is_credit_note: bool | None
  supplier_invoice_number: str | None
  payment_reference: str | None
  fortnox_number: str | None

  @property
  def live(self) -> bool:
    return self.status not in _NOT_LIVE


@dataclass
class _Record:
  ord: int
  given: str | None
  given_num: Decimal | None
  rec_date: date | None
  rec_total: Decimal | None
  rec_currency: str | None
  rec_credit: bool
  new_number: str | None
  source: str | None
  given_rank: int
  target: _Invoice | None = None
  outcome: str | None = None
  stamp: bool = False
  final_number: str | None = None
  final_reference: str | None = None
  seq: int | None = None

  def same_header(self, invoice: _Invoice) -> bool:
    return (invoice.invoice_date, invoice.total, invoice.currency, invoice.is_credit_note) == (
      self.rec_date,
      self.rec_total,
      self.rec_currency,
      self.rec_credit,
    )


def _require_actor(rpc: str, actor: dict[str, Any] | None) -> None:
  if not isinstance(actor, dict) or any(actor.get(key) in (None, "") for key in ("type", "id")):
    raise RpcRaise(f"{rpc}: p_actor {{type, id}} is required for a write", "22023")


async def _refuse_reset_source(session: AsyncSession, rpc: str, company_id: UUID) -> None:
  found = await session.execute(text("SELECT 1 FROM company_migration_resets WHERE source_company_id = :c LIMIT 1"), {"c": company_id})
  if found.scalar_one_or_none() is not None:
    raise RpcRaise(f"{rpc}: company {company_id} is a migration-reset source and stays frozen", "55000")


def _find_targets(records: list[_Record], invoices: list[_Invoice]) -> None:
  """Every record to its invoice, and every outcome no other record affects."""
  by_fortnox = {invoice.fortnox_number: invoice for invoice in invoices if invoice.fortnox_number is not None}
  unstamped: defaultdict[str, list[_Invoice]] = defaultdict(list)
  for invoice in invoices:
    if invoice.fortnox_number is None and invoice.supplier_invoice_number is not None:
      unstamped[invoice.supplier_invoice_number].append(invoice)

  seen: set[str] = set()
  for record in records:
    if record.given is None or record.given in seen:
      record.outcome = "invalid_row"
      continue
    seen.add(record.given)
    invoice = by_fortnox.get(record.given)
    if invoice is None:
      # Imported before fortnox_number: the löpnummer is its supplier number, and only the same header makes it this record.
      numbered = unstamped.get(record.given, [])
      matches = [candidate for candidate in numbered if record.same_header(candidate)]
      if len(matches) != 1:
        record.outcome = "ambiguous" if matches else "header_mismatch" if numbered else "not_found"
        continue
      invoice = matches[0]
    record.target = invoice
    if not record.same_header(invoice):
      record.outcome = "header_mismatch"
      continue
    if record.new_number is None:
      record.outcome = "no_supplier_number"
    elif invoice.supplier_invoice_number == record.new_number:
      record.outcome = "already_correct"
    elif invoice.supplier_invoice_number != record.given:
      record.outcome = "changed_by_user"
    else:
      record.outcome = "pending"
    record.stamp = invoice.fortnox_number is None and record.outcome in ("no_supplier_number", "already_correct")


def _decide(record: _Record, target: _Invoice, records: list[_Record], siblings: list[_Invoice]) -> str | None:
  """The outcome of a record that changes a number, on the state the run leaves behind so far; None while an invoice
  holding the number is itself undecided. `siblings` are the supplier's other live invoices."""
  if not target.live:
    return "corrected"  # Outside the unique number rule: nothing can hold the number against it.
  outcome_of = {other.target.id: other.outcome for other in records if other.target is not None}
  if any(s.supplier_invoice_number == record.new_number and outcome_of.get(s.id) == "pending" for s in siblings):
    return None

  staying = [s for s in siblings if outcome_of.get(s.id) not in _MOVED]
  moved = [
    (other, other.target)
    for other in records
    if other.outcome in _MOVED
    and other.target is not None
    and other.target.live
    and other.target.supplier_id == target.supplier_id
    and target.supplier_id is not None
  ]
  holder_dates = [s.invoice_date for s in staying if s.supplier_invoice_number == record.new_number]
  holder_dates += [invoice.invoice_date for other, invoice in moved if other.final_number == record.new_number]
  if not holder_dates:
    return "corrected"
  # An invoice already stored with the number as its payment reference on the same date is the same invoice too.
  referenced_same_day = any(
    s.supplier_invoice_number is None and s.payment_reference == record.new_number and s.invoice_date == target.invoice_date for s in staying
  ) or any(other.final_reference == record.new_number and invoice.invoice_date == target.invoice_date for other, invoice in moved)
  other_reference = bool(target.payment_reference) and target.payment_reference != record.new_number
  if holder_dates[0] == target.invoice_date or referenced_same_day or other_reference:
    return "number_taken"
  return "reused_number"


def _decide_changes(records: list[_Record], invoices: list[_Invoice]) -> None:
  """The records that change a number, earliest invoice first (crm#1039's rule). A pass that decides nothing ends it."""
  live_of_supplier: defaultdict[UUID, list[_Invoice]] = defaultdict(list)
  for invoice in invoices:
    if invoice.live and invoice.supplier_id is not None:
      live_of_supplier[invoice.supplier_id].append(invoice)

  pending = [(record, record.target) for record in records if record.outcome == "pending" and record.target is not None]
  pending.sort(
    key=lambda item: (
      item[1].invoice_date or date.max,
      item[1].invoice_date is None,
      item[0].given_num is None,
      item[0].given_num or Decimal(0),
      item[0].given_rank,
    )
  )
  records_of_supplier: defaultdict[UUID | None, list[_Record]] = defaultdict(list)
  for record in records:
    if record.target is not None:
      records_of_supplier[record.target.supplier_id].append(record)

  seq = 0
  progress = True
  while progress:
    progress = False
    waiting = []
    for record, target in pending:
      siblings = [s for s in live_of_supplier[target.supplier_id] if s.id != target.id] if target.supplier_id is not None else []
      outcome = _decide(record, target, records_of_supplier[target.supplier_id], siblings)
      if outcome is None:
        waiting.append((record, target))
        continue
      progress = True
      seq += 1
      record.outcome = outcome
      record.seq = seq
      record.final_number = record.new_number if outcome == "corrected" else None
      record.final_reference = record.new_number if outcome == "reused_number" else None
      record.stamp = outcome in _MOVED and target.fortnox_number is None
    pending = waiting
  # Still waiting when nothing moves any more (two invoices each holding the other's number): left alone.
  for record, _ in pending:
    record.outcome = "number_taken"


async def _write(session: AsyncSession, company_id: UUID, correlation_id: UUID, actor: dict[str, Any] | None, records: list[_Record]) -> None:
  """In decision order: a number is taken only after the invoice that held it has moved off it."""
  moved = [(record, record.target) for record in records if record.outcome in _MOVED and record.target is not None]
  for record, target in sorted(moved, key=lambda item: item[0].seq or 0):
    written = (
      await session.execute(
        text("""
          UPDATE supplier_invoices
             SET supplier_invoice_number = :number,
                 payment_reference = COALESCE(CAST(:reference AS text), payment_reference),
                 fortnox_number = COALESCE(fortnox_number, :given)
           WHERE id = :id AND company_id = :c AND supplier_invoice_number = :given
          RETURNING id
        """),
        {"number": record.final_number, "reference": record.final_reference, "given": record.given, "id": target.id, "c": company_id},
      )
    ).all()
    if len(written) != 1:
      raise RpcRaise(f"repair_fortnox_supplier_invoice_numbers: invoice {target.id} changed during the run", "40001")
    payload = {
      "issue": "crm#1157",
      "rule": "reused_number_as_payment_reference" if record.outcome == "reused_number" else "fortnox_lopnummer_as_supplier_number",
      "fortnox_number": record.given,
      "source": record.source,
      "seq": record.seq,  # The write order: a revert goes back in reverse.
      "before": {
        "supplier_invoice_number": target.supplier_invoice_number,
        "payment_reference": target.payment_reference,
        "fortnox_number": target.fortnox_number,
      },
      "after": {
        "supplier_invoice_number": record.final_number,
        "payment_reference": record.final_reference if record.final_reference is not None else target.payment_reference,
        "fortnox_number": target.fortnox_number if target.fortnox_number is not None else record.given,
      },
    }
    await session.execute(
      _LOG_EVENT,
      {
        "company_id": company_id,
        "correlation_id": correlation_id,
        "causation_id": None,
        "invoice_id": target.id,
        "event_type": "SupplierInvoiceNumberCorrected",
        "payload": json.dumps(payload),
        "actor": json.dumps(actor, default=str),
      },
    )
  stamped = [(r.target.id, r.given) for r in records if r.stamp and r.target is not None and r.outcome in ("already_correct", "no_supplier_number")]
  if stamped:
    await session.execute(
      text("""
        UPDATE supplier_invoices si SET fortnox_number = t.given
          FROM unnest(CAST(:ids AS uuid[]), CAST(:givens AS text[])) AS t(id, given)
         WHERE si.id = t.id AND si.company_id = :c AND si.fortnox_number IS NULL
      """),
      {"ids": [i for i, _ in stamped], "givens": [given for _, given in stamped], "c": company_id},
    )


async def _references_used(session: AsyncSession, company_id: UUID, records: list[_Record]) -> dict[UUID, list[dict[str, Any]]]:
  """Payments made with the löpnummer as their reference, of the invoices whose number is another one."""
  asked = [(r.target.id, r.given) for r in records if r.target is not None and r.new_number != r.given]
  used: defaultdict[UUID, list[dict[str, Any]]] = defaultdict(list)
  if asked:
    params = {"company_id": company_id, "ids": [i for i, _ in asked], "givens": [given for _, given in asked]}
    for row in (await session.execute(_REFERENCES_USED, params)).all():
      used[row.invoice_id].append({"source": row.source, "status": row.status, "date": row.date})
  return used


async def repair_fortnox_supplier_invoice_numbers(
  session: AsyncSession, company_id: UUID | None, rows: Any, actor: dict[str, Any] | None, dry_run: bool = True, correlation_id: UUID | None = None
) -> dict[str, Any]:
  rpc = "repair_fortnox_supplier_invoice_numbers"
  if company_id is None:
    raise RpcRaise(f"{rpc}: p_company_id is required, this never runs across companies", "22023")
  if not isinstance(rows, list):
    raise RpcRaise(f"{rpc}: p_rows must be a json array", "22023")
  if not dry_run:
    _require_actor(rpc, actor)
  await _refuse_reset_source(session, rpc, company_id)

  run_id = correlation_id or uuid4()
  async with session.begin_nested():
    # A write decides and writes against one state of the company's invoices: an edit or a payment that starts
    # meanwhile waits for it.
    lock = "" if dry_run else " FOR UPDATE"
    invoices = [_Invoice(**row) for row in (await session.execute(text(_INVOICES + lock), {"company_id": company_id})).mappings()]
    records = [_Record(**row) for row in (await session.execute(_RECORDS, {"rows": json.dumps(rows, default=str)})).mappings()]
    _find_targets(records, invoices)
    _decide_changes(records, invoices)
    if not dry_run:
      await _write(session, company_id, run_id, actor, records)
    used = await _references_used(session, company_id, records)

  return {
    "company_id": str(company_id),
    "dry_run": dry_run,
    "correlation_id": None if dry_run else str(run_id),
    "counts": dict(Counter(record.outcome for record in records)),
    "rows": [
      {
        "given_number": record.given,
        "invoice_id": str(record.target.id) if record.target is not None else None,
        "outcome": record.outcome,
        "old_number": record.target.supplier_invoice_number if record.target is not None else None,
        "new_number": record.new_number,
        "payment_reference": record.final_reference,
        "stamped": record.stamp,
        "old_reference_used": used.get(record.target.id, []) if record.target is not None else [],
      }
      for record in records
    ],
  }


async def _revert_event(
  session: AsyncSession, company_id: UUID, reverted_id: UUID, run_id: UUID, actor: dict[str, Any] | None, dry_run: bool, event: Any
) -> str:
  before = event.payload.get("before") or {}
  after = event.payload.get("after") or {}
  try:
    async with session.begin_nested():
      written = (
        await session.execute(
          text("""
            UPDATE supplier_invoices SET supplier_invoice_number = :number, payment_reference = :reference
             WHERE id = :id AND company_id = :c
               AND supplier_invoice_number IS NOT DISTINCT FROM CAST(:after_number AS text)
               AND payment_reference IS NOT DISTINCT FROM CAST(:after_reference AS text)
            RETURNING id
          """),
          {
            "number": before.get("supplier_invoice_number"),
            "reference": before.get("payment_reference"),
            "after_number": after.get("supplier_invoice_number"),
            "after_reference": after.get("payment_reference"),
            "id": event.aggregate_id,
            "c": company_id,
          },
        )
      ).all()
      if not written:
        return "changed_since"
      if not dry_run:
        columns = ("supplier_invoice_number", "payment_reference")
        payload = {
          "issue": "crm#1157",
          "reverted_correlation_id": str(reverted_id),
          "reverted_event_id": str(event.event_id),
          "fortnox_number": event.payload.get("fortnox_number"),
          "before": {key: after.get(key) for key in columns},
          "after": {key: before.get(key) for key in columns},
        }
        await session.execute(
          _LOG_EVENT,
          {
            "company_id": company_id,
            "correlation_id": run_id,
            "causation_id": event.event_id,
            "invoice_id": event.aggregate_id,
            "event_type": "SupplierInvoiceNumberCorrectionReverted",
            "payload": json.dumps(payload),
            "actor": json.dumps(actor, default=str),
          },
        )
  except IntegrityError as e:
    if getattr(e.orig, "sqlstate", None) != "23505":
      raise
    return "number_taken"
  return "reverted"


async def revert_fortnox_supplier_invoice_numbers(
  session: AsyncSession, company_id: UUID | None, correlation_id: UUID | None, actor: dict[str, Any] | None, dry_run: bool = True
) -> dict[str, Any]:
  rpc = "revert_fortnox_supplier_invoice_numbers"
  if company_id is None or correlation_id is None:
    raise RpcRaise(f"{rpc}: p_company_id and p_correlation_id are required", "22023")
  if not dry_run:
    _require_actor(rpc, actor)
  await _refuse_reset_source(session, rpc, company_id)

  run_id = uuid4()
  report: list[dict[str, Any]] = []
  # A dry run makes the same writes and rolls them back, so its report includes every conflict a write would meet.
  async with session.begin_nested() as savepoint:
    if not dry_run:
      await session.execute(text("SELECT 1 FROM supplier_invoices WHERE company_id = :c FOR UPDATE"), {"c": company_id})
    events = (
      await session.execute(
        text("""
          SELECT event_id, aggregate_id, payload FROM processing_history
           WHERE company_id = :c AND correlation_id = :run AND event_type = 'SupplierInvoiceNumberCorrected'
           ORDER BY (payload->>'seq')::integer DESC NULLS LAST, seq DESC
        """),
        {"c": company_id, "run": correlation_id},
      )
    ).all()
    for event in events:
      report.append(
        {
          "invoice_id": str(event.aggregate_id),
          "fortnox_number": event.payload.get("fortnox_number"),
          "outcome": await _revert_event(session, company_id, correlation_id, run_id, actor, dry_run, event),
          "current": event.payload.get("after"),
          "restore": event.payload.get("before"),
        }
      )
    if dry_run:
      await savepoint.rollback()

  return {
    "company_id": str(company_id),
    "dry_run": dry_run,
    "reverted_correlation_id": str(correlation_id),
    "correlation_id": None if dry_run else str(run_id),
    "counts": dict(Counter(row["outcome"] for row in report)),
    "rows": report,
  }
