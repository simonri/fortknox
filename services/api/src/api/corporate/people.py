"""The people of the registers and their private particulars (src/lib/bolaget/people.ts, corporate.api.04).

Stubs for the routes of corporate.api.01, which land before the library."""

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.port_stub import PortStub
from api.corporate.types import RegisterParty


async def load_register_parties(session: AsyncSession, company_id: UUID, party_ids: Sequence[str]) -> dict[str, RegisterParty]:
  """loadRegisterParties: The parties by id, personnummer masked. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/people.ts:loadRegisterParties")


async def load_full_identity(session: AsyncSession, company_id: UUID, party_ids: Sequence[str]) -> dict[str, str]:
  """loadFullIdentity: Full personnummer (or foreign id) by party id: only for an owner or admin. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/people.ts:loadFullIdentity")


async def rename_register_party(ctx: OperationContext, party_id: str, input_: Mapping[str, Any], *, dry_run: bool = False) -> OperationOutcome:
  """renameRegisterParty: input_ {name, org_number}, only the keys sent. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/people.ts:renameRegisterParty")


async def save_person_private(session: AsyncSession, company_id: UUID, party_id: str, input_: Mapping[str, Any]) -> OperationOutcome:
  """savePersonPrivate: data {party_id, personnummer_masked}. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/people.ts:savePersonPrivate")
