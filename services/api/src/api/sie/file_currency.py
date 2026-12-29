"""The currency of an SIE file (sieCurrencyRefusal of src/lib/import/sie-parser.ts)."""

from collections.abc import Mapping
from typing import Any

from api.common.js_error import js_slice, js_trim
from api.currency.currency_utils import is_ledger_currency


def sie_currency_refusal(header: Mapping[str, Any]) -> str | None:
  """The refusal of a file kept in another currency than kronor, or None. #VALUTA names the currency of every amount in the
  file, SEK when absent. The import never converts, so EUR amounts would be booked as kronor, and an entry scaled by an
  exchange rate still balances: nothing later would catch it."""
  currency = js_slice(js_trim(header["currency"]).upper(), 10)
  if is_ledger_currency(currency):
    return None
  return (
    f"SIE-filens belopp är i {currency} (#VALUTA {currency}). Fortknox bokför bara i svenska kronor, och beloppen skulle "
    + "bokföras som kronor utan omräkning, så filen importeras inte. Exportera bokföringen i SEK om källsystemet kan det."
  )
