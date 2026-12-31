"""Whose firm is a sole trader's firm (port of src/lib/company-lookup/own-firm.ts).

An enskild firma's organisationsnummer is the owner's personnummer, so the one proof that such a firm belongs to the signed-in person is
that number being their own, BankID-verified personnummer. A name proves nothing: the register holds many sole traders under the same name,
and offering them by name hands each one's personnummer and register data to whoever typed it (crm#1456). A juridisk person's number
identifies the company, and anyone may look one up."""

from collections.abc import Callable, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt
from api.auth.bankid import hash_personal_number
from api.common.invariants.org_number import is_legal_person_org_number, org_number_key, registration_number_key
from api.companies.entity_type import uses_personnummer_as_org_number
from api.company_lookup.entity_type_map import map_entity_type
from api.models.auth import BankidIdentity


def _is_sole_trader(org_number: str | None, legal_form: str | None) -> bool:
  """A person-shaped number, or the form says so."""
  key = registration_number_key(org_number)
  if key and not is_legal_person_org_number(key):
    return True
  form = map_entity_type(legal_form)
  return form is not None and uses_personnummer_as_org_number(form)


async def own_personal_number_hash(session: AsyncSession, user_id: UUID) -> str | None:
  """The signed-in user's BankID personnummer hash, or None when they have no proven BankID link: none at all, or a signup whose address
  was never confirmed. A read error is None too, so a failure offers fewer firms, never someone else's."""
  c = BankidIdentity.__table__.c
  read = await attempt(session, select(c.personal_number_hash, c.email_verified_at).where(c.user_id == user_id))
  if read.first is None or read.first["email_verified_at"] is None:
    return None
  return read.first["personal_number_hash"]


def is_own_personal_number(org_number: str | None, own_hash: str | None) -> bool:
  """Whether a person-shaped org number (10, 12 or TIC's 16 digits) is the personnummer behind `own_hash` (the hash of the 12-digit form
  BankID returns). Both centuries are tried: the 10-digit key does not carry one."""
  if not own_hash:
    return False
  key = registration_number_key(org_number)
  return bool(key) and own_hash in (hash_personal_number(f"19{key}"), hash_personal_number(f"20{key}"))


def offerable_search_hits[T](rows: Sequence[T], describe: Callable[[T], tuple[str | None, str | None]], own_hash: str | None) -> list[T]:
  """Register search hits a person may be offered: every juridisk person, and a sole trader's firm only when it is their own (own_hash).
  Without a proven BankID link no sole trader is offered by name; the owner types the org number. `describe` gives each row's
  (orgNumber, legalForm)."""

  def offerable(row: T) -> bool:
    org_number, legal_form = describe(row)
    return not _is_sole_trader(org_number, legal_form) or is_own_personal_number(org_number, own_hash)

  return [row for row in rows if offerable(row)]


def own_company_roles[R: Any](roles: Sequence[R], personal_number: str) -> list[R]:
  """The CompanyRoles a BankID identification may keep: every role in a juridisk person, and a sole trader's firm only when its
  registration number is `personal_number` itself. Called where the personnummer is in hand, before anything is stored."""
  own = org_number_key(personal_number)

  def kept(role: R) -> bool:
    number = role.get("companyRegistrationNumber")
    if not _is_sole_trader(number, role.get("legalEntityType")):
      return True
    return bool(own) and registration_number_key(number) == own

  return [role for role in roles if kept(role)]
