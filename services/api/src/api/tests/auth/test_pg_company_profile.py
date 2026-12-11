"""Port of tests/pg/company-profile.pg.test.ts (migrations 20261016190000_companies_profile and
20261016190100_validate_companies_profile_checks).

companies gains a nullable profile (id + version) and a recorded suggestion (id + version). NULL is "Standard (allt
på)", so a company written without them stays unchanged. The id CHECKs hold exactly the profile ids in code, id and
version travel together, and only a company admin may set a profile.

The ids in code are src/lib/modules/profiles.ts PROFILE_IDS, which tenancy ports (tenancy.api.07); until it lands
they are the model's mirror of the CHECK, CompanyProfileId and CompanySuggestedProfileId, in the same order. The
companies_update policy that admitted only admins from a user session is api.companies.permissions.
user_is_company_admin under the app's tenancy (PLAN 4.1 step 4), so the last case asks it of the session's user.
"""

import re
from typing import Any
from uuid import UUID

import pytest
from api.companies.permissions import user_is_company_admin
from api.models.tenancy import CompanyProfileId, CompanySuggestedProfileId
from api.tests.fixtures.pg import as_user, insert_company_member, insert_user, refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PROFILE_COLUMNS = ["profile_id", "profile_version", "suggested_profile_id", "suggested_profile_version"]
PROFILE_IDS = [p.value for p in CompanyProfileId]


async def profile_of(session: AsyncSession, company_id: UUID) -> dict[str, Any]:
  row = await session.execute(
    text("SELECT profile_id, profile_version, suggested_profile_id, suggested_profile_version FROM companies WHERE id = :c"), {"c": company_id}
  )
  return dict(row.mappings().one())


async def update(session: AsyncSession, company_id: UUID, assignments: str, **params: Any) -> None:
  await session.execute(text(f"UPDATE companies SET {assignments} WHERE id = :c"), {"c": company_id, **params})


class TestCompaniesProfileColumns:
  async def test_are_nullable_typed_text_and_integer_and_null_for_a_company_written_without_them(self, session: AsyncSession) -> None:
    rows = (
      (
        await session.execute(
          text("""
            SELECT column_name, data_type, is_nullable, column_default FROM information_schema.columns
             WHERE table_schema = 'public' AND table_name = 'companies' AND column_name = ANY(:cols)
             ORDER BY column_name
          """),
          {"cols": PROFILE_COLUMNS},
        )
      )
      .mappings()
      .all()
    )
    assert [r["column_name"] for r in rows] == sorted(PROFILE_COLUMNS)
    for r in rows:
      assert r["is_nullable"] == "YES", r["column_name"]
      assert r["column_default"] is None, r["column_name"]
      assert r["data_type"] == ("integer" if r["column_name"].endswith("_version") else "text"), r["column_name"]

    seeded = await seed_company(session)
    assert await profile_of(session, seeded.company_id) == dict.fromkeys(PROFILE_COLUMNS)

  async def test_validates_its_checks_and_the_id_checks_hold_exactly_the_profile_ids_in_code(self, session: AsyncSession) -> None:
    names = [
      "companies_profile_id_check",
      "companies_profile_version_check",
      "companies_suggested_profile_id_check",
      "companies_suggested_profile_version_check",
    ]
    rows = (
      (
        await session.execute(
          text("""
            SELECT conname, convalidated, pg_get_constraintdef(oid) AS def FROM pg_constraint
             WHERE conrelid = 'public.companies'::regclass AND conname = ANY(:names)
          """),
          {"names": names},
        )
      )
      .mappings()
      .all()
    )
    assert len(rows) == 4
    for r in rows:
      assert r["convalidated"] is True, r["conname"]
    defs = {r["conname"]: r["def"] for r in rows}
    for name in ("companies_profile_id_check", "companies_suggested_profile_id_check"):
      assert re.findall(r"'([a-z-]+)'::text", defs[name]) == PROFILE_IDS, name
    assert [p.value for p in CompanySuggestedProfileId] == PROFILE_IDS

  async def test_accepts_every_profile_id_at_a_version_and_refuses_an_unknown_id(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    for profile_id in PROFILE_IDS:
      await update(
        session,
        seeded.company_id,
        "profile_id = :p, profile_version = 1, suggested_profile_id = :p, suggested_profile_version = 1",
        p=profile_id,
      )
      assert (await profile_of(session, seeded.company_id))["profile_id"] == profile_id
    async with refused(session, "companies_profile_id_check"):
      await update(session, seeded.company_id, "profile_id = 'freelancer', profile_version = 1")
    async with refused(session, "companies_suggested_profile_id_check"):
      await update(session, seeded.company_id, "suggested_profile_id = 'Standard', suggested_profile_version = 1")

  async def test_stores_id_and_version_together_with_versions_from_1(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    for assignments in ("profile_id = 'retail'", "profile_version = 1", "profile_id = 'retail', profile_version = 0"):
      async with refused(session, "companies_profile_version_check"):
        await update(session, seeded.company_id, assignments)
    async with refused(session, "companies_suggested_profile_version_check"):
      await update(session, seeded.company_id, "suggested_profile_id = 'retail'")

    # Back to no profile: both NULL again is Standard.
    await update(session, seeded.company_id, "profile_id = 'retail', profile_version = 1")
    await update(session, seeded.company_id, "profile_id = NULL, profile_version = NULL")
    assert (await profile_of(session, seeded.company_id))["profile_id"] is None

  async def test_lets_a_company_admin_set_the_profile_from_a_user_session_and_not_a_plain_member(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    member_id = await insert_user(session)
    await insert_company_member(session, seeded.company_id, member_id, "member")

    async def set_profile_as(user_id: UUID) -> list[str]:
      async with as_user(session, user_id, seeded.company_id):
        if not await user_is_company_admin(session, seeded.company_id):
          return []
        res = await session.execute(
          text("UPDATE companies SET profile_id = 'association', profile_version = 1 WHERE id = :c RETURNING profile_id"), {"c": seeded.company_id}
        )
        return list(res.scalars().all())

    assert await set_profile_as(seeded.user_id) == ["association"]
    await update(session, seeded.company_id, "profile_id = NULL, profile_version = NULL")
    assert await set_profile_as(member_id) == []
    assert (await profile_of(session, seeded.company_id))["profile_id"] is None
