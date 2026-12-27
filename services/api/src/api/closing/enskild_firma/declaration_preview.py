"""The year's NE-bilaga sida 2 from the booked result (src/lib/bokslut/enskild-firma/ef-declaration-preview.ts)."""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.closing import repository
from api.closing.enskild_firma.egenavgifter import calculate_egenavgifter
from api.closing.enskild_firma.expansionsfond import calculate_expansionsfond_change
from api.closing.enskild_firma.periodiseringsfond import EfFondState, classify_ef_pfonder, propose_ef_pfond_ateforing, propose_ef_pfond_avsattning
from api.closing.enskild_firma.rantefordelning import calculate_rantefordelning
from api.closing.enskild_firma.types import EfDeclarationItem, EfNeRutor, EfOvrigUppgift
from api.companies.entity_type import files_income_return, resolve_company_entity_type
from api.money import Number, truncate_to_whole_kronor


class EfDeclarationNotApplicableError(Exception):
  """Egenavgifter, räntefördelning and the EF periodiseringsfond exist only for a form that files NE-bilagan. Same shape as the
  NE engine's refusal, with a stable code so an MCP client can dispatch on it instead of parsing prose."""

  code = "EF_DECLARATION_WRONG_LEGAL_FORM"

  def __init__(self, entity_type: str) -> None:
    super().__init__(f"EF declaration preview is only for a form that files NE-bilagan (enskild firma); this company is {entity_type}")
    self.entity_type = entity_type


class EfDeclarationFigures(TypedDict):
  # The cards, in the order of the form: R30/R31, R32, R34, R36/R37, R43.
  items: list[EfDeclarationItem]
  # Every earlier fund the caller entered, oldest first, with its last year and whether it returns now. Only `mandatory` and
  # `overdue` funds are in `items`; an `optional` one stays unless the owner chooses otherwise.
  pfondFonder: list[EfFondState]
  # NE-bilaga sida 2 from R29 to R43, whole kronor.
  rutor: EfNeRutor
  # The Övriga uppgifter the form asks for in this case (its footnotes 4 and 5).
  ovrigaUppgifter: list[EfOvrigUppgift]
  # What the figures leave out, for the owner to check.
  warnings: list[str]


class EfDeclarationPreview(EfDeclarationFigures):
  # {id, name, period_start, period_end}
  fiscalPeriod: dict[str, str]
  # NE R11 (bokfört resultat), whole kronor.
  bookedSurplus: int


R29_FROM_BOOKED_RESULT = (
  "R29 utgår från bokfört resultat (R12) med ej avdragsgilla kostnader (R13) och ej skattepliktiga intäkter (R14) från de BAS-konton "
  + "kontoplanen anger. Övriga justeringar i R15-R28, till exempel underskott från förra året (R24), är inte med: har du sådana ändras "
  + "R29 och alla belopp efter den."
)
"""R29 is the booked result with R13 and R14 from the BAS accounts; R15-R28 are not computed. Said on every preview: the owner is the
one who knows whether they have such adjustments, and every figure after R29 moves with them."""


def _kronor(amount: Number | None) -> int:
  return int(truncate_to_whole_kronor(amount or 0))


def _list_years(years: Sequence[int]) -> str:
  names = [str(year) for year in years]
  return "".join(names) if len(names) <= 1 else f"{', '.join(names[:-1])} och {names[-1]}"


def _mandatory_ateforing(fonder: Sequence[Mapping[str, Any]], fiscal_year: int) -> EfDeclarationItem | None:
  """The återföring that cannot wait, as the one NE R32 figure it is on the form, naming every fund year in it."""
  per_fund = propose_ef_pfond_ateforing(fonder, fiscal_year)
  if not per_fund:
    return None
  years = [item["computation"]["cohort_year"] for item in per_fund]
  amount = _kronor(sum((item["amount"] for item in per_fund), Decimal(0)))
  return {
    "kind": "periodiseringsfond_ateforing",
    "label": f"{'Periodiseringsfond' if len(years) == 1 else 'Periodiseringsfonder'} {_list_years(years)}: återföring",
    "description": "Måste återföras i år, senast det sjätte året efter avsättningen. Fylls i i NE-bilaga R32 och ökar överskottet före "
    + "årets avsättning (R33). Bokförs inte.",
    "amount": amount,
    "ne_ruta": "R32",
    "computation": {"cohorts": [item["computation"] for item in per_fund], "total": amount},
    "warnings": [warning for item in per_fund for warning in item["warnings"]],
  }


