"""The arrival of one raw bank feed page (port of src/lib/bank-feed/page-arrival.ts, ported early by banking.delta.07).

Both bank syncs archive every page the bank answered as a document before anything is booked from it. That document is
the page exactly as it came, so the arrival points at its bytes and links it; the reference is the document id. No
arrival_outputs per row: every row ingested from the page carries raw_document_id. Best effort: never raises.
"""

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.logger import create_logger
from api.documents import arrivals
from api.transactions.bank_aggregator import BankAggregator

log = create_logger("bank-feed/page-arrival")


async def record_bank_feed_page_arrival(
  session: AsyncSession, *, company_id: str, user_id: str, document_id: str, connection_id: str, account_uid: str, page: int, aggregator: BankAggregator
) -> None:
  """`page` is 1-based, as in the archived file name."""
  try:
    async with session.begin_nested():
      await arrivals.record_document_arrival(
        session,
        company_id=company_id,
        source="bank_feed",
        document_id=document_id,
        fetched_by={"type": "system", "user_id": user_id, "label": aggregator},
        source_meta={"aggregator": aggregator, "bank_connection_id": connection_id, "account_uid": account_uid, "page": page},
      )
  except Exception as err:
    log.warn("bank feed page arrival could not be recorded", {"companyId": company_id, "entityId": document_id, "reason": str(err)})
