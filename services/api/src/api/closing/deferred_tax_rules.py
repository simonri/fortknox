"""Uppskjuten skatt in a K3 legal entity, BFNAR 2012:1 kap. 29 (src/lib/bokslut/tax-provision/deferred-tax.ts). Pure.

A temporary difference is the difference between an item's carrying amount and its tax value (29.14): for an asset, carrying
above tax value is taxable (a deferred tax liability), below it deductible (a deferred tax asset); for a liability the other
way round. A tax loss carried forward is a deductible difference with no carrying amount (29.19 c). Deferred tax is the
difference at the tax rate decided before the balansdag (29.25), undiscounted.

Not here, on purpose: obeskattade reserver. In the legal entity their tax stays inside the gross reserve (29.37), and an
IL 18 kap. pool under räkenskapsenlig avskrivning has no other difference: its tax value is the book value less the reserve.

The balance is presented net, as a liability on 2240 or an asset on 1370: a Swedish company's taxes are levied by one
authority and settled net, the legal right of offset of 29.32."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from api.closing.asset_disposal import voucher_line
from api.common.zod import js_trim
from api.money import from_double, round_ore, to_double

type DeferredTaxKind = Literal["loss_carryforward", "building", "manual"]

DEFERRED_TAX_EXPENSE_ACCOUNT = "8940"
DEFERRED_TAX_LIABILITY_ACCOUNT = "2240"
DEFERRED_TAX_ASSET_ACCOUNT = "1370"

_ZERO = Decimal(0)
_HALF_ORE = Decimal("0.005")


@dataclass(frozen=True, slots=True)
class TemporaryDifferenceInput:
  """An item with a carrying amount and a tax value (29.14-29.18)."""

  kind: DeferredTaxKind
  label: str
  # Decides which way the difference is taxable.
  nature: Literal["asset", "liability"]
  carrying_amount: Decimal
  tax_value: Decimal
  # K3 29.29: why a recognised loss carried forward is expected to be used.
  reason: str | None = None


def temporary_difference(difference: TemporaryDifferenceInput) -> Decimal:
  """Positive taxable, negative deductible. Subtracted as doubles: an amount entered by hand can have more than two decimals, and
  Accounted rounds a half öre as its double subtraction left it."""
  above = to_double(difference.carrying_amount) - to_double(difference.tax_value)
  return round_ore(above if difference.nature == "asset" else -above)


def deferred_tax_item(difference: TemporaryDifferenceInput, rate: float) -> dict[str, Any]:
  """One row of deferred_tax_items, as commit_deferred_tax takes it: {kind, label, carrying_amount, tax_value,
  temporary_difference, tax_rate, deferred_tax}, the deferred tax positive for a liability and negative for an asset. A
  recognised loss carried forward also has its `reason`, the 29.29 judgement as it stood when the voucher posted, kept on the
  immutable item (the assessment stays editable)."""
  amount = temporary_difference(difference)
  reason = js_trim(difference.reason or "")
  return {
    "kind": difference.kind,
    "label": js_trim(difference.label),
    "carrying_amount": round_ore(difference.carrying_amount),
    "tax_value": round_ore(difference.tax_value),
    "temporary_difference": amount,
    "tax_rate": from_double(rate),
    "deferred_tax": round_ore(to_double(amount) * rate),
    **({"reason": reason} if reason else {}),
  }


def loss_carryforward_difference(deficit: Decimal, reason: str | None = None) -> TemporaryDifferenceInput:
  """A tax loss carried forward as a deductible difference (29.19 c), with the 29.29 reason it is recognised."""
  return TemporaryDifferenceInput("loss_carryforward", "Underskottsavdrag", "asset", _ZERO, round_ore(deficit), reason)


def closing_deferred_tax(items: Iterable[Mapping[str, Any]]) -> Decimal:
  """The deferred tax on the balansdag: positive a liability, negative an asset."""
  return round_ore(sum((item["deferred_tax"] for item in items), _ZERO))


@dataclass(frozen=True, slots=True)
class DeferredTaxBalances:
  """What the ledger holds before the posting: the credit balance on 2240 and the debit balance on 1370."""

  liability: Decimal
  asset: Decimal


@dataclass(frozen=True, slots=True)
class DeferredTaxPosting:
  # The net deferred tax the ledger holds: liability less asset.
  opening: Decimal
  closing: Decimal
  # closing - opening; positive is a cost on 8940.
  change: Decimal
  lines: list[dict[str, Any]]


def deferred_tax_posting(balances: DeferredTaxBalances, closing: Decimal) -> DeferredTaxPosting:
  """The voucher that takes the ledger from what it holds to the closing deferred tax, presented net (29.32): a net liability
  on 2240 and nothing on 1370, or the reverse; the change against 8940 (29.22: in the income statement, there being no item
  here recognised in equity)."""
  opening = round_ore(balances.liability - balances.asset)
  change = round_ore(closing - opening)
  moves = (
    (DEFERRED_TAX_EXPENSE_ACCOUNT, "Uppskjuten skattekostnad" if change > 0 else "Uppskjuten skatteintäkt", change),
    (DEFERRED_TAX_LIABILITY_ACCOUNT, "Avsättning för uppskjuten skatt", -round_ore(max(_ZERO, closing) - balances.liability)),
    (DEFERRED_TAX_ASSET_ACCOUNT, "Uppskjuten skattefordran", round_ore(max(_ZERO, -closing) - balances.asset)),
  )
  lines = [
    voucher_line(account, description, debit=max(_ZERO, amount), credit=max(_ZERO, -amount))
    for account, description, amount in moves
    if abs(amount) >= _HALF_ORE
  ]
  return DeferredTaxPosting(opening, round_ore(closing), change, lines)
