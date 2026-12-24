"""Befarad kundförlust: the reserve a payment or a credit makes unnecessary (port of src/lib/customer-loss/doubtful.ts,
invoicing.api.20, in part: ported early by banking.delta.02 for the bank match).

release_doubtful_reserve_after_change is the hook the payment and credit paths call. Its lookup is ported: only an
invoice with a kundförlust decision goes on to the release (Dr 1519 / Cr 6352), which stays a PortStub.
"""

from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

log = structlog.get_logger("customer-loss/doubtful")


async def release_doubtful_reserve(session: AsyncSession, company_id: Any, user_id: Any, params: dict[str, Any]) -> dict[str, Any] | None:
  """releaseDoubtfulReserve: book back the part of the reserve the open claim no longer needs. Params {invoiceId, entryDate,
  decidedBy, reason}; answers None when nothing is released, else a CustomerLossOutcome {ok, code?}."""
  raise PortStub("src/lib/customer-loss/doubtful.ts:releaseDoubtfulReserve")


async def release_doubtful_reserve_after_change(session: AsyncSession, company_id: Any, user_id: Any, params: dict[str, Any]) -> None:
  """releaseDoubtfulReserveAfterChange: release any excess reserve after a change ({invoiceId, entryDate, trigger:
  'payment' | 'credit_note'}). Never raises (the payment already stands): a refusal is logged and the reserve stays."""
  context = {"companyId": str(company_id), "invoiceId": str(params["invoiceId"]), "trigger": params["trigger"]}
  try:
    async with session.begin_nested():
      decided = await session.scalar(
        text("SELECT id FROM invoice_write_offs WHERE company_id = :c AND invoice_id = CAST(:i AS uuid) LIMIT 1"),
        {"c": company_id, "i": str(params["invoiceId"])},
      )
    if decided is None:
      return
    outcome = await release_doubtful_reserve(
      session,
      company_id,
      user_id,
      {
        "invoiceId": params["invoiceId"],
        "entryDate": params["entryDate"],
        "decidedBy": user_id,
        "reason": "Betalning efter befarad kundförlust" if params["trigger"] == "payment" else "Kreditering efter befarad kundförlust",
      },
    )
    if outcome is not None and not outcome["ok"]:
      log.error("befarad reserve not released after a change on the invoice", code=outcome["code"], **context)
  except PortStub:
    raise
  except Exception as err:
    log.exception("befarad reserve release failed", error=repr(err), **context)


async def record_doubtful_loss(session: AsyncSession, company_id: Any, user_id: Any, params: dict[str, Any]) -> dict[str, Any]:
  """recordDoubtfulLoss({invoiceId, entryDate, reason, decidedBy}): a CustomerLossOutcome, `{ok: True, writeOffId,
  journalEntryId, invoiceStatus, amount}` or `{ok: False, code, details?}`."""
  raise PortStub("src/lib/customer-loss/doubtful.ts:recordDoubtfulLoss")
