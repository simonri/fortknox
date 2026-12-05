"""A deleted company's Open Payments connections end with it (port of
src/lib/events/handlers/company-deleted-bank-feed-handler.ts). Once the company is archived nobody can open Kopplingar to
disconnect them, yet each consent stays live at the bank, and the sync would keep reading a company its members were told
is gone.

Every row that may still hold a consent (any status but 'revoked') goes through the same disconnect a person makes
(disconnect_bank_feed_connection). The actor is the owner who deleted the company; members are kept on an archived
company, so the disconnect's membership check holds. Read as the service role did: raw SQL, outside the ORM's tenancy
filter.

One at a time: each disconnect checks the company's bank configuration token, which the one before it changes. Best
effort and never raised: the deletion has already happened, and a connection that fails twice is logged without stopping
the next. Enable Banking rows are not touched here.
"""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.logger import create_logger
from api.events.consumers import ConsumerEvent, EventConsumer, EventConsumerContext, event_consumer
from api.events.types import CompanyDeleted
from api.transactions import service as banking

log = create_logger("company-deleted-bank-feed")


async def end_bank_feeds_of_deleted_company(payload: CompanyDeleted, session: AsyncSession | None) -> None:
  if session is None:
    from api.worker import AsyncSessionMaker

    async with AsyncSessionMaker() as own:
      await _end(payload, own)
      await own.commit()
    return
  await _end(payload, session)


async def _end(payload: CompanyDeleted, session: AsyncSession) -> None:
  company_id, user_id = payload.company_id, payload.user_id

  # Only an archived company: ending a consent makes its owner sign again with BankID, so a stray event never reaches a
  # live company's bank.
  try:
    async with session.begin_nested():
      company = (await session.execute(text("SELECT archived_at FROM companies WHERE id::text = :id"), {"id": company_id})).first()
  except Exception as error:
    log.error("deleted company not read; its bank connections were left as they are", {"companyId": company_id, "message": str(error)})  # noqa: TRY400 (create_logger)
    return
  if company is None or company.archived_at is None:
    log.warn("company.deleted for a company that is not archived; its bank connections were left as they are", {"companyId": company_id})
    return

  try:
    async with session.begin_nested():
      connections = (
        await session.execute(
          text("SELECT id FROM bank_connections WHERE company_id::text = :company_id AND aggregator = :aggregator AND status <> 'revoked'"),
          {"company_id": company_id, "aggregator": banking.OPEN_PAYMENTS_AGGREGATOR},
        )
      ).all()
  except Exception as error:
    log.error("bank connections of the deleted company not read; none was disconnected", {"companyId": company_id, "message": str(error)})  # noqa: TRY400 (create_logger)
    return

  for row in connections:
    connection_id = str(row.id)
    # Once more after a failure: a sync that writes the connection between the disconnect's configuration read and its
    # write is refused as BANK_CONFIGURATION_CHANGED, and nothing else reaches this row once the company is hidden.
    failure = await _disconnect_once(session, company_id, user_id, connection_id)
    if failure:
      failure = await _disconnect_once(session, company_id, user_id, connection_id)
    if failure:
      log.error("bank connection of the deleted company not disconnected", {"companyId": company_id, "connectionId": connection_id, "failure": failure})
    else:
      log.info("bank connection of the deleted company disconnected", {"companyId": company_id, "connectionId": connection_id})


async def _disconnect_once(session: AsyncSession, company_id: str, user_id: str, connection_id: str) -> str | None:
  """None when the connection is disconnected (or already gone), else why not."""
  try:
    async with session.begin_nested():
      outcome = await banking.disconnect_bank_feed_connection(session, company_id, user_id, connection_id)
  except Exception as error:
    return str(error)
  return None if outcome.get("ok") or outcome.get("code") == "NOT_FOUND" else str(outcome.get("code"))


async def _handle(event: ConsumerEvent, ctx: EventConsumerContext, session: AsyncSession | None) -> None:
  await end_bank_feeds_of_deleted_company(event.payload, session)  # type: ignore[arg-type]


DELETED_COMPANY_BANK_FEEDS_CONSUMER: EventConsumer = event_consumer(
  id="deleted-company-bank-feeds", owner="bank-feed", event_types=["company.deleted"], handle=_handle
)
"""A deleted company's Open Payments connections are disconnected and their consents ended at the bank, as a person's
disconnect does: nobody can reach them once the company is hidden, and each live consent is billed."""
