"""Port of src/lib/salary/benefit-payments.ts: the one definition of "taxable förmånsvärde after the employee's own
payment", read by the calculation engine, the AGI generator and the KU route so the three never disagree.

The TS computes in doubles; so does this port (amounts go through `to_double` on the way in). The TaxableBenefits
amounts stay doubles, as the TS numbers they are: callers that persist or print one convert at their boundary.

Rule: a payment lowers one benefit type, never below zero.
- A payment row that names its benefit (benefit_type, crm#1492) lowers that type; a named type that is not on the payslip
  lowers nothing.
- An unnamed payment lowers the payslip's only benefit type; next to two or more it is refused rather than guessed, since
  the AGI reports each type in its own field.
"""

from dataclasses import dataclass, field
from typing import Any

from api.common.format import format_currency
from api.money import js_math_round, round_ore_double, to_double

BENEFIT_ITEM_TYPES: tuple[str, ...] = (
  "benefit_car",
  "benefit_housing",
  "benefit_meals",
  "benefit_wellness",
  "benefit_bike",
  "benefit_other",
)

BENEFIT_PAYMENT_ITEM_TYPE = "net_deduction_benefit_payment"

BENEFIT_LABELS: dict[str, str] = {
  "benefit_car": "bilförmån",
  "benefit_housing": "bostadsförmån",
  "benefit_meals": "kostförmån",
  "benefit_wellness": "friskvård",
  "benefit_bike": "cykelförmån",
  "benefit_other": "övrig förmån",
}

# employee_benefits.benefit_type, what a payment names as the benefit it is for (crm#1492).
PAYMENT_BENEFIT_TYPES: tuple[str, ...] = ("bike", "car", "meals", "housing", "wellness", "other")


def benefit_item_type_of(benefit_type: str) -> str:
  return f"benefit_{benefit_type}"


def payment_benefit_label(benefit_type: str) -> str:
  return BENEFIT_LABELS[benefit_item_type_of(benefit_type)]


# Explicit bruttolöneavdrag rows. Keyed on item type, not on is_gross_deduction: derived sick/VAB/parental rows
# carry that flag too.
GROSS_DEDUCTION_ITEM_TYPES: tuple[str, ...] = ("gross_deduction_pension", "gross_deduction_other")


def is_benefit_item_type(item_type: str) -> bool:
  return item_type in BENEFIT_ITEM_TYPES


def _r(x: float) -> float:
  return round_ore_double(x)


def _ore(x: float) -> float:
  return js_math_round(abs(x) * 100)


@dataclass
class BenefitLine:
  item_type: str
  amount: float
  description: str = ""
  from_recurring_line: bool = False
  benefit_type: str | None = None
  """On a payment row: the benefit it pays for (employee_benefits.benefit_type)."""


@dataclass
class TaxableBenefits:
  gross_by_type: dict[str, float] = field(default_factory=dict)
  taxable_by_type: dict[str, float] = field(default_factory=dict)
  gross_total: float = 0.0
  paid: float = 0.0
  reduction: float = 0.0
  reduced_types: list[str] = field(default_factory=list)
  taxable_total: float = 0.0


@dataclass
class TaxableBenefitsResult:
  ok: bool
  benefits: TaxableBenefits | None = None
  error: str | None = None


def _line(li: Any) -> BenefitLine:
  if isinstance(li, BenefitLine):
    return li
  return BenefitLine(item_type=li["item_type"], amount=to_double(li["amount"]), benefit_type=li.get("benefit_type"))


def find_double_benefit_adjustments(lines: list[BenefitLine], benefits: TaxableBenefits) -> list[BenefitLine]:
  """Bruttolöneavdrag rows equal to the öre to the reduction or to a payment row: a hand-made version of the
  reduction this module applies (callers warn, never refuse)."""
  if benefits.reduction <= 0:
    return []
  suspect = {_ore(benefits.reduction)}
  for li in lines:
    if li.item_type == BENEFIT_PAYMENT_ITEM_TYPE and li.amount < 0:
      suspect.add(_ore(li.amount))
  return [li for li in lines if li.item_type in GROSS_DEDUCTION_ITEM_TYPES and li.amount < 0 and _ore(li.amount) in suspect]


def collect_described_lines(stored_rows: list[dict[str, Any]], derived_recurring_rows: list[dict[str, Any]]) -> list[BenefitLine]:
  """Hand-entered stored rows plus the recurring rows just derived from the register (stored rows with a register
  back-link are skipped: the fresh derivation replaces them)."""
  out = [
    BenefitLine(item_type=li["item_type"], amount=to_double(li["amount"]), description=li.get("description") or "", from_recurring_line=False)
    for li in stored_rows
    if not li.get("source_benefit_id") and not li.get("source_recurring_line_id")
  ]
  out += [
    BenefitLine(item_type=row["item_type"], amount=to_double(row["amount"]), description=row.get("description") or "", from_recurring_line=True)
    for row in derived_recurring_rows
  ]
  return out


def describe_double_benefit_adjustments(employee_name: str, lines: list[BenefitLine], benefits: TaxableBenefits) -> list[str]:
  return [
    f'{employee_name}: bruttolöneavdraget "{s.description}" ({format_currency(abs(s.amount))}) '
    + ("tas bort under Återkommande lönerader på den anställde" if s.from_recurring_line else "tas bort på lönebeskedet")
    for s in find_double_benefit_adjustments(lines, benefits)
  ]


