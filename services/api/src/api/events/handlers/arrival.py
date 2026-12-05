"""The arrival handlers: what core does when bank rows arrive or a supplier invoice is settled. Ports of
src/lib/events/handlers/forecast-realise-handler.ts, inbox-bank-match-handler.ts and inbox-companion-handler.ts.

- forecast-realise: actuals replace forecasts. Arriving bank rows that pay open liquidity forecast rows mark them
  realised (api.reports.service.realise_forecast_rows). Only the forecast's own rows are written; nothing is booked.
- inbox-bank-match: match on arrival, the bank's side. The open inbox items an arriving row could pay are looked at
  again, so an invoice that came in before its payment shows "Ser redan betald ut" once the payment is in the bank.
- inbox-receipt-follow: the receipt follows its invoice onto the payment. A supplier invoice registered from an inbox
  item that came with its receipt was settled against a bank row, so the receipt becomes an underlag of the payment's
  verifikat. A refusal is an answer, logged where it is made; an exception raises to the bus.

Best effort inline: a failure raises to the event bus, which logs it as an error with the event type and this
consumer's name and never fails the sync or the settlement with it (api.events.bus).
"""

from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.agent import service as operations
from api.events.consumers import ConsumerEvent, EventConsumer, EventConsumerContext, event_consumer
from api.events.types import SupplierInvoiceMatchConfirmed, TransactionSynced
from api.reports import service as forecast


async def _on_session[T](session: AsyncSession | None, run: Callable[[AsyncSession], Awaitable[T]]) -> T:
  """The emitter's session, or, for an emit without one (EventBus.emit(session=None)), a session of the handler's own
  that it commits: the TS handlers always had a client (createServiceClientNoCookies)."""
  if session is not None:
    return await run(session)
  from api.worker import AsyncSessionMaker

  async with AsyncSessionMaker() as own:
    result = await run(own)
    await own.commit()
  return result


async def realise_forecast_rows_on_arrival(payload: TransactionSynced, session: AsyncSession | None) -> None:
  transactions = payload.transactions
  company_id = payload.company_id
  if not company_id or not isinstance(transactions, list) or len(transactions) == 0:
    return
  rows: list[dict[str, Any]] = list(transactions)
  await _on_session(session, lambda own: forecast.realise_forecast_rows(own, company_id, rows))


async def propose_inbox_bank_matches(payload: TransactionSynced, session: AsyncSession | None) -> None:
  transactions = payload.transactions
  company_id = payload.company_id
  if not company_id or not isinstance(transactions, list) or len(transactions) == 0:
    return
  rows: list[dict[str, Any]] = list(transactions)
  await _on_session(session, lambda own: operations.propose_bank_matches_for_arrived_rows(own, company_id, rows))


async def follow_receipt_on_supplier_payment(payload: SupplierInvoiceMatchConfirmed, session: AsyncSession | None) -> None:
  supplier_invoice = payload.supplier_invoice
  invoice_id = supplier_invoice.get("id") if isinstance(supplier_invoice, dict) else None
  company_id = payload.company_id
  if not company_id or not invoice_id:
    return
  follows = await _on_session(session, lambda own: operations.follow_receipts_of_supplier_invoice(own, company_id, payload.user_id, str(invoice_id)))
  crashed = sum(1 for follow in follows if follow.get("status") == "failed" and follow.get("code") == "UNKNOWN_ERROR")
  if crashed > 0:
    raise RuntimeError(f"inbox companion: {crashed} receipt follow(s) could not run")


async def _inbox_bank_match(event: ConsumerEvent, ctx: EventConsumerContext, session: AsyncSession | None) -> None:
  await propose_inbox_bank_matches(event.payload, session)  # type: ignore[arg-type]


async def _forecast_realise(event: ConsumerEvent, ctx: EventConsumerContext, session: AsyncSession | None) -> None:
  await realise_forecast_rows_on_arrival(event.payload, session)  # type: ignore[arg-type]


async def _inbox_receipt_follow(event: ConsumerEvent, ctx: EventConsumerContext, session: AsyncSession | None) -> None:
  await follow_receipt_on_supplier_payment(event.payload, session)  # type: ignore[arg-type]


INBOX_BANK_MATCH_CONSUMER: EventConsumer = event_consumer(id="inbox-bank-match", owner="inbox", event_types=["transaction.synced"], handle=_inbox_bank_match)
FORECAST_REALISE_CONSUMER: EventConsumer = event_consumer(id="forecast-realise", owner="ledger", event_types=["transaction.synced"], handle=_forecast_realise)
INBOX_RECEIPT_FOLLOW_CONSUMER: EventConsumer = event_consumer(
  id="inbox-receipt-follow", owner="inbox", event_types=["supplier_invoice.match_confirmed"], handle=_inbox_receipt_follow
)
