"""Shared setup for the API-key settings route tests.

The TS tests mocked getActiveCompanyId, requireWritePermission and listUserCompaniesForPicker and kept the real
resolveCompanySelection. Here the database is real: the test user is a member of three real companies, the active
company is a recorder in tenancy's place, the write gate is auth's real one, and the two company-picker functions
(tenancy's, PortStubs until it lands) are doubles: the picker answers a programmed list, and the selection double
is a line-for-line copy of company-picker.ts resolveCompanySelection, as the TS tests used the real one.
"""

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.api_keys import service
from api.companies import service as companies_service
from api.companies.service import CompanySelection, PickerCompany
from api.models.user import User
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

ACTIVE = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
THIRD = "33333333-3333-4333-8333-333333333333"
FOREIGN = "99999999-9999-4999-8999-999999999999"

MEMBERSHIPS = [
  PickerCompany(company_id=ACTIVE, name="Aktiva AB", role="owner"),
  PickerCompany(company_id=OTHER, name="Andra AB", role="owner"),
  PickerCompany(company_id=THIRD, name="Tredje AB", role="member"),
]
ONLY_ACTIVE = [PickerCompany(company_id=ACTIVE, name="Test AB", role="owner")]

_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def resolve_company_selection_double(
  submitted: list[object], memberships: list[PickerCompany], active_company_id: str | None, submitted_read_only: list[object] | None = None
) -> CompanySelection | None:
  ticked = {v.lower() for v in submitted if isinstance(v, str) and _UUID.match(v)}
  selected = [c for c in memberships if c.company_id.lower() in ticked]
  if not selected:
    return None
  read_only_ticked = {v.lower() for v in (submitted_read_only or []) if isinstance(v, str) and _UUID.match(v)}
  read_only_ids = [c.company_id for c in selected if c.company_id.lower() in read_only_ticked]
  unrestricted = len(selected) == len(memberships) and not read_only_ids
  selected_ids = [c.company_id for c in selected]
  default = active_company_id if active_company_id and active_company_id in selected_ids else selected_ids[0]
  return CompanySelection(company_ids=None if unrestricted else selected_ids, read_only_company_ids=read_only_ids or None, default_company_id=default)


@dataclass
class Routes:
  active: UUID | None = UUID(ACTIVE)
  memberships: list[PickerCompany] | Exception = field(default_factory=lambda: list(ONLY_ACTIVE))
  picker_calls: list[tuple[UUID, Any]] = field(default_factory=list)
  creates: list[dict[str, Any]] = field(default_factory=list)
  create_result: Any = None  # None: the real port runs; an exception raises; "no id" returns None
  replaces: list[dict[str, Any]] = field(default_factory=list)
  replace_error: Exception | None = None


@pytest_asyncio.fixture
async def routes(session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> Routes:
  state = Routes()
  for company_id, name, role in [(ACTIVE, "Aktiva AB", "owner"), (OTHER, "Andra AB", "owner"), (THIRD, "Tredje AB", "member")]:
    await session.execute(
      text("INSERT INTO companies (id, name, entity_type, created_by) VALUES (:id, :n, 'aktiebolag', :u)"), {"id": company_id, "n": name, "u": user.id}
    )
    await session.execute(text("INSERT INTO company_members (company_id, user_id, role) VALUES (:c, :u, :r)"), {"c": company_id, "u": user.id, "r": role})

  async def get_active_company_id(session: AsyncSession, user_id: UUID, facts: Any = None) -> UUID | None:
    return state.active

  async def list_user_companies_for_picker(session: AsyncSession, user_id: UUID, *, active_company_id: Any = None) -> list[PickerCompany]:
    state.picker_calls.append((user_id, active_company_id))
    if isinstance(state.memberships, Exception):
      raise state.memberships
    return list(state.memberships)

  real_create = service.create_api_key_with_allowlist
  real_replace = service.replace_api_key_allowlist

  async def create(session: AsyncSession, **kwargs: Any) -> Any:
    state.creates.append(kwargs)
    if isinstance(state.create_result, Exception):
      raise state.create_result
    if state.create_result == "no id":
      return None
    return await real_create(session, **kwargs)

  async def replace(session: AsyncSession, **kwargs: Any) -> Any:
    state.replaces.append(kwargs)
    if state.replace_error is not None:
      raise state.replace_error
    return await real_replace(session, **kwargs)

  monkeypatch.setattr(companies_service, "get_active_company_id", get_active_company_id)
  monkeypatch.setattr(companies_service, "list_user_companies_for_picker", list_user_companies_for_picker)
  monkeypatch.setattr(companies_service, "resolve_company_selection", resolve_company_selection_double)
  monkeypatch.setattr(service, "create_api_key_with_allowlist", create)
  monkeypatch.setattr(service, "replace_api_key_allowlist", replace)
  return state


async def insert_key(session: AsyncSession, user_id: UUID, *, company_id: str = ACTIVE, name: str = "k", **cols: Any) -> str:
  key, key_hash, prefix = service.generate_api_key()
  values = {
    "u": user_id,
    "c": company_id,
    "h": key_hash,
    "p": prefix,
    "n": name,
    "client": cols.get("client"),
    "created": datetime.fromisoformat(cols["created_at"].replace("Z", "+00:00")) if cols.get("created_at") else None,
  }
  key_id = (
    await session.execute(
      text("""
        INSERT INTO api_keys (user_id, company_id, key_hash, key_prefix, name, client, created_at)
        VALUES (:u, :c, :h, :p, :n, :client, COALESCE(CAST(:created AS timestamptz), now())) RETURNING id
      """),
      values,
    )
  ).scalar_one()
  return str(key_id)


async def allow(session: AsyncSession, key_id: str, company_id: str, access: str = "write") -> None:
  await session.execute(text("INSERT INTO api_key_companies (api_key_id, company_id, access) VALUES (:k, :c, :a)"), {"k": key_id, "c": company_id, "a": access})


async def allowlist(session: AsyncSession, key_id: str) -> list[tuple[str, str]]:
  rows = await session.execute(text("SELECT company_id, access FROM api_key_companies WHERE api_key_id = :k ORDER BY created_at, company_id"), {"k": key_id})
  return [(str(r.company_id), r.access) for r in rows]
