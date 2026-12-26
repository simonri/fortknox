"""Port of src/lib/collections/rebook.ts and of the collections_rebook_release RPC (migration 20261021120200_collections_rebook.sql,
db_objects python_service): the collections rebook ("Bokför om"), which corrects a booked payment the collections provider collected
(step C). The generic storno of its voucher is refused (reverse_entry, CANNOT_REVERSE_COLLECTED_PAYMENT) and its payment row cannot be
deleted (block_delete_collected_payment), so this is the one path:

  1. claim the collected payment (its booking lease);
  2. storno the C voucher through reverse_entry with the rebook option: the voucher is reversed (särskild rättelsepost, BFL 5 kap 5 §),
     the invoice reopened, and the collections payment row left in place;
  3. collections_rebook_release: inside the gnubok.collections_rebook window and only for a voucher a posted storno reversed, delete
     that payment row and put the collected payment back to pending (remembering the reversed voucher);
  4. book it again (book_collected_payment), with a new payment record.

A payment booked as återvunnen kundförlust (a written-off invoice, see collected_payments.py) takes the same path: the storno of its
customer_loss voucher annuls the recovery decision and the invoice stays written off; step 3 has no payment row to delete.

Accounted committed each step, so a run that died was finished by the next click; here the steps are one transaction and a failure
undoes them all. The states a died run left are still answered: a voucher already reversed is not reversed again, and a payment already
released (pending, with a reversed voucher behind it) is booked. A payment a booked payout already settled is refused: the payout
voucher is reversed first, which unties it (collections_settlement_reversal.py). Always a person's click, never automatic.
"""

from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import Any, TypedDict
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import posting_port
from api.bookkeeping.ledger_business_events import voucher_storno_business_event
from api.bookkeeping.link_stamp import link_basis_columns
from api.common.dates import today_iso_stockholm
from api.common.db import sanctioned
from api.invoices.collected_payments import COLLECTED_BOOKING_LEASE_MS, book_collected_payment, load_collected_payment
from api.invoices.collections_rows import Row, read_row, table_of, update_rows
from api.logging import Logger
from api.models.platform import CollectionCollectedPayment

_default_log = structlog.get_logger("collections/rebook")

_COLLECTED = table_of(CollectionCollectedPayment)

# What a payment put back to pending no longer carries.
_RELEASED: Mapping[str, Any] = {
  "status": "pending",
  "journal_entry_id": None,
  "payment_record_document_id": None,
  "booked_by": None,
  "booked_at": None,
  "review_reason": None,
  "booking_lease_until": None,
}


class RebookRelease(TypedDict):
  reversed_entry_id: UUID
  storno_entry_id: UUID
  invoice_id: UUID


class CollectionsRebookError(Exception):
  """A release the books refuse; the message starts with the code (COLLECTIONS_REBOOK_...)."""


# The storno's call: (session, company_id, user_id, entry_id, options) to the storno entry.
type Reverse = Callable[[AsyncSession, Any, Any, str, Mapping[str, Any]], Awaitable[Mapping[str, Any]]]


async def _reverse_through_port(session: AsyncSession, company_id: Any, user_id: Any, entry_id: str, options: Mapping[str, Any]) -> Mapping[str, Any]:
  """The rebook's storno through the posting port: the engine gets reverse_entry's own arguments, and while posting events are on the
  storno's event (a person asked for the rebook) is recorded and linked first."""
  return await posting_port.reverse_journal_entry(
    session,
    company_id,
    user_id,
    entry_id=entry_id,
    options=options,
    event=lambda: voucher_storno_business_event(entry_id=entry_id, occurred_on=today_iso_stockholm(), link_basis=link_basis_columns("user_created")),
    role="reversal",
  )


