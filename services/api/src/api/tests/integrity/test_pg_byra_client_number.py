"""Port of tests/pg/byra-client-number.pg.test.ts (20261020083700_companies_byra_client_number and
20261020083701_companies_byra_client_number_validate).

companies gains byra_client_number: the byrå's own customer number for a client, NULL when unset, trimmed, 1 to 40
characters, one line. It belongs to the company's current team: moving the company to another team clears a
carried-over number (companies_byra_client_number_follows_team, kept SQL).

- run: the column shape, the CHECK, and the team-move trigger, as SQL.
- run (tenancy gate): from a user session the companies_update policy decided who writes it. Fortknox has no RLS
  (PLAN 4.1 step 4); the only user-session writer is PUT /clients/{company_id}/client-number (api.teams.endpoints),
  which carries the policy's condition (the byrå's owners and admins, company admins through team sync). So the
  admin and the plain byrå member each call the route, and the member's read is the route's membership read.
"""

from uuid import UUID, uuid4

import httpx
import pytest
from api.companies.permissions import is_company_member
from api.models.user import User
from api.tests.fixtures.pg import insert_company_member, insert_user, refused, scalar
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_team(session: AsyncSession, created_by: UUID, kind: str = "byra") -> UUID:
  return await scalar(session, "INSERT INTO teams (name, created_by, kind) VALUES ('Byrå', :u, :k) RETURNING id", u=created_by, k=kind)


async def insert_team_member(session: AsyncSession, team_id: UUID, user_id: UUID, role: str) -> None:
  # team_member_sync_insert copies the membership into every company on the team: owner/admin become company admins,
  # member a company member.
  await session.execute(text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, :r)"), {"t": team_id, "u": user_id, "r": role})


async def seed_client(session: AsyncSession) -> tuple[UUID, UUID]:
  """A client company on a byrå team, with the client's own owner: (company_id, team_id)."""
  team_id = await insert_team(session, await insert_user(session))
  client_owner = await insert_user(session)
  company_id = uuid4()
  await session.execute(
    text("INSERT INTO companies (id, name, entity_type, created_by, team_id) VALUES (:id, 'Klient AB', 'aktiebolag', :u, :t)"),
    {"id": company_id, "u": client_owner, "t": team_id},
  )
  await insert_company_member(session, company_id, client_owner, "owner")
  return company_id, team_id


async def number_of(session: AsyncSession, company_id: UUID) -> str | None:
  return await scalar(session, "SELECT byra_client_number FROM companies WHERE id = :c", c=company_id)


async def set_number(session: AsyncSession, company_id: UUID, value: str | None) -> None:
  await session.execute(text("UPDATE companies SET byra_client_number = :v WHERE id = :c"), {"c": company_id, "v": value})


class TestByraClientNumber:
  async def test_is_a_nullable_text_column_with_no_default_null_for_a_company_written_without_it(self, session: AsyncSession) -> None:
    rows = (
      await session.execute(
        text("""
          SELECT data_type, is_nullable, column_default FROM information_schema.columns
           WHERE table_schema = 'public' AND table_name = 'companies' AND column_name = 'byra_client_number'
        """)
      )
    ).all()
    assert [tuple(r) for r in rows] == [("text", "YES", None)]
    company_id, _ = await seed_client(session)
    assert await number_of(session, company_id) is None

  async def test_validates_its_check(self, session: AsyncSession) -> None:
    validated = await scalar(
      session,
      "SELECT convalidated FROM pg_constraint WHERE conrelid = 'public.companies'::regclass AND conname = 'companies_byra_client_number_check'",
    )
    assert validated is True

  async def test_accepts_a_trimmed_one_line_number_of_1_to_40_characters_and_refuses_the_rest(self, session: AsyncSession) -> None:
    company_id, _ = await seed_client(session)
    for value in ["1042", "K-0193", "Kund 7", "x" * 40]:
      await set_number(session, company_id, value)
      assert await number_of(session, company_id) == value
    for value in ["", " 1042", "1042 ", "x" * 41, "a\nb", "a\tb"]:
      async with refused(session, "companies_byra_client_number_check"):
        await set_number(session, company_id, value)
    await set_number(session, company_id, None)
    assert await number_of(session, company_id) is None

  async def test_keeps_the_number_while_the_company_stays_on_its_team(self, session: AsyncSession) -> None:
    company_id, _ = await seed_client(session)
    await set_number(session, company_id, "1042")
    await session.execute(text("UPDATE companies SET name = 'Klient AB (nytt namn)' WHERE id = :c"), {"c": company_id})
    assert await number_of(session, company_id) == "1042"

  async def test_clears_a_carried_over_number_when_the_company_changes_team_or_leaves_it(self, session: AsyncSession) -> None:
    company_id, _ = await seed_client(session)
    other_team = await insert_team(session, await insert_user(session))

    await set_number(session, company_id, "1042")
    await session.execute(text("UPDATE companies SET team_id = :t WHERE id = :c"), {"c": company_id, "t": other_team})
    assert await number_of(session, company_id) is None

    await set_number(session, company_id, "77")
    await session.execute(text("UPDATE companies SET team_id = NULL WHERE id = :c"), {"c": company_id})
    assert await number_of(session, company_id) is None

  async def test_keeps_a_number_written_in_the_same_statement_as_the_move_it_belongs_to_the_new_team(self, session: AsyncSession) -> None:
    company_id, _ = await seed_client(session)
    other_team = await insert_team(session, await insert_user(session))
    await set_number(session, company_id, "1042")
    await session.execute(text("UPDATE companies SET team_id = :t, byra_client_number = 'NY-1' WHERE id = :c"), {"c": company_id, "t": other_team})
    assert await number_of(session, company_id) == "NY-1"

  async def test_lets_a_byra_owner_or_admin_set_it_from_a_user_session_and_not_a_plain_byra_member(
    self,
    session: AsyncSession,
    client: httpx.AsyncClient,
    other_client: httpx.AsyncClient,
    user: User,
    other_user: User,
  ) -> None:
    company_id, team_id = await seed_client(session)
    await insert_team_member(session, team_id, user.id, "admin")
    await insert_team_member(session, team_id, other_user.id, "member")

    by_admin = await client.put(f"/clients/{company_id}/client-number", json={"client_number": "1042"})
    assert by_admin.status_code == 200
    assert by_admin.json()["data"]["client_number"] == "1042"

    await set_number(session, company_id, None)
    by_member = await other_client.put(f"/clients/{company_id}/client-number", json={"client_number": "1042"})
    assert by_member.status_code == 403
    assert await number_of(session, company_id) is None

    # Reading it is open to every member, the plain byrå member included.
    await set_number(session, company_id, "1042")
    assert await is_company_member(session, company_id, other_user.id)
    seen_by_member = await scalar(
      session,
      "SELECT byra_client_number FROM companies WHERE id = :c AND id IN (SELECT company_id FROM company_members WHERE user_id = :u)",
      c=company_id,
      u=other_user.id,
    )
    assert seen_by_member == "1042"
