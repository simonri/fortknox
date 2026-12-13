"""The one compare-and-set every door uses to settle an inbox item (Underlag) on a verifikat (port of
src/lib/documents/inbox-item-claim.ts).

created_journal_entry_id is the item's "booked" mark. A booking door reads it, posts a verifikat and then writes it.
Read-then-write alone lets two concurrent calls for the same item both pass the read and both post a verifikat, and no
constraint catches that (several items may back one verifikat). The guard is the predicate on the write itself: the
stamp lands only while the pointer still holds the value the door read (NULL, or a stale pointer at a reversed
verifikat the door may replace) and no supplier invoice has claimed the item, so exactly one caller wins.

The engine assigns the voucher number when it posts, so the claim can only run after the verifikat exists. A door that
loses takes its own verifikat back out of the books through the storno service (reverse_orphaned_journal_entry); it
never edits or deletes it. The document link and any other follow-up must run after a won claim, never before.

Each statement runs through `repository.fetch` (a savepoint), so a failed write answers `failed` as the TS's `{ error }`
did instead of aborting the request's transaction.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import cancel_orphaned_entry
from api.common.logger import create_logger
from api.common.port_stub import PortStub
from api.documents import repository
from api.documents.inbox_item_state import INBOX_ITEM_DOCUMENT_HOLD, SPENT_ENTRY_STATUSES, with_document_hold

log = create_logger("documents/inbox-item-claim")

# Gap note used only when the storno itself fails after its number was allocated.
LOSER_GAP_EXPLANATION = "Verifikation för ett underlag som redan var bokfört; automatisk storno misslyckades. Manuell avstämning krävs."

# InboxItemClaim: {'status': 'claimed'} | {'status': 'taken'} (another verifikat or a supplier invoice holds the item) |
# {'status': 'failed', 'error': {message, code?}} (the write errored; it may or may not have landed).
type InboxItemClaim = dict[str, Any]

# InboxItemBookingState: {'state': 'missing'} | {'state': 'open', 'replaces', 'extracted_data'?, 'document_id'?} |
# {'state': 'booked', 'journal_entry_id', 'supplier_invoice_id'} | {'state': 'error', 'error': {message}}.
type InboxItemBookingState = dict[str, Any]


@dataclass(frozen=True, slots=True)
class ClaimOptions:
  # The pointer value the door read and may replace: None (the default), or a stale pointer at a reversed verifikat.
  # The write lands only while the row still holds exactly this value.
  expected: str | None = None
  # Columns that belong to the same terminal write (the bank row book-direct settled): {'matched_transaction_id': ...}.
  # An absent key leaves the column alone; a None writes NULL.
  also: Mapping[str, str | None] = field(default_factory=dict)
  # Stamp even when a supplier invoice holds the item. Only for a door that posts nothing itself (the v1 stamp of an
  # existing verifikat); a booking door never sets this.
  ignore_supplier_invoice: bool = False
  # The posting port's event for the storno a lost claim makes, from a door that posted its verifikat through the
  # port. reverse_orphaned_journal_entry takes it with bookkeeping.delta.18 (stubs/documents.csv); until then the
  # storno runs through the engine as before, which is what POSTING_EVENTS off (the default) does.
  storno_event: Callable[[], Any] | None = None


def _id(value: Any) -> str | None:
  return str(value) if value is not None else None


async def claim_inbox_item_for_entry(
  session: AsyncSession, company_id: UUID | str, inbox_item_id: str, journal_entry_id: str, options: ClaimOptions | None = None
) -> InboxItemClaim:
  """Stamp `journal_entry_id` on the item when, and only when, its pointer still holds `expected` and no supplier
  invoice has claimed it."""
  opts = options or ClaimOptions()
  params: dict[str, Any] = {"je": journal_entry_id, "id": inbox_item_id, "c": str(company_id)}
  sets = ["created_journal_entry_id = CAST(CAST(:je AS text) AS uuid)"]
  if "matched_transaction_id" in opts.also:
    sets.append("matched_transaction_id = CAST(CAST(:mt AS text) AS uuid)")
    params["mt"] = opts.also["matched_transaction_id"]
  if opts.expected is None:
    guard = "created_journal_entry_id IS NULL"
  else:
    guard = "created_journal_entry_id = CAST(CAST(:expected AS text) AS uuid)"
    params["expected"] = opts.expected
  if not opts.ignore_supplier_invoice:
    guard += " AND created_supplier_invoice_id IS NULL"
  updated = await repository.fetch(
    session,
    f"""
      UPDATE invoice_inbox_items SET {", ".join(sets)}
      WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(CAST(:c AS text) AS uuid) AND {guard}
      RETURNING id
    """,
    params,
  )
  if updated.error is not None:
    return {"status": "failed", "error": updated.error}
  return {"status": "claimed"} if updated.rows else {"status": "taken"}


async def release_inbox_item_claim(
  session: AsyncSession, company_id: UUID | str, inbox_item_id: str, journal_entry_id: str, restore_to: str | None = None
) -> None:
  """Undo a claim that may have landed, keyed on this verifikat's own id so a winner's stamp is never touched,
  restoring the value the door replaced. Used after an errored claim write: the UPDATE can commit before the
  connection drops, and an item left pointing at a verifikat that is about to be reversed would read as booked for
  good. Never raises; a failure is logged with what an operator needs."""
  context = {"companyId": str(company_id), "inboxItemId": inbox_item_id, "journalEntryId": journal_entry_id}
  try:
    released = await repository.fetch(
      session,
      """
        UPDATE invoice_inbox_items SET created_journal_entry_id = CAST(CAST(:restore AS text) AS uuid)
        WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(CAST(:c AS text) AS uuid)
          AND created_journal_entry_id = CAST(CAST(:je AS text) AS uuid)
      """,
      {"restore": restore_to, "id": inbox_item_id, "c": str(company_id), "je": journal_entry_id},
    )
    if released.error is not None:
      log.error("failed to release inbox item claim (item may point at a reversed verifikat)", released.error, context)
  except PortStub:
    raise
  except Exception as err:
    log.error("unexpected failure releasing inbox item claim", err, context)  # noqa: TRY400 - logged as the TS logged it


async def claim_inbox_item_or_reverse_entry(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  inbox_item_id: str,
  journal_entry_id: str,
  options: ClaimOptions | None = None,
) -> InboxItemClaim:
  """For a door that has just posted `journal_entry_id` for the item: claim it, and when the claim does not land,
  reverse that verifikat (storno) so the books hold one booking of the underlag. The caller answers 409 on 'taken' and
  an error on 'failed'; both leave nothing of this call in effect."""
  opts = options or ClaimOptions()
  claim = await claim_inbox_item_for_entry(session, company_id, inbox_item_id, journal_entry_id, opts)
  if claim["status"] == "claimed":
    return claim
  if claim["status"] == "failed":
    await release_inbox_item_claim(session, company_id, inbox_item_id, journal_entry_id, opts.expected)
  log.warn(
    "inbox item claim lost; reversing the verifikat posted for it",
    {"companyId": str(company_id), "inboxItemId": inbox_item_id, "journalEntryId": journal_entry_id, "outcome": claim["status"]},
  )
  await cancel_orphaned_entry.reverse_orphaned_journal_entry(session, company_id, user_id, journal_entry_id, LOSER_GAP_EXPLANATION)
  return claim


async def read_inbox_item_booking_state(session: AsyncSession, company_id: UUID | str, inbox_item_id: str) -> InboxItemBookingState:
  """Whether the item may be booked, read before posting. Booked means a supplier invoice holds it, or a verifikat that
  still books it (anything but reversed or cancelled) does: its pointer's, or the one its document sits on, stamp or
  not. A pointer at a reversed verifikat is stale: the door may replace exactly that value."""
  read = await repository.fetch(
    session,
    f"""
      SELECT created_journal_entry_id, created_supplier_invoice_id, document_id, extracted_data, {INBOX_ITEM_DOCUMENT_HOLD}
      FROM invoice_inbox_items
      WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(CAST(:c AS text) AS uuid)
    """,
    {"id": inbox_item_id, "c": str(company_id)},
  )
  if read.error is not None:
    return {"state": "error", "error": read.error}
  item = read.first
  if item is None:
    return {"state": "missing"}
  booking = await booking_state_of_item(session, company_id, with_document_hold(item))
  if booking["state"] != "open":
    return booking
  extracted = item.get("extracted_data")
  document_id = item.get("document_id")
  return {
    **booking,
    **({"extracted_data": extracted} if extracted is not None else {}),
    **({"document_id": str(document_id)} if document_id else {}),
  }


async def booking_state_of_item(session: AsyncSession, company_id: UUID | str, item: Mapping[str, Any]) -> InboxItemBookingState:
  """read_inbox_item_booking_state for a door that read the row itself, INBOX_ITEM_DOCUMENT_HOLD included (through
  with_document_hold: the row carries document_journal_entry_id)."""
  pointer = _id(item.get("created_journal_entry_id"))
  supplier_invoice_id = _id(item.get("created_supplier_invoice_id"))
  if supplier_invoice_id:
    return {"state": "booked", "journal_entry_id": pointer, "supplier_invoice_id": supplier_invoice_id}
  held_by = _id(item.get("document_journal_entry_id"))

  def open_or_held(replaces: str | None) -> InboxItemBookingState:
    if held_by:
      return {"state": "booked", "journal_entry_id": held_by, "supplier_invoice_id": None}
    return {"state": "open", "replaces": replaces}

  if not pointer:
    return open_or_held(None)

  entry = await repository.fetch(
    session,
    "SELECT status FROM journal_entries WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(CAST(:c AS text) AS uuid)",
    {"id": pointer, "c": str(company_id)},
  )
  if entry.error is not None:
    return {"state": "error", "error": entry.error}
  status = entry.first.get("status") if entry.first else None
  if status and status in SPENT_ENTRY_STATUSES:
    return open_or_held(pointer)
  return {"state": "booked", "journal_entry_id": pointer, "supplier_invoice_id": None}
