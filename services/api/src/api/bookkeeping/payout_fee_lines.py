"""Fee rows on a split bank row ("Dela betalning"; port of src/lib/bookkeeping/payout-fee-lines.ts): one bank row settles N
invoices and the difference is a fee the payment service took.

- customer side: a payout net of the provider's fee (Stripe, Klarna, card acquirers): the invoices less the fees equal
  the bank row.
- supplier side: a payment the bank charged a fee on top of: the invoices plus the fees equal the bank row.

Every invoice settles for what it owed, the bank leg books what the bank moved, and each fee is a cost on its own debit
line, never netted against revenue (ÅRL 2 kap. 4 §). A payment service's charge for moving money is exempt (ML 10 kap.
33 §): no VAT line, nothing in the momsdeklaration. So a fee books only on BAS class 6, where card, bank and factoring
fees live (6040, 6064, 6570) and which no momsdeklaration ruta reads; the class 4 purchase accounts that carry a
reverse-charge base (4415 to 4547) are out of reach. A platform's commission is a taxable service and is not a fee row.

One builder for both sides of the bank row: match_transaction_batch hands payout_fee_lines() to match_batch_allocate as
p_fee_lines, and the preview (api.invoices.batch_allocation_preview) projects the same rows.

The request schema's checks (is_payout_fee_account, payout_fee_total, payout_fees_within_invoices) run on the doubles
Zod compared.
"""

from collections.abc import Iterable, Mapping
from decimal import Decimal
from typing import Any, Literal, TypedDict

from api.bookkeeping.payment_fee import PAYMENT_FEE_ACCOUNT
from api.common.js_error import js_slice
from api.common.zod import compile_js_regex, js_trim
from api.money import Number, round_ore, round_ore_double, to_double

MAX_PAYOUT_FEES = 5
"""At most this many fee rows on one bank row (MatchBatchSchema, match_batch_allocate)."""

PAYOUT_FEE_DESCRIPTION_MAX = 100
"""A fee row's text on the verifikat is cut to this length."""

PAYOUT_FEE_DEFAULT_DESCRIPTION = "Avgift betaltjänst"
"""The line text when the request gives none (as the single-invoice fee line, payment_fee)."""


class PayoutFeeLine(TypedDict):
  """One fee row as match_batch_allocate takes it (p_fee_lines) and books it."""

  account: str
  amount: Decimal
  description: str


_PAYOUT_FEE_CLASS = PAYMENT_FEE_ACCOUNT[0:1]
_FOUR_DIGITS = compile_js_regex(r"^\d{4}$")


def is_payout_fee_account(account: Any) -> bool:
  """A BAS account in the class of the payment_fees role (class 6)."""
  return isinstance(account, str) and _FOUR_DIGITS.search(account) is not None and account[0] == _PAYOUT_FEE_CLASS


def _fee_field(fee: Any, key: str) -> Any:
  return fee.get(key) if isinstance(fee, Mapping) else getattr(fee, key, None)


def payout_fee_lines(fees: Iterable[Any] | None) -> list[PayoutFeeLine]:
  """The rows as the verifikat carries them: öre-rounded amounts, the default text where none is given."""
  return [
    {
      "account": _fee_field(fee, "account"),
      "amount": round_ore(_fee_field(fee, "amount")),
      "description": js_slice(js_trim(_fee_field(fee, "description") or "") or PAYOUT_FEE_DEFAULT_DESCRIPTION, PAYOUT_FEE_DESCRIPTION_MAX),
    }
    for fee in fees or ()
  ]


def payout_fee_total(fees: Iterable[Any] | None) -> float:
  """sumOre of the öre-rounded fee amounts, as a double."""
  total = 0.0
  for fee in fees or ():
    total += round_ore_double(to_double(_fee_field(fee, "amount")))
  return round_ore_double(total)


def payout_bank_amount(kind: Literal["customer_invoice", "supplier_invoice"], allocated_total: Number, fee_total: Number, debt_total: Number = 0) -> Decimal:
  """What the bank row must carry for invoices settled for `allocated_total` with `fee_total` in fees: the customer's
  provider withheld the fees, the supplier's bank added them. The row also carries `debt_total`, the rows from before that
  it pays beside the invoices: the supplier debt (supplier_debt_lines) or the customer receivable
  (customer_receivable_lines)."""
  allocated, fees, debt = to_double(allocated_total), to_double(fee_total), to_double(debt_total)
  return round_ore(allocated - fees + debt if kind == "customer_invoice" else allocated + fees + debt)


def payout_fees_within_invoices(allocated_total: float, fee_total: float) -> bool:
  """A fee is smaller than the invoices it settles: past that the row is not a payment of these invoices at all.
  Replaces, for a split row, the single invoice's 10 % cap: an OTA's commission runs 15 to 18 %."""
  return round_ore_double(fee_total) < round_ore_double(allocated_total)
