"""The server's part of the Inkorg's focus decision (src/lib/inkorg/decision.ts, documents.api.06).

The decision itself (focusDecision, rowStatus, offersRemoval, UNDO_OF, bookedOnAccount) runs in the browser:
apps/web/src/lib/inkorg/decision.ts. The server reads two things off it: nothingRead, which picks the inbox items whose
documents the list read gives a second look (the invoice-inbox items route), and InkorgStartable with ALL_STARTABLE,
which lib/inkorg/startable.ts derives from the company's packages.
"""

import math
from decimal import Decimal
from typing import Any, Final, TypedDict

from api.common.js_error import truthy


class InkorgStartable(TypedDict):
  """What the company can start, as far as the Inkorg's answers go (the TS camelCase keys snake_cased)."""

  # Leverantörsfakturor och betalningar is on: a supplier invoice can be registered.
  supplier_invoices: bool
  # Utlägg is on: an expense claim can be started.
  expenses: bool
  # An enskild firma: a cost paid with the owner's own money is an egen insättning.
  sole_trader: bool
  # Kontantmetoden: a purchase is booked when it is paid.
  cash_method: bool


# Every package on: the Inkorg as it was before packages could be switched off.
ALL_STARTABLE: Final[InkorgStartable] = {
  "supplier_invoices": True,
  "expenses": True,
  "sole_trader": False,
  "cash_method": False,
}


def _prop(value: Any, key: str) -> Any:
  return value.get(key) if isinstance(value, dict) else None


def _length(value: Any) -> int:
  return len(value) if isinstance(value, list | str) else 0


def _printed(entry: Any) -> bool:
  """`Number.isFinite(a.amount) && a.amount !== 0`."""
  amount = _prop(entry, "amount")
  if isinstance(amount, bool) or not isinstance(amount, int | float | Decimal):
    return False
  return math.isfinite(amount) and amount != 0


def nothing_read(data: Any) -> bool:
  """Nothing was read off the document: no seller, no number, no date, no amount. The same test the Underlag workspace
  offers "Tolka med AI igen" by (hasAnyExtractedField); the currency alone is the empty reading's default, never a
  sign of one."""
  if not truthy(data):
    return True
  s = _prop(data, "supplier")
  inv = _prop(data, "invoice")
  t = _prop(data, "totals")
  return not (
    any(truthy(_prop(s, key)) for key in ("name", "orgNumber", "vatNumber", "bankgiro", "plusgiro"))
    or any(truthy(_prop(inv, key)) for key in ("invoiceNumber", "invoiceDate", "dueDate", "paymentReference"))
    or any(_prop(t, key) is not None for key in ("subtotal", "vatAmount", "total"))
    or _length(_prop(data, "lineItems")) > 0
    or _length(_prop(data, "vatBreakdown")) > 0
    or any(_printed(a) for a in (_prop(data, "prominentAmounts") or []))
  )
