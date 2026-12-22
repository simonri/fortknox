"""A payment provider's fee withheld from a customer's payment (port of lib/bookkeeping/payment-fee.ts, ported early by
bookkeeping.delta.21; crm#1364).

The customer paid the invoice in full through Stripe, PayPal, Klarna, SumUp or the like, and the bank row is the
provider's payout, net of its fee. The invoice settles for exactly what it owed, in one verifikat: revenue and moms on
the full amount under kontantmetoden (the beskattningsunderlag is what the customer paid, ML 8 kap. 2 §, not the
payout), or 1510 credited the full remaining under faktureringsmetoden; the bank leg books what arrived, and the fee
is a cost on its own line, never netted against revenue (ÅRL 2 kap. 4 §).

  6570 Bankkostnader: the provider's charge for moving the money is a payment service exempt from VAT (ML 10 kap.
       33 §): no input VAT, no reverse charge, nothing in the momsdeklaration.

Never booked without the user naming the account, and only for a shortfall of a krona or more (under that it is
öresavrundning) and strictly under PAYMENT_FEE_MAX_PERCENT of what the invoice owed: above that the gap is a partial
payment, not a fee.
"""

from decimal import Decimal
from typing import Any

from api.accounts.account_roles import PINNED_JURISDICTION, resolve_account_role
from api.money import ORE_ROUNDING_SETTLEMENT_MAX, Number, from_double, round_ore_double, to_double

# The payment_fees role: BAS 6570 Bankkostnader in the SE pack.
PAYMENT_FEE_ACCOUNT = resolve_account_role(PINNED_JURISDICTION, "payment_fees")

# The accounts a payment provider's withheld fee may be booked on.
PAYMENT_FEE_ACCOUNTS: tuple[str, ...] = (PAYMENT_FEE_ACCOUNT,)

# A fee is strictly under this share (percent) of what the invoice owed. Card and wallet fees run from about 1,5 % to
# 5 % plus a fixed part, so a tenth leaves room for an international card with currency conversion.
PAYMENT_FEE_MAX_PERCENT = 10


def is_payment_fee_account(value: Any) -> bool:
  return isinstance(value, str) and value in PAYMENT_FEE_ACCOUNTS


def payment_fee_shortfall(owed_sek: Number, bank_sek: Number) -> Decimal:
  """round_ore(owed - bank) when the bank moved a krona or more LESS than was owed, else 0 (an exact or overpaid
  settlement, or an öre residual that ore_rounding.py books)."""
  shortfall = round_ore_double(round_ore_double(to_double(owed_sek)) - round_ore_double(to_double(bank_sek)))
  return from_double(shortfall) if shortfall >= float(ORE_ROUNDING_SETTLEMENT_MAX) else Decimal(0)


def payment_fee_allowed(account: str, fee: Number, owed_sek: Number) -> bool:
  """Whether `account` may take `fee` of a settlement that owed `owed_sek`."""
  if not is_payment_fee_account(account) or not fee > 0:
    return False
  return to_double(fee) * 100 < round_ore_double(to_double(owed_sek)) * PAYMENT_FEE_MAX_PERCENT


def payment_fee_line(fee: Decimal, account: str) -> dict[str, Any]:
  """The debit line for a non-zero allowed fee on the chosen account."""
  return {"account_number": account, "debit_amount": fee, "credit_amount": Decimal(0), "line_description": "Avgift betaltjänst"}
