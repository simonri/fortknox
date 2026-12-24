"""Settling a bank payment order with its own debit, without a person (port of src/lib/payments/orders/auto-settle.ts, ported early
by banking.delta.18 for the ingest pass; the status sync's sweep, banking.api.18, is its other caller).

The owner approved and BankID-signed exactly this payment (payment_orders), so the bank's matching debit in the feed is the
confirmation: the supplier payment is booked as the user who approved the order, through the function the match route books with
(book_supplier_bank_match), and the payment row settles the order.

Every refusal is a refusal, never a raise (a PortStub excepted): the callers fall back to today's suggestion (ingest) or leave the
order for the next run (the sweep). Right before booking, the order and the transaction are read again, so a debit is never booked
twice and an order never settled twice.

The settlement trigger (settle_payment_order_on_supplier_payment) links an executed order by a payment of its amount, and any signed
order by a debit carrying its end-to-end id. An order the bank has not yet reported executed, matched by amount, account and date,
is outside the trigger's rule: it is linked here, with a 'matched' event that says the debit decided it.

An order without a supplier invoice (skattekonto, salary) has no payment row and no trigger: its debit is booked the way it always
is, and link_order_to_debit only links the order to it and moves it to executed. Nothing is booked there.

Who may link depends on the caller, as orderWriter decided it in Accounted. A bank feed's debit (is_bank_feed_debit, the debits the
status sync's sweep also trusts) links for every caller: Accounted wrote it with the service role. Any other debit was written with
the caller's own client. The service role links it (an API key, MCP, a cron or the system); a signed-in person's session, which may
only read payment orders, books the debit but is refused the link (42501), such as for a bank file a person uploaded. Fortknox has
one session, so the rule is a check on its context (_may_link, authenticated_user), with the same refusal logged. A door that acts
for a credential must therefore name it in the DBContext's actor_type. Every write is filtered to the order and the company the
caller read it from.
"""

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.booking_review_check import unattended_settlement_may_match
from api.bookkeeping.rows import pg_error_code, pg_error_message, pg_row
from api.common.js_error import error_message
from api.common.port_stub import PortStub
from api.invoices.book_supplier_bank_match import book_supplier_bank_match
from api.invoices.matchable_statuses import MATCHABLE_SUPPLIER_INVOICE_STATUSES
from api.money import round_ore_double, to_double
from api.transactions.ingest_route import authenticated_user
from api.transactions.payments.order_debit_match import (
  DEBIT_LINKABLE_ORDER_STATUSES,
  debit_of_transaction,
  find_linkable_order_for_debit,
  is_bank_feed_debit,
  is_debit_linkable_order,
  is_debit_settleable_order,
)
from api.transactions.payments.order_events import log_payment_order_events
from api.transactions.payments.order_status import SIGNING_FINISHED_BATCH_STATUSES

OPEN_ORDER_LOOKBACK_DAYS = 60
"""How far back an open order is still a candidate for a debit in a new batch."""
PAYMENT_ORDER_MATCH_METHOD = "payment_order"
"""The match method the log and the order's event carry for a debit-settled order."""

_LINK_BASIS = {"end_to_end_id": "rule_ocr_reference", "payee": "rule_counterparty", "amount_account_date": "rule_amount_date"}

_LINK_DENIED = ("42501", "permission denied for table payment_orders")
"""The refusal a signed-in person's session met when the debit came from anything but a bank feed."""

type SettleRefusal = Literal[
  "order_not_open",
  "transaction_not_open",
  "amount_mismatch",
  "invoice_not_matchable",
  "booking_review_rule",  # A block (Spärr) may hold what the settlement books: a person books it.
  "booking_failed",
]
type LinkRefusal = Literal["order_not_linkable", "transaction_not_open", "debit_does_not_match", "transaction_linked_elsewhere", "link_failed"]


def _may_link(session: AsyncSession, debit: Mapping[str, Any]) -> bool:
  """orderWriter: a feed debit links for every caller, any other only where the caller was the service role."""
  return is_bank_feed_debit(debit) or authenticated_user(session) is None