def double_benefit_adjustment_warning(entries: list[str]) -> str | None:
  if not entries:
    return None
  return (
    "Förmånsvärdet sätts nu ned automatiskt med den anställdes nettolöneavdrag för förmånen. "
    + "Ett bruttolöneavdrag med samma belopp ser ut att justera samma förmån en gång till, och då blir skatten och arbetsgivaravgifterna för låga. "
    + "Ta bort raden och räkna om, om den inte är ett verkligt bruttolöneavdrag: "
    + f"{'; '.join(entries)}."
  )


def stale_benefit_total_refusal(
  *, who: str, period_year: int, period_month: int, document: str, stored_benefit_values: Any, benefits: TaxableBenefits
) -> str | None:
  """Why a declaration must not be built from this payslip (stored totals predate the reduction), or None."""
  if benefits.reduction <= 0:
    return None
  # `typeof storedBenefitValues !== 'number'`: a missing column or null passes.
  if stored_benefit_values is None or isinstance(stored_benefit_values, bool | str):
    return None
  stored = to_double(stored_benefit_values)
  if _ore(stored) == _ore(benefits.taxable_total):
    return None
  period = f"{period_year}-{period_month:02d}"
  return (
    f"{who}, {period}: lönebeskedet har ett nettolöneavdrag för förmån men är beräknat innan förmånsvärdet sattes ned med betalningen, "
    + "så avdragen skatt och underlag stämmer inte med förmånsvärdet. "
    + f"Räkna om lönekörningen (Tillbaka till utkast) eller, om den är bokförd, korrigera den (Korrigera lönekörning) innan {document} skapas."
  )


def benefit_payment_refusal_details(employee_name: str, error: str) -> dict[str, Any]:
  """The calculate route's refusal: issues as objects with a message (the client renders only that shape)."""
  return {"issues": [{"message": f"{employee_name}: {error}"}], "reason": "benefit_payment_ambiguous"}


def resolve_taxable_benefits(lines: list[Any]) -> TaxableBenefitsResult:
  items = [_line(li) for li in lines]
  benefit_lines = [li for li in items if is_benefit_item_type(li.item_type)]
  total = 0.0
  for li in benefit_lines:
    total += li.amount
  gross_total = _r(total)

  gross_by_type: dict[str, float] = {}
  for li in benefit_lines:
    gross_by_type[li.item_type] = _r(gross_by_type.get(li.item_type, 0.0) + li.amount)

  # Payslip deductions are negative. A positive row is a repayment TO the employee and must never lower a förmånsvärde,
  # hence no abs. Rows are summed per benefit they name (None: unnamed).
  payment_sum_by_target: dict[str | None, float] = {}
  for li in items:
    if li.item_type != BENEFIT_PAYMENT_ITEM_TYPE:
      continue
    named = benefit_item_type_of(li.benefit_type) if li.benefit_type in PAYMENT_BENEFIT_TYPES else None
    payment_sum_by_target[named] = payment_sum_by_target.get(named, 0.0) + li.amount

  payable = [t for t in BENEFIT_ITEM_TYPES if gross_by_type.get(t, 0.0) > 0]
  paid_for: dict[str, float] = {}
  paid = 0.0
  for named, payment_sum in payment_sum_by_target.items():
    group_paid = _r(-payment_sum)
    if group_paid <= 0:
      continue
    paid = _r(paid + group_paid)
    target = named
    if target is None:
      # An unnamed payment with no benefit on the payslip lowers nothing: plain net deduction.
      if not payable:
        continue
      if len(payable) > 1:
        names = ", ".join(BENEFIT_LABELS[t] for t in payable)
        return TaxableBenefitsResult(
          ok=False,
          error=(
            f"Nettolöneavdraget för förmån kan inte kopplas till en bestämd förmån: lönebeskedet har flera förmånstyper ({names}). "
            + "En betalning sänker bara värdet på den förmån den avser, och förmånerna redovisas i olika fält i arbetsgivardeklarationen. "
            + "Ange på avdragsraden vilken förmån den betalar, eller ta bort avdraget och ange förmånens värde efter betalning på förmånsraden."
          ),
        )
      target = payable[0]
    paid_for[target] = _r(paid_for.get(target, 0.0) + group_paid)

  taxable_by_type = dict(gross_by_type)
  reduced_types: list[str] = []
  reduction = 0.0
  for type_ in payable:
    # A named benefit that is not on the payslip lowers nothing.
    gross = gross_by_type[type_]
    cut = _r(min(paid_for.get(type_, 0.0), gross))
    if cut <= 0:
      continue
    taxable_by_type[type_] = _r(gross - cut)
    reduction = _r(reduction + cut)
    reduced_types.append(type_)

  return TaxableBenefitsResult(
    ok=True,
    benefits=TaxableBenefits(
      gross_by_type=gross_by_type,
      taxable_by_type=taxable_by_type,
      gross_total=gross_total,
      paid=paid,
      reduction=reduction,
      reduced_types=reduced_types,
      taxable_total=_r(gross_total - reduction) if reduction > 0 else gross_total,
    ),
  )
