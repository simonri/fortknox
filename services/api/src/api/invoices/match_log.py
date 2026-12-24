"""The payment match audit trail (port of src/lib/invoices/match-log.ts, ported early by invoicing.api.02)."""

import json
from collections.abc import Mapping
from typing import Any

import structlog
from fastapi.encoders import jsonable_encoder
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_code, pg_error_message

log = structlog.get_logger("invoices/match-log")


def _jsonb(value: Any) -> str | None:
  return json.dumps(jsonable_encoder(value)) if value is not None else None


async def log_match_event(session: AsyncSession, user_id: Any, transaction_id: Any, action: str, opts: Mapping[str, Any] | None = None) -> None:
  """Append a payment_match_log row, in its own savepoint. Never raises: the audit row must never break the match it
  records, but a lost row is a gap in the trail, so it is logged. Always await it.

  `action` must also be in the payment_match_log.action CHECK ('matched', 'unmatched', 'auto_suggested',
  'suggestion_cleared', 'storno_conflict_resolved', 'linked_to_existing_voucher', and 'auto_matched' for a match booked
  without a person: the debit of a bank payment order settled its invoice); a value the CHECK lacks is only logged.
  `opts` keeps the TS names: invoiceId, supplierInvoiceId, matchConfidence, matchMethod, previousState, newState."""
  opts = opts or {}
  try:
    async with session.begin_nested():
      await session.execute(
        text("""
          INSERT INTO payment_match_log (
            user_id, transaction_id, invoice_id, supplier_invoice_id, action, match_confidence, match_method, previous_state, new_state
          )
          VALUES (CAST(:u AS uuid), CAST(:t AS uuid), CAST(:inv AS uuid), CAST(:sinv AS uuid), :action, :conf, :method,
                  CAST(:prev AS jsonb), CAST(:new AS jsonb))
        """),
        {
          "u": str(user_id),
          "t": str(transaction_id),
          "inv": str(opts["invoiceId"]) if opts.get("invoiceId") is not None else None,
          "sinv": str(opts["supplierInvoiceId"]) if opts.get("supplierInvoiceId") is not None else None,
          "action": action,
          "conf": opts.get("matchConfidence"),
          "method": opts.get("matchMethod"),
          "prev": _jsonb(opts.get("previousState")),
          "new": _jsonb(opts.get("newState")),
        },
      )
  except DBAPIError as error:
    log.error(  # noqa: TRY400 (the TS logged a refused insert without a stack)
      "payment match audit row not written", transactionId=str(transaction_id), action=action, code=pg_error_code(error), message=pg_error_message(error)
    )
  except Exception:
    log.exception("payment match audit row not written", transactionId=str(transaction_id), action=action)
