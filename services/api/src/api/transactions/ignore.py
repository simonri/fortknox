"""Ignore a bank transaction (port of src/lib/transactions/ignore.ts, ported early by banking.api.02; issue #1661).

Ignoring is the legal escape hatch for a bank row that is not an affärshändelse (a PSD2 ghost row, a duplicate from a
reconnect, a transfer that never executed): it writes no verifikat, so BFL 5 kap. does not apply and a locked or
closed period does not block it. A private marking, by contrast, IS a booking and stays subject to the period lock.

The dashboard route, the v1 verb and the MCP executor call this one function so they cannot drift. "Already booked"
is decided by is_transaction_booked(): a bulk-booked or multi-allocated row keeps transactions.journal_entry_id NULL
and is anchored through transaction_voucher_links / invoice_payments / supplier_invoice_payments instead.
"""

from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.db_error import db_error
from api.transactions.is_booked import is_transaction_booked

type TransactionIgnoreRefusalCode = Literal["TX_CATEGORIZE_TX_NOT_FOUND", "TX_IGNORE_ALREADY_BOOKED"]


@dataclass(frozen=True, slots=True)
class IgnoreDone:
  transaction_id: str
  is_ignored: bool
  # False when the row was already in the requested state (idempotent no-op).
  changed: bool
  # True when the caller asked for a dry run: nothing was written.
  dry_run: bool
  ok: Literal[True] = True


@dataclass(frozen=True, slots=True)
class IgnoreRefused:
  code: TransactionIgnoreRefusalCode
  status: Literal[404, 409]
  ok: Literal[False] = False


type SetTransactionIgnoredOutcome = IgnoreDone | IgnoreRefused


async def _rows(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  try:
    async with session.begin_nested():
      return [dict(r) for r in (await session.execute(text(sql), params)).mappings().all()]
  except DBAPIError as e:
    raise db_error(e, None) from e


async def set_transaction_ignored(
  session: AsyncSession, company_id: Any, transaction_id: str, ignored: bool, *, dry_run: bool = False, user_id: Any = None
) -> SetTransactionIgnoredOutcome:
  """Set or clear the ignore flag on one bank transaction.

  - Unknown row in this company: TX_CATEGORIZE_TX_NOT_FOUND (404).
  - ignored=True on a booked row (any of the three anchors): TX_IGNORE_ALREADY_BOOKED (409). Restoring needs no such
    check: the DB CHECK transactions_is_ignored_no_journal_entry already guarantees an ignored row is unbooked.
  - Same state as requested: ok with changed=False (idempotent).
  - Database failures raise (db_error); callers map them through api.common.errors.

  `user_id`: who decided. ignore.ts at f55bc8614 records it with the dismissal in suggestion_log and with a released
  stale pointer; banking.delta.18 brings both, and until then nothing reads it."""
  try:
    async with session.begin_nested():
      found = (
        (
          await session.execute(
            text("SELECT id, journal_entry_id, is_ignored FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = :c"),
            {"id": transaction_id, "c": company_id},
          )
        )
        .mappings()
        .one_or_none()
      )
  except DBAPIError as e:
    raise db_error(e, None) from e
  if not found:
    return IgnoreRefused(code="TX_CATEGORIZE_TX_NOT_FOUND", status=404)
  tx = {"id": str(found["id"]), "journal_entry_id": found["journal_entry_id"], "is_ignored": found["is_ignored"]}

  if ignored:
    booked = tx["journal_entry_id"] is not None
    if not booked:
      # The two junction shapes that keep journal_entry_id NULL on the row.
      params = {"t": tx["id"]}
      voucher_links = await _rows(session, "SELECT transaction_id FROM transaction_voucher_links WHERE transaction_id = :t LIMIT 1", params)
      invoice_payments = await _rows(session, "SELECT transaction_id FROM invoice_payments WHERE transaction_id = :t LIMIT 1", params)
      supplier_payments = await _rows(session, "SELECT transaction_id FROM supplier_invoice_payments WHERE transaction_id = :t LIMIT 1", params)
      booked = is_transaction_booked(tx, [*invoice_payments, *supplier_payments], voucher_links)
    if booked:
      return IgnoreRefused(code="TX_IGNORE_ALREADY_BOOKED", status=409)

  already_in_state = bool(tx["is_ignored"]) == ignored
  if already_in_state or dry_run:
    return IgnoreDone(transaction_id=tx["id"], is_ignored=ignored, changed=not already_in_state, dry_run=dry_run)

  try:
    async with session.begin_nested():
      await session.execute(
        text("UPDATE transactions SET is_ignored = :v WHERE id = CAST(:id AS uuid) AND company_id = :c"), {"v": ignored, "id": transaction_id, "c": company_id}
      )
  except DBAPIError as e:
    raise db_error(e, None) from e
  return IgnoreDone(transaction_id=tx["id"], is_ignored=ignored, changed=True, dry_run=False)
