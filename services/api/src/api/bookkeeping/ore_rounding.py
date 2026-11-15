"""Öresavrundning on a bank settlement (port of `src/lib/bookkeeping/ore-rounding.ts`).

A whole-krona Bankgiro/Swish payment of an öre-bearing amount leaves a sub-krona gap between what was owed and what
moved through the bank. The bank leg books what actually moved (so 1930 follows the bank statement), the debt or
revenue side books what was owed, and 3740 Öres- och kronutjämning carries the gap. 3740 carries no VAT, so the
revenue and moms lines never move. Only the 3740 side differs between the customer and supplier ledgers, so that is
the one parameter.

SEK only: a cross-currency settlement carries a kursdiff (3960/7960) instead, and öresavrundning is meaningful only
in whole Swedish kronor. Callers decide that before asking.

The arithmetic follows the TS in doubles (`round_ore_double`) and turns Decimal only on the way out, so the
residual is the one Accounted booked, pinned by `api/tests/parity/bookkeeping/`.
"""

from decimal import Decimal
from typing import Literal, TypedDict

from api.money import ORE_ROUNDING_ACCOUNT, ORE_ROUNDING_SETTLEMENT_MAX, Number, from_double, round_ore_double, to_double

type OreRoundingSide = Literal["customer", "supplier"]
"""Which ledger the settlement clears. It decides the 3740 side:

  customer (1510 or revenue credited, bank debited):
    paid short (residual > 0) -> öresavrundningsförlust -> Dr 3740
    paid over  (residual < 0) -> öresavrundningsvinst   -> Cr 3740
  supplier (2440 or cost debited, bank credited):
    paid short (residual > 0) -> öresavrundningsvinst   -> Cr 3740
    paid over  (residual < 0) -> öresavrundningsförlust -> Dr 3740
"""


class OreRoundingLine(TypedDict):
  """The 3740 journal line, shaped as the engine's line input (`CreateJournalEntryLineInput` in the TS)."""

  account_number: str
  debit_amount: Decimal
  credit_amount: Decimal
  line_description: str


def ore_settlement_residual(owed_sek: Number, bank_sek: Number) -> Decimal:
  """The öresavrundning residual of a SEK settlement.

  round_ore(owed - bank) when it is non-zero and strictly inside ORE_ROUNDING_SETTLEMENT_MAX, else 0 (an exact
  settlement, or a genuine difference of a krona or more, which is never rounding).

    > 0: the bank moved LESS than owed
    < 0: the bank moved MORE than owed
  """
  diff = round_ore_double(round_ore_double(to_double(owed_sek)) - round_ore_double(to_double(bank_sek)))
  if diff != 0 and abs(diff) < float(ORE_ROUNDING_SETTLEMENT_MAX):
    return from_double(diff)
  return Decimal(0)


def ore_rounding_line(residual: Number, side: OreRoundingSide) -> OreRoundingLine:
  """The 3740 line for a non-zero `ore_settlement_residual`."""
  value = to_double(residual)
  amount = from_double(abs(value))
  debit = value > 0 if side == "customer" else value < 0
  return {
    "account_number": ORE_ROUNDING_ACCOUNT,
    "debit_amount": amount if debit else Decimal(0),
    "credit_amount": Decimal(0) if debit else amount,
    "line_description": "Öresavrundning",
  }
