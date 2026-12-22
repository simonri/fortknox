"""Workspace services. Stubs for the parts other modules need before workspace is ported (PLAN 4.10)."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

# src/lib/legal/data-choices.ts (workspace.api.02): the company's data choices (Inställningar, Datadelning och AI),
# needed by GET/PATCH /settings/data-sharing (tenancy.api.05). Value stubs (RULINGS 1, pinned by
# tests/tenancy/test_owner_value_stubs.py).
type DataChoice = Literal["ai", "pooling", "contribution"]
DATA_CHOICES: tuple[DataChoice, ...] = ("ai", "pooling", "contribution")
DATA_CHOICE_CONFIG_KEYS: dict[DataChoice, str] = {"ai": "ai", "pooling": "data:pooling", "contribution": "data:contribution"}


@dataclass(frozen=True, slots=True)
class SetDataChoiceResult:
  """data-choices-store.ts SetDataChoiceResult: ok with unchanged/enabled, or a refusal code
  (DATA_CHOICE_ADMIN_REQUIRED, DATA_CHOICE_UNKNOWN)."""

  ok: bool
  unchanged: bool = False
  enabled: bool | None = None
  code: str | None = None


async def read_company_data_choices(session: Any, company_id: Any) -> dict[str, bool]:
  """data-choices-store.ts readCompanyDataChoices: the three choices, defaults filled in; raises on a failed read."""
  raise PortStub("src/lib/legal/data-choices-store.ts:readCompanyDataChoices")


async def set_company_data_choice(
  session: Any,
  *,
  company_id: Any,
  choice: DataChoice,
  enabled: bool,
  decided_by: Any,
  actor_type: str | None = None,
  actor_label: str | None = None,
) -> SetDataChoiceResult:
  """data-choices-store.ts setCompanyDataChoice: the one write, through set_company_data_choice."""
  raise PortStub("src/lib/legal/data-choices-store.ts:setCompanyDataChoice")


async def is_ai_switched_off(session: AsyncSession, company_id: str, now: float | None = None) -> bool:
  """Whether the company switched AI off (company_capability_config, the data-choices AI key), cached per company."""
  raise PortStub("src/lib/legal/data-choices-store.ts:isAiSwitchedOff")


async def companies_with_pooling_off(session: AsyncSession, company_ids: Sequence[str]) -> set[str]:
  """Of `company_ids`, the ones whose data must not join what is shared across companies: the ones that opted out of
  pooling and every sandbox company. Raises on a failed read, so a caller that shares can refuse to."""
  raise PortStub("src/lib/legal/data-choices-store.ts:companiesWithPoolingOff")


async def is_pooling_on(session: AsyncSession, company_id: str) -> bool:
  """Whether one company's patterns may join the shared ones. False on a failed read."""
  raise PortStub("src/lib/legal/data-choices-store.ts:isPoolingOn")
