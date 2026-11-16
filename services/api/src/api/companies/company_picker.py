"""The company picker shown wherever a user narrows what a key or a consent may reach: the OAuth consent page and the
API-key settings (port of src/lib/company/company-picker.ts)."""

from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.invariants.uuid import is_uuid
from api.companies.context import get_user_companies


@dataclass(frozen=True, slots=True)
class PickerCompany:
  company_id: str
  # Display name: company_settings.company_name, falling back to companies.name.
  name: str
  # The caller's role in that company (company_members.role).
  role: str


async def list_user_companies_for_picker(session: AsyncSession, user_id: UUID | str, *, active_company_id: str | None = None) -> list[PickerCompany]:
  """Every non-archived company the user belongs to, with the display name the rest of the app shows, in membership
  order with the active company (when given and present) moved first. Errors propagate: callers validate a submitted
  selection against this list and must fail closed."""
  memberships = await get_user_companies(session, user_id)
  accessible: list[PickerCompany] = []
  for membership in memberships:
    company = membership["companies"]
    if not company or company["archived_at"] is not None:
      continue
    accessible.append(PickerCompany(company_id=str(company["id"]), name=company["name"], role=membership["role"] or ""))
  if not accessible:
    return []

  rows = (
    await session.execute(
      text("SELECT company_id::text AS company_id, company_name FROM company_settings WHERE company_id = ANY(CAST(:ids AS uuid[])) ORDER BY company_id"),
      {"ids": [c.company_id for c in accessible]},
    )
  ).all()
  display_names = {row.company_id: row.company_name for row in rows if row.company_name}
  named = [PickerCompany(company_id=c.company_id, name=display_names.get(c.company_id, c.name), role=c.role) for c in accessible]

  if not active_company_id:
    return named
  active_index = next((i for i, c in enumerate(named) if c.company_id == active_company_id), -1)
  if active_index <= 0:
    return named
  active = named.pop(active_index)
  return [active, *named]


@dataclass(frozen=True, slots=True)
class CompanySelection:
  # None when the user kept every company at full access: the key stays unrestricted and follows future memberships.
  company_ids: list[str] | None
  # Selected companies where the key may only read, in picker order; None when there are none.
  read_only_company_ids: list[str] | None
  # The active company when selected, else the first selected company in picker order.
  default_company_id: str


def _uuid_set(values: list[Any]) -> set[str]:
  return {value.lower() for value in values if is_uuid(value)}


def resolve_company_selection(
  submitted: list[Any], memberships: list[PickerCompany], active_company_id: str | None, submitted_read_only: list[Any] | None = None
) -> CompanySelection | None:
  """A validated selection from what a form or JSON body submitted: ids that are not UUID-shaped or not among the
  user's live memberships are dropped, duplicates collapse, and the result follows the picker order. None when
  nothing valid remains (the caller answers 400)."""
  ticked = _uuid_set(submitted)
  selected = [c for c in memberships if c.company_id.lower() in ticked]
  if not selected:
    return None
  read_only_ticked = _uuid_set(submitted_read_only or [])
  read_only_ids = [c.company_id for c in selected if c.company_id.lower() in read_only_ticked]
  unrestricted = len(selected) == len(memberships) and not read_only_ids
  selected_ids = [c.company_id for c in selected]
  default_company_id = active_company_id if active_company_id and active_company_id in selected_ids else selected_ids[0]
  return CompanySelection(
    company_ids=None if unrestricted else selected_ids,
    read_only_company_ids=read_only_ids or None,
    default_company_id=default_company_id,
  )


type CompanyAccessChoice = Literal["write", "read", "none"]

_ACCESS_RANK: dict[str, int] = {"none": 0, "read": 1, "write": 2}


def parse_company_access_choices(values: list[Any]) -> tuple[list[str], list[str]]:
  """The consent page's per-company access fields (`<company id>:<write|read|none>`) as (company_ids,
  read_only_company_ids); anything else is dropped, and a duplicated company keeps its most restrictive choice."""
  choices: dict[str, str] = {}
  for value in values:
    if not isinstance(value, str):
      continue
    separator = value.rfind(":")
    if separator <= 0:
      continue
    company_id = value[:separator].lower()
    choice = value[separator + 1 :]
    if not is_uuid(company_id) or choice not in _ACCESS_RANK:
      continue
    previous = choices.get(company_id)
    if previous is None or _ACCESS_RANK[choice] < _ACCESS_RANK[previous]:
      choices[company_id] = choice
  company_ids = [company_id for company_id, choice in choices.items() if choice != "none"]
  read_only = [company_id for company_id, choice in choices.items() if choice == "read"]
  return company_ids, read_only
