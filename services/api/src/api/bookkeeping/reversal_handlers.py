"""What the ledger does when a verifikat is reversed or corrected (port of
src/lib/bookkeeping/handlers/unlearn-on-reversal.ts and cancel-accruals-on-origin-reversal.ts), subscribed by
api.events.registry as the consumers unlearn-on-reversal and accrual-origin-reversal.

unlearn-on-reversal: a reversed bank booking takes back what it taught. Every way a verifikat is reversed (Ångra on the
row, "Ångra alla", storno from the verifikat, an agent's reverse) ends in reverse_entry, which emits
journal_entry.reversed, or in correct_entry, which emits journal_entry.corrected instead. Both are handled here, so the
counterpart template learned from the booking is corrected in one place.

accrual-origin-reversal: a reversed verifikat takes its manual periodiseringar with it. The storno took the amount off the
17xx/29xx account, so the plans that spread it are cancelled and the months they posted stornoed, as crediting an invoice
cancels the invoice's plans. A storno and rättelse (correct_entry, journal_entry.corrected) keeps its plans: the rättelse
stands in for the origin.

Neither blocks the reversal: a failure raises to the event bus, which logs it as an error with the event type and the
consumer's name and isolates it from the other consumers and the emitter. The posting run then still books no month of a
plan whose origin is gone (accruals_service).
"""

from collections.abc import Awaitable, Callable, Mapping, Sequence, Set
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import accruals_manual, counterparty_templates, vat_registration
from api.bookkeeping.counterparty_templates import UnlearnOutcome
from api.bookkeeping.line_side import js_number_or_zero
from api.bookkeeping.rows import pg_error_message, pg_row
from api.common.logger import create_logger
from api.events.consumers import ConsumerEvent, EventConsumer, EventConsumerContext, event_consumer
from api.events.types import JournalEntryCorrected, JournalEntryReversed

log = create_logger("bookkeeping.accruals.origin-reversal")

type Entry = Mapping[str, Any]
type Lines = Sequence[Mapping[str, Any]]


async def _on_session(session: AsyncSession | None, run: Callable[[AsyncSession], Awaitable[None]]) -> None:
  """The emitter's session, or, for an emit without one, a session of the handler's own that it commits: the TS handlers
  always had a client (createServiceClientNoCookies)."""
  if session is not None:
    return await run(session)
  from api.worker import AsyncSessionMaker

  async with AsyncSessionMaker() as own:
    await run(own)
    await own.commit()


async def _read(session: AsyncSession, failure: str, sql: str, **params: Any) -> list[dict[str, Any]]:
  """The rows of a read, or a RuntimeError "<failure>: <database message>": a failed read must not read as no row."""
  try:
    async with session.begin_nested():
      return [pg_row(row) for row in (await session.execute(text(sql), params)).mappings()]
  except DBAPIError as error:
    raise RuntimeError(f"{failure}: {pg_error_message(error)}") from error


async def _entry_lines(session: AsyncSession, entry: Entry, failure: str) -> Lines:
  if entry.get("lines"):
    return entry["lines"]
  return await _read(
    session,
    failure,
    "SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = CAST(:id AS uuid) ORDER BY id",
    id=str(entry["id"]),
  )


# ── unlearn-on-reversal ──────────────────────────────────────────────────────────────────────────────────────────


async def unlearn_on_reversal(payload: JournalEntryReversed, session: AsyncSession | None) -> None:
  """unlearnOnReversal, the journal_entry.reversed handler."""

  async def run(own: AsyncSession) -> None:
    await unlearn_reversed_bank_booking(own, payload.company_id, payload.original_entry)

  await _on_session(session, run)


async def unlearn_on_correction(payload: JournalEntryCorrected, session: AsyncSession | None) -> None:
  """unlearnOnCorrection, the journal_entry.corrected handler. A correction that drops an account or side the booking
  taught (another cost account, other moms), or adds a moms account it did not book (moms on a booking that had none,
  reverse charge on one learned without it), takes the original's occurrence back, as a reversal does. One that keeps every
  taught account on its side and adds no moms rejected nothing: a new date, amount or text, or lines only added to it (the
  missing reverse-charge basis pair, a rounding line). A correction the system made (keep_learned_templates: the
  kontantmetod cut-off) rejected nothing either."""
  if payload.keep_learned_templates:
    return

  async def run(own: AsyncSession) -> None:
    await _unlearn_corrected(own, payload.company_id, payload.original, payload.corrected)

  await _on_session(session, run)


_LINES_FAILURE = "corrected bank booking: verifikat lines read failed"


async def _unlearn_corrected(session: AsyncSession, company_id: str, original: Entry, corrected: Entry) -> None:
  # The verifikat corrected here may itself be a correction (source_type 'correction', no bank identity): the occurrence
  # was taught by the bank booking at the start of its correction_of_id chain.
  chain = await _correction_chain(session, company_id, original)
  booking = chain[-1]
  taught = _kontering_sides(await _entry_lines(session, booking, _LINES_FAILURE))
  if not _rejects_kontering(taught, await _entry_lines(session, corrected, _LINES_FAILURE)):
    return
  # An earlier correction that rejected the kontering already took the occurrence back; a second withdrawal would take
  # one the booking never gave.
  for link in chain[:-1]:
    if _rejects_kontering(taught, await _entry_lines(session, link, _LINES_FAILURE)):
      return
  await unlearn_reversed_bank_booking(session, company_id, booking)


