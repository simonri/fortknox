"""What an enskild firma's owner enters for the NE-bilaga's sida 2, kept per räkenskapsår in ne_declaration_inputs
(src/lib/bokslut/enskild-firma/declaration-inputs.ts): the year-end preview's input without the legal-form hint. Every figure is
optional: an empty one means not entered, which the preview reports."""

from collections.abc import Mapping
from decimal import Decimal
from typing import Annotated, Any, Literal, NotRequired, TypedDict
from uuid import UUID

from pydantic import ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from api.closing import repository
from api.closing.enskild_firma.declaration_preview import EfDeclarationNotApplicableError, EfDeclarationPreview, compute_ef_declaration_preview
from api.closing.own_name import require_own_name
from api.common.zod import OMIT, ZInt, ZMoney, ZodModel, gt, gte, lte, max_len, refine, safe_parse, zod_output
from api.companies.entity_type import files_income_return, resolve_company_entity_type

__all__ = [
  "EfDeclarationNotApplicableError",
  "LoadedNeDeclarationInputs",
  "NeDeclarationInputsSchema",
  "NePeriodiseringsfondSchema",
  "carried_inputs",
  "compute_ef_declaration_preview",
  "load_ne_declaration_inputs",
  "save_ne_declaration_inputs",
]


class NePeriodiseringsfondSchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  cohort_year: Annotated[ZInt, gte(2000), lte(2100)]
  balance: Annotated[ZMoney, gt(0)]


def _one_fund_per_year(fonder: list[Any]) -> bool:
  """Runs on the raw rows too, once a row's own range check failed (Zod's refine does); a row of the wrong shape aborts
  the array in Zod, as a list over its max does, so both pass here."""
  if len(fonder) > 10:
    return True
  if not all(isinstance(f, NePeriodiseringsfondSchema) for f in fonder):
    if not all(isinstance(f, dict) and set(f) == {"cohort_year", "balance"} and all(type(v) in (int, float) for v in f.values()) for f in fonder):
      return True
    return len({f["cohort_year"] for f in fonder}) == len(fonder)
  return len({f.cohort_year for f in fonder}) == len(fonder)


class NeDeclarationInputsSchema(ZodModel):
  """The year-end preview's input. An absent figure is not entered, never 0."""

  model_config = ConfigDict(extra="forbid")

  category: Literal["full", "pensioner", "passive"] = OMIT
  kapitalunderlag: ZMoney = OMIT
  sparatFordelningsbelopp: Annotated[ZMoney, gte(0)] = OMIT
  expansionsfondKapitalunderlag: ZMoney = OMIT
  priorYearSchablonavdrag: Annotated[ZMoney, gte(0)] = OMIT
  priorYearActualCharged: Annotated[ZMoney, gte(0)] = OMIT
  pfondDesiredAmount: Annotated[ZMoney, gte(0)] = OMIT
  pfondExistingFonder: Annotated[
    list[NePeriodiseringsfondSchema],
    max_len(10, "Högst 10 periodiseringsfonder"),
    refine(_one_fund_per_year, "Ett år kan bara ha en periodiseringsfond"),
  ] = OMIT
  expansionsfondExistingBalance: Annotated[ZMoney, gte(0)] = OMIT
  expansionsfondDesiredChange: ZMoney = OMIT


class CarriedFrom(TypedDict):
  fiscalPeriodId: str
  name: str


class LoadedNeDeclarationInputs(TypedDict):
  inputs: dict[str, Any]
  # saved: this year's own row. carried: nothing saved yet, so the figures last year's declaration hands on (R40 from last
  # year's R43, the funds that stay, the expansionsfond, the sparat fördelningsbelopp) are proposed. none: neither.
  source: Literal["saved", "carried", "none"]
  # The räkenskapsår the carried figures come from.
  carriedFrom: NotRequired[CarriedFrom]


async def _assert_files_ne(session: AsyncSession, company_id: UUID) -> None:
  form = await resolve_company_entity_type(session, company_id)
  if files_income_return(form) != "NE":
    raise EfDeclarationNotApplicableError(form)


