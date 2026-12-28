"""Writes one planned migrated-invoice deduction (api.invoices.migrated_deduction_plan) into the books and onto the invoice
(src/lib/invoices/migrated-deduction-apply.ts).

Per invoice, in this order:

1. a dry run of apply_migrated_invoice_deduction, so an invoice the RPC would refuse (drift since the preview, a begäran
   made meanwhile, rows that changed) never gets a voucher first;
2. the reclassification voucher through the engine, debit 1513 / credit 1510 for the deduction, dated the run day
   (create_migrated_deduction_entry). The engine refuses a locked or closed period; the run stops there. A voucher an earlier
   run posted is reused, never booked twice: the partial unique index
   journal_entries_rot_rut_reclassification_live_unique turns a concurrent second booking into a duplicate, after which the
   winner's voucher is looked up and used;
3. the RPC proper, which checks the voucher moved exactly the deduction, derives remaining_amount and status, and writes the
   invoice and its work rows at once.

A failure after the voucher is resumable: the next run plans the invoice again, finds the voucher and completes step 3. The
voucher is never undone here (BFL 5 kap 5 §: a storno is the user's decision). It stands only if the caller commits, so a
failed outcome is answered, never raised.

The status-only plan is one RPC call: a part-paid import at sent/overdue becomes partially_paid.
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Final, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.chart_of_accounts_service import activate_accounts
from api.accounts.ops import LedgerOperationContext
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.rot_rut_entries import create_migrated_deduction_entry
from api.bookkeeping.service import BookkeepingDatabaseError
from api.common.port_stub import PortStub
from api.invoices.migrated_deduction_plan import ApplyPlan, StatusOnlyPlan
from api.invoices.migrated_deduction_rpc import (
  MigratedDeduction,
  MigratedDeductionRefusal,
  MigratedDeductionResult,
  MigratedDeductionTrail,
  apply_migrated_invoice_deduction,
)
from api.money import round_ore
from api.salary import personnummer as salary_personnummer

_RECLASSIFICATION_INDEX: Final = "journal_entries_rot_rut_reclassification_live_unique"


@dataclass(frozen=True, slots=True)
class DeductionApplied:
  """`applied` False: an earlier run (or a concurrent one) already wrote it."""

  applied: bool
  status: str
  remaining_amount: Decimal
  journal_entry_id: str | None


@dataclass(frozen=True, slots=True)
class DeductionRefused:
  code: MigratedDeductionRefusal
  journal_entry_id: str | None


@dataclass(frozen=True, slots=True)
class DeductionFailed:
  stage: Literal["check", "book", "apply"]
  error: Exception
  journal_entry_id: str | None


type MigratedDeductionApplyOutcome = DeductionApplied | DeductionRefused | DeductionFailed


async def ensure_deduction_accounts(ctx: LedgerOperationContext) -> bool:
  """1510 and 1513 present and active, once per run, before any voucher."""
  return (await activate_accounts(ctx, ["1510", "1513"])).ok


def _is_duplicate_voucher(error: Exception) -> bool:
  if isinstance(error, BookkeepingDatabaseError):
    return error.pgCode == "23505" or (isinstance(error.cause, str) and _RECLASSIFICATION_INDEX in error.cause)
  return _RECLASSIFICATION_INDEX in str(error)


async def find_live_reclassification_voucher(session: AsyncSession, company_id: Any, invoice_id: Any) -> str | None:
  """The posted reclassification voucher of this invoice, if one stands."""
  async with session.begin_nested():
    entry_id = (
      await session.execute(
        text("""
          SELECT id FROM journal_entries
           WHERE company_id = CAST(:c AS uuid) AND source_type = 'rot_rut_reclassification' AND source_id = CAST(:i AS uuid) AND status = 'posted'
        """),
        {"c": str(company_id), "i": str(invoice_id)},
      )
    ).scalar_one_or_none()
  return str(entry_id) if entry_id else None


def _settled(result: MigratedDeductionResult, journal_entry_id: str | None) -> MigratedDeductionApplyOutcome:
  if not result.ok:
    return DeductionRefused(result.code or "DEDUCTION_INVALID", journal_entry_id)
  return DeductionApplied(result.applied, result.status, round_ore(result.remaining_amount or 0), journal_entry_id)


async def _book_voucher(
  session: AsyncSession, company_id: Any, user_id: Any, plan: ApplyPlan, *, booking_date: str, invoice_number: str | None, provider: str
) -> str | DeductionFailed:
  try:
    async with session.begin_nested():
      entry = await create_migrated_deduction_entry(
        session,
        company_id,
        user_id,
        {
          "invoiceId": plan.invoice_id,
          "invoiceNumber": invoice_number,
          "deductionType": plan.deduction_type,
          "amount": plan.deduction_total,
          "bookingDate": booking_date,
        },
        # The posting port's event: the deduction came over from the provider's records (the run's provider).
        lambda: {"link_basis": link_basis_columns("import_carried_over", {"source_system": provider})},
      )
    return str(entry["id"])
  except PortStub:
    raise
  except Exception as book_error:
    if not _is_duplicate_voucher(book_error):
      return DeductionFailed("book", book_error, None)
    # A concurrent run booked it first: use that voucher.
    try:
      winner = await find_live_reclassification_voucher(session, company_id, plan.invoice_id)
    except Exception as lookup_error:
      return DeductionFailed("book", lookup_error, None)
    return winner or DeductionFailed("book", book_error, None)


async def apply_migrated_deduction(
  session: AsyncSession,
  company_id: Any,
  user_id: Any,
  plan: ApplyPlan,
  *,
  booking_date: str,
  invoice_number: str | None,
  trail: MigratedDeductionTrail,
) -> MigratedDeductionApplyOutcome:
  deduction = MigratedDeduction(
    deduction_type=plan.deduction_type,
    deduction_total=plan.deduction_total,
    personnummer_encrypted=salary_personnummer.encrypt_personnummer(plan.personnummer),
    personnummer_last4=salary_personnummer.extract_last4(plan.personnummer),
    paid_on=plan.paid_on,
    items=plan.items,
  )

  async def call(journal_entry_id: str | None, *, dry_run: bool) -> MigratedDeductionResult:
    return await apply_migrated_invoice_deduction(
      session,
      company_id,
      plan.invoice_id,
      expected=plan.expected,
      deduction=deduction,
      journal_entry_id=journal_entry_id,
      dry_run=dry_run,
      trail=trail,
    )

  try:
    check = await call(None, dry_run=True)
  except Exception as error:
    return DeductionFailed("check", error, None)
  if not check.ok:
    return _settled(check, None)

  journal_entry_id = plan.reuse_voucher_id
  if not journal_entry_id:
    booked = await _book_voucher(session, company_id, user_id, plan, booking_date=booking_date, invoice_number=invoice_number, provider=trail.provider)
    if isinstance(booked, DeductionFailed):
      return booked
    journal_entry_id = booked

  try:
    applied = await call(journal_entry_id, dry_run=False)
  except Exception as error:
    return DeductionFailed("apply", error, journal_entry_id)
  return _settled(applied, journal_entry_id)


async def repair_migrated_invoice_status(
  session: AsyncSession, company_id: Any, plan: StatusOnlyPlan, trail: MigratedDeductionTrail
) -> MigratedDeductionApplyOutcome:
  try:
    result = await apply_migrated_invoice_deduction(
      session, company_id, plan.invoice_id, expected=plan.expected, deduction=None, journal_entry_id=None, dry_run=False, trail=trail
    )
  except Exception as error:
    return DeductionFailed("apply", error, None)
  return _settled(result, None)
