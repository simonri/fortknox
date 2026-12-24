"""The status sync's two debit sweeps (settleExecutedOrdersByDebit and linkOrdersWithoutInvoiceByDebit of
src/lib/payments/orders/sync.ts): the debits already in the feed of orders nobody has settled or linked. They call no bank, so they run on
a budget of their own.

An executed order still unsettled whose debit is in the feed and still unbooked (the debit arrived before the bank reported the payment
executed) is booked with it (order_auto_settle), the same way ingest books a debit that arrives after. And a signed order without an
invoice (skattekonto, salary) whose debit is in the feed, booked or not, is linked to it and executed (link_order_to_debit): a bank may
answer RCVD long after the money left.
"""

from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message, pg_row
from api.common.dates import add_days_iso, today_iso_stockholm
from api.common.js_error import error_message
from api.common.run_budget import RunBudget
from api.transactions.payments.order_auto_settle import link_order_to_debit, settle_order_with_debit, with_finished_signings
from api.transactions.payments.order_debit_match import (
  DEBIT_FEEDS,
  DEBIT_LINKABLE_ORDER_STATUSES,
  DEBIT_WINDOW_DAYS_AFTER,
  DEBIT_WINDOW_DAYS_BEFORE,
  debit_of_transaction,
  find_linkable_order_for_debit,
  find_order_for_debit,
  is_debit_linkable_order,
  is_debit_settleable_order,
)
from api.transactions.payments.order_release import keep_written

EXECUTED_ORDER_SWEEP_DAYS = 14
"""An executed order is swept for its debit this long after the bank executed it."""
_ORDER_LIMIT = 200
_DEBIT_READ_SLACK_DAYS = 3
"""The debit read is bounded by booking date; the matcher then applies the exact window to the booking date or the value date, which may lie
a few days apart around a weekend."""

type _Row = dict[str, Any]


def logged_error(error: Exception) -> str:
  """An error's own message: the database's without SQLAlchemy's statement and its parameters."""
  return pg_error_message(error) if isinstance(error, DBAPIError) else error_message(error)


async def _rows(session: AsyncSession, sql: str, params: Mapping[str, Any]) -> list[_Row]:
  """A read that may fail without costing the run its transaction."""
  async with session.begin_nested():
    return [pg_row(row) for row in (await session.execute(text(sql), dict(params))).mappings()]


async def _debits_of_shape(session: AsyncSession, source: str, order: _Row, extra: str = "") -> list[_Row]:
  """The feed's debits of the order's amount from its account around its execution day."""
  requested = order["requested_execution_date"]
  return await _rows(
    session,
    f"""
      SELECT * FROM {source}
       WHERE company_id = CAST(:company AS uuid) AND cash_account_id = CAST(:account AS uuid) AND currency = :currency AND amount = :amount
         AND supplier_invoice_id IS NULL AND import_source = ANY(CAST(:feeds AS text[])) AND date BETWEEN :from AND :to {extra}
       LIMIT 20
    """,
    {
      "company": order["company_id"],
      "account": order["cash_account_id"],
      "currency": order["currency"],
      "amount": -Decimal(str(order["amount"])),
      "feeds": list(DEBIT_FEEDS),
      "from": date.fromisoformat(add_days_iso(requested, -(DEBIT_WINDOW_DAYS_BEFORE + _DEBIT_READ_SLACK_DAYS))),
      "to": date.fromisoformat(add_days_iso(requested, DEBIT_WINDOW_DAYS_AFTER + _DEBIT_READ_SLACK_DAYS)),
    },
  )


def _the_one(matches: Sequence[_Row]) -> _Row | None:
  """The only match, or the only one the bank itself named by the order's end-to-end id. Anything else is left for a person."""
  if len(matches) == 1:
    return matches[0]
  named = [match for match in matches if match["basis"] == "end_to_end_id"]
  return named[0] if len(named) == 1 else None


async def _unbooked_debit_for(session: AsyncSession, order: _Row) -> _Row | None:
  """The one unbooked debit in the feed that is this order's (find_order_for_debit decides, with the same rules ingest applies)."""
  matches = []
  for row in await _debits_of_shape(session, "open_bank_rows", order):
    if match := find_order_for_debit(debit_of_transaction(row), [order]):
      matches.append({"transaction": row, "confidence": match["confidence"], "basis": match["basis"]})
  return _the_one(matches)