async def collections_rebook_release(session: AsyncSession, company_id: Any, collected_payment_id: Any) -> RebookRelease:
  """Take a booked collected payment whose C voucher a posted storno reversed off the books: delete its collections invoice_payments
  row inside the one gnubok.collections_rebook window and put the collected payment back to pending, appending the reversed voucher to
  rebooked_entry_ids. Never reachable by a signed-in member on its own."""
  company = UUID(str(company_id))
  row = (
    (
      await session.execute(
        text("SELECT * FROM collection_collected_payments WHERE id = CAST(:i AS uuid) AND company_id = :c FOR UPDATE"),
        {"i": str(collected_payment_id), "c": company},
      )
    )
    .mappings()
    .one_or_none()
  )
  if row is None:
    raise CollectionsRebookError("COLLECTIONS_REBOOK_NOT_FOUND: no such collected payment in this company")
  if row["status"] != "booked" or row["journal_entry_id"] is None or row["invoice_payment_id"] is None:
    raise CollectionsRebookError("COLLECTIONS_REBOOK_NOT_BOOKED: only a booked collected payment can be rebooked")
  # A payout already cleared this capital: the payout voucher is reversed first, which unties the payment.
  if row["settlement_id"] is not None:
    raise CollectionsRebookError("COLLECTIONS_REBOOK_SETTLED: the payment is part of a booked payout; reverse the payout voucher first")

  storno_id = (
    await session.execute(
      text("""
        SELECT s.id
          FROM journal_entries e
          JOIN journal_entries s ON s.id = e.reversed_by_id AND s.company_id = e.company_id AND s.source_type = 'storno' AND s.status = 'posted'
         WHERE e.id = :e AND e.company_id = :c AND e.status = 'reversed'
      """),
      {"e": row["journal_entry_id"], "c": company},
    )
  ).scalar_one_or_none()
  if storno_id is None:
    raise CollectionsRebookError("COLLECTIONS_REBOOK_NOT_REVERSED: the voucher of the collected payment must be reversed by a posted storno first")

  payment_id = (
    await session.execute(
      text("""
        SELECT id FROM invoice_payments
         WHERE id = :p AND company_id = :c AND invoice_id = :i AND journal_entry_id = :e AND source = 'collections' AND external_ref = :ref
         FOR UPDATE
      """),
      {
        "p": row["invoice_payment_id"],
        "c": company,
        "i": row["invoice_id"],
        "e": row["journal_entry_id"],
        "ref": row["provider_payment_ref"],
      },
    )
  ).scalar_one_or_none()
  if payment_id is None:
    raise CollectionsRebookError("COLLECTIONS_REBOOK_PAYMENT_MISMATCH: the payment row of the collected payment is not the one on its voucher")

  # The one window block_delete_collected_payment opens, for this statement.
  async with sanctioned(session, "gnubok.collections_rebook"):
    await session.execute(text("DELETE FROM invoice_payments WHERE id = :p"), {"p": payment_id})
  await update_rows(
    session,
    CollectionCollectedPayment,
    {**_RELEASED, "invoice_payment_id": None, "rebooked_entry_ids": [*row["rebooked_entry_ids"], row["journal_entry_id"]]},
    _COLLECTED.c.id == row["id"],
  )
  return {"reversed_entry_id": row["journal_entry_id"], "storno_entry_id": storno_id, "invoice_id": row["invoice_id"]}


async def _release_recovery(session: AsyncSession, row: Row, entry_id: str, storno_entry_id: str | None) -> None:
  """Step 3 for a payment booked as a recovery: only for a voucher a posted storno reversed, put the payment back to pending,
  remembering the reversed voucher. Nothing to delete: the decision rows are append-only and the annulment already stands beside the
  recovery."""
  storno = await _voucher(session, row["company_id"], storno_entry_id) if storno_entry_id else None
  if storno is None or storno["status"] != "posted":
    raise CollectionsRebookError("collections rebook: the recovery voucher must be reversed by a posted storno first")
  c = _COLLECTED.c
  released = await update_rows(
    session,
    CollectionCollectedPayment,
    {**_RELEASED, "write_off_id": None, "rebooked_entry_ids": [UUID(e) for e in (*row["rebooked_entry_ids"], entry_id)]},
    c.company_id == row["company_id"],
    c.id == row["id"],
    c.status == "booked",
    c.journal_entry_id == entry_id,
    c.settlement_id.is_(None),
  )
  if not released:
    raise CollectionsRebookError("collections rebook: the collected payment changed under the rebook")


