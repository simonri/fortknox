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

from api.closing.enskild_firma.declaration_preview import EfDeclarationNotApplicableError, compute_ef_declaration_preview
from api.common.port_stub import PortStub
from api.common.zod import OMIT, ZInt, ZMoney, ZodModel, gt, gte, lte, max_len, refine

__all__ = [
  "EfDeclarationNotApplicableError",
  "NeDeclarationInputsSchema",
  "NePeriodiseringsfondSchema",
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


async def load_ne_declaration_inputs(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> dict[str, Any]:
  """declaration-inputs.ts loadNeDeclarationInputs: `{inputs, source: 'saved' | 'carried' | 'none', carriedFrom?}`."""
  raise PortStub("src/lib/bokslut/enskild-firma/declaration-inputs.ts:loadNeDeclarationInputs")


async def save_ne_declaration_inputs(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID, user_id: UUID, inputs: dict[str, Any]) -> dict[str, Any]:
  """declaration-inputs.ts saveNeDeclarationInputs: replace the räkenskapsår's inputs, in the caller's name;
  `{inputs, source: 'saved'}`."""
  raise PortStub("src/lib/bokslut/enskild-firma/declaration-inputs.ts:saveNeDeclarationInputs")
