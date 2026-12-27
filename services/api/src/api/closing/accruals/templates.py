"""Pre-filled periodiseringar the year-end wizard offers as one-click templates
(src/lib/bokslut/accruals/templates.ts).

Each names the engine side the wizard maps onto the propose_* calculators of accrual_detector. BAS accounts follow the
standard 2026 chart: 17xx förutbetalda kostnader (1790 övriga), 29xx upplupna kostnader and förutbetalda intäkter
(2960 upplupna räntekostnader, 2970 förutbetalda intäkter, 2990 övriga upplupna kostnader).
"""

from typing import Literal, NotRequired, TypedDict

type PeriodiseringTemplateKind = Literal[
  "prepaid_rent",
  "prepaid_insurance",
  "prepaid_subscription",
  "other_prepaid_expense",
  "accrued_expense",
  "deferred_revenue",
  "accrued_interest_expense",
  "accrued_utilities",
]


class PeriodiseringTemplate(TypedDict):
  kind: PeriodiseringTemplateKind
  # Swedish label for the wizard card.
  name: str
  # One-sentence Swedish description / typical use case.
  hint: str
  # The engine that builds the AccrualProposal.
  side: Literal["prepaid", "accrued", "deferred_revenue", "accrued_interest", "accrued_utility"]
  # Default BAS accounts pre-filled in the form.
  prepaid_account: NotRequired[str]
  expense_account: NotRequired[str]
  deferred_account: NotRequired[str]
  revenue_account: NotRequired[str]
  accrued_account: NotRequired[str]


PERIODISERING_TEMPLATES: tuple[PeriodiseringTemplate, ...] = (
  {
    "kind": "prepaid_rent",
    "name": "Förutbetald hyra",
    "hint": "Hyra som löper över årsskiftet (t.ex. lokalhyra för januari betald i december).",
    "side": "prepaid",
    "prepaid_account": "1710",
    "expense_account": "5010",
  },
  {
    "kind": "prepaid_insurance",
    "name": "Förutbetald försäkring",
    "hint": "Försäkringspremie för kommande räkenskapsår, betald i förskott.",
    "side": "prepaid",
    "prepaid_account": "1710",
    "expense_account": "6310",
  },
  {
    "kind": "prepaid_subscription",
    "name": "Förutbetald prenumeration",
    "hint": "Mjukvara, licens eller medlemskap som löper över årsskiftet.",
    "side": "prepaid",
    "prepaid_account": "1710",
    "expense_account": "5800",
  },
  {
    "kind": "other_prepaid_expense",
    "name": "Övrig förutbetald kostnad",
    "hint": "Annan kostnad betald i förskott för nästa räkenskapsår; ange kostnadskontot.",
    "side": "prepaid",
    "prepaid_account": "1790",
  },
  {
    "kind": "accrued_expense",
    "name": "Upplupen kostnad",
    "hint": "Kostnad som hör till året men faktureras först nästa år; ange kostnadskontot.",
    "side": "accrued",
    "accrued_account": "2990",
  },
  {
    "kind": "deferred_revenue",
    "name": "Förutbetald intäkt",
    "hint": "Kund har betalat för en tjänst eller prenumeration som avser nästa räkenskapsår.",
    "side": "deferred_revenue",
    "deferred_account": "2970",
    "revenue_account": "3000",
  },
  {
    "kind": "accrued_interest_expense",
    "name": "Upplupen ränta",
    "hint": "Räntekostnad som löpt under perioden men ännu inte fakturerats av banken.",
    "side": "accrued_interest",
    "accrued_account": "2960",
    "expense_account": "8410",
  },
  {
    "kind": "accrued_utilities",
    "name": "Upplupna förbrukningar",
    "hint": "El, vatten, sophämtning eller bredband: kostnaden har uppstått men fakturan dröjer.",
    "side": "accrued_utility",
    "accrued_account": "2990",
    "expense_account": "5020",
  },
)