async def _voucher(session: AsyncSession, company_id: str, entry_id: str) -> Row | None:
  return await read_row(
    session, "SELECT status, reversed_by_id FROM journal_entries WHERE company_id = CAST(:c AS uuid) AND id = CAST(:e AS uuid)", c=company_id, e=entry_id
  )


async def _claim(session: AsyncSession, row: Row, now: datetime) -> bool:
  """Take the row's lease: free when it was never taken or has run out. Another rebook holds the row's lock, not a committed lease, so
  this waits for it; the voucher it put on the payment then refuses the claim."""
  c = _COLLECTED.c
  claimed = await update_rows(
    session,
    CollectionCollectedPayment,
    {"booking_lease_until": now + timedelta(milliseconds=COLLECTED_BOOKING_LEASE_MS)},
    c.company_id == row["company_id"],
    c.id == row["id"],
    c.status == "booked",
    c.journal_entry_id == row["journal_entry_id"],
    c.settlement_id.is_(None),
    c.booking_lease_until.is_(None) | (c.booking_lease_until < now),
  )
  return bool(claimed)


async def _free_lease(session: AsyncSession, row: Row) -> None:
  await update_rows(
    session, CollectionCollectedPayment, {"booking_lease_until": None}, _COLLECTED.c.company_id == row["company_id"], _COLLECTED.c.id == row["id"]
  )


async def rebook_collected_payment(
  session: AsyncSession,
  company_id: Any,
  payment_id: str,
  *,
  user_id: Any,
  log: Logger | None = None,
  now: datetime | None = None,
  reverse: Reverse = _reverse_through_port,
  **booking: Any,
) -> dict[str, Any]:
  """Reverse a booked collected payment's voucher and book the payment again. `booking` passes on to book_collected_payment.

  Answers `{ok: True, reversedEntryId, stornoEntryId, booking}` (book_collected_payment's answer), or `{ok: False, outcome}` with outcome
  'not_found', 'not_booked', 'settled', 'busy' or 'voucher_not_posted'. A refusal of the storno (a locked period, a closed year) changes
  nothing and reaches the caller as it is."""
  logger = log or _default_log
  current = now or datetime.now(UTC)
  row = await load_collected_payment(session, company_id, payment_id)
  if row is None:
    return {"ok": False, "outcome": "not_found"}

  async def book() -> dict[str, Any]:
    return await book_collected_payment(session, company_id, row["id"], user_id=user_id, log=log, now=now, **booking)

  # Released before, and not booked since: the payment waits to be booked again.
  if row["status"] in ("pending", "needs_review") and row["rebooked_entry_ids"]:
    return {"ok": True, "reversedEntryId": row["rebooked_entry_ids"][-1], "stornoEntryId": None, "booking": await book()}
  if row["status"] != "booked" or not row["journal_entry_id"]:
    return {"ok": False, "outcome": "not_booked"}
  if row["settlement_id"]:
    return {"ok": False, "outcome": "settled"}
  if not await _claim(session, row, current):
    return {"ok": False, "outcome": "busy"}

  entry_id: str = row["journal_entry_id"]
  try:
    async with session.begin_nested():
      entry = await _voucher(session, row["company_id"], entry_id)
      status = entry["status"] if entry else None
      if status == "posted":
        storno_id: str | None = str((await reverse(session, company_id, user_id, entry_id, {"collectionsRebook": True}))["id"])
      elif entry is not None and status == "reversed":
        storno_id = entry["reversed_by_id"]
      else:
        await _free_lease(session, row)
        return {"ok": False, "outcome": "voucher_not_posted"}

      if row["write_off_id"]:
        await _release_recovery(session, row, entry_id, storno_id)
      else:
        await collections_rebook_release(session, row["company_id"], row["id"])
      logger.info("collected payment released for rebooking", collectedPaymentId=row["id"], reversedEntryId=entry_id, stornoEntryId=storno_id)
      return {"ok": True, "reversedEntryId": entry_id, "stornoEntryId": storno_id, "booking": await book()}
  except Exception:
    with suppress(Exception):
      async with session.begin_nested():
        await _free_lease(session, row)
    raise