async def _read_one(session: AsyncSession, sql: str, params: Mapping[str, Any]) -> dict[str, Any] | None:
  """`.maybeSingle()` whose error the TS dropped: a refused read is no row."""
  try:
    async with session.begin_nested():
      row = (await session.execute(text(sql), dict(params))).mappings().one_or_none()
  except DBAPIError:
    return None
  return pg_row(row) if row is not None else None


async def _read_order(session: AsyncSession, order_id: Any, company_id: Any) -> dict[str, Any] | None:
  return await _read_one(
    session,
    "SELECT * FROM payment_orders WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
    {"id": str(order_id), "c": str(company_id)},
  )


async def _read_transaction(session: AsyncSession, transaction_id: Any, company_id: Any) -> dict[str, Any] | None:
  return await _read_one(
    session,
    "SELECT * FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
    {"id": str(transaction_id), "c": str(company_id)},
  )


async def load_open_payment_orders(session: AsyncSession, company_id: UUID | str, now: datetime | None = None) -> list[dict[str, Any]]:
  """loadOpenPaymentOrders: the company's open bank payment orders a debit may settle or link, created within the lookback: signed
  at the bank and not yet matched, with an invoice (booked by its debit) or without one (only linked). Never raises."""
  since = (now or datetime.now(UTC)) - timedelta(days=OPEN_ORDER_LOOKBACK_DAYS)
  try:
    async with session.begin_nested():
      rows = (
        (
          await session.execute(
            # The settleable statuses and awaiting_signature, for an order without an invoice whose signing finished while the
            # bank still answers RCVD.
            text(
              """SELECT * FROM payment_orders
                  WHERE company_id = CAST(:c AS uuid) AND status = ANY(CAST(:statuses AS text[]))
                    AND supplier_invoice_payment_id IS NULL AND provider_payment_id IS NOT NULL AND created_at >= :since
                  ORDER BY created_at LIMIT 500"""
            ),
            {"c": str(company_id), "statuses": list(DEBIT_LINKABLE_ORDER_STATUSES), "since": since},
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError:
    return []
  orders = await with_finished_signings(session, [pg_row(row) for row in rows])
  return [order for order in orders if is_debit_settleable_order(order) or is_debit_linkable_order(order)]


async def with_finished_signings(session: AsyncSession, orders: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
  """withFinishedSignings: the orders with signed_at filled in from their signing where the order itself has none: an order without an
  invoice still awaiting_signature whose BankID finished while the bank keeps answering RCVD. Only the copy in memory changes. Never
  raises: a failed read leaves every such order unsigned, and so unlinked."""

  def is_waiting(order: Mapping[str, Any]) -> bool:
    return order["status"] == "awaiting_signature" and not order["signed_at"] and bool(order["batch_id"]) and order["supplier_invoice_id"] is None

  batch_ids = list(dict.fromkeys(str(order["batch_id"]) for order in orders if is_waiting(order)))
  if not batch_ids:
    return list(orders)
  try:
    async with session.begin_nested():
      batches = (
        (
          await session.execute(
            text("SELECT id, company_id, status, signed_at FROM payment_order_batches WHERE id = ANY(CAST(:ids AS uuid[]))"), {"ids": batch_ids}
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError:
    return list(orders)
  finished = {str(b["id"]): pg_row(b) for b in batches if b["signed_at"] and b["status"] in SIGNING_FINISHED_BATCH_STATUSES}

  def signed(order: dict[str, Any]) -> dict[str, Any]:
    batch = finished.get(str(order["batch_id"])) if is_waiting(order) else None
    return {**order, "signed_at": batch["signed_at"]} if batch and batch["company_id"] == str(order["company_id"]) else order

  return [signed(order) for order in orders]


async def _load_invoice(session: AsyncSession, invoice_id: str, company_id: str) -> dict[str, Any] | None:
  """`select('*, supplier:suppliers(*), items:supplier_invoice_items(*)')`: the cash-method builder books the items."""
  return await _read_one(
    session,
    """SELECT si.*, (SELECT to_jsonb(s) FROM suppliers s WHERE s.id = si.supplier_id) AS supplier,
              COALESCE((SELECT json_agg(to_jsonb(it) ORDER BY it.sort_order, it.created_at, it.id)
                        FROM supplier_invoice_items it WHERE it.supplier_invoice_id = si.id), '[]'::json) AS items
         FROM supplier_invoices si WHERE si.id = CAST(:id AS uuid) AND si.company_id = CAST(:c AS uuid)""",
    {"id": invoice_id, "c": company_id},
  )


def _refused(reason: SettleRefusal, details: dict[str, Any] | None = None, code: str | None = None) -> dict[str, Any]:
  return {"ok": False, "reason": reason, "code": code, "details": details}


async def settle_order_with_debit(session: AsyncSession, args: Mapping[str, Any]) -> dict[str, Any]:
  """settleOrderWithDebit: book `transaction` as the payment of `order`'s invoice and settle the order. Never raises.

  `args`: {order: {id, company_id}, transaction: {id}, confidence, basis, log}, both rows read again before booking. Answers {ok:
  True, journalEntryId, orderLinked, linkedBy: 'trigger' | 'debit' | None} (orderLinked False when the payment row landed but the
  order could not be linked: a person resolves it) or {ok: False, reason, code, details}, `code` the structured error code of a
  booking refusal."""
  try:
    async with session.begin_nested():
      return await _settle(session, args)
  except PortStub:
    raise
  except Exception as err:
    args["log"].warning(
      "payment order could not be settled with its debit",
      orderId=args["order"]["id"],
      transactionId=args["transaction"]["id"],
      error=error_message(err),
    )
    return _refused("booking_failed", code="UNEXPECTED_ERROR")


async def _settle(session: AsyncSession, args: Mapping[str, Any]) -> dict[str, Any]:
  confidence, basis, log = args["confidence"], args["basis"], args["log"]
  company_id = str(args["order"]["company_id"])
  # The order, as it is now: another debit or a person may have settled it since the caller read it.
  order = await _read_order(session, args["order"]["id"], company_id)
  if order is None or not is_debit_settleable_order(order):
    return _refused("order_not_open")

  # The debit, as it is now: unbooked, unlinked, not ignored, an expense. A row booked only through voucher links passes this read;
  # the booking below refuses it (MATCH_SI_TX_ALREADY_BOOKED).
  transaction = await _read_transaction(session, args["transaction"]["id"], company_id)
  if transaction is None or transaction["journal_entry_id"] or transaction["supplier_invoice_id"] or transaction["is_ignored"] or not transaction["amount"] < 0:
    return _refused("transaction_not_open")

  # The debit must move exactly what the order said, in its currency. An end-to-end match of another amount (a partial execution, a
  # fee the bank took on the same row) is still only a suggestion for a person.
  currency = transaction["currency"] if transaction["currency"] is not None else "SEK"
  if currency != order["currency"] or round_ore_double(abs(transaction["amount"])) != round_ore_double(order["amount"]):
    return _refused("amount_mismatch", {"transaction_amount": transaction["amount"], "order_amount": order["amount"]})

  # Still open for at least the order's amount.
  invoice = await _load_invoice(session, order["supplier_invoice_id"], company_id)
  remaining = 0.0
  if invoice is not None:
    left = invoice["remaining_amount"]
    remaining = to_double(left if left is not None else invoice["total"] - (invoice["paid_amount"] or 0))
  if invoice is None or invoice["status"] not in MATCHABLE_SUPPLIER_INVOICE_STATUSES or remaining + 0.005 < order["amount"]:
    return _refused("invoice_not_matchable", {"invoice_status": invoice["status"] if invoice else None, "remaining_amount": remaining if invoice else None})

  # A settlement that books the purchase itself (kontantmetoden, a deferred invoice) a block may hold waits for a person: the
  # database would refuse it without one, on every run of the sweep.
  if await unattended_settlement_may_match(session, company_id, invoice, transaction):
    return _refused("booking_review_rule")

  booked = await book_supplier_bank_match(
    session,
    {
      "transaction": transaction,
      "invoice": invoice,
      # The person who approved the payment books it, not the feed's sender.
      "userId": order["user_id"],
      "companyId": company_id,
      "log": log,
      "match": {
        "action": "auto_matched",
        "method": PAYMENT_ORDER_MATCH_METHOD,
        "confidence": confidence,
        "newState": {"payment_order_id": order["id"], "confidence": confidence, "matched_by": basis},
      },
      # The debit of an order the owner already signed, paired by the debit matcher: nobody chose this bank row for the invoice.
      "linkBasis": {"basis": _LINK_BASIS[basis], "evidence": {"rule_id": f"{PAYMENT_ORDER_MATCH_METHOD}:{basis}", "score": confidence}},
    },
  )
  if not booked["ok"]:
    return _refused("booking_failed", booked.get("details"), booked["code"])

  link = await _link_order_to_payment(session, order, transaction, confidence=confidence, basis=basis, log=log)
  return {"ok": True, "journalEntryId": booked["journalEntryId"], "orderLinked": link is not None, "linkedBy": link}


async def _link_order_to_payment(
  session: AsyncSession, order: Mapping[str, Any], transaction: Mapping[str, Any], *, confidence: float, basis: str, log: Any
) -> Literal["trigger", "debit"] | None:
  """The trigger settles an executed order by a payment of its amount; this links what the trigger left: an order the bank has not
  reported executed yet, or a payment row whose debt differs from the order by öre (3740). Returns who linked the order, or None when
  nobody could. The payment is booked by now and nothing links the order later, so every miss is an error with the order's id."""
  ids = {"id": order["id"], "c": order["company_id"]}
  try:
    async with session.begin_nested():
      after = (
        (
          await session.execute(
            text("""SELECT status, supplier_invoice_payment_id FROM payment_orders WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"""),
            ids,
          )
        )
        .mappings()
        .one_or_none()
      )
    read_error = None
  except DBAPIError as err:
    after, read_error = None, pg_error_message(err)
  if after is None:
    log.error("debit-settled payment order could not be read again to link it", orderId=order["id"], transactionId=transaction["id"], error=read_error)
    return None
  if after["supplier_invoice_payment_id"]:
    return "trigger"

  payment = await _read_one(
    session,
    """SELECT id FROM supplier_invoice_payments
        WHERE company_id = CAST(:c AS uuid) AND transaction_id = CAST(:t AS uuid) AND supplier_invoice_id = CAST(:i AS uuid)""",
    {"c": order["company_id"], "t": transaction["id"], "i": order["supplier_invoice_id"]},
  )
  if payment is None:
    log.error("payment row of a debit-settled order not found; order left unsettled", orderId=order["id"], transactionId=transaction["id"])
    return None

  def unlinked(code: str | None, error: str | None) -> None:
    log.error(
      "debit-settled payment order could not be linked to its payment row",
      orderId=order["id"],
      transactionId=transaction["id"],
      paymentId=payment["id"],
      status=after["status"],
      code=code,
      error=error,
    )

  if not _may_link(session, transaction):
    return unlinked(*_LINK_DENIED)
  linked, error = 0, None
  try:
    async with session.begin_nested():
      linked = len(
        (
          await session.execute(
            # An order the bank already reported executed keeps the bank's time.
            text(
              """UPDATE payment_orders
                    SET status = 'executed', executed_at = CASE WHEN status = 'executed' THEN executed_at ELSE :now END,
                        supplier_invoice_payment_id = CAST(:p AS uuid), matched_transaction_id = CAST(:t AS uuid), matched_at = :now
                  WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND status = :status
                    AND supplier_invoice_payment_id IS NULL
                  RETURNING id"""
            ),
            {**ids, "now": datetime.now(UTC), "p": payment["id"], "t": transaction["id"], "status": after["status"]},
          )
        ).all()
      )
  except DBAPIError as err:
    error = err
  if error is not None or linked != 1:
    # A refusal, or the order moved since the read (a lost compare-and-set).
    return unlinked(pg_error_code(error) if error else None, pg_error_message(error) if error else None)
  await log_payment_order_events(
    session,
    [
      {
        "company_id": order["company_id"],
        "payment_order_id": order["id"],
        "event_type": "matched",
        "from_status": after["status"],
        "to_status": "executed",
        "detail": {
          "supplier_invoice_payment_id": payment["id"],
          "transaction_id": transaction["id"],
          "by": "debit",
          "matched_by": basis,
          "confidence": confidence,
        },
      }
    ],
    log,
  )
  return "debit"


def _not_linked(reason: LinkRefusal) -> dict[str, Any]:
  return {"ok": False, "reason": reason}


async def link_order_to_debit(session: AsyncSession, args: Mapping[str, Any]) -> dict[str, Any]:
  """linkOrderToDebit: link an order without a supplier invoice (skattekonto, salary) to its own debit and move it to executed: the
  money left the account, whatever the bank's status API still says. Books nothing and writes nothing on the transaction. The order,
  its signing and the debit are read again first, so an unsigned order is never linked, a debit never links two orders, and the
  update is a compare-and-set on the status read. An order the bank already reported executed keeps the bank's executed_at; any other
  gets the debit's day. Never raises.

  `args`: {order: {id, company_id}, transaction: {id}, basis, log}. Answers {ok: True, fromStatus} or {ok: False, reason}."""
  try:
    async with session.begin_nested():
      return await _link(session, args)
  except Exception as err:
    refusal = {"code": pg_error_code(err), "error": pg_error_message(err)} if isinstance(err, DBAPIError) else {"error": error_message(err)}
    args["log"].error("payment order could not be linked to its debit", orderId=args["order"]["id"], transactionId=args["transaction"]["id"], **refusal)
  return _not_linked("link_failed")


async def _link(session: AsyncSession, args: Mapping[str, Any]) -> dict[str, Any]:
  company_id = str(args["order"]["company_id"])
  read = await _read_order(session, args["order"]["id"], company_id)
  order = (await with_finished_signings(session, [read]))[0] if read is not None else None
  if order is None or not is_debit_linkable_order(order):
    return _not_linked("order_not_linkable")

  transaction = await _read_transaction(session, args["transaction"]["id"], company_id)
  if transaction is None or transaction["is_ignored"] or transaction["supplier_invoice_id"] or not transaction["amount"] < 0:
    return _not_linked("transaction_not_open")
  # The same rule the caller applied, on the rows as they are now.
  if find_linkable_order_for_debit(debit_of_transaction(transaction), [order]) is None:
    return _not_linked("debit_does_not_match")

  try:
    async with session.begin_nested():
      elsewhere = (
        await session.execute(
          text("SELECT id FROM payment_orders WHERE company_id = CAST(:c AS uuid) AND matched_transaction_id = CAST(:t AS uuid) LIMIT 1"),
          {"c": company_id, "t": transaction["id"]},
        )
      ).first()
  except DBAPIError:
    return _not_linked("link_failed")
  if elsewhere is not None:
    return _not_linked("transaction_linked_elsewhere")

  if not _may_link(session, transaction):
    code, error = _LINK_DENIED
    args["log"].error("payment order could not be linked to its debit", orderId=order["id"], transactionId=transaction["id"], code=code, error=error)
    return _not_linked("link_failed")
  linked = (
    await session.execute(
      # The bank's own time stays.
      text(
        """UPDATE payment_orders
              SET status = 'executed', executed_at = COALESCE(executed_at, :day), matched_transaction_id = CAST(:t AS uuid), matched_at = :now
            WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND status = :status
              AND matched_transaction_id IS NULL AND supplier_invoice_id IS NULL
            RETURNING id"""
      ),
      {
        "day": datetime.fromisoformat(transaction["date"]).replace(tzinfo=UTC),
        "now": datetime.now(UTC),
        "t": transaction["id"],
        "id": order["id"],
        "c": company_id,
        "status": order["status"],
      },
    )
  ).all()
  if len(linked) != 1:
    args["log"].warning("payment order moved before it could be linked to its debit", orderId=order["id"], transactionId=transaction["id"])
    return _not_linked("link_failed")
  await log_payment_order_events(
    session,
    [
      {
        "company_id": company_id,
        "payment_order_id": order["id"],
        "event_type": "matched",
        "from_status": order["status"],
        "to_status": "executed",
        "provider_status": order["provider_status"],
        "detail": {
          "transaction_id": transaction["id"],
          "by": "debit",
          "method": PAYMENT_ORDER_MATCH_METHOD,
          "matched_by": args["basis"],
          "purpose": order["purpose"],
          "debit_date": transaction["date"],
        },
      }
    ],
    args["log"],
  )
  return {"ok": True, "fromStatus": order["status"]}
