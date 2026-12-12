"""Which way an underlag's money went against a bank row (src/lib/documents/underlag-bank-candidates.ts).

bankAmountGoesTheWay and directionWhenNamed ported early by documents.api.04 (bank-match/decide.ts and fit.ts import
them); the rest of the file (underlagPaymentFacts and the candidate ranking) is documents.api.06's.
"""

from typing import Literal

from api.common.zod import js_trim
from api.money import Number, to_double

type UnderlagDirection = Literal["out", "in"] | None


def bank_amount_goes_the_way(amount: Number, direction: UnderlagDirection) -> bool:
  """Whether a bank amount moved the way the underlag's money went: out is a row below zero, in a row above it; a
  None direction takes either. The one comparison every door that pairs an underlag with a bank row makes, so a
  purchase receipt is never offered for a refund that came in, nor a refund for the purchase it refunds (crm#1779)."""
  if direction is None:
    return True
  return to_double(amount) < 0 if direction == "out" else to_double(amount) > 0


def direction_when_named(direction: UnderlagDirection, seller: str | None) -> UnderlagDirection:
  """The direction a door may hold a document to when it judges a pairing it did not rank itself (the fit gate on a
  chosen pairing, the candidates an agent is handed for one transaction): the document's own, but only when it names
  its seller; None, either way, otherwise. The reading leaves the company itself out as seller (extract-invoice-fields
  stripOwnCompanyAsSupplier) and the inbox has no kind for a sales invoice, so a nameless "supplier invoice" is as
  often the company's own invoice, paid by money coming in: of the 83 agent attaches of an invoice or a receipt to
  money in over the 30 days to 2026-11-11, 69 named no seller."""
  return direction if isinstance(seller, str) and js_trim(seller) != "" else None
