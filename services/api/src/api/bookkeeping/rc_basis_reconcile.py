"""The reverse-charge set of a bank booking, settled against the accounts its cost lines are finally booked on (crm#1096;
port of src/lib/bookkeeping/rc-basis-reconcile.ts).

Every bank-categorization builder (category, mapping rule, booking template, learned counterparty template) books the
complete reverse-charge set as for an ordinary cost account, at the builder's rate: the fiktiv moms AND the
44xx|45xx / 4598 basis pair for rutor 20-24. Whether that is right depends on the company's chart, which the builders
cannot read, and on the account the cost line lands on, which an account_override still changes after them. So it is
decided here, last, by the declaration's own rule (reverse_charge_purchases_on): a cost line on an account that reports
ruta 20-24 itself (a BAS basis account such as 4535, or a class 4-6 account whose momskod is a reverse-charge purchase)
takes its share out of the pair, which goes when nothing is left, and is self-assessed at that account's momssats, where
the declaration buckets its basis. Every pair balances on its own, so the verifikat still does.

Each door settles once, after its account_override and before it previews, learns or books the result;
evaluate_mapping_rules returns its result settled. A settled set no longer has the builders' shape (_rc_set_of), so
settling it a second time changes nothing.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from api.bookkeeping.chart_vat_treatments import ChartVatTreatments, ChartVatTreatmentsLoader
from api.bookkeeping.vat_entries import (
  RC_BASIS_OFFSET_ACCOUNT,
  generate_reverse_charge_purchase_lines,
  is_reverse_charge_basis_account,
  is_reverse_charge_vat_account,
  reverse_charge_kind_for_basis_account,
  reverse_charge_kind_on_own_account,
  reverse_charge_kind_ruta,
  reverse_charge_on_account,
  reverse_charge_purchases_on,
)
from api.common.js_regex import js_re
from api.money import from_double, to_double

# The offset leg: 4598, or a company's own 4599 that a learned pattern replays.
_RC_BASIS_OFFSET = js_re(r"^4[45]9\d$")


@dataclass(frozen=True, slots=True)
class _RcSet:
  # The fiktiv pair and the basis pair, as the result carries them (compared by identity).
  lines: list[Any]
  # The purchase the builder booked them for {base, rate, kind}: the pair's amount, at the basis account's rate and kind.
  purchase: dict[str, Any]
  # Where the basis leg sits: debit for a purchase, credit for a mirrored refund.
  side: str
  basis_account: str
  offset_account: str


def _is_offset(line: Mapping[str, Any]) -> bool:
  return _RC_BASIS_OFFSET.search(line["account_number"]) is not None


def _leg_amount(line: Mapping[str, Any]) -> float:
  return to_double(line["debit_amount"] if line["debit_amount"] > 0 else line["credit_amount"])


def _side_of(line: Mapping[str, Any]) -> str:
  return "debit" if line["debit_amount"] > 0 else "credit"


def _rc_set_of(mapping_result: Mapping[str, Any]) -> _RcSet | None:
  """rcSetOf: the reverse-charge set of a result as a builder books it (generate_reverse_charge_purchase_lines): a basis
  leg on a static basis account and an offset leg of the same amount on the other side, and one fiktiv pair, the input
  leg (2645, 2647 for domestic) beside the basis leg and the output leg at the basis account's rate opposite it, charged
  on the pair's amount (to within the öre the builder's rounding of an unrounded base allows). Business lines (a learned
  pattern's cost lines) are never a leg. None for anything else: no set, several, or one already settled (a shrunk pair
  or a re-rated fiktiv pair no longer fits), which is left as it is."""
  generated = [line for line in mapping_result["vat_lines"] if not line.get("business_line")]
  legs = [line for line in generated if is_reverse_charge_basis_account(line["account_number"]) or _is_offset(line)]
  if len(legs) != 2:
    return None
  basis = next((line for line in legs if is_reverse_charge_basis_account(line["account_number"])), None)
  offset = next((line for line in legs if line is not basis), None)
  if basis is None or offset is None or not _is_offset(offset):
    return None
  kind_and_rate = reverse_charge_kind_for_basis_account(basis["account_number"])
  if not kind_and_rate:
    return None
  side = _side_of(basis)
  base = _leg_amount(basis)
  if _side_of(offset) == side or abs(base - _leg_amount(offset)) > 0.005:
    return None

  pair = generate_reverse_charge_purchase_lines(**kind_and_rate, base=base, basis_base=0)
  fiktiv = [line for line in generated if is_reverse_charge_vat_account(line["account_number"])]
  if len(fiktiv) != 2 or len(pair) < 2:
    return None
  input_leg = next((line for line in fiktiv if line["account_number"] == pair[0]["account_number"]), None)
  output_leg = next((line for line in fiktiv if line["account_number"] == pair[1]["account_number"]), None)
  if input_leg is None or output_leg is None or _side_of(input_leg) != side or _side_of(output_leg) == side:
    return None
  vat = base * kind_and_rate["rate"]
  if abs(_leg_amount(input_leg) - vat) >= 0.01 or abs(_leg_amount(output_leg) - vat) >= 0.01:
    return None

  return _RcSet(
    lines=[input_leg, output_leg, basis, offset],
    purchase={"base": base, **kind_and_rate},
    side=side,
    basis_account=basis["account_number"],
    offset_account=offset["account_number"],
  )


def _cost_lines_of(mapping_result: Mapping[str, Any], rc_set: _RcSet) -> list[dict[str, Any]]:
  """costLinesOf: the cost lines the set stands beside, on the basis leg's side (a purchase debits both, a mirrored
  refund credits both). A single-pair result books one business line, on its debit account for a purchase and its credit
  account for a refund, carrying the whole purchase. A learned line pattern marks its cost lines business_line."""
  if not mapping_result.get("all_lines_complete"):
    account = mapping_result["debit_account"] if rc_set.side == "debit" else mapping_result["credit_account"]
    return [{"account": account, "amount": rc_set.purchase["base"]}]
  return [
    {"account": line["account_number"], "amount": _leg_amount(line)}
    for line in mapping_result["vat_lines"]
    if line.get("business_line") and _side_of(line) == rc_set.side and _leg_amount(line) > 0
  ]


def reverse_charge_cost_accounts(mapping_result: Mapping[str, Any]) -> list[str] | None:
  """reverseChargeCostAccounts: the accounts of the cost lines a builder's reverse-charge set stands beside, or None when
  the result carries no such set. Read before the set is settled: a door refuses an account that cannot take the
  purchase instead of settling it."""
  rc_set = _rc_set_of(mapping_result)
  return None if rc_set is None else [line["account"] for line in _cost_lines_of(mapping_result, rc_set)]


def reverse_charge_boxes_booked(mapping_result: Mapping[str, Any], chart: ChartVatTreatments) -> list[str] | None:
  """reverseChargeBoxesBooked: the momsdeklaration boxes (ruta 20-24) the purchase of a builder's reverse-charge set is
  declared in once it is booked, settled with the chart by the rule reconcile_rc_basis_with_cost_lines settles it by: a
  cost line on an account that reports its own box declares that box, and the share the basis pair keeps (all of it when
  no cost line stands beside the set) declares the box of the set's basis account, read the same way. None when the
  result carries no set. The review's reading of a proposal does not see the chart; this is the booking's."""
  rc_set = _rc_set_of(mapping_result)
  if rc_set is None:
    return None

  def own_box(account: str) -> str | None:
    own = reverse_charge_kind_on_own_account(account, chart.get(account))
    return own["ruta"] if own else None

  pair_box = own_box(rc_set.basis_account) or reverse_charge_kind_ruta(rc_set.purchase["kind"])
  cost_lines = _cost_lines_of(mapping_result, rc_set)
  boxes = {
    own_box(line["account"]) or pair_box for line in cost_lines if not reverse_charge_on_account(line["account"], rc_set.purchase["rate"], chart)["basisPair"]
  }
  if any(purchase["basis_base"] > 0 for purchase in reverse_charge_purchases_on(rc_set.purchase, cost_lines, chart)):
    boxes.add(pair_box)
  return sorted(boxes)


def reconcile_rc_basis_with_cost_lines[T: Mapping[str, Any]](mapping_result: T, chart: ChartVatTreatments) -> T:
  """See the module docstring. Returns `mapping_result` itself when the set stays as it is."""
  rc_set = _rc_set_of(mapping_result)
  if rc_set is None:
    return mapping_result
  purchase = rc_set.purchase
  purchases = reverse_charge_purchases_on(purchase, _cost_lines_of(mapping_result, rc_set), chart)
  if len(purchases) == 1:
    [only] = purchases
    if only["rate"] == purchase["rate"] and only["base"] == purchase["base"] and only["basis_base"] == purchase["base"]:
      return mapping_result

  settled: list[dict[str, Any]] = []
  for settled_purchase in purchases:
    for line in generate_reverse_charge_purchase_lines(**settled_purchase):
      debit, credit = from_double(to_double(line["debit_amount"])), from_double(to_double(line["credit_amount"]))
      settled.append(
        {
          "account_number": rc_set.offset_account if line["account_number"] == RC_BASIS_OFFSET_ACCOUNT else line["account_number"],
          "debit_amount": debit if rc_set.side == "debit" else credit,
          "credit_amount": credit if rc_set.side == "debit" else debit,
          "description": line.get("line_description") or "",
        }
      )

  def in_set(line: Any) -> bool:
    return any(line is leg for leg in rc_set.lines)

  # In place of the set, where its first line stood.
  vat_lines = mapping_result["vat_lines"]
  at = next(i for i, line in enumerate(vat_lines) if in_set(line))
  rest = [line for line in vat_lines if not in_set(line)]
  return {**mapping_result, "vat_lines": [*rest[:at], *settled, *rest[at:]]}  # type: ignore[return-value]


async def reconcile_rc_basis_with_chart[T: Mapping[str, Any]](mapping_result: T, load_chart: ChartVatTreatmentsLoader) -> T:
  """reconcileRcBasisWithChart: reconcile_rc_basis_with_cost_lines with the company's chart, read only when the result
  carries a set to settle: a booking without reverse charge costs no query."""
  if _rc_set_of(mapping_result) is None:
    return mapping_result
  return reconcile_rc_basis_with_cost_lines(mapping_result, await load_chart())
