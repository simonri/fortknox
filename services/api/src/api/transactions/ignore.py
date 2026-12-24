"""Ignore a bank transaction (port of src/lib/transactions/ignore.ts, ported early by banking.api.02; issue #1661).

Ignoring is the legal escape hatch for a bank row that is not an affärshändelse (a PSD2 ghost row, a duplicate from a
reconnect, a transfer that never executed): it writes no verifikat, so BFL 5 kap. does not apply and a locked or
closed period does not block it. A private marking, by contrast, IS a booking and stays subject to the period lock.

The dashboard route, the v1 verb and the MCP executor call this one function so they cannot drift. "Already booked"
is the row's is_booked (bank_row_anchors): a bulk-booked or multi-allocated row keeps transactions.journal_entry_id NULL
and is anchored through transaction_voucher_links / invoice_payments / supplier_invoice_payments instead.

One booked shape is ignorable (PH 214): a row the user created whose verifikat books no bank line
(api.transactions.stale_bank_anchor). Its link is dropped in the same write and logged as unmatched; the verifikat stays
exactly as it is.
"""

from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent import service as agent_service
from api.agent.suggestion_log import record as suggestion_log
from api.common.db_error import db_error
from api.invoices import service as invoices_service
from api.transactions.stale_bank_anchor import find_stale_bank_anchors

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
  - ignored=True on a booked row (any of the three anchors): TX_IGNORE_ALREADY_BOOKED (409), unless the row is the stale
    shape above: then its pointer is cleared with the flag. Restoring needs no such check: the DB CHECK
    transactions_is_ignored_no_journal_entry already guarantees an ignored row is unbooked.
  - Same state as requested: ok with changed=False (idempotent).
  - Database failures raise (db_error); callers map them through api.common.errors.

  `user_id`: who decided, recorded with the dismissal in suggestion_log."""
  found = await _rows(
    session,
    """
      SELECT id::text AS id, journal_entry_id::text AS journal_entry_id, public.is_transaction_booked(id) AS is_booked, is_ignored, reconciliation_method,
             cash_account_id::text AS cash_account_id, currency, amount, bank_connection_id::text AS bank_connection_id, import_source,
             invoice_id::text AS invoice_id, supplier_invoice_id::text AS supplier_invoice_id
        FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = :c
    """,
    {"id": transaction_id, "c": company_id},
  )
  if not found:
    return IgnoreRefused(code="TX_CATEGORIZE_TX_NOT_FOUND", status=404)
  [tx] = found

  # The pointer this write clears: set only for a row whose verifikat books no bank line (PH 214) or is no longer posted
  # (an ignored row holds no pointer, so a stale one goes with the flag), and only with a person to record the unlink for.
  release: str | None = None
  if ignored and (tx["is_booked"] or tx["journal_entry_id"]):
    if user_id and tx["journal_entry_id"] and (not tx["is_booked"] or tx["id"] in await find_stale_bank_anchors(session, company_id, [tx])):
      release = tx["journal_entry_id"]
    if release is None:
      return IgnoreRefused(code="TX_IGNORE_ALREADY_BOOKED", status=409)

  already_in_state = bool(tx["is_ignored"]) == ignored
  if already_in_state or dry_run:
    return IgnoreDone(transaction_id=tx["id"], is_ignored=ignored, changed=not already_in_state, dry_run=dry_run)

  # Ignoring is a decision on the bank line: what was on offer is recorded as dismissed. Restoring the row is not a
  # decision on any suggestion.
  snapshot = await suggestion_log.snapshot_suggestions(session, company_id, [tx["id"]]) if ignored else None

  target = {"id": transaction_id, "c": company_id}
  if release is not None:
    # Compare-and-set on the pointer read above: a concurrent link or storno wins.
    released = await _rows(
      session,
      """
        UPDATE transactions SET is_ignored = true, journal_entry_id = NULL, reconciliation_method = NULL, is_business = NULL
         WHERE id = CAST(:id AS uuid) AND company_id = :c AND journal_entry_id = CAST(:je AS uuid)
        RETURNING id
      """,
      {**target, "je": release},
    )
    if not released:
      return IgnoreRefused(code="TX_IGNORE_ALREADY_BOOKED", status=409)
    # Behandlingshistorik: the link removal lands in the append-only payment_match_log, as every Koppla bort does.
    # Never fails the ignore.
    await invoices_service.log_match_event(
      session,
      user_id,
      tx["id"],
      "unmatched",
      {
        "previousState": {
          "journal_entry_id": release,
          "reconciliation_method": tx["reconciliation_method"],
          "reason": "verifikat_books_no_bank_line" if tx["is_booked"] else "verifikat_no_longer_posted",
        },
        "newState": {"is_ignored": True},
      },
    )
  else:
    await _rows(session, "UPDATE transactions SET is_ignored = :v WHERE id = CAST(:id AS uuid) AND company_id = :c RETURNING id", {**target, "v": ignored})

  if snapshot is not None:
    # Ignoring ran one guard: the row was not booked.
    await suggestion_log.record_decisions(
      session, snapshot, [{"transactionId": tx["id"], "final": None, "checks": [agent_service.passed("already_booked")]}], user_id
    )
  return IgnoreDone(transaction_id=tx["id"], is_ignored=ignored, changed=True, dry_run=False)
