"""Putting a foreign receipt into kronor so it can be compared at all: port of src/lib/receipt-hunt/fx.ts
(purchasing.api.04, ported early by purchasing.api.01 for the receipt-hunt routes).

Swedish banks post a converted SEK figure for a card purchase abroad, and the receipt states the original. The
conversion is deliberately not a match on its own: it fills in the one missing number and hands the pair back to the
same matcher, whose tolerance absorbs the difference between Riksbanken's mid rate and the card issuer's.
"""

from collections.abc import Sequence
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.currency import riksbanken
from api.currency.currency_utils import sek_of_foreign
from api.expenses.receipt_hunt.select import HuntPoolItem
from api.money import to_double

log = structlog.get_logger("receipt-hunt-fx")

# Currencies Riksbanken publishes a series for.
_SUPPORTED = frozenset({"EUR", "USD", "GBP", "NOK", "DKK", "CHF", "JPY", "PLN"})


def _signals_of(item: HuntPoolItem) -> tuple[str, Any, str | None]:
  data = item.get("extracted_data")
  invoice = data.get("invoice") if isinstance(data, dict) else None
  totals = data.get("totals") if isinstance(data, dict) else None
  currency = ((invoice or {}).get("currency") or "SEK").upper()
  total = (totals or {}).get("total")
  date = (invoice or {}).get("invoiceDate")
  return currency, total, date


async def attach_sek_totals(session: AsyncSession, pool: Sequence[HuntPoolItem]) -> list[HuntPoolItem]:
  """Resolve a SEK total for every pool item stated in another currency. Rates are fetched once per currency and day
  and reused (Riksbanken answers 429 to a caller that asks per document); an item whose rate cannot be resolved is
  returned untouched, exactly as incomparable as before."""
  rates: dict[str, float | None] = {}

  async def rate_for(currency: str, date: str | None) -> float | None:
    # No date, no conversion: today's rate on a receipt of unknown age is a guess.
    if not date:
      return None
    key = f"{currency}::{date}"
    if key in rates:
      return rates[key]
    try:
      rate = await riksbanken.fetch_exchange_rate(currency, date[:10], session)  # type: ignore[arg-type]
      value = to_double(rate["rate"]) if rate is not None and rate.get("rate") is not None else None
    except Exception as error:
      log.warning("could not resolve an exchange rate", currency=currency, day=date, error=str(error))
      value = None
    rates[key] = value
    return value

  out: list[HuntPoolItem] = []
  converted = 0
  for item in pool:
    currency, total, date = _signals_of(item)
    if currency == "SEK" or total is None or currency not in _SUPPORTED:
      out.append(item)
      continue
    rate = await rate_for(currency, date)
    if rate is None:
      out.append(item)
      continue
    converted += 1
    # Öre, like every other money value here.
    out.append({**item, "sek_total": to_double(sek_of_foreign(to_double(total), rate))})
  if converted > 0:
    log.info("resolved foreign receipt totals", converted=converted, rates=len(rates))
  return out
