# ruff: noqa: TRY400 (failures are logged at error with the error attached, as the TS log.error did)
"""The payment and credit paths' hook of src/lib/customer-loss/doubtful.ts (invoicing.api.20): a befarad kundförlust
reserve the payment made unnecessary comes back in the same run (Dr 1519 / Cr 6352).

Ported ahead by invoicing.delta.03: the hook and its one indexed read. The release itself (release_doubtful_reserve) is a
stub (stubs/invoicing.csv): only the unported kundförlust decisions write the rows that reach it."""

from typing import Any, Literal

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

log = structlog.get_logger("customer-loss/doubtful")


async def release_doubtful_reserve(session: AsyncSession, company_id: Any, user_id: Any, params: dict[str, Any]) -> dict[str, Any] | None:
  raise PortStub("src/lib/customer-loss/doubtful.ts:releaseDoubtfulReserve")


async def release_doubtful_reserve_after_change(
  session: AsyncSession, company_id: Any, user_id: Any, *, invoice_id: Any, entry_date: str, trigger: Literal["payment", "credit_note"]
) -> None:
  """releaseDoubtfulReserveAfterChange: called after the payment or credit committed. Releases any excess reserve and
  never raises but the stub's PortStub (the payment already stands). A refusal (a locked period, say) is logged loudly;
  the reserve then stays until the next payment, the konstaterad decision or a manual voucher."""
  ctx = {"companyId": str(company_id), "invoiceId": str(invoice_id), "trigger": trigger}
  try:
    # One indexed read on every payment: only an invoice with a kundförlust decision goes on to the full release.
    async with session.begin_nested():
      decision = (
        await session.execute(
          text("SELECT id FROM invoice_write_offs WHERE company_id = CAST(:c AS uuid) AND invoice_id = CAST(:i AS uuid) LIMIT 1"),
          {"c": str(company_id), "i": str(invoice_id)},
        )
      ).first()
    if decision is None:
      return
    outcome = await release_doubtful_reserve(
      session,
      company_id,
      user_id,
      {
        "invoiceId": str(invoice_id),
        "entryDate": entry_date,
        "decidedBy": str(user_id),
        "reason": "Betalning efter befarad kundförlust" if trigger == "payment" else "Kreditering efter befarad kundförlust",
      },
    )
    if outcome and not outcome["ok"]:
      log.error("befarad reserve not released after a change on the invoice", code=outcome["code"], **ctx)
  except PortStub:
    raise
  except Exception as err:
    log.error("befarad reserve release failed", error=repr(err), **ctx)
