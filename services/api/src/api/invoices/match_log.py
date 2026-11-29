"""The payment match audit trail (port of src/lib/invoices/match-log.ts, ported early by invoicing.api.02)."""

import json
from collections.abc import Mapping
from typing import Any

from fastapi.encoders import jsonable_encoder
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def _jsonb(value: Any) -> str | None:
  return json.dumps(jsonable_encoder(value)) if value is not None else None


async def log_match_event(session: AsyncSession, user_id: Any, transaction_id: Any, action: str, opts: Mapping[str, Any] | None = None) -> None:
  """Append a payment_match_log row. Fire-and-forget: never raises, never blocks the caller (its own savepoint).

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
  except Exception:
    pass
