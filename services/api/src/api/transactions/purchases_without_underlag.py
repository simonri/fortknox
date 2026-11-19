"""Purchases that have no underlag (port of src/lib/transactions/purchases-without-underlag.ts).

The receipt hunt has asked this question since it was built, privately, in `fetchCandidates`. The Underlag page needs
the same answer to show a purchase that is still missing its paper, so the query lives here.

One thing differs between the two callers. The hunt filters on `journal_entry_id IS NULL` alone, which is not the same
as "not booked": a bulk-booked transaction (transaction_voucher_links) and a payment split across several invoices
both leave that column null. A list shown to a person cannot tolerate those false candidates: they would sit under
"saknar underlag" forever, already booked. So the column filter stays as the cheap first pass, and
`is_transaction_booked` settles it afterwards with the link tables. That predicate is canonical; nothing here
re-implements it.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.transactions.is_booked import is_transaction_booked

# Deliberately below the receipt hunt's own floor (MIN_AMOUNT_SEK = 100 in lib/receipt-hunt/hunt.ts): the hunt pays a
# mail search and a model read per candidate, this list costs a query, and Bokföringslagen wants an underlag for the
# 45 kr purchase exactly as much as for the 4 500 kr one. Matching the hunt's floor hid 52 of one real company's 119
# unreceipted purchases.
MIN_PURCHASE_AMOUNT_SEK = 0
PURCHASE_LOOKBACK_MONTHS = 12

_IDS = bindparam("ids", type_=ARRAY(PG_UUID(as_uuid=False)))


class PurchaseWithoutUnderlag(TypedDict):
  id: str
  company_id: str
  date: str
  description: str | None
  merchant_name: str | None
  amount: Decimal
  currency: str | None
  amount_sek: Decimal | None
  exchange_rate: Decimal | None
  journal_entry_id: str | None


def lookback_since(now: datetime, months: int) -> str:
  """`since = new Date(); since.setMonth(since.getMonth() - months); since.toISOString().slice(0, 10)` on a UTC
  server: Date#setMonth keeps the day of month and rolls an overflow into the next month (2026-03-31 minus one month
  is 2026-03-03, 2028-02-29 minus twelve is 2027-03-01) rather than clamping."""
  now = now.astimezone(UTC)
  total = now.year * 12 + (now.month - 1) - months
  year, month_index = divmod(total, 12)
  first = now.replace(year=year, month=month_index + 1, day=1)
  return (first + timedelta(days=now.day - 1)).date().isoformat()


def _s(value: Any) -> str | None:
  return None if value is None else str(value)


async def fetch_purchases_without_underlag(
  session: AsyncSession,
  company_id: UUID | str,
  *,
  lookback_months: int | None = None,
  min_amount_sek: int | Decimal | None = None,
  now: datetime | None = None,
) -> list[PurchaseWithoutUnderlag]:
  """fetchPurchasesWithoutUnderlag: outflows with no document, not ignored, not privately flagged, and not booked by
  any of the three routes a transaction can be booked through, newest first (a receipt for last week is findable,
  one from a year ago usually is not). `now` is the clock (the TS's `new Date()`)."""
  lookback = PURCHASE_LOOKBACK_MONTHS if lookback_months is None else lookback_months
  min_amount = MIN_PURCHASE_AMOUNT_SEK if min_amount_sek is None else min_amount_sek
  since_date = lookback_since(now or datetime.now(UTC), lookback)

  # One statement, not Accounted's 1000-row pages (SQLAlchemy has no PostgREST cap).
  # is_business IS DISTINCT FROM false: NULL is untriaged and true is "business, not yet booked". Only an explicit
  # false means the user called it private, and a private purchase needs no underlag. Outflows only: with no floor
  # this is every negative row.
  result = await session.execute(
    text("""
      SELECT id, company_id, date, description, merchant_name, amount, currency, amount_sek, exchange_rate, journal_entry_id
        FROM transactions
       WHERE company_id = CAST(:c AS uuid)
         AND journal_entry_id IS NULL
         AND document_id IS NULL
         AND is_ignored = false
         AND is_business IS DISTINCT FROM false
         AND amount < :below
         AND date >= CAST(CAST(:since AS text) AS date)
       ORDER BY date DESC
    """),
    {"c": str(company_id), "below": Decimal(-min_amount) if min_amount > 0 else Decimal(0), "since": since_date},
  )
  rows: list[PurchaseWithoutUnderlag] = [
    {
      "id": str(r.id),
      "company_id": str(r.company_id),
      "date": r.date.isoformat(),
      "description": r.description,
      "merchant_name": r.merchant_name,
      "amount": r.amount,
      "currency": r.currency,
      "amount_sek": r.amount_sek,
      "exchange_rate": r.exchange_rate,
      "journal_entry_id": _s(r.journal_entry_id),
    }
    for r in result
  ]
  if not rows:
    return []

  # The column filter above cannot see the link tables. Read once for the whole page rather than per row, scoped to
  # the company (RLS did that in Accounted). A failed lookup reads as no rows, as the TS's `data ?? []` did.
  ids = [r["id"] for r in rows]
  anchors: dict[str, list[dict[str, Any]]] = {}
  for table in ("transaction_voucher_links", "invoice_payments", "supplier_invoice_payments"):
    try:
      async with session.begin_nested():
        found = (
          await session.execute(
            text(f"SELECT transaction_id FROM {table} WHERE company_id = CAST(:c AS uuid) AND transaction_id = ANY(:ids)").bindparams(_IDS),
            {"c": str(company_id), "ids": ids},
          )
        ).all()
    except DBAPIError:
      found = []
    anchors[table] = [{"transaction_id": _s(a.transaction_id)} for a in found]

  payments = [*anchors["invoice_payments"], *anchors["supplier_invoice_payments"]]
  return [tx for tx in rows if not is_transaction_booked(tx, payments, anchors["transaction_voucher_links"])]
