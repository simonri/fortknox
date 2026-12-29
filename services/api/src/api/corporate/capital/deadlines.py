"""The deadlines a capital event raises, as rows in `deadlines` keyed by source_key (port of src/lib/bolaget/capital/deadlines.ts):

  bolaget:ku31:<year>                 KU31 by 31 January (SFL 24:1), only when the company has not turned on the
                                      kontrolluppgifter deadline the generator already raises, so the two never duplicate.
  bolaget:capital:<id>:registration   nyemission 6 months (ABL 13:27), fondemission genast (12:10), minskning 4 months (20:19).
  bolaget:capital:<id>:notice         minskning: notice by post to the holders whose shares go (20:18).
  bolaget:dividend:<id>:registration  dividend decided at an extra stämma, filed genast (18:10).

A reminder is a help, never the record: a failed write is logged and the capital event stands."""

from sqlalchemy.exc import DBAPIError

from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.rows import pg_error_message
from api.common.dates import today_iso_stockholm
from api.corporate import repository
from api.corporate.system_deadlines import SystemDeadlineDraft, write_system_deadline


async def upsert_capital_deadline(ctx: OperationContext, draft: SystemDeadlineDraft) -> None:
  try:
    async with ctx.session.begin_nested():
      row = await repository.deadline_by_source_key(ctx.session, ctx.company_id, draft.source_key)
      await write_system_deadline(ctx.session, ctx.company_id, draft, row, today_iso_stockholm())
  except DBAPIError as e:
    ctx.log.warning("[bolaget] capital deadline write failed", companyId=str(ctx.company_id), sourceKey=draft.source_key, error=pg_error_message(e))


async def complete_capital_deadlines(ctx: OperationContext, source_key_prefix: str) -> None:
  """Complete the open deadlines under a key prefix (the event they reminded of is done)."""
  try:
    async with ctx.session.begin_nested():
      await repository.complete_deadlines(ctx.session, ctx.company_id, source_key_prefix)
  except DBAPIError as e:
    ctx.log.warning(
      "[bolaget] capital deadline completion failed",
      companyId=str(ctx.company_id),
      sourceKeyPrefix=source_key_prefix,
      error=pg_error_message(e),
    )


def ku31_deadline_key(year: int) -> str:
  return f"bolaget:ku31:{year}"


async def sync_ku31_deadline(ctx: OperationContext, year: int) -> None:
  """The KU31 reminder for an inkomstår in which a dividend is paid: 31 January the year after (SFL 24:1). Left to the existing
  kontrolluppgifter deadline when the company has turned it on."""
  if await repository.kontrolluppgifter_enabled(ctx.session, ctx.company_id):
    return
  notes = (
    f"Utdelning har betalats ut under {year}. Kontrolluppgift KU31 för varje fysisk person och dödsbo som fått utdelning "
    + f"ska lämnas till Skatteverket senast den 31 januari {year + 1} (24 kap. 1 § skatteförfarandelagen). "
    + "Filen skapas under Bolaget, Kapital och utdelning, och lämnas i Skatteverkets e-tjänst Lämna kontrolluppgifter."
  )
  await upsert_capital_deadline(
    ctx,
    SystemDeadlineDraft(
      source_key=ku31_deadline_key(year),
      title=f"Kontrolluppgift KU31 (utdelning) för inkomstår {year}",
      due_on=f"{year + 1}-01-31",
      priority="important",
      notes=notes,
    ),
  )
