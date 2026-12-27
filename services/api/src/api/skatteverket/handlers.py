"""A tax account row follows the rättelse of the verifikat it names (src/lib/skatteverket/handlers/tax-row-follows-correction.ts).

A row booked from the skattekonto, or linked to a verifikat that settles it, names that verifikat in
skattekonto_transactions.journal_entry_id. A rättelse (correct_entry) reverses the verifikat and posts the corrected one in its place.
Left behind, the row names the reversed original: the reconciliation reads a dead link and counts the corrected verifikat's amount as
unexplained. So the pointer moves to the corrected verifikat, and only the pointer: a changed amount shows in the reconciliation.

Only when the original was actually reversed: a storno moved out of a locked year leaves the original posted, and what names it stays.

Never raises: the correction is posted, and a failure here must not reach the other consumers of the event. It is logged."""

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.logger import create_logger
from api.events.consumers import ConsumerEvent, EventConsumer, EventConsumerContext, event_consumer
from api.events.types import JournalEntryCorrected

log = create_logger("skattekonto-row-follows-correction")


async def move_tax_account_rows_on_correction(payload: JournalEntryCorrected, session: AsyncSession | None) -> None:
  original_id, corrected_id = str(payload.original["id"]), str(payload.corrected["id"])
  try:
    if session is not None:
      return await _move_rows(session, str(payload.company_id), original_id, corrected_id)
    from api.worker import AsyncSessionMaker

    async with AsyncSessionMaker() as own:
      await _move_rows(own, str(payload.company_id), original_id, corrected_id)
      await own.commit()
  except Exception as err:
    log.error("tax account rows did not follow the correction", err, {"originalEntryId": original_id})  # noqa: TRY400


async def _move_rows(session: AsyncSession, company_id: str, original_id: str, corrected_id: str) -> None:
  try:
    async with session.begin_nested():
      status = await session.scalar(
        text("SELECT status FROM journal_entries WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"), {"id": original_id, "c": company_id}
      )
  except DBAPIError as err:
    log.error("could not read the corrected verifikat", err, {"originalEntryId": original_id})  # noqa: TRY400
    return
  if status != "reversed":
    return
  try:
    async with session.begin_nested():
      await session.execute(
        text("""
          UPDATE skattekonto_transactions SET journal_entry_id = CAST(:corrected AS uuid)
          WHERE company_id = CAST(:c AS uuid) AND journal_entry_id = CAST(:original AS uuid)
        """),
        {"corrected": corrected_id, "c": company_id, "original": original_id},
      )
  except DBAPIError as err:
    log.error("could not move tax account rows to the corrected verifikat", err, {"originalEntryId": original_id, "correctedEntryId": corrected_id})  # noqa: TRY400


async def _follow(event: ConsumerEvent, _ctx: EventConsumerContext, session: AsyncSession | None) -> None:
  await move_tax_account_rows_on_correction(event.payload, session)  # type: ignore[arg-type]


TAX_ACCOUNT_ROW_FOLLOWS_CORRECTION_CONSUMER: EventConsumer = event_consumer(
  id="tax-account-row-follows-correction", owner="skatteverket", event_types=["journal_entry.corrected"], handle=_follow
)
