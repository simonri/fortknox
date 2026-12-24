"""Stub (PLAN 4.10): src/lib/supplier-invoices/registration-first.ts, settling a supplier invoice the books do not have yet
books its registration first (faktureringsmetoden with defer_invoice_booking). Purchasing and banking replace it.

Results are dicts with the TS's keys: a plan is `{ok: True, required: False}` or the Bokför step's dry run
(`required: True`), a refusal `{ok: False, code, error?, details}` with details.registration_first."""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy import text

from api.bookkeeping.booking_mode import invoice_booking_moment
from api.bookkeeping.fiscal_year_service import OperationContext
from api.common.port_stub import PortStub


async def plan_registration_before_settlement_by_id(ctx: OperationContext, invoice_id: UUID | str, options: Mapping[str, Any] | None = None) -> dict[str, Any]:
  """planRegistrationBeforeSettlementById. Every link to a verifikat asks, so the stub answers "not required" for the
  companies that never defer and raises only where a registration would have to be booked first."""
  settings = (
    (
      await ctx.session.execute(
        text("SELECT accounting_method, defer_invoice_booking FROM company_settings WHERE company_id = CAST(:c AS uuid)"), {"c": str(ctx.company_id)}
      )
    )
    .mappings()
    .one_or_none()
  )
  if invoice_booking_moment(dict(settings) if settings is not None else None) != "manual":
    return {"ok": True, "required": False}
  unbooked = (
    await ctx.session.execute(
      text("""
        SELECT 1 FROM supplier_invoices WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)
          AND registration_journal_entry_id IS NULL AND is_credit_note IS NOT TRUE
      """),
      {"id": str(invoice_id), "c": str(ctx.company_id)},
    )
  ).first()
  if unbooked is None:
    return {"ok": True, "required": False}
  raise PortStub("src/lib/supplier-invoices/registration-first.ts:planRegistrationBeforeSettlementById")


async def book_registration_before_settlement(_ctx: OperationContext, _plan: Mapping[str, Any]) -> dict[str, Any]:
  """bookRegistrationBeforeSettlement: `{ok: True, journalEntryId, bookedHere, warnings}` or a refusal."""
  raise PortStub("src/lib/supplier-invoices/registration-first.ts:bookRegistrationBeforeSettlement")
