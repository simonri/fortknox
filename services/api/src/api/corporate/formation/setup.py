"""The one approval after registration: turn a formation into a Fortknox company, set up as the formation's answers say
(src/lib/formation/setup.ts). `check_setup_input` is ported ahead by corporate.api.01 (store.test.ts covers it);
`run_formation_setup` is corporate.api.06's: it needs the register, roles, people, capital and document services."""

from collections.abc import Mapping
from datetime import UTC
from typing import Any, NotRequired, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import add_days_iso
from api.common.invariants.iso_date import is_sane_date_string
from api.common.port_stub import PortStub
from api.common.zod import js_trim
from api.corporate.formation.rules import is_valid_org_number
from api.logging import Logger
from api.models.corporate import CompanyFormation


class SetupInput(TypedDict):
  orgNumber: str
  # The registered name, as Bolagsverket registered it (one of the proposals, usually the first).
  companyName: str
  # ISO date Bolagsverket registered the company.
  registrationDate: str
  # The founders confirm the beneficial owners match what they reported.
  beneficialOwnersConfirmed: bool
  # The company lookup's answer (CompanyLookupResult), when there was one.
  lookup: NotRequired[Mapping[str, Any] | None]


class SetupResult(TypedDict):
  companyId: str
  state: dict[str, Any]


def check_setup_input(input_: SetupInput, formation: CompanyFormation, today: str) -> str | None:
  """The registered company the founders confirm, checked before anything is written: None, or the refusal's code."""
  mismatch = "FORMATION_ORG_NUMBER_MISMATCH"
  if not is_valid_org_number(input_["orgNumber"]):
    return mismatch
  # When the register answered, it must be an aktiebolag that is not ceased.
  lookup = input_.get("lookup") or {}
  form = (lookup.get("legalEntityType") or "").lower()
  if form and form != "ab" and not form.startswith("aktiebolag"):
    return mismatch
  if lookup.get("isCeased"):
    return mismatch
  registered = input_["registrationDate"]
  if not is_sane_date_string(registered) or registered > today:
    return mismatch
  # Registered after the formation was started (a day's slack for time zones).
  if registered < add_days_iso(formation.created_at.astimezone(UTC).date().isoformat(), -1):
    return mismatch
  return None if js_trim(input_["companyName"]) else mismatch


async def run_formation_setup(session: AsyncSession, *, user_id: UUID, formation_id: str, input_: SetupInput, log: Logger, today: str) -> SetupResult:
  """runFormationSetup: creates the company and sets it up, each step recorded in setup_state so a retry continues where
  it stopped. Stub (PLAN 4.10), needed by corporate.api.01."""
  raise PortStub("src/lib/formation/setup.ts:runFormationSetup")
