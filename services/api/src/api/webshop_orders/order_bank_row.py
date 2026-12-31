"""The bank row a webshop order's booking links to in the same act (src/lib/webshop-orders/order-bank-row.ts, crm#1993):
the Swish payment on 1930 with the order number in its reference, or the Stripe charge on 1686.

check_order_bank_row runs before anything is posted, on the dry run and at the approval alike; link_order_bank_row runs
after the verifikat is posted, through the link door every other caller uses
(api.transactions.link_journal_entry.link_transaction_to_journal_entry). Only the operation registry's door names a bank
row (agent.api.23); the order routes never do.
"""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt, db_message
from api.bookkeeping import settlement_account
from api.bookkeeping.rows import pg_value
from api.common.structured_errors import get_error_entry
from api.currency.currency_utils import is_kronor_currency
from api.logging import Logger
from api.money import round_ore
from api.transactions import is_booked, link_journal_entry
from api.transactions.voucher_bank_leg import bank_leg_room, books_direction

_log: Logger = structlog.get_logger("webshop-orders.order-bank-row")

_ROW = """
  SELECT t.id, t.date, t.amount, t.currency, t.description, t.merchant_name, t.cash_account_id, t.journal_entry_id, t.reconciliation_method, t.is_ignored,
         coalesce(
           (SELECT jsonb_agg(jsonb_build_object('journal_entry_id', l.journal_entry_id, 'role', l.role))
            FROM transaction_voucher_links l WHERE l.transaction_id = t.id AND l.company_id = t.company_id),
           '[]'::jsonb) AS transaction_voucher_links
  FROM transactions t
  WHERE t.id = CAST(CAST(:id AS text) AS uuid) AND t.company_id = CAST(:c AS uuid)
"""


def _refused(code: str, transaction_id: str, **details: Any) -> dict[str, Any]:
  return {"ok": False, "code": code, "details": {"transaction_id": transaction_id, **{key: pg_value(value) for key, value in details.items()}}}


def _order_payment_in(order: Mapping[str, Any], currency: str) -> Decimal | None:
  """The order's payment in the row's currency: the order's own amount when the row is in the order's currency, its kronor
  amount when the row is in SEK, None when the row is in a third currency. Signed like the order row (a refund is
  negative), which is the bank's sign for the same money."""
  if currency == order["currency"].upper():
    return round_ore(order["total"])
  if is_kronor_currency(currency) and order["total_sek"] is not None:
    return round_ore(order["total_sek"])
  return None


async def check_order_bank_row(
  session: AsyncSession, company_id: UUID | str, order: Mapping[str, Any], lines: Sequence[Mapping[str, Any]], transaction_id: str, log: Logger = _log
) -> dict[str, Any]:
  """checkOrderBankRow: may this bank row be linked to the verifikat these lines will post for the order? `{ok: True, row}`
  with the row as the approver sees it (`amount` signed like the bank, `account_number` its cash account's), or
  `{ok: False, code, details}`.

  Refused unless the row is the company's, open by the gate every booking door shares (not booked, not linked, not
  ignored), its amount is the order's payment in the row's currency, and the lines book exactly that amount on the row's
  own account in the row's direction (what the link door checks on the posted verifikat). `order` has its exchange rate
  resolved (resolve_order_fx)."""
  read = await attempt(session, _ROW, {"id": transaction_id, "c": str(company_id)})
  if read.error is not None:
    log.warning("webshop order bank row could not be read", transaction_id=transaction_id, error=db_message(read.error))
    return _refused("BANK_ROW_READ_FAILED", transaction_id)
  tx = read.first
  if tx is None:
    return _refused("TX_CATEGORIZE_TX_NOT_FOUND", transaction_id)

  rebooking = await is_booked.decide_bank_row_rebooking(session, company_id, tx, replace=False)
  if rebooking["outcome"] == "refuse":
    return _refused(
      is_booked.bank_row_refusal_code(rebooking, "LINK_TX_TX_ALREADY_LINKED"),
      transaction_id,
      journal_entry_id=rebooking["journalEntryId"],
      voucher=rebooking["voucher"],
      via=rebooking["via"],
    )

  currency = (tx["currency"] or "SEK").upper()
  amount = round_ore(tx["amount"])
  if _order_payment_in(order, currency) != amount:
    return _refused(
      "WEBSHOP_ORDER_TRANSACTION_AMOUNT_MISMATCH",
      transaction_id,
      transaction_amount=amount,
      transaction_currency=currency,
      order_total=order["total"],
      order_currency=order["currency"],
      order_total_sek=order["total_sek"],
    )

  cash_account_id = None if tx["cash_account_id"] is None else str(tx["cash_account_id"])
  try:
    account_number = await settlement_account.resolve_settlement_account(session, company_id, cash_account_id, log, currency)
  except Exception as err:
    code = getattr(err, "code", None)
    log.warning("webshop order bank row account could not be resolved", transaction_id=transaction_id, code=code)
    return _refused("BANK_BOOKING_CURRENCY_MISMATCH" if code == "BANK_BOOKING_CURRENCY_MISMATCH" else "BANK_ROW_READ_FAILED", transaction_id, reason=str(err))

  # The link door asks the posted verifikat the same: a line on the row's account in its direction. Asked of the lines
  # here, the amount is the row's to the öre, so the row is this order's payment and nothing else.
  on_account = [line for line in lines if line["account_number"] == account_number]
  room = bank_leg_room(on_account, [], currency)
  booked = room.booked_in if amount > 0 else room.booked_out
  if not on_account or not room.measurable or not books_direction(room, amount) or booked != amount:
    return _refused(
      "WEBSHOP_ORDER_TRANSACTION_ACCOUNT_MISMATCH",
      transaction_id,
      account_number=account_number,
      transaction_amount=amount,
      lines_on_account=booked if room.measurable else None,
    )

  return {
    "ok": True,
    "row": {
      "transaction_id": transaction_id,
      "date": pg_value(tx["date"]),
      "amount": amount,
      "currency": currency,
      "description": tx["merchant_name"] or tx["description"] or None,
      "account_number": account_number,
    },
  }


async def link_order_bank_row(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, transaction_id: str, journal_entry_id: str, log: Logger = _log
) -> dict[str, Any]:
  """linkOrderBankRow: link the bank row to the order's posted verifikat through the link door. `{transaction_id, linked:
  True}`, or linked False with the door's `code`, its sentence in both languages (`message_sv`, `message_en`) and
  `details` when it gave any.

  Never raises and never undoes the booking: the caller reports a refusal or a failure, and the row can be linked once its
  cause is fixed. The savepoint keeps the posted verifikat when the door raises."""
  try:
    async with session.begin_nested():
      linked = await link_journal_entry.link_transaction_to_journal_entry(
        session, user_id, company_id, {"transactionId": transaction_id, "journalEntryId": journal_entry_id}
      )
    if linked["ok"]:
      return {"transaction_id": transaction_id, "linked": True}
    code, details = linked["code"], linked.get("details")
  except Exception as err:
    code, details = "LINK_TX_DB_ERROR", {"reason": db_message(err)}
  log.warning("webshop order booked, but its bank row was not linked", transaction_id=transaction_id, journal_entry_id=journal_entry_id, code=code)
  entry = get_error_entry(code)
  return {
    "transaction_id": transaction_id,
    "linked": False,
    "code": code,
    "message_sv": entry.message_sv if entry else code,
    "message_en": entry.message_en if entry else code,
    **({"details": details} if details is not None else {}),
  }
