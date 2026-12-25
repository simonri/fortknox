"""The people a mail about a company's attest can reach: port of src/lib/supplier-invoices/attest-audience.ts (ported
early by purchasing.delta.02).

The company's members who keep the books (with their roles), its byrå team, and the names and addresses of those people
and of the registrants and attesters a mail names. Who hears about an invoice is attest_decision_notify's rule.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.invoicer_role import is_bookkeeping_writer_role
from api.supplier_invoices.attest_policy_read import read_rows


@dataclass(frozen=True, slots=True)
class AttestPersonContact:
  email: str | None
  name: str | None


@dataclass(frozen=True, slots=True)
class AttestAudience:
  """`writers` are the members who keep the books, by user id with their role; `byra_team` the byrå team's members
  (empty without a byrå); `reachable` the user ids with an address."""

  company_name: str
  writers: Mapping[str, str]
  byra_team: frozenset[str]
  people: Mapping[str, AttestPersonContact]
  reachable: frozenset[str]


async def load_attest_audience(session: AsyncSession, company_id: UUID | str, user_ids: Sequence[str]) -> AttestAudience:
  params = {"c": str(company_id)}
  company = await read_rows(session, "SELECT name FROM companies WHERE id = CAST(:c AS uuid)", params)
  members = await read_rows(session, "SELECT user_id, role FROM company_members WHERE company_id = CAST(:c AS uuid)", params)
  writers = {str(row["user_id"]): row["role"] for row in members if is_bookkeeping_writer_role(row["role"])}
  team = await read_rows(
    session,
    """SELECT tm.user_id FROM companies c JOIN teams t ON t.id = c.team_id AND t.kind = 'byra' JOIN team_members tm ON tm.team_id = t.id
        WHERE c.id = CAST(:c AS uuid)""",
    params,
  )
  ids = [i for i in dict.fromkeys([*user_ids, *writers]) if i]
  profiles = await read_rows(session, "SELECT id, email, full_name FROM profiles WHERE id = ANY(CAST(:ids AS uuid[]))", {"ids": ids})
  people = {str(row["id"]): AttestPersonContact(email=(row["email"] or "").strip() or None, name=(row["full_name"] or "").strip() or None) for row in profiles}
  return AttestAudience(
    company_name=((company[0]["name"] if company else None) or "").strip() or "Företaget",
    writers=writers,
    byra_team=frozenset(str(row["user_id"]) for row in team),
    people=people,
    reachable=frozenset(user_id for user_id, person in people.items() if person.email),
  )


def contact_name(people: Mapping[str, AttestPersonContact], user_id: str) -> str | None:
  """A person's name for a mail line, else their address, else None."""
  person = people.get(user_id)
  return (person.name or person.email) if person is not None else None
