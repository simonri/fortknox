"""What an enskild firma's owner enters for the NE-bilaga's sida 2, kept per räkenskapsår in ne_declaration_inputs
(src/lib/bokslut/enskild-firma/declaration-inputs.ts, closing.api.12), and the year's preview computed from it
(ef-declaration-preview.ts).

Stub (PLAN 4.10) for platform.tests.09 (tests/pg/ne-declaration-inputs) and the ef-declaration routes of
bookkeeping.api.13: closing.api.12 ports the module. The insert and update policies' `updated_by = auth.uid()` (a write
in the caller's own name only) has no RLS to live in, so it is this door's: a `user_id` other than the session's acting
user is refused. The inputs schema and the refusal are owner-value stubs (RULINGS ruling 1), pinned to the TS by
tests/parity/bookkeeping/test_parity_bookkeeping_api13.py.
"""

from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.common.zod import OMIT, ZInt, ZMoney, ZodModel, gt, gte, lte, max_len, refine


class NePeriodiseringsfondSchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  cohort_year: Annotated[ZInt, gte(2000), lte(2100)]
  balance: Annotated[ZMoney, gt(0)]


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
    refine(lambda fonder: len({fond.cohort_year for fond in fonder}) == len(fonder), "Ett år kan bara ha en periodiseringsfond"),
  ] = OMIT
  expansionsfondExistingBalance: Annotated[ZMoney, gte(0)] = OMIT
  expansionsfondDesiredChange: ZMoney = OMIT


class EfDeclarationNotApplicableError(Exception):
  """Egenavgifter, räntefördelning and the EF periodiseringsfond exist only for a form that files NE-bilagan."""

  code = "EF_DECLARATION_WRONG_LEGAL_FORM"

  def __init__(self, entity_type: str) -> None:
    super().__init__(f"EF declaration preview is only for a form that files NE-bilagan (enskild firma); this company is {entity_type}")
    self.entity_type = entity_type


async def compute_ef_declaration_preview(session: AsyncSession, company_id: UUID, fiscal_period_id: str, inputs: dict[str, Any]) -> dict[str, Any]:
  """ef-declaration-preview.ts computeEfDeclarationPreview: the NE-bilaga figures (EfDeclarationFigures and the surplus
  they stand on) for the inputs given; EfDeclarationNotApplicableError for another legal form."""
  raise PortStub("src/lib/bokslut/enskild-firma/ef-declaration-preview.ts:computeEfDeclarationPreview")


async def load_ne_declaration_inputs(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> dict[str, Any]:
  """declaration-inputs.ts loadNeDeclarationInputs: `{inputs, source: 'saved' | 'carried' | 'none', carriedFrom?}`."""
  raise PortStub("src/lib/bokslut/enskild-firma/declaration-inputs.ts:loadNeDeclarationInputs")


async def save_ne_declaration_inputs(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID, user_id: UUID, inputs: dict[str, Any]) -> dict[str, Any]:
  """declaration-inputs.ts saveNeDeclarationInputs: replace the räkenskapsår's inputs, in the caller's name;
  `{inputs, source: 'saved'}`."""
  raise PortStub("src/lib/bokslut/enskild-firma/declaration-inputs.ts:saveNeDeclarationInputs")
