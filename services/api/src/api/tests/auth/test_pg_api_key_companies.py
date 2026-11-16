"""Port of tests/pg/api-key-companies.pg.test.ts (migration 20260928112721_api_key_companies): the table's shape, its
cascade from api_keys, and validate_and_increment_api_key's allowed_company_ids (the Python port in
api.api_keys.service).

Dropped under PLAN 4.1 step 4: 'has RLS enabled, no policies, and no privileges for anon or authenticated' (RLS,
the roles and the grants are gone; the API is the only client and the table's only reader is the validation
service).
"""

from datetime import UTC, datetime

import pytest
from api.tests.auth.api_key_pg import allow, insert_api_key, second_company, validate
from api.tests.fixtures.pg import insert_company, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def at(month: int) -> datetime:
  return datetime(2026, month, 1, tzinfo=UTC)


class TestApiKeyCompaniesShape:
  async def test_has_the_expected_columns_and_a_composite_primary_key(self, session: AsyncSession) -> None:
    rows = await session.execute(
      text("""
        SELECT column_name, data_type, is_nullable FROM information_schema.columns
         WHERE table_schema = 'public' AND table_name = 'api_key_companies'
         ORDER BY ordinal_position
      """)
    )
    assert [tuple(r) for r in rows] == [
      ("api_key_id", "uuid", "NO"),
      ("company_id", "uuid", "NO"),
      ("created_at", "timestamp with time zone", "NO"),
      # Added by 20260928112724 (per-company access level, default 'write').
      ("access", "text", "NO"),
    ]

    pk = await scalar(
      session,
      """
      SELECT array_agg(a.attname::text ORDER BY k.ord)
        FROM pg_constraint c
        JOIN LATERAL unnest(c.conkey) WITH ORDINALITY AS k(attnum, ord) ON true
        JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.attnum
       WHERE c.conrelid = 'public.api_key_companies'::regclass AND c.contype = 'p'
      """,
    )
    assert pk == ["api_key_id", "company_id"]

  async def test_cascades_from_both_api_keys_and_companies_and_indexes_company_id(self, session: AsyncSession) -> None:
    rows = await session.execute(
      text("""
        SELECT a.attname::text AS column, c.confrelid::regclass::text AS foreign_table, c.confdeltype::text AS on_delete
          FROM pg_constraint c
          JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)
         WHERE c.conrelid = 'public.api_key_companies'::regclass AND c.contype = 'f'
         ORDER BY a.attname
      """)
    )
    # confdeltype 'c' = CASCADE.
    assert [tuple(r) for r in rows] == [("api_key_id", "api_keys", "c"), ("company_id", "companies", "c")]

    index = (
      (
        await session.execute(
          text("""
          SELECT indexdef FROM pg_indexes
           WHERE schemaname = 'public' AND tablename = 'api_key_companies' AND indexname = 'idx_api_key_companies_company_id'
        """)
        )
      )
      .scalars()
      .all()
    )
    assert len(index) == 1
    assert "(company_id)" in index[0]

  async def test_drops_the_allowlist_rows_when_the_api_keys_row_is_deleted(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    key_id, _ = await insert_api_key(session, seeded.user_id, seeded.company_id, name="pg-real allowlist key")
    await allow(session, key_id, seeded.company_id)

    assert await scalar(session, "SELECT count(*)::int FROM api_key_companies WHERE api_key_id = :k", k=key_id) == 1

    await session.execute(text("DELETE FROM api_keys WHERE id = :k"), {"k": key_id})

    assert await scalar(session, "SELECT count(*)::int FROM api_key_companies WHERE api_key_id = :k", k=key_id) == 0


class TestValidateAndIncrementApiKeyAllowedCompanyIds:
  async def test_returns_null_for_a_key_without_allowlist_rows_every_membership_reachable(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    key_id, key_hash = await insert_api_key(session, seeded.user_id, seeded.company_id)

    rows = await validate(session, key_hash)

    assert len(rows) == 1
    assert {k: rows[0][k] for k in ("user_id", "company_id", "api_key_id", "rate_limited", "allowed_company_ids")} == {
      "user_id": seeded.user_id,
      "company_id": seeded.company_id,
      "api_key_id": key_id,
      "rate_limited": False,
      "allowed_company_ids": None,
    }

  async def test_returns_the_listed_companies_in_created_at_order_for_a_restricted_key(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    second = await second_company(session, seeded.user_id, "Second AB", "admin")
    key_id, key_hash = await insert_api_key(session, seeded.user_id, seeded.company_id)
    # Listed second but created earlier: created_at decides the order.
    await allow(session, key_id, second, at(1))
    await allow(session, key_id, seeded.company_id, at(2))

    rows = await validate(session, key_hash)

    assert len(rows) == 1
    assert rows[0]["company_id"] == seeded.company_id
    assert rows[0]["allowed_company_ids"] == [second, seeded.company_id]

  async def test_swaps_a_default_company_outside_the_allowlist_for_the_first_allowed_one(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    allowed_late = await second_company(session, seeded.user_id, "Allowed late AB", "owner")
    allowed_early = await second_company(session, seeded.user_id, "Allowed early AB", "owner")
    # Stored default is the seeded company, which the allowlist does not name.
    key_id, key_hash = await insert_api_key(session, seeded.user_id, seeded.company_id)
    await allow(session, key_id, allowed_late, at(3))
    await allow(session, key_id, allowed_early, at(1))

    rows = await validate(session, key_hash)

    assert len(rows) == 1
    assert rows[0]["company_id"] == allowed_early
    assert rows[0]["allowed_company_ids"] == [allowed_early, allowed_late]

    # The swap is computed per call, never written back to api_keys.
    assert await scalar(session, "SELECT company_id FROM api_keys WHERE id = :k", k=key_id) == seeded.company_id

  async def test_skips_an_allowed_company_the_user_has_left_when_picking_the_swapped_default(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    left = await insert_company(session, seeded.user_id, name="Left AB")
    still_in = await second_company(session, seeded.user_id, "Still in AB", "member")
    key_id, key_hash = await insert_api_key(session, seeded.user_id, seeded.company_id)
    await allow(session, key_id, left, at(1))
    await allow(session, key_id, still_in, at(2))

    rows = await validate(session, key_hash)

    assert len(rows) == 1
    assert rows[0]["company_id"] == still_in

  async def test_refuses_a_restricted_key_whose_allowlist_names_no_company_the_user_still_belongs_to(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    stranger = await seed_company(session)
    key_id, key_hash = await insert_api_key(session, seeded.user_id, seeded.company_id)
    await allow(session, key_id, stranger.company_id)

    assert await validate(session, key_hash) == []

  async def test_still_refuses_a_key_whose_user_left_its_allowed_default_company(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    restricted_id, restricted_hash = await insert_api_key(session, seeded.user_id, seeded.company_id)
    await allow(session, restricted_id, seeded.company_id)
    _, unrestricted_hash = await insert_api_key(session, seeded.user_id, seeded.company_id)

    # Both validate while the membership exists.
    assert len(await validate(session, restricted_hash)) == 1
    assert len(await validate(session, unrestricted_hash)) == 1

    await session.execute(text("DELETE FROM company_members WHERE user_id = :u AND company_id = :c"), {"u": seeded.user_id, "c": seeded.company_id})

    assert await validate(session, restricted_hash) == []
    assert await validate(session, unrestricted_hash) == []

  async def test_binds_a_company_less_restricted_key_to_its_first_allowed_live_membership(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    key_id, key_hash = await insert_api_key(session, seeded.user_id, None)
    await allow(session, key_id, seeded.company_id)

    rows = await validate(session, key_hash)

    assert len(rows) == 1
    assert rows[0]["company_id"] == seeded.company_id
    assert rows[0]["allowed_company_ids"] == [seeded.company_id]
