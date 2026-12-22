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

from collections.abc import Mapping
from decimal import Decimal
from typing import Literal, TypedDict

from api.money import ORE_ROUNDING_ACCOUNT, ORE_ROUNDING_SETTLEMENT_MAX, Number, from_double, round_ore, round_ore_double, to_double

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
  """A 3740 or kursdiff journal line, shaped as the engine's line input (`CreateJournalEntryLineInput` in the TS)."""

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


def booked_ore_rounding(remaining_sek: Number, carried_sek: Number | None) -> Decimal:
  """bookedOreRounding: the öresavrundning a SEK customer invoice's own verifikat already booked, what the reskontra
  says is still owed less what 1510 carries for it, when that gap is inside the öre band.

  It is there when the issue verifikat put 1510 at the rounded "Att betala" and the öre on 3740. A settlement of that
  invoice clears what 1510 carries and books only the rest of the öre; otherwise the rounding lands on 3740 twice and
  1510 keeps the öre.

    > 0: 1510 carries LESS than owed (the issue verifikat debited 3740)
    < 0: 1510 carries MORE than owed (the issue verifikat credited 3740)
    0:   1510 carries the remainder, the ledger cannot say (None), or the gap is a krona or more
  """
  return Decimal(0) if carried_sek is None else ore_settlement_residual(remaining_sek, carried_sek)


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


# 3960 Valutakursvinster and 7960 Valutakursförluster.
FX_GAIN_ACCOUNT = "3960"
FX_LOSS_ACCOUNT = "7960"

_REALISED_FX_TEXTS = {"gain": "Valutakursvinst", "loss": "Valutakursförlust"}


def fx_difference_line(gain_sek: Number, texts: Mapping[str, str] = _REALISED_FX_TEXTS) -> OreRoundingLine:
  """fxDifferenceLine: the kursdiff leg of a cross-currency settlement or revaluation. A gain (gain_sek > 0) credits
  3960, a loss debits 7960, the amount öre-rounded; only the texts differ between generators. Callers decide whether
  there is a difference at all before asking."""
  value = to_double(gain_sek)
  amount = round_ore(abs(value))
  if value > 0:
    return {"account_number": FX_GAIN_ACCOUNT, "debit_amount": Decimal(0), "credit_amount": amount, "line_description": texts["gain"]}
  return {"account_number": FX_LOSS_ACCOUNT, "debit_amount": amount, "credit_amount": Decimal(0), "line_description": texts["loss"]}