# Longer than any real run of corrections; a guard against a cycle in the links.
_MAX_CORRECTION_CHAIN = 50


async def _correction_chain(session: AsyncSession, company_id: str, entry: Entry) -> list[Entry]:
  """The entry, then each verifikat it corrects through correction_of_id, ending at the first booking."""
  chain: list[Entry] = [entry]
  current = entry
  while current.get("source_type") == "correction":
    if len(chain) > _MAX_CORRECTION_CHAIN:
      raise RuntimeError(f"corrected bank booking: correction chain of {current['id']} too long")
    if "correction_of_id" in current:
      parent_id = current["correction_of_id"]
    else:
      links = await _read(
        session,
        "corrected bank booking: correction link read failed",
        "SELECT correction_of_id FROM journal_entries WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
        id=str(current["id"]),
        c=str(company_id),
      )
      parent_id = links[0]["correction_of_id"] if links else None
    if not parent_id:
      break
    parents = await _read(
      session,
      "corrected bank booking: corrected verifikat read failed",
      "SELECT id, source_type, source_id, correction_of_id FROM journal_entries WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
      id=str(parent_id),
      c=str(company_id),
    )
    if not parents:
      break
    current = parents[0]
    chain.append(current)
  return chain


def _kontering_sides(lines: Lines) -> set[str]:
  """The accounts a verifikat books, each with its side."""
  sides: set[str] = set()
  for line in lines:
    if js_number_or_zero(line["debit_amount"]) > 0:
      sides.add(f"D{line['account_number']}")
    if js_number_or_zero(line["credit_amount"]) > 0:
      sides.add(f"K{line['account_number']}")
  return sides


def _rejects_kontering(taught: Set[str], lines: Lines) -> bool:
  """Whether these lines reject the booking's kontering: they leave out an account or side it taught, or book a moms
  account (26xx, isMomsAccount) it did not."""
  kept = _kontering_sides(lines)
  return bool(taught - kept) or any(side[1:].startswith("26") for side in kept - taught)


async def unlearn_reversed_bank_booking(session: AsyncSession, company_id: UUID | str, entry: Entry) -> UnlearnOutcome | None:
  """unlearnReversedBankBooking: None when the entry booked no bank line of the company."""
  if entry.get("source_type") != "bank_transaction" or not entry.get("source_id"):
    return None
  transactions = await _read(
    session,
    "reversed bank booking: transaction read failed",
    "SELECT merchant_name, original_description, description FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
    id=str(entry["source_id"]),
    c=str(company_id),
  )
  if not transactions:
    return None
  lines = await _entry_lines(session, entry, "reversed bank booking: verifikat lines read failed")
  # Registered or not decides whether a booking without moms says anything against the moms the template holds.
  registered = await vat_registration.read_vat_registration(session, company_id)
  return await counterparty_templates.unlearn_counterparty_template(session, company_id, transactions[0], lines, registered)


async def _unlearn(event: ConsumerEvent, ctx: EventConsumerContext, session: AsyncSession | None) -> None:
  if event.type == "journal_entry.corrected":
    await unlearn_on_correction(event.payload, session)  # type: ignore[arg-type]
  else:
    await unlearn_on_reversal(event.payload, session)  # type: ignore[arg-type]


UNLEARN_ON_REVERSAL_CONSUMER: EventConsumer = event_consumer(
  id="unlearn-on-reversal", owner="transactions", event_types=["journal_entry.reversed", "journal_entry.corrected"], handle=_unlearn
)
"""A reversed or corrected bank booking takes back the counterpart template it taught."""


# ── accrual-origin-reversal ──────────────────────────────────────────────────────────────────────────────────────


async def cancel_accruals_on_origin_reversal(payload: JournalEntryReversed, session: AsyncSession | None) -> None:
  """cancelAccrualsOnOriginReversal: cancel the manual plans of the reversed verifikat, stornoes dated as the storno."""
  original = payload.original_entry
  # A dissolution's or a storno's own reversal is never a manual plan's origin.
  if original.get("source_type") in ("accrual", "storno"):
    return

  async def run(own: AsyncSession) -> None:
    result = await accruals_manual.cancel_manual_schedules_for_origin(
      own, UUID(str(payload.company_id)), payload.user_id, str(original["id"]), reversal_date=payload.reversal_entry["entry_date"]
    )
    if result.failed_reversals > 0:
      # An error, not a warning: this consumer runs once per reversal and nothing retries it, so a month left standing here
      # stays on the interim account until a person undoes the plan. The plan stays active with the reason on its months
      # (cancel_schedules), which is what the user sees.
      log.error(
        "manual accrual months could not be reversed with their origin",
        RuntimeError("accrual months left standing after their origin was reversed"),
        {"companyId": payload.company_id, "originEntryId": original["id"], "failedReversals": result.failed_reversals},
      )

  await _on_session(session, run)


async def _cancel_accruals(event: ConsumerEvent, ctx: EventConsumerContext, session: AsyncSession | None) -> None:
  await cancel_accruals_on_origin_reversal(event.payload, session)  # type: ignore[arg-type]


ACCRUAL_ORIGIN_REVERSAL_CONSUMER: EventConsumer = event_consumer(
  id="accrual-origin-reversal", owner="ledger", event_types=["journal_entry.reversed"], handle=_cancel_accruals
)
"""A reversed verifikat cancels the manual periodiseringar it is the origin of and stornoes the months they posted, as a
credit does for an invoice."""
