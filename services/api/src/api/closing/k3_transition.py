"""The transition to K3 (BFNAR 2012:1 kap. 35) as a service (src/lib/bokslut/k3-transition/transition-service.ts, with
the relief rules of transition.ts).

Stub (PLAN 4.10) for the k3-transition routes of bookkeeping.api.13: the closing module ports the files. The body schemas
and the relief rule codes are owner-value stubs (RULINGS ruling 1), pinned to the TS by
tests/parity/bookkeeping/test_parity_bookkeeping_api13.py; every function raises PortStub. A refusal is raised as
K3TransitionBlockedError or K3TransitionInvalidError (api.bookkeeping.service).
"""

from typing import Annotated, Any
from uuid import UUID

from pydantic import ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from api.closing.deferred_tax import ManualDifferenceSchema
from api.common.api_schemas._shared import one_of
from api.common.invariants.zod import AccountNumberSchema
from api.common.port_stub import PortStub
from api.common.zod import OMIT, ZBool, ZMoney, ZodModel, ZString, gte, lte, max_len, min_len, trim, uuid

# The relief rules of 35.21-35.29 and 35.34 a company may apply (35.27, deferred tax, is its own choice).
K3_RELIEF_RULE_CODES: tuple[str, ...] = ("35.21", "35.22", "35.23", "35.24", "35.25", "35.26", "35.28", "35.29", "35.34")

type _ReliefRule = Annotated[
  str, one_of(K3_RELIEF_RULE_CODES, 'Invalid option: expected one of "' + '"|"'.join(K3_RELIEF_RULE_CODES) + '"', "invalid_value")
]


class StartK3TransitionSchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  fiscal_period_id: Annotated[ZString, uuid()]


class UpdateK3TransitionSchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  deferred_tax_relief: ZBool = OMIT
  relief_rules: Annotated[list[_ReliefRule], max_len(len(K3_RELIEF_RULE_CODES))] = OMIT
  changed_principles: Annotated[ZString, max_len(4000)] = OMIT


class TransitionAdjustmentSchema(ZodModel):
  """An adjustment of the opening balance: a balance sheet account, + debit / - credit."""

  model_config = ConfigDict(extra="forbid")

  account_number: AccountNumberSchema
  amount: Annotated[ZMoney, gte(-1_000_000_000_000), lte(1_000_000_000_000)]
  description: Annotated[ZString, trim(), min_len(1), max_len(200)]


class LossCarryforwardSchema(ZodModel):
  """A tax loss carried into the first K3 year, recognised only with the 29.29 judgement."""

  model_config = ConfigDict(extra="forbid")

  deficit: Annotated[ZMoney, gte(0), lte(1_000_000_000_000)]
  reason: Annotated[ZString, trim(), min_len(1), max_len(2000)]


class K3TransitionPostingSchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  adjustments: Annotated[list[TransitionAdjustmentSchema], max_len(50)] = []
  loss_carryforward: LossCarryforwardSchema | None = None
  manual_items: Annotated[list[ManualDifferenceSchema], max_len(100)] = []


def k3_transition_posting_input(body: K3TransitionPostingSchema) -> dict[str, Any]:
  """The parsed K3TransitionPostingSchema with every key, loss_carryforward's null default included."""
  from api.common.zod import zod_output

  return {"loss_carryforward": None, **zod_output(body)}


async def get_k3_transition(session: AsyncSession, company_id: UUID) -> dict[str, Any]:
  """getK3Transition: the transition ({transition: None, ...} when not started) and the assets the 35.18 split concerns."""
  raise PortStub("src/lib/bokslut/k3-transition/transition-service.ts:getK3Transition")


async def k3_transition_year(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> Any:
  raise PortStub("src/lib/bokslut/k3-transition/transition-service.ts:k3TransitionYear")


async def start_k3_transition(session: AsyncSession, company_id: UUID, user_id: UUID, input_: dict[str, Any]) -> dict[str, Any]:
  raise PortStub("src/lib/bokslut/k3-transition/transition-service.ts:startK3Transition")


async def update_k3_transition(session: AsyncSession, company_id: UUID, input_: dict[str, Any]) -> dict[str, Any]:
  raise PortStub("src/lib/bokslut/k3-transition/transition-service.ts:updateK3Transition")


async def delete_k3_transition(session: AsyncSession, company_id: UUID) -> None:
  raise PortStub("src/lib/bokslut/k3-transition/transition-service.ts:deleteK3Transition")


async def preview_k3_transition(session: AsyncSession, company_id: UUID, input_: dict[str, Any]) -> dict[str, Any]:
  raise PortStub("src/lib/bokslut/k3-transition/transition-service.ts:previewK3Transition")


async def commit_k3_transition_posting(session: AsyncSession, company_id: UUID, user_id: UUID, input_: dict[str, Any]) -> dict[str, Any]:
  raise PortStub("src/lib/bokslut/k3-transition/transition-service.ts:commitK3TransitionPosting")
