"""The people of the registers and their private particulars (src/lib/bolaget/people.ts, corporate.api.04).

check_party_ref and assert_parties_in_company are ported; the rest is stubs for corporate.api.01, which lands before the library."""

from collections.abc import Mapping, Sequence
from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.invariants.org_number import is_valid_org_number
from api.common.port_stub import PortStub
from api.common.zod import js_trim
from api.corporate import repository
from api.corporate.types import PartyKind, RegisterParty
from api.customers.personal_number_shape import looks_like_swedish_personal_number


class PartyRef(TypedDict, total=False):
  """A person or company of the registers: an existing party, or a new one by name."""

  party_id: str | None
  name: str | None
  kind: PartyKind | None
  org_number: str | None


class PartyRefError(Exception):
  def __init__(self, code: Literal["BOLAGET_PARTY_NOT_FOUND", "BOLAGET_PARTY_INVALID", "BOLAGET_PERSONNUMMER_IN_APP_ONLY"], message: str) -> None:
    self.code = code
    super().__init__(message)


def check_party_ref(ref: PartyRef, label: str) -> None:
  """What a reference must hold before anything is written; `label` names it in the refusal (e.g. "aktieägaren")."""
  if ref.get("party_id"):
    return
  name = js_trim(ref.get("name") or "")
  if not name:
    raise PartyRefError("BOLAGET_PARTY_INVALID", f"Ange {label}: en befintlig person eller ett namn.")
  org = js_trim(ref.get("org_number") or "")
  if org and looks_like_swedish_personal_number(org):
    raise PartyRefError("BOLAGET_PERSONNUMMER_IN_APP_ONLY", "Ett personnummer registreras bara i Fortknox, under Aktiebok, aldrig i ett anrop.")
  if org and not is_valid_org_number(org):
    raise PartyRefError("BOLAGET_PARTY_INVALID", f"Organisationsnumret för {name} är inte giltigt.")


async def assert_parties_in_company(session: AsyncSession, company_id: UUID, party_ids: Sequence[str | None]) -> None:
  """Fails when a referenced party id is not this company's."""
  wanted = {party_id for party_id in party_ids if party_id}
  if wanted - await repository.parties_in_company(session, company_id, wanted):
    raise PartyRefError("BOLAGET_PARTY_NOT_FOUND", "Personen eller företaget finns inte i bolagets register.")


async def ensure_register_party(ctx: OperationContext, ref: PartyRef) -> str:
  """ensureRegisterParty: The party's id, created when the reference is a new name. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/people.ts:ensureRegisterParty")


async def load_register_parties(session: AsyncSession, company_id: UUID, party_ids: Sequence[str]) -> dict[str, RegisterParty]:
  """loadRegisterParties: The parties by id, personnummer masked. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/people.ts:loadRegisterParties")


async def load_full_personnummer(session: AsyncSession, company_id: UUID, party_ids: Sequence[str]) -> dict[str, str]:
  """loadFullPersonnummer: The full personnummer (YYYYMMDD-NNNN) by party id, for the tax returns: only for an owner or admin. Stub
  (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/people.ts:loadFullPersonnummer")


async def load_full_identity(session: AsyncSession, company_id: UUID, party_ids: Sequence[str]) -> dict[str, str]:
  """loadFullIdentity: Full personnummer (or foreign id) by party id: only for an owner or admin. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/people.ts:loadFullIdentity")


async def rename_register_party(ctx: OperationContext, party_id: str, input_: Mapping[str, Any], *, dry_run: bool = False) -> OperationOutcome:
  """renameRegisterParty: input_ {name, org_number}, only the keys sent. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/people.ts:renameRegisterParty")


async def save_person_private(session: AsyncSession, company_id: UUID, party_id: str, input_: Mapping[str, Any]) -> OperationOutcome:
  """savePersonPrivate: data {party_id, personnummer_masked}. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/people.ts:savePersonPrivate")
