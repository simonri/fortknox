"""Bank payments that wait for a person: prepared and not approved, or approved and not signed (payment_order_waits_for). Nothing has
gone to the bank, and nothing is paid until someone signs with BankID (port of src/lib/payments/orders/unsigned-payments.ts).

A payment prepared by an agent or through the API stops here until a person approves and signs it, and so does every payment whose BankID
ended unsigned (the orders go back to approved, crm#1470). The order already covers its invoice, so the invoice has left "Betala N
leverantörsfakturor", and nothing asked for the signature: the payment was found only by opening Betalningar (crm#1925). The Att göra row
"Signera N betalningar" is derived here on every read, nothing written.
"""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.money import sum_ore
from api.transactions.payments.order_status import UNSIGNED_PAYMENT_ORDER_STATUSES, payment_order_waits_for

_SCAN_CAP = 1000
"""How many unsigned orders one read considers, earliest payment day first. A company with more than this many payments waiting for a
signature has a row that says so already; the count clamps there."""


class PaymentsToSignDue(TypedDict):
  """PaymentsToSignDue of src/lib/worklist/types.ts."""

  count: int
  to_approve: int
  """How many of them nobody has approved yet; the rest wait only for the BankID."""
  next_date: str
  """The earliest day the bank is asked to pay one of them."""
  amount: Decimal | None
  """What they add up to when they share one currency; None across currencies."""
  currency: str | None


def summarize_unsigned_payments(rows: Sequence[Mapping[str, Any]]) -> PaymentsToSignDue | None:
  """summarizeUnsignedPayments: the row's facts from the orders that wait (status, amount, currency, requested_execution_date). None when
  none waits. Rows of any other status are left out, so a caller may pass more than it should."""
  waiting = [(row, waits_for) for row in rows if (waits_for := payment_order_waits_for(row)) is not None]
  if not waiting:
    return None
  currencies = {row["currency"] for row, _ in waiting}
  one_currency = len(currencies) == 1
  return {
    "count": len(waiting),
    "to_approve": sum(waits_for == "approval" for _, waits_for in waiting),
    "next_date": min(str(row["requested_execution_date"]) for row, _ in waiting),
    "amount": sum_ore(row["amount"] for row, _ in waiting) if one_currency else None,
    "currency": currencies.pop() if one_currency else None,
  }


async def read_unsigned_payments(session: AsyncSession, company_id: UUID | str) -> PaymentsToSignDue | None:
  """readUnsignedPayments: the company's bank payments that wait for a person's approval or BankID signature, of every purpose (a
  supplier invoice, the skattekonto, a salary): the orders the Betalningar page lists under Att godkänna and Att signera. Raises on a
  failed read, leaving the session usable: the worklist soft-fails it."""
  async with session.begin_nested():
    rows = await session.execute(
      text("""
        SELECT status, amount, currency, requested_execution_date FROM payment_orders
         WHERE company_id = :c AND status = ANY(CAST(:statuses AS text[]))
         ORDER BY requested_execution_date LIMIT :cap
      """),
      {"c": company_id, "statuses": list(UNSIGNED_PAYMENT_ORDER_STATUSES), "cap": _SCAN_CAP},
    )
  return summarize_unsigned_payments([dict(row) for row in rows.mappings()])