async def settle_executed_orders_by_debit(session: AsyncSession, log: Any, result: dict[str, Any], budget: RunBudget) -> None:
  """settleExecutedOrdersByDebit: executed orders nobody has settled, each booked with its own debit when exactly one unbooked debit in
  the feed is it. Idempotent: the order and the debit are read again right before booking (settle_order_with_debit), and a settled order
  leaves the read's filter."""
  try:
    read = await _rows(
      session,
      """
        SELECT * FROM payment_orders
         WHERE status = 'executed' AND supplier_invoice_payment_id IS NULL AND supplier_invoice_id IS NOT NULL AND provider_payment_id IS NOT NULL
           AND executed_at >= :since
         ORDER BY executed_at LIMIT :cap
      """,
      {"since": datetime.now(UTC) - timedelta(days=EXECUTED_ORDER_SWEEP_DAYS), "cap": _ORDER_LIMIT},
    )
  except Exception as error:
    # Additive to the status sync: its failure never undoes the statuses applied before it.
    result["errors"] += 1
    log.error("executed payment orders could not be read for the debit sweep", error=logged_error(error))  # noqa: TRY400 - as the TS log.error
    return
  orders = [order for order in read if is_debit_settleable_order(order)]

  for index, order in enumerate(orders):
    # Idempotent and read oldest first: what is left is settled by the next run.
    if not budget.allows():
      result["deferred"] += len(orders) - index
      break
    try:
      debit = await _unbooked_debit_for(session, order)
      if debit is None:
        continue
      outcome = await settle_order_with_debit(session, {"order": order, **debit, "log": log})
      await keep_written(session)
    except Exception as error:
      result["errors"] += 1
      log.warning("debit sweep failed for one order", orderId=order["id"], error=logged_error(error))
      continue
    ids = {"orderId": order["id"], "transactionId": debit["transaction"]["id"]}
    if outcome["ok"]:
      result["settledByDebit"] += 1
      log.info("executed payment order settled with its debit", **ids, basis=debit["basis"], orderLinked=outcome["orderLinked"])
    else:
      log.info("executed payment order left unsettled", **ids, reason=outcome["reason"], code=outcome["code"])


async def _linkable_debit_for(session: AsyncSession, order: _Row, company_orders: Sequence[_Row]) -> _Row | None:
  """The one debit in the feed, booked or not, that is this order's: the order's amount from its account in its execution window, naming
  it (find_linkable_order_for_debit decides among all of the company's linkable orders, so a debit two of them could be is left alone). A
  debit another order is linked to already is not a candidate."""
  matches = []
  for row in await _debits_of_shape(session, "transactions", order, "AND is_ignored = false"):
    link = find_linkable_order_for_debit(debit_of_transaction(row), company_orders)
    if link and link["order"]["id"] == order["id"]:
      matches.append({"transaction": row, "basis": link["basis"]})
  if len(matches) > 1:
    # Another order's debit of the same shape (a salary run pays several employees the same message) is not this one's.
    linked = {
      row["matched_transaction_id"]
      for row in await _rows(
        session,
        """
          SELECT matched_transaction_id FROM payment_orders
           WHERE company_id = CAST(:company AS uuid) AND matched_transaction_id = ANY(CAST(:ids AS uuid[]))
        """,
        {"company": order["company_id"], "ids": [match["transaction"]["id"] for match in matches]},
      )
    }
    matches = [match for match in matches if match["transaction"]["id"] not in linked]
  return _the_one(matches)


async def link_orders_without_invoice_by_debit(session: AsyncSession, log: Any, result: dict[str, Any], budget: RunBudget) -> None:
  """linkOrdersWithoutInvoiceByDebit: signed orders without an invoice (skattekonto, salary) nobody has linked, each linked to its own
  debit when exactly one debit in the feed is it. Books nothing. An order is read from the day before its execution date (the earliest its
  debit may land) until EXECUTED_ORDER_SWEEP_DAYS after. Idempotent: link_order_to_debit reads the order, its signing and the debit again,
  and a linked order leaves the read's filter."""
  today = today_iso_stockholm()
  try:
    read = await _rows(
      session,
      """
        SELECT * FROM payment_orders
         WHERE status = ANY(CAST(:statuses AS text[])) AND supplier_invoice_id IS NULL AND matched_transaction_id IS NULL
           AND provider_payment_id IS NOT NULL AND requested_execution_date BETWEEN :from AND :to
         ORDER BY requested_execution_date LIMIT :cap
      """,
      {
        "statuses": list(DEBIT_LINKABLE_ORDER_STATUSES),
        "from": date.fromisoformat(add_days_iso(today, -EXECUTED_ORDER_SWEEP_DAYS)),
        "to": date.fromisoformat(add_days_iso(today, DEBIT_WINDOW_DAYS_BEFORE)),
        "cap": _ORDER_LIMIT,
      },
    )
    # With the signings that finished while the bank still answers RCVD.
    orders = [order for order in await with_finished_signings(session, read) if is_debit_linkable_order(order)]
  except Exception as error:
    result["errors"] += 1
    log.error("payment orders without an invoice could not be read for the debit sweep", error=logged_error(error))  # noqa: TRY400 - as the TS log.error
    return

  for index, order in enumerate(orders):
    if not budget.allows():
      result["deferred"] += len(orders) - index
      break
    try:
      debit = await _linkable_debit_for(session, order, [o for o in orders if o["company_id"] == order["company_id"]])
      if debit is None:
        continue
      outcome = await link_order_to_debit(session, {"order": order, **debit, "log": log})
      await keep_written(session)
    except Exception as error:
      result["errors"] += 1
      log.warning("debit link sweep failed for one order", orderId=order["id"], error=logged_error(error))
      continue
    ids = {"orderId": order["id"], "transactionId": debit["transaction"]["id"]}
    if outcome["ok"]:
      result["linkedByDebit"] += 1
      log.info("payment order without an invoice linked to its debit", **ids, basis=debit["basis"], fromStatus=outcome["fromStatus"])
    else:
      log.info("payment order without an invoice left unlinked", **ids, reason=outcome["reason"])
