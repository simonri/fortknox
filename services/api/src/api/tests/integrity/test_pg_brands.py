"""Port of tests/pg/brands.pg.test.ts (20260826130200_brands.sql, white-label foundation WL-01/WL-02): one brand per
team, one unique domain per brand, the hex/hostname/status CHECK gates.

Dropped under PLAN 4.1 step 4 (no RLS, no `authenticated` role; the API is the only database client): 'members of the
owning team can read their brand; outsiders cannot' and 'has no write policies: user sessions cannot insert, update,
or delete'. Who may read a brand, and that no user session writes one (brand rows are ops-managed), moves to the
service layer; the policy row brands.brands_select stays open for the tenancy test that closes it (PLAN 4.2).
"""

from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.pg import insert_user, refused
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

NO_TEAM = UUID("00000000-0000-0000-0000-000000000000")


async def insert_team(session: AsyncSession, created_by: UUID, *, kind: str = "byra", name: str = "Byra Team") -> UUID:
  team_id = uuid4()
  await session.execute(
    text("INSERT INTO teams (id, name, created_by, kind) VALUES (:id, :name, :u, :kind)"), {"id": team_id, "name": name, "u": created_by, "kind": kind}
  )
  await session.execute(text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'owner')"), {"t": team_id, "u": created_by})
  return team_id


async def insert_brand(
  session: AsyncSession,
  team_id: UUID,
  *,
  domain: str | None = None,
  app_name: str = "Siffra",
  brand_color: str = "#2563eb",
  chrome_color: str | None = None,
  sender_domain_status: str | None = None,
) -> UUID:
  brand_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO brands (id, team_id, domain, app_name, brand_color, chrome_color, support_email, sender_domain_status)
      VALUES (:id, :team, :domain, :app_name, :brand_color, :chrome_color, 'support@siffra.se', COALESCE(:status, 'unverified'))
    """),
    {
      "id": brand_id,
      "team": team_id,
      "domain": f"{uuid4().hex[:8]}.accounted.se" if domain is None else domain,
      "app_name": app_name,
      "brand_color": brand_color,
      "chrome_color": chrome_color,
      "status": sender_domain_status,
    },
  )
  return brand_id


async def expect_sqlstate(session: AsyncSession, expected: str, **brand: object) -> None:
  async with refused(session) as refusal:
    await insert_brand(session, **brand)  # type: ignore[arg-type]
  assert refusal.sqlstate == expected


class TestShapeAndDefaults:
  async def test_inserts_a_valid_brand_and_reads_defaults_back(self, session: AsyncSession) -> None:
    team_id = await insert_team(session, await insert_user(session))
    brand_id = await insert_brand(session, team_id, domain="app.siffra.se")

    row = (await session.execute(text("SELECT domain, font_key, sender_domain_status, chrome_color FROM brands WHERE id = :id"), {"id": brand_id})).one()
    assert row._asdict() == {"domain": "app.siffra.se", "font_key": "default", "sender_domain_status": "unverified", "chrome_color": None}

  async def test_deleting_the_team_cascades_the_brand(self, session: AsyncSession) -> None:
    team_id = await insert_team(session, await insert_user(session))
    brand_id = await insert_brand(session, team_id)

    await session.execute(text("DELETE FROM teams WHERE id = :id"), {"id": team_id})

    assert (await session.execute(text("SELECT 1 FROM brands WHERE id = :id"), {"id": brand_id})).all() == []


class TestUniqueness:
  async def test_enforces_one_brand_per_team_unique_team_id_23505(self, session: AsyncSession) -> None:
    team_id = await insert_team(session, await insert_user(session))
    await insert_brand(session, team_id)

    await expect_sqlstate(session, "23505", team_id=team_id)

  async def test_enforces_globally_unique_domains_23505(self, session: AsyncSession) -> None:
    team_a = await insert_team(session, await insert_user(session))
    team_b = await insert_team(session, await insert_user(session))
    domain = f"{uuid4().hex[:8]}.accounted.se"
    await insert_brand(session, team_a, domain=domain)

    await expect_sqlstate(session, "23505", team_id=team_b, domain=domain)


class TestCheckConstraints:
  async def test_rejects_non_hex_brand_color_values_23514(self, session: AsyncSession) -> None:
    for bad in ("blue", "#12345", "#12345g", "1a2b3c"):
      await expect_sqlstate(session, "23514", team_id=NO_TEAM, brand_color=bad)

  async def test_accepts_upper_and_lowercase_hex_colors_rejects_bad_chrome_color_23514(self, session: AsyncSession) -> None:
    team_id = await insert_team(session, await insert_user(session))
    await insert_brand(session, team_id, brand_color="#AABBCC", chrome_color="#0f1722")

    await expect_sqlstate(session, "23514", team_id=NO_TEAM, chrome_color="dark")

  async def test_rejects_domains_with_scheme_slash_uppercase_or_leading_dot_23514(self, session: AsyncSession) -> None:
    for bad in ("https://app.siffra.se", "app.siffra.se/login", "App.Siffra.se", ".siffra.se", "app siffra.se", ""):
      await expect_sqlstate(session, "23514", team_id=NO_TEAM, domain=bad)

  async def test_accepts_bare_hostnames_including_umbrella_subdomains(self, session: AsyncSession) -> None:
    team_a = await insert_team(session, await insert_user(session))
    team_b = await insert_team(session, await insert_user(session))
    await insert_brand(session, team_a, domain=f"siffra-{uuid4().hex[:6]}.accounted.se")
    await insert_brand(session, team_b, domain=f"app.rodvik-{uuid4().hex[:6]}.se")

  async def test_rejects_unknown_sender_domain_status_23514(self, session: AsyncSession) -> None:
    await expect_sqlstate(session, "23514", team_id=NO_TEAM, sender_domain_status="maybe")