def build_ef_declaration_figures(
  booked_surplus: Number,
  *,
  period_start: str,
  period_end: str,
  inputs: Mapping[str, Any] | None = None,
  non_deductible_expenses: Number = 0,
  non_taxable_income: Number = 0,
) -> EfDeclarationFigures:
  """NE-bilaga sida 2 from the booked result, in the form's order: each sum is defined once here and each deduction by its
  calculator, from the sum the form caps it at.

    R29 = R12 (= R11) + R13 - R14 (R15-R28 not computed)
    R30/R31 räntefördelning, R30 at most R29
    R32 återföring of earlier periodiseringsfonder
    R33 = R29 - R30 + R31 + R32; R34 at most 30 % of R33
    R35 = R33 - R34; R36 at most R35 and the 125,94 % room, R37 minskning
    R42 = R35 - R36 + R37 - R38 - R39 + R40 - R41; R43 a schablon of R42

  `inputs` has the keys of NeDeclarationInputsSchema, an absent one not entered. Two of them need saying: kapitalunderlag is the
  räntefördelning's, the previous year's closing balance (IL 33 kap), as on hjälpblankett SKV 2196, the addition of
  sparatFordelningsbelopp included; expansionsfondKapitalunderlag is this year's closing balance (IL 34 kap), a different date,
  so it is never derived from it. pfondExistingFonder are the earlier years' periodiseringsfonder (NE R34 of each year), which
  an enskild firma never books (K1), so the books cannot give them.

  `non_deductible_expenses` and `non_taxable_income` are R13 and R14 as the NE-bilaga's sida 2 gives them."""
  given = inputs or {}
  fiscal_year = int(period_end[:4])
  warnings = [R29_FROM_BOOKED_RESULT]
  items: list[EfDeclarationItem] = []

  r12 = _kronor(booked_surplus)
  r13 = max(0, _kronor(non_deductible_expenses))
  r14 = max(0, _kronor(non_taxable_income))
  r29 = r12 + r13 - r14

  underlag = given.get("kapitalunderlag") or 0
  rantefordelning = calculate_rantefordelning(
    kapitalunderlag=underlag,
    sparat_fordelningsbelopp=given.get("sparatFordelningsbelopp"),
    result_before_rantefordelning=r29,
    period_start=period_start,
    period_end=period_end,
  )
  items += rantefordelning.items
  warnings += rantefordelning.warnings
  r30, r31 = rantefordelning.r30, rantefordelning.r31

  # Funds in or past their sixth year return now, oldest first.
  fonder = given.get("pfondExistingFonder") or []
  ateforing = _mandatory_ateforing(fonder, fiscal_year)
  if ateforing:
    items.append(ateforing)
  r32 = int(ateforing["amount"]) if ateforing else 0

  # R33, the för periodiseringsfond justerade resultatet (IL 30 kap 6 §): before any avdrag för egenavgifter, which comes later
  # on the form (R40-R43) and which 6 § adds back.
  r33 = r29 - r30 + r31 + r32
  pfond = propose_ef_pfond_avsattning(surplus=r33, fiscal_year=fiscal_year, desired_amount=given.get("pfondDesiredAmount"))
  if pfond:
    items.append(pfond)
  r34 = int(pfond["amount"]) if pfond else 0

  r35 = r33 - r34
  expansionsfond_underlag = given.get("expansionsfondKapitalunderlag")
  expansionsfond = calculate_expansionsfond_change(
    kapitalunderlag=expansionsfond_underlag,
    existing_balance=given.get("expansionsfondExistingBalance"),
    desired_change=given.get("expansionsfondDesiredChange"),
    result_before_expansionsfond=r35,
  )
  if expansionsfond.item:
    items.append(expansionsfond.item)
  r36, r37 = expansionsfond.r36, expansionsfond.r37

  r40 = max(0, _kronor(given.get("priorYearSchablonavdrag")))
  r41 = _kronor(given.get("priorYearActualCharged"))
  r42 = r35 - r36 + r37 + r40 - r41
  egenavgifter = calculate_egenavgifter({"surplus_before_egenavgifter": r42, "category": given.get("category")})
  items.append(egenavgifter)

  ovriga_uppgifter: list[EfOvrigUppgift] = []
  kapitalunderlag = _kronor(underlag)
  if rantefordelning.kapitalunderlag_required and kapitalunderlag > 0:
    ovriga_uppgifter.append({"faltkod": "8009", "label": "Kapitalunderlag för räntefördelning (positivt)", "amount": kapitalunderlag})
  if rantefordelning.kapitalunderlag_required and kapitalunderlag < 0:
    ovriga_uppgifter.append({"faltkod": "8010", "label": "Kapitalunderlag för räntefördelning (negativt)", "amount": -kapitalunderlag})
  if rantefordelning.sparat_till_nasta_ar > 0:
    ovriga_uppgifter.append(
      {"faltkod": "8011", "label": "Positivt fördelningsbelopp som sparas till nästa beskattningsår", "amount": rantefordelning.sparat_till_nasta_ar}
    )
  # Footnote 5: given by one who has an expansionsfond left at year-end.
  if expansionsfond.new_balance > 0 and expansionsfond_underlag is not None:
    ovriga_uppgifter.append({"faltkod": "8012", "label": "Kapitalunderlag expansionsfond (positivt)", "amount": max(0, _kronor(expansionsfond_underlag))})

  return {
    "items": items,
    "pfondFonder": classify_ef_pfonder(fonder, fiscal_year),
    "rutor": {
      "R12": r12,
      "R13": r13,
      "R14": r14,
      "R29": r29,
      "R30": r30,
      "R31": r31,
      "R32": r32,
      "R33": r33,
      "R34": r34,
      "R35": r35,
      "R36": r36,
      "R37": r37,
      "R40": r40,
      "R41": r41,
      "R42": r42,
      "R43": int(egenavgifter["amount"]),
    },
    "ovrigaUppgifter": ovriga_uppgifter,
    "warnings": warnings,
  }


