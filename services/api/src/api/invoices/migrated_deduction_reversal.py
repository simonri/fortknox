"""Business-state mirror of a reversed rot_rut_reclassification voucher (src/lib/invoices/migrated-deduction-reversal.ts).

The post-migration deduction step (api.invoices.migrated_deduction_apply) moves a migrated invoice's household deduction from
1510 to 1513 and writes the deduction onto the invoice. When that voucher is reversed, the storno puts the deduction back on
1510, so the invoice must read it as the buyer's again (revert_migrated_invoice_deduction).

Two hooks of reverse_entry():

- assert_migrated_deduction_reversible runs BEFORE the storno is booked. A begäran made here that holds the invoice (or a
  reclaim that followed one) refuses the reversal: the begäran asks Skatteverket for exactly this 1513 claim, and a storno
  would leave the ledger and the begäran disagreeing. Cancel the begäran first.
- sync_migrated_deduction_after_reversal runs after the storno is posted and reverts the invoice. It asks the same question
  again under the row lock; a failure is logged loudly and is retryable by support through the same idempotent function (the
  storno stands either way).
"""

from collections.abc import Mapping
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.service import MigratedDeductionHeldByRequestError
from api.invoices import migrated_deduction_rpc

_log = structlog.get_logger("invoices/migrated-deduction-reversal")


async def assert_migrated_deduction_reversible(session: AsyncSession, company_id: Any, entry: Mapping[str, Any]) -> None:
  """Raises MigratedDeductionHeldByRequestError while a begäran holds the invoice, and the check's own RpcError: unverifiable is
  not reversible, since the storno can be retried and an inconsistent begäran cannot be taken back."""
  if not entry["source_id"]:
    return
  result = await migrated_deduction_rpc.revert_migrated_invoice_deduction(session, company_id, entry["source_id"], entry["id"], check_only=True)
  if result.code == "HELD_BY_REQUEST":
    raise MigratedDeductionHeldByRequestError(str(entry["source_id"]))
  if not result.ok:
    _log.warning("reclassification reversal check refused; reversing anyway", entryId=str(entry["id"]), invoiceId=str(entry["source_id"]), code=result.code)


async def sync_migrated_deduction_after_reversal(session: AsyncSession, company_id: Any, entry: Mapping[str, Any]) -> None:
  if not entry["source_id"]:
    return
  ids = {"entryId": str(entry["id"]), "invoiceId": str(entry["source_id"])}
  failed = "reclassification reversed but the invoice still carries its deduction (re-run the revert)"
  try:
    result = await migrated_deduction_rpc.revert_migrated_invoice_deduction(session, company_id, entry["source_id"], entry["id"])
  except Exception as error:
    _log.error(failed, error=repr(error), **ids)
    return
  if not result.ok:
    _log.error(failed, code=result.code, **ids)
  elif result.reverted:
    _log.info("migrated deduction reverted after storno", status=result.status, **ids)