async def _saved_inputs(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> dict[str, Any] | None:
  """The year's own row. A stored value that no longer fits the schema is treated as not entered rather than trusted: the owner
  sees empty fields and enters them again."""
  stored = await repository.ne_declaration_inputs(session, company_id, fiscal_period_id)
  if stored is None:
    return None
  parsed = safe_parse(NeDeclarationInputsSchema, stored)
  return zod_output(parsed.data) if parsed.success else {}


def carried_inputs(previous: Mapping[str, Any], preview: EfDeclarationPreview, previous_closing_year: int) -> dict[str, Any]:
  """The figures last year's NE-bilaga hands on to this year's, computed from last year's saved inputs by the same preview the
  year-end step shows:

  - R40 (last year's schablonavdrag) is last year's R43;
  - the periodiseringsfonder that stay are last year's funds not återförda (status optional) plus last year's avsättning (R34)
    as that year's fund;
  - the expansionsfond is last year's balance plus R36 less R37;
  - the sparat fördelningsbelopp is last year's Övriga uppgifter 8011;
  - the egenavgift category stays.

  R41 (egenavgifter charged on the slutskattebesked) and both kapitalunderlag are this year's own figures and are never
  carried."""
  rutor = preview["rutor"]
  staying = [{"cohort_year": fond["cohort_year"], "balance": fond["balance"]} for fond in preview["pfondFonder"] if fond["status"] == "optional"]
  if rutor["R34"] > 0 and all(fond["cohort_year"] != previous_closing_year for fond in staying):
    staying.append({"cohort_year": previous_closing_year, "balance": Decimal(rutor["R34"])})
  expansionsfond = previous.get("expansionsfondExistingBalance", 0) + rutor["R36"] - rutor["R37"]
  sparat = next((row["amount"] for row in preview["ovrigaUppgifter"] if row["faltkod"] == "8011"), 0)

  carried: dict[str, Any] = {}
  if previous.get("category"):
    carried["category"] = previous["category"]
  if rutor["R43"] > 0:
    carried["priorYearSchablonavdrag"] = rutor["R43"]
  if staying:
    carried["pfondExistingFonder"] = staying[:10]
  if expansionsfond > 0:
    carried["expansionsfondExistingBalance"] = expansionsfond
  if sparat > 0:
    carried["sparatFordelningsbelopp"] = sparat
  return carried


async def load_ne_declaration_inputs(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID | str) -> LoadedNeDeclarationInputs:
  """This year's saved inputs, or what last year's saved inputs hand on, or none."""
  await _assert_files_ne(session, company_id)
  period_id = UUID(str(fiscal_period_id))
  saved = await _saved_inputs(session, company_id, period_id)
  # An empty row is a saved one: the owner cleared the fields.
  if saved is not None:
    return {"inputs": saved, "source": "saved"}

  period = await repository.fiscal_period(session, company_id, period_id)
  if period is None:
    raise RuntimeError("Fiscal period not found")
  prior = await repository.period_ending_before(session, company_id, period.period_start)
  if prior is None:
    return {"inputs": {}, "source": "none"}
  previous = await _saved_inputs(session, company_id, UUID(prior.id))
  if previous is None:
    return {"inputs": {}, "source": "none"}

  preview = await compute_ef_declaration_preview(session, company_id, prior.id, {**previous, "entityType": "enskild_firma"})
  return {
    "inputs": carried_inputs(previous, preview, int(prior.period_end[:4])),
    "source": "carried",
    "carriedFrom": {"fiscalPeriodId": prior.id, "name": prior.name},
  }


async def save_ne_declaration_inputs(
  session: AsyncSession, company_id: UUID, fiscal_period_id: UUID | str, user_id: UUID, inputs: Mapping[str, Any]
) -> LoadedNeDeclarationInputs:
  """Replace the räkenskapsår's inputs, in the caller's name."""
  await _assert_files_ne(session, company_id)
  require_own_name(session, user_id, "ne_declaration_inputs")
  values = {"company_id": company_id, "fiscal_period_id": UUID(str(fiscal_period_id)), "inputs": dict(inputs), "updated_by": user_id}
  return {"inputs": await repository.upsert_ne_declaration_inputs(session, values), "source": "saved"}