async def compute_ef_declaration_preview(
  session: AsyncSession, company_id: UUID, fiscal_period_id: str, inputs: Mapping[str, Any] | None = None
) -> EfDeclarationPreview:
  """The preview the wizard and the MCP tool show. No inputs means "no adjustment", which leaves the egenavgifter line and the
  most a periodiseringsfond may take. `inputs` may carry `entityType` when the caller already resolved the company's form; an
  invalid hint falls back to companies.entity_type."""
  # The NE engine imports api.reports, which imports closing.
  from api.tax.ne_bilaga.engine import generate_ne_declaration

  given = inputs or {}
  # Resolved before any other read, never defaulted: an aktiebolag or an ideell förening has no egenavgifter and no NE-bilaga, so
  # computing the figures at all would hand an agent numbers that mean nothing for it.
  form = await resolve_company_entity_type(session, company_id, given.get("entityType"))
  if files_income_return(form) != "NE":
    raise EfDeclarationNotApplicableError(form)

  period = await repository.fiscal_period(session, company_id, fiscal_period_id)
  if period is None:
    raise RuntimeError("Fiscal period not found")

  # The base is NE R11 (bokfört resultat), the figure the declaration starts from. The operating income statement leaves out every
  # year-end entry, so booked avskrivningar and the kontantmetod cut-off would be missing from the surplus.
  declaration = await generate_ne_declaration(session, company_id, fiscal_period_id)
  booked_surplus = declaration["rutor"]["R11"]

  return {
    "fiscalPeriod": {"id": period.id, "name": period.name, "period_start": period.period_start, "period_end": period.period_end},
    "bookedSurplus": booked_surplus,
    # R13 and R14 as the NE-bilaga files them (the declaration's sida 2), so the preview and the SRU file cannot disagree.
    **build_ef_declaration_figures(
      booked_surplus,
      period_start=period.period_start,
      period_end=period.period_end,
      inputs=given,
      non_deductible_expenses=declaration["sida2"]["R13"],
      non_taxable_income=declaration["sida2"]["R14"],
    ),
  }
