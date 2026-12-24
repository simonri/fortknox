"""Purchases that have no underlag (port of src/lib/receipt-hunt/purchases-without-underlag.ts).

The receipt hunt has asked this question since it was built, privately, in `fetchCandidates`. The Underlag page needs
the same answer to show a purchase that is still missing its paper, so the query lives here.

One thing differs between the two callers. The hunt filters on `journal_entry_id IS NULL` alone, which is not the same
as "not booked": a bulk-booked transaction (transaction_voucher_links) and a payment split across several invoices
both leave that column null. A list shown to a person cannot tolerate those false candidates: they would sit under
"saknar underlag" forever, already booked. So the list reads public.open_bank_rows, which holds every anchor; nothing
here re-implements it.

Accounted keeps the file in its inbox block (src/lib/receipt-hunt/) so the agent's worklist can read it without closing
an import cycle; Python has no such cycle and the module stays here.
"""

from datetime import datetime
from decimal import Decimal
from typing import TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import add_months_iso, today_iso_stockholm

# Deliberately below the receipt hunt's own floor (MIN_AMOUNT_SEK = 100 in lib/receipt-hunt/hunt.ts): the hunt pays a
# mail search and a model read per candidate, this list costs a query, and Bokföringslagen wants an underlag for the
# 45 kr purchase exactly as much as for the 4 500 kr one. Matching the hunt's floor hid 52 of one real company's 119
# unreceipted purchases. The agent's Kvittojakten worklist reads this list for the same reason: its mail search runs in
# the user's own agent (crm#1785).
MIN_PURCHASE_AMOUNT_SEK = 0
PURCHASE_LOOKBACK_MONTHS = 12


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
  # The feed the row came from (transactions.import_source), e.g. 'stripe' for the Stripe balance.
  import_source: str | None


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
  one from a year ago usually is not). The lookback counts from the Swedish calendar day; `now` is the clock."""
  lookback = PURCHASE_LOOKBACK_MONTHS if lookback_months is None else lookback_months
  min_amount = MIN_PURCHASE_AMOUNT_SEK if min_amount_sek is None else min_amount_sek
  since_date = add_months_iso(today_iso_stockholm(now), -lookback)

  # One statement, not Accounted's 1000-row pages (SQLAlchemy has no PostgREST cap). Outflows only: with no floor this
  # is every negative row.
  result = await session.execute(
    text("""
      SELECT id, company_id, date, description, merchant_name, amount, currency, amount_sek, exchange_rate, journal_entry_id,
             import_source
        FROM open_bank_rows
       WHERE company_id = CAST(:c AS uuid)
         AND document_id IS NULL
         AND amount < :below
         AND date >= CAST(CAST(:since AS text) AS date)
       ORDER BY date DESC, id
    """),
    {"c": str(company_id), "below": Decimal(-min_amount) if min_amount > 0 else Decimal(0), "since": since_date},
  )
  return [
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
      "journal_entry_id": None if r.journal_entry_id is None else str(r.journal_entry_id),
      "import_source": r.import_source,
    }
    for r in result
  ]
