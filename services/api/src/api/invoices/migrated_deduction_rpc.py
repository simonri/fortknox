"""apply_migrated_invoice_deduction and revert_migrated_invoice_deduction (python_service ports of the SQL functions of those
names): the deduction of a migrated invoice, or only its status, written onto the invoice and its work rows in one savepoint, and
taken off again once its voucher is reversed, each with the InvoiceDeductionMigrated event. The invoice row is the lock; every
refusal comes before the first write. A database error is an RpcError.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import today_iso_stockholm
from api.common.db import current_db_context
from api.customers.rot_rut_outstanding import rot_rut_customer_outstanding
from api.invoices.complete_invoice_rows import _caller_may_write, _function_timeouts
from api.invoices.paid_events import paid_at_from_date
from api.parties.rpc import as_rpc

if TYPE_CHECKING:  # the planner reads api.salary, which imports the engine that runs this module's revert as a reversal hook
  from api.invoices.migrated_deduction_plan import PlanExpected, PlannedItemDeduction

# The codes the RPC answers a refusal with.
type MigratedDeductionRefusal = Literal[
  "FORBIDDEN",
  "INVOICE_NOT_FOUND",
  "NOT_AN_OPEN_INVOICE",
  "DRIFT",
  "CURRENCY",
  "HELD_BY_REQUEST",
  "ALREADY_HAS_DEDUCTION",
  "DEDUCTION_INVALID",
  "DEDUCTION_EXCEEDS_REMAINING",
  "ITEMS_MISMATCH",
  "PERSONNUMMER_MISSING",
  "PAYMENT_DATE_MISSING",
  "VOUCHER_INVALID",
  "STATUS_NOT_REPAIRABLE",
]

_PROVIDERS = ("fortnox", "visma", "briox", "bokio", "bjornlunden", "wint")


@dataclass(frozen=True, slots=True)
class MigratedDeductionTrail:
  """`correlation_id`: one id per run, so its events read as one batch."""

  provider: str
  consent_id: str | None
  correlation_id: str | None


@dataclass(frozen=True, slots=True)
class MigratedDeduction:
  """p_deduction: the deduction with its personnummer already encrypted."""

  deduction_type: str
  deduction_total: Decimal
  personnummer_encrypted: str
  personnummer_last4: str
  paid_on: str | None
  items: Sequence[PlannedItemDeduction]


@dataclass(frozen=True, slots=True)
class MigratedDeductionResult:
  """`applied` False: a dry run, or an earlier run already wrote it. `code` when refused."""

  ok: bool
  code: MigratedDeductionRefusal | None = None
  applied: bool = False
  status: str = ""
  remaining_amount: Decimal | None = None


def _refused(code: MigratedDeductionRefusal) -> MigratedDeductionResult:
  return MigratedDeductionResult(ok=False, code=code)


async def _exists(session: AsyncSession, sql: str, params: dict[str, Any]) -> bool:
  return bool((await session.execute(text(f"SELECT EXISTS ({sql})"), params)).scalar_one())


async def _items_refusal(session: AsyncSession, invoice_id: Any, deduction: MigratedDeduction) -> MigratedDeductionRefusal | None:
  """Every work row must be this invoice's own, unchanged since the preview, and claim no more than its own price including
  moms; together they are the deduction."""
  rows = {
    str(row.id): row
    for row in await session.execute(
      text("SELECT id, line_type, line_total, vat_amount FROM invoice_items WHERE invoice_id = CAST(:i AS uuid)"), {"i": str(invoice_id)}
    )
  }
  seen: set[str] = set()
  for item in deduction.items:
    row = rows.get(item.id)
    if row is None or item.id in seen or row.line_type == "text" or row.line_total != item.line_total or row.vat_amount != item.vat_amount:
      return "ITEMS_MISMATCH"
    if item.deduction_amount < 0 or item.deduction_amount > row.line_total + row.vat_amount or not item.work_type:
      return "DEDUCTION_INVALID"
    seen.add(item.id)
  if sum((item.deduction_amount for item in deduction.items), Decimal(0)) != deduction.deduction_total:
    return "DEDUCTION_INVALID"
  return None


async def _voucher_moved_deduction(session: AsyncSession, company_id: Any, invoice_id: Any, journal_entry_id: Any, amount: Decimal) -> bool:
  """The voucher moved exactly the deduction from 1510 to 1513."""
  if journal_entry_id is None:
    return False
  if not await _live_voucher(session, company_id, invoice_id, journal_entry_id):
    return False
  moved = (
    await session.execute(
      text("""
        SELECT COALESCE(sum(debit_amount) FILTER (WHERE account_number = '1513'), 0) AS debit_1513,
               COALESCE(sum(credit_amount) FILTER (WHERE account_number = '1510'), 0) AS credit_1510,
               count(*) FILTER (WHERE NOT (
                 (account_number = '1513' AND COALESCE(credit_amount, 0) = 0) OR (account_number = '1510' AND COALESCE(debit_amount, 0) = 0)
               )) AS other_lines
          FROM journal_entry_lines WHERE journal_entry_id = CAST(:je AS uuid)
      """),
      {"je": str(journal_entry_id)},
    )
  ).one()
  return moved.debit_1513 == amount and moved.credit_1510 == amount and moved.other_lines == 0


async def _live_voucher(session: AsyncSession, company_id: Any, invoice_id: Any, journal_entry_id: Any) -> bool:
  return await _exists(
    session,
    """
      SELECT 1 FROM journal_entries
       WHERE id = CAST(:je AS uuid) AND company_id = CAST(:c AS uuid) AND source_type = 'rot_rut_reclassification'
         AND source_id = CAST(:i AS uuid) AND status = 'posted'
    """,
    {"je": str(journal_entry_id), "c": str(company_id), "i": str(invoice_id)},
  )


async def _held_by_request(session: AsyncSession, company_id: Any, invoice_id: Any) -> bool:
  """A begäran made here that is neither cancelled nor rejected holds the invoice."""
  return await _exists(
    session,
    """
      SELECT 1 FROM rot_rut_payout_request_items i JOIN rot_rut_payout_requests r ON r.id = i.request_id
       WHERE i.invoice_id = CAST(:i AS uuid) AND r.company_id = CAST(:c AS uuid) AND r.status NOT IN ('cancelled', 'rejected')
    """,
    {"i": str(invoice_id), "c": str(company_id)},
  )


@as_rpc
async def apply_migrated_invoice_deduction(
  session: AsyncSession,
  company_id: Any,
  invoice_id: Any,
  *,
  expected: PlanExpected,
  deduction: MigratedDeduction | None,
  journal_entry_id: Any,
  dry_run: bool,
  trail: MigratedDeductionTrail,
) -> MigratedDeductionResult:
  """`deduction` None is the status-only mode: a part-paid import the provider left at sent becomes partially_paid. A dry run
  checks everything but the voucher and writes nothing."""
  async with _function_timeouts(session, "2s"):
    return await _apply(session, company_id, invoice_id, expected, deduction, journal_entry_id, dry_run, trail)


async def _apply(
  session: AsyncSession,
  company_id: Any,
  invoice_id: Any,
  expected: PlanExpected,
  deduction: MigratedDeduction | None,
  journal_entry_id: Any,
  dry_run: bool,
  trail: MigratedDeductionTrail,
) -> MigratedDeductionResult:
  if not await _caller_may_write(session, company_id):
    return _refused("FORBIDDEN")

  ids = {"i": str(invoice_id), "c": str(company_id)}
  invoice = (await session.execute(text("SELECT * FROM invoices WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid) FOR UPDATE"), ids)).one_or_none()
  if invoice is None:
    return _refused("INVOICE_NOT_FOUND")
  paid = invoice.paid_amount or Decimal(0)

  # Idempotency: a deduction already written by this voucher is done.
  already = MigratedDeductionResult(ok=True, status=invoice.status, remaining_amount=invoice.remaining_amount)
  if deduction is not None and (invoice.deduction_total or 0) > 0:
    if journal_entry_id is not None and await _live_voucher(session, company_id, invoice_id, journal_entry_id):
      return already
    return _refused("ALREADY_HAS_DEDUCTION")
  if deduction is None and invoice.status == "partially_paid":
    return already

  if invoice.document_type != "invoice" or invoice.credited_invoice_id is not None or (invoice.total or 0) <= 0:
    return _refused("NOT_AN_OPEN_INVOICE")

  # Drift: the plan holds only for the state the preview saw.
  counts = (
    await session.execute(
      text("""
        SELECT (SELECT count(*) FROM invoice_items WHERE invoice_id = CAST(:i AS uuid)) AS items,
               (SELECT count(*) FROM invoice_payments WHERE invoice_id = CAST(:i AS uuid)) AS payments
      """),
      {"i": ids["i"]},
    )
  ).one()
  if (invoice.status, invoice.total, paid, counts.payments, counts.items) != (
    expected.status,
    expected.total,
    expected.paid_amount,
    expected.payment_count,
    expected.item_count,
  ):
    return _refused("DRIFT")

  paid_at: str | None = None
  if deduction is None:
    if invoice.status not in ("sent", "overdue") or not 0 < paid < invoice.total:
      return _refused("STATUS_NOT_REPAIRABLE")
    remaining = rot_rut_customer_outstanding(invoice.total, paid, invoice.deduction_total, invoice.deduction_reclaimed_total)
    status = "partially_paid"
  else:
    refusal = await _deduction_refusal(session, company_id, invoice, paid, deduction)
    if refusal:
      return _refused(refusal)
    remaining = rot_rut_customer_outstanding(invoice.total, paid, deduction.deduction_total, invoice.deduction_reclaimed_total)
    if remaining > 0:
      status = "partially_paid" if paid > 0 else invoice.status
    else:
      # The buyer has paid their whole share: the invoice is paid, on the day that payment arrived, which the begäran reports
      # to Skatteverket.
      if not deduction.paid_on or deduction.paid_on > today_iso_stockholm():
        return _refused("PAYMENT_DATE_MISSING")
      status = "paid"
      paid_at = paid_at_from_date(deduction.paid_on)

  if dry_run:
    return MigratedDeductionResult(ok=True, status=status, remaining_amount=remaining)

  if deduction is None:
    await session.execute(
      text("UPDATE invoices SET status = :status, remaining_amount = :remaining WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid)"),
      {**ids, "status": status, "remaining": remaining},
    )
  else:
    if not await _voucher_moved_deduction(session, company_id, invoice_id, journal_entry_id, deduction.deduction_total):
      return _refused("VOUCHER_INVALID")
    await _write_deduction(session, ids, deduction, status, remaining, paid_at)

  await _record(session, company_id, invoice, deduction, journal_entry_id, status, remaining, trail)
  return MigratedDeductionResult(ok=True, applied=True, status=status, remaining_amount=remaining)


async def _deduction_refusal(
  session: AsyncSession, company_id: Any, invoice: Any, paid: Decimal, deduction: MigratedDeduction
) -> MigratedDeductionRefusal | None:
  if invoice.status not in ("sent", "overdue", "partially_paid"):
    return "NOT_AN_OPEN_INVOICE"
  if (invoice.currency or "SEK").upper() != "SEK":
    return "CURRENCY"
  params = {"i": str(invoice.id)}
  if await _held_by_request(session, company_id, invoice.id):
    return "HELD_BY_REQUEST"
  if await _exists(session, "SELECT 1 FROM invoice_items WHERE invoice_id = CAST(:i AS uuid) AND deduction_type IS NOT NULL", params):
    return "ALREADY_HAS_DEDUCTION"
  total = deduction.deduction_total
  if deduction.deduction_type not in ("rot", "rut", "gron_teknik") or total <= 0 or total != total.to_integral_value() or not deduction.items:
    return "DEDUCTION_INVALID"
  if not deduction.personnummer_encrypted or not re.fullmatch(r"[0-9]{4}", deduction.personnummer_last4 or ""):
    return "PERSONNUMMER_MISSING"
  refusal = await _items_refusal(session, invoice.id, deduction)
  if refusal:
    return refusal
  return "DEDUCTION_EXCEEDS_REMAINING" if total > invoice.total - paid else None


async def _write_deduction(
  session: AsyncSession, ids: dict[str, str], deduction: MigratedDeduction, status: str, remaining: Decimal, paid_at: str | None
) -> None:
  await session.execute(
    text("""
      UPDATE invoice_items
         SET deduction_type = :type, deduction_amount = :amount, labor_hours = :hours, work_type = :work_type,
             housing_designation = :housing, apartment_number = :apartment, brf_org_number = :brf
       WHERE id = CAST(:item AS uuid) AND invoice_id = CAST(:i AS uuid)
    """),
    [
      {
        "item": item.id,
        "i": ids["i"],
        "type": deduction.deduction_type,
        "amount": item.deduction_amount,
        "hours": item.labor_hours,
        "work_type": item.work_type,
        "housing": item.housing_designation or None,
        "apartment": item.apartment_number or None,
        "brf": item.brf_org_number or None,
      }
      for item in deduction.items
    ],
  )
  await session.execute(
    text("""
      UPDATE invoices
         SET deduction_total = :total, deduction_personnummer_encrypted = :encrypted, deduction_personnummer_last4 = :last4,
             remaining_amount = :remaining, status = :status, paid_at = COALESCE(CAST(CAST(:paid_at AS text) AS timestamptz), paid_at)
       WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid)
    """),
    {
      **ids,
      "total": deduction.deduction_total,
      "encrypted": deduction.personnummer_encrypted,
      "last4": deduction.personnummer_last4,
      "remaining": remaining,
      "status": status,
      "paid_at": paid_at,
    },
  )


def _actor(session: AsyncSession) -> str:
  """Session callers cannot name another actor."""
  ctx = current_db_context(session)
  user_id = ctx.user_id if ctx is not None else None
  return json.dumps({"type": "user", "id": str(user_id)} if user_id is not None else {"type": "system", "id": "migrated-deduction"})


async def _record(
  session: AsyncSession,
  company_id: Any,
  invoice: Any,
  deduction: MigratedDeduction | None,
  journal_entry_id: Any,
  status: str,
  remaining: Decimal,
  trail: MigratedDeductionTrail,
) -> None:
  consent = (
    await session.execute(
      text("SELECT id FROM provider_consents WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(:c AS uuid)"),
      {"id": trail.consent_id or None, "c": str(company_id)},
    )
  ).scalar_one_or_none()
  await session.execute(
    text("""
      INSERT INTO processing_history (company_id, correlation_id, aggregate_type, aggregate_id, event_type, payload,
                                      payload_schema_version, actor, occurred_at)
      VALUES (CAST(:c AS uuid), CAST(:corr AS uuid), 'Invoice', CAST(:i AS uuid), 'InvoiceDeductionMigrated',
        jsonb_strip_nulls(jsonb_build_object(
          'action', CAST(:action AS text), 'provider', CAST(:provider AS text), 'consent_id', CAST(:consent AS uuid),
          'journal_entry_id', CAST(:je AS uuid), 'deduction_type', CAST(:type AS text), 'deduction_total', CAST(:total AS numeric),
          'status_before', CAST(:status_before AS text), 'status_after', CAST(:status_after AS text),
          'remaining_before', CAST(:remaining_before AS numeric), 'remaining_after', CAST(:remaining_after AS numeric),
          'work_rows', CAST(:work_rows AS integer))),
        1, CAST(:actor AS jsonb), clock_timestamp())
    """),
    {
      "c": str(company_id),
      "corr": trail.correlation_id or str(uuid4()),
      "i": str(invoice.id),
      "action": "status_repaired" if deduction is None else "applied",
      "provider": trail.provider if trail.provider in _PROVIDERS else None,
      "consent": str(consent) if consent else None,
      "je": None if deduction is None else str(journal_entry_id),
      "type": deduction.deduction_type if deduction else None,
      "total": deduction.deduction_total if deduction else None,
      "status_before": invoice.status,
      "status_after": status,
      "remaining_before": invoice.remaining_amount,
      "remaining_after": remaining,
      "work_rows": len(deduction.items) if deduction else None,
      "actor": _actor(session),
    },
  )


type RevertRefusal = Literal["FORBIDDEN", "VOUCHER_INVALID", "INVOICE_NOT_FOUND", "HELD_BY_REQUEST"]


@dataclass(frozen=True, slots=True)
class RevertResult:
  """`reverted` False: a check only, never applied, or already reverted. `code` when refused."""

  ok: bool
  code: RevertRefusal | None = None
  reverted: bool = False
  status: str | None = None
  remaining_amount: Decimal | None = None


@as_rpc
async def revert_migrated_invoice_deduction(
  session: AsyncSession, company_id: Any, invoice_id: Any, journal_entry_id: Any, *, check_only: bool = False
) -> RevertResult:
  """The deduction is the buyer's again: taken off the invoice and its rows, with the full open amount and a status derived from
  what was paid. The voucher must be reversed; `check_only` asks the same questions while it is still posted and writes nothing."""
  async with _function_timeouts(session, "2s"):
    return await _revert(session, company_id, invoice_id, journal_entry_id, check_only)


async def _revert(session: AsyncSession, company_id: Any, invoice_id: Any, journal_entry_id: Any, check_only: bool) -> RevertResult:
  if not await _caller_may_write(session, company_id):
    return RevertResult(ok=False, code="FORBIDDEN")

  ids = {"i": str(invoice_id), "c": str(company_id)}
  voucher = {**ids, "je": str(journal_entry_id), "status": "posted" if check_only else "reversed"}
  is_the_voucher = await _exists(
    session,
    """
      SELECT 1 FROM journal_entries
       WHERE id = CAST(:je AS uuid) AND company_id = CAST(:c AS uuid) AND source_type = 'rot_rut_reclassification'
         AND source_id = CAST(:i AS uuid) AND status = :status
    """,
    voucher,
  )
  if not is_the_voucher:
    return RevertResult(ok=False, code="VOUCHER_INVALID")

  invoice = (await session.execute(text("SELECT * FROM invoices WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid) FOR UPDATE"), ids)).one_or_none()
  if invoice is None:
    return RevertResult(ok=False, code="INVOICE_NOT_FOUND")
  if not invoice.deduction_total:
    return RevertResult(ok=True)
  if (invoice.deduction_reclaimed_total or 0) > 0 or await _held_by_request(session, company_id, invoice_id):
    return RevertResult(ok=False, code="HELD_BY_REQUEST")
  moved = (
    await session.execute(
      text("""
        SELECT COALESCE(sum(debit_amount) FILTER (WHERE account_number = '1513'), 0)
          FROM journal_entry_lines WHERE journal_entry_id = CAST(:je AS uuid)
      """),
      {"je": str(journal_entry_id)},
    )
  ).scalar_one()
  if moved != invoice.deduction_total:
    return RevertResult(ok=False, code="VOUCHER_INVALID")
  if check_only:
    return RevertResult(ok=True)

  paid = invoice.paid_amount or Decimal(0)
  remaining = max(Decimal(0), (invoice.total - paid).quantize(Decimal("0.01"), ROUND_HALF_UP))
  if paid > 0:
    status = "partially_paid" if remaining > 0 else "paid"
  elif invoice.due_date is not None and invoice.due_date.isoformat() < today_iso_stockholm():
    status = "overdue"
  else:
    status = "sent"

  await session.execute(
    text("""
      UPDATE invoice_items
         SET deduction_type = NULL, deduction_amount = 0, labor_hours = NULL, work_type = NULL,
             housing_designation = NULL, apartment_number = NULL, brf_org_number = NULL
       WHERE invoice_id = CAST(:i AS uuid) AND deduction_type IS NOT NULL
    """),
    {"i": ids["i"]},
  )
  await session.execute(
    text("""
      UPDATE invoices
         SET deduction_total = 0, deduction_personnummer_encrypted = NULL, deduction_personnummer_last4 = NULL,
             remaining_amount = :remaining, status = CAST(:status AS text),
             paid_at = CASE WHEN CAST(:status AS text) = 'paid' THEN paid_at END
       WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid)
    """),
    {**ids, "remaining": remaining, "status": status},
  )
  await session.execute(
    text("""
      INSERT INTO processing_history (company_id, correlation_id, aggregate_type, aggregate_id, event_type, payload,
                                      payload_schema_version, actor, occurred_at)
      VALUES (CAST(:c AS uuid), gen_random_uuid(), 'Invoice', CAST(:i AS uuid), 'InvoiceDeductionMigrated',
        jsonb_build_object(
          'action', 'reverted', 'journal_entry_id', CAST(:je AS uuid), 'deduction_total', CAST(:total AS numeric),
          'status_before', CAST(:status_before AS text), 'status_after', CAST(:status_after AS text),
          'remaining_before', CAST(:remaining_before AS numeric), 'remaining_after', CAST(:remaining_after AS numeric)),
        1, CAST(:actor AS jsonb), clock_timestamp())
    """),
    {
      **ids,
      "je": str(journal_entry_id),
      "total": invoice.deduction_total,
      "status_before": invoice.status,
      "status_after": status,
      "remaining_before": invoice.remaining_amount,
      "remaining_after": remaining,
      "actor": _actor(session),
    },
  )
  return RevertResult(ok=True, reverted=True, status=status, remaining_amount=remaining)
