"""Prior years' tax losses of a juridisk person (underskott, IL 40 kap.) for one beskattningsår
(src/lib/bokslut/loss-carryforward/calculator.ts). Pure: the register feeds it a row and what the rows before it say, and stores
what it answers.

The year on INK2S (SKV 2002):
  4.14 a (7763) the whole deficit brought forward, spärrat or not;
  4.14 b (7671) the part cut off for good: beloppsspärr (40:15), an overriding tax reason (40:17 a), ackord or konkurs (40:20-21);
  4.14 c (7672) the part the koncernbidragsspärr keeps from this year's deduction (40:18); it is not lost and is also reported on 1.2;
  4.15 / 4.16   the year's result before 4.14 less 4.14 a plus 4.14 b and c.
Carried to the next year (INK2 1.2) is the 4.16 underskott plus 4.14 c.

Rules, read from IL 40 kap. as amended through SFS 2026:1393:
  40:2   the deficit remaining from the previous year is deducted in full.
  40:15  in the year a beloppsspärr enters, deficits from before that year that exceed 300 % of the utgift for the controlling
         interest are not deductible (the year's own deficit is outside the rule).
  40:16  that utgift is reduced by kapitaltillskott made before the change but not earlier than two beskattningsår before its year
         (except tillskott from a company in the same koncern before and after).
  40:18  while the koncernbidragsspärr lasts (the year it entered and the five following beskattningsår), deficits from before it
         are deducted at most up to the year's överskott computed without the deficit deduction and without koncernbidrag taxable
         under 35 kap. (40:19 lets koncernbidrag from companies already in the koncern before the change count); the beloppsspärr's
         cut is taken first.
Not modelled: the 24 kap. ränteavdrag limits the 40:18 ceiling is read before, a government exemption (40:17), and the division
across several deficit companies in one koncern (40:15 last sentence). Those are entered as manual reductions."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from api.money import equal_ore, round_ore

# IL 40 kap. 15 §: 300 % of the utgift.
AMOUNT_BLOCK_MULTIPLIER = 3
# IL 40 kap. 18 §: the koncernbidragsspärr lasts through the fifth beskattningsår after the year it entered.
GROUP_BLOCK_YEARS_AFTER_CHANGE = 5

type LossYearWarningCode = Literal[
  # A beloppsspärr applies but the utgift is missing: 4.14 b is not computed and nothing is cut.
  "amount_block_missing_cost",
  # A manual 4.14 b differs from the computed beloppsspärr.
  "amount_block_manual_differs",
  # The koncernbidragsspärr applies but the year's result is missing: 4.14 c is not computed.
  "group_block_missing_result",
  # The koncernbidragsspärr continues but the previous year is not in the register: 4.14 c is not computed.
  "group_block_missing_pool",
  # A manual 4.14 c differs from the computed koncernbidragsspärr.
  "group_block_manual_differs",
]

_ZERO = Decimal(0)


@dataclass(frozen=True, slots=True)
class AmountBlock:
  # Utgiften för att förvärva det bestämmande inflytandet (40:15); None while not entered.
  acquisition_cost: Decimal | None
  # Kapitaltillskott that reduce the utgift (40:16).
  capital_contributions: Decimal


@dataclass(frozen=True, slots=True)
class GroupBlock:
  """The koncernbidragsspärr in this year: the year it entered (the whole deficit brought forward, after the beloppsspärr, is
  spärrat) or a later year inside its window, whose `pool` is what the previous year's 4.14 c kept back (None when that year is
  not in the register)."""

  kind: Literal["change_year", "continuing"]
  pool: Decimal | None = None


@dataclass(frozen=True, slots=True)
class LossYearInput:
  # INK2S 4.14 a: the deficit brought forward from the previous year.
  brought_forward: Decimal = _ZERO
  # The year's result on INK2S before 4.14 (4.1 to 4.13); negative for a deficit, None while unknown.
  result_before_deficit: Decimal | None = None
  # Koncernbidrag in that result that 40:18 keeps out of the ceiling.
  group_contributions_received: Decimal = _ZERO
  # Set in the year of an ownership change that triggers a beloppsspärr.
  amount_block: AmountBlock | None = None
  # Set while a koncernbidragsspärr applies.
  group_block: GroupBlock | None = None
  # A 4.14 b the user states instead (40:17 a, ackord, konkurs, or a checked figure).
  manual_amount_block_reduction: Decimal | None = None
  # A 4.14 c the user states instead.
  manual_group_block_reduction: Decimal | None = None


@dataclass(frozen=True, slots=True)
class LossYear:
  brought_forward: Decimal
  # 300 % of the utgift less tillskott, when a beloppsspärr is computed.
  amount_block_limit: Decimal | None
  computed_amount_block_reduction: Decimal | None
  # INK2S 4.14 b used: the manual figure when given, else the computed one, else 0.
  amount_block_reduction: Decimal
  computed_group_block_reduction: Decimal | None
  # INK2S 4.14 c used: the manual figure when given, else the computed one, else 0.
  group_block_reduction: Decimal
  # What the year deducts: 4.14 a less 4.14 b and 4.14 c. The tax adjustments prefill this.
  deductible: Decimal
  # INK2S 4.15 when positive, 4.16 when negative; None while the year's result is unknown.
  taxable_result: Decimal | None
  # To the next year's 4.14 a (INK2 1.2: 4.16 plus 4.14 c); None while the year's result is unknown.
  carried_forward: Decimal | None
  warnings: list[LossYearWarningCode]


def amount_block_limit(acquisition_cost: Decimal, capital_contributions: Decimal) -> Decimal:
  """300 % of the utgift after the 40:16 reduction, never below zero."""
  return round_ore(_non_negative(acquisition_cost - capital_contributions) * AMOUNT_BLOCK_MULTIPLIER)


def default_group_block_last_year(change_year: int) -> int:
  """The last fiscal year (by the calendar year it ends in) a koncernbidragsspärr entered in `change_year` covers."""
  return change_year + GROUP_BLOCK_YEARS_AFTER_CHANGE


def _non_negative(value: Decimal) -> Decimal:
  return max(_ZERO, round_ore(value))


def compute_loss_year(year: LossYearInput) -> LossYear:
  warnings: list[LossYearWarningCode] = []
  brought_forward = _non_negative(year.brought_forward)
  result = None if year.result_before_deficit is None else round_ore(year.result_before_deficit)

  # 4.14 b: the beloppsspärr cuts, for good, what exceeds 300 % of the utgift.
  limit = computed_b = None
  if year.amount_block:
    if year.amount_block.acquisition_cost is None:
      warnings.append("amount_block_missing_cost")
    else:
      limit = amount_block_limit(year.amount_block.acquisition_cost, _non_negative(year.amount_block.capital_contributions))
      computed_b = _non_negative(brought_forward - limit)
  amount_block_reduction = _reduction(year.manual_amount_block_reduction, computed_b, at_most=brought_forward)
  if year.manual_amount_block_reduction is not None and computed_b is not None and not equal_ore(amount_block_reduction, computed_b):
    warnings.append("amount_block_manual_differs")
  usable = round_ore(brought_forward - amount_block_reduction)

  # 4.14 c: while the koncernbidragsspärr lasts, the spärrat deficit is deducted only up to the year's överskott without
  # koncernbidrag.
  computed_c = None
  if year.group_block:
    pool = _blocked_pool(year.group_block, usable)
    if pool is None:
      warnings.append("group_block_missing_pool")
    elif result is None:
      warnings.append("group_block_missing_result")
    else:
      ceiling = _non_negative(result - _non_negative(year.group_contributions_received))
      computed_c = round_ore(pool - min(pool, ceiling))
  group_block_reduction = _reduction(year.manual_group_block_reduction, computed_c, at_most=usable)
  if year.manual_group_block_reduction is not None and computed_c is not None and not equal_ore(group_block_reduction, computed_c):
    warnings.append("group_block_manual_differs")

  deductible = round_ore(usable - group_block_reduction)
  taxable_result = None if result is None else round_ore(result - deductible)
  return LossYear(
    brought_forward=brought_forward,
    amount_block_limit=limit,
    computed_amount_block_reduction=computed_b,
    amount_block_reduction=amount_block_reduction,
    computed_group_block_reduction=computed_c,
    group_block_reduction=group_block_reduction,
    deductible=deductible,
    taxable_result=taxable_result,
    carried_forward=None if taxable_result is None else round_ore(max(_ZERO, -taxable_result) + group_block_reduction),
    warnings=warnings,
  )


def _reduction(manual: Decimal | None, computed: Decimal | None, *, at_most: Decimal) -> Decimal:
  if manual is not None:
    return min(at_most, _non_negative(manual))
  return _ZERO if computed is None else computed


def _blocked_pool(block: GroupBlock, usable: Decimal) -> Decimal | None:
  if block.kind == "change_year":
    return usable
  return None if block.pool is None else min(usable, _non_negative(block.pool))
