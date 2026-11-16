"""Port of tests/pg/api-key-allowlist-fail-closed.pg.test.ts (migration
20260928112723_api_key_allowlist_fail_closed_on_company_delete).

api_key_companies.company_id is ON DELETE CASCADE and "no rows" means "every company the user belongs to". The kept
SQL trigger trg_api_key_companies_revoke_on_empty (revoke_api_key_on_emptied_allowlist, db_objects sql_integrity)
revokes a key whose allowlist a company deletion emptied instead of widening it. replace_api_key_allowlist and
validate_and_increment_api_key are the Python ports in api.api_keys.service.

The key's default company (api_keys.company_id, itself ON DELETE CASCADE) is deliberately a company outside the
allowlist: that is the shape where the key survives the company deletion and the widening was reachable.

Translated: the last case keeps SECURITY DEFINER and the fixed search_path; its 'not executable by
anon/authenticated' half is dropped under PLAN 4.1 step 4 (no such roles).
"""

from datetime import UTC, datetime
from uuid import UUID

import pytest
from api.tests.auth.api_key_pg import allow, insert_api_key, replace, second_company, validate
from api.tests.fixtures.pg import scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

T0 = datetime(2026, 9, 23, 10, 0, tzinfo=UTC)
T1 = datetime(2026, 9, 23, 10, 1, tzinfo=UTC)


async def seed_user_with_three_companies(session: AsyncSession) -> tuple[UUID, UUID, UUID, UUID]:
  """A user with a default company plus two more companies, all live memberships."""
  seeded = await seed_company(session)
  b = await second_company(session, seeded.user_id, "Allowed B AB", "owner")
  c = await second_company(session, seeded.user_id, "Allowed C AB", "owner")
  return seeded.user_id, seeded.company_id, b, c


async def delete_company(session: AsyncSession, company_id: UUID) -> None:
  await session.execute(text("DELETE FROM companies WHERE id = :c"), {"c": company_id})


async def revoked_at(session: AsyncSession, api_key_id: UUID) -> datetime | None:
  rows = (await session.execute(text("SELECT revoked_at FROM api_keys WHERE id = :k"), {"k": api_key_id})).scalars().all()
  assert len(rows) == 1
  return rows[0]


async def validated(session: AsyncSession, key_hash: str) -> list[dict[str, object]]:
  return [{"company_id": row["company_id"], "allowed_company_ids": row["allowed_company_ids"]} for row in await validate(session, key_hash)]


class TestApiKeyCompaniesFailClosedOnCompanyDelete:
  async def test_revokes_the_key_when_its_only_allowlisted_company_is_deleted(self, session: AsyncSession) -> None:
    user_id, default_company, b, _ = await seed_user_with_three_companies(session)
    key_id, key_hash = await insert_api_key(session, user_id, default_company, name="pg-real fail-closed key")
    await allow(session, key_id, b, T0)

    # Before: restricted to b.
    assert await validated(session, key_hash) == [{"company_id": b, "allowed_company_ids": [b]}]

    await delete_company(session, b)

    assert isinstance(await revoked_at(session, key_id), datetime)
    # Revoked: no row, the caller answers 401. Never "every company".
    assert await validated(session, key_hash) == []

  async def test_keeps_the_key_restricted_to_the_remaining_company_when_one_of_two_is_deleted(self, session: AsyncSession) -> None:
    user_id, default_company, b, c = await seed_user_with_three_companies(session)
    key_id, key_hash = await insert_api_key(session, user_id, default_company, name="pg-real fail-closed key")
    await allow(session, key_id, b, T0)
    await allow(session, key_id, c, T1)

    await delete_company(session, b)

    assert await revoked_at(session, key_id) is None
    assert await validated(session, key_hash) == [{"company_id": c, "allowed_company_ids": [c]}]

  async def test_does_not_revoke_when_the_allowlist_is_cleared_explicitly_the_all_companies_edit(self, session: AsyncSession) -> None:
    user_id, default_company, b, _ = await seed_user_with_three_companies(session)
    key_id, key_hash = await insert_api_key(session, user_id, default_company, name="pg-real fail-closed key")
    await allow(session, key_id, b, T0)

    assert await replace(session, key_id, None) == 0

    assert await revoked_at(session, key_id) is None
    assert await validated(session, key_hash) == [{"company_id": default_company, "allowed_company_ids": None}]

  async def test_does_not_revoke_when_an_explicit_replace_swaps_the_only_company_for_another(self, session: AsyncSession) -> None:
    user_id, default_company, b, c = await seed_user_with_three_companies(session)
    key_id, key_hash = await insert_api_key(session, user_id, default_company, name="pg-real fail-closed key")
    await allow(session, key_id, b, T0)

    await replace(session, key_id, [c])

    assert await revoked_at(session, key_id) is None
    assert await validated(session, key_hash) == [{"company_id": c, "allowed_company_ids": [c]}]

  async def test_leaves_an_unrestricted_key_alone_when_one_of_its_companies_is_deleted(self, session: AsyncSession) -> None:
    user_id, default_company, b, _ = await seed_user_with_three_companies(session)
    key_id, key_hash = await insert_api_key(session, user_id, default_company, name="pg-real fail-closed key")

    await delete_company(session, b)

    assert await revoked_at(session, key_id) is None
    assert await validated(session, key_hash) == [{"company_id": default_company, "allowed_company_ids": None}]

  async def test_deleting_the_key_itself_cascades_through_the_trigger_without_error(self, session: AsyncSession) -> None:
    user_id, default_company, b, _ = await seed_user_with_three_companies(session)
    key_id, _ = await insert_api_key(session, user_id, default_company, name="pg-real fail-closed key")
    await allow(session, key_id, b, T0)

    await session.execute(text("DELETE FROM api_keys WHERE id = :k"), {"k": key_id})

    assert await scalar(session, "SELECT count(*)::int FROM api_key_companies WHERE api_key_id = :k", k=key_id) == 0

  async def test_is_security_definer_with_a_fixed_search_path(self, session: AsyncSession) -> None:
    row = (
      await session.execute(text("SELECT p.prosecdef, p.proconfig FROM pg_proc p WHERE p.oid = 'public.revoke_api_key_on_emptied_allowlist()'::regprocedure"))
    ).one()
    assert row.prosecdef is True
    assert "search_path=public" in row.proconfig
