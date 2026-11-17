"""Port of tests/pg/api-key-unattended-commit-limit.pg.test.ts: api_keys.unattended_commit_limit (migration
20260831111519), the storage half of the approval-authority envelope.

What must hold, as the TS pins it:
  1. the column defaults to NULL (unlimited), so keys that existed before keep their behaviour;
  2. the CHECK rejects 0 and negatives;
  3. validate_and_increment_api_key returns it, through exactly one entry point;
  4. writing it produces an audit_log row (BFL 5 kap. 11 §).

Point 3's "exactly one signature" guarded against a PostgREST overload of the SQL function. The function is a
python_service in Fortknox (api.api_keys.service.validate_and_increment_api_key, PLAN 4.4), dropped from SQL: the case
asserts that no SQL function of that name is left to drift from the Python port, and that the port returns the
ceiling."""

from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from api.api_keys.service import validate_and_increment_api_key
from api.tests.auth.api_key_pg import fresh_hash
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_user, refused
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def owner_company(session: AsyncSession) -> tuple[UUID, UUID]:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  await insert_company_member(session, company_id, user_id, "owner")
  return user_id, company_id


async def seed_key(session: AsyncSession, limit: int | None = None) -> tuple[UUID, str]:
  user_id, company_id = await owner_company(session)
  key_id, key_hash = uuid4(), fresh_hash()
  await session.execute(
    text("""
      INSERT INTO api_keys (id, user_id, company_id, key_hash, key_prefix, name, scopes, unattended_commit_limit)
      VALUES (:id, :u, :c, :h, 'gnubok_sk_test', 'Envelope test key', :s, :l)
    """),
    {"id": key_id, "u": user_id, "c": company_id, "h": key_hash, "s": ["reports:read"], "l": limit},
  )
  return key_id, key_hash


class TestApiKeysUnattendedCommitLimit:
  async def test_defaults_to_null_so_pre_existing_keys_stay_unlimited(self, session: AsyncSession) -> None:
    user_id, company_id = await owner_company(session)
    # Omits the column instead of storing an explicit NULL: the case pins the DATABASE DEFAULT.
    limit = (
      await session.execute(
        text("""
          INSERT INTO api_keys (user_id, company_id, key_hash, key_prefix, name, scopes)
          VALUES (:u, :c, :h, 'gnubok_sk_test', 'Default test key', :s)
          RETURNING unattended_commit_limit
        """),
        {"u": user_id, "c": company_id, "h": fresh_hash(), "s": ["reports:read"]},
      )
    ).scalar_one()
    assert limit is None

  async def test_rejects_a_zero_or_negative_ceiling_with_the_check_constraint(self, session: AsyncSession) -> None:
    user_id, company_id = await owner_company(session)
    for bad in (0, -1):
      async with refused(session) as refusal:
        await session.execute(
          text("""
            INSERT INTO api_keys (user_id, company_id, key_hash, key_prefix, name, scopes, unattended_commit_limit)
            VALUES (:u, :c, :h, 'gnubok_sk_test', 'Bad ceiling', :s, :l)
          """),
          {"u": user_id, "c": company_id, "h": fresh_hash(), "s": ["reports:read"], "l": bad},
        )
      assert refusal.sqlstate == "23514"
      assert refusal.constraint == "api_keys_unattended_commit_limit_positive"

  async def test_validate_and_increment_api_key_returns_the_ceiling_and_has_exactly_one_signature(self, session: AsyncSession) -> None:
    _, key_hash = await seed_key(session, 2500)

    overloads = (
      await session.execute(
        text("""
          SELECT count(*)::int FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
           WHERE n.nspname = 'public' AND p.proname = 'validate_and_increment_api_key'
        """)
      )
    ).scalar_one()
    assert overloads == 0  # the Python port is the one entry point

    row = await validate_and_increment_api_key(session, key_hash)
    assert row is not None
    assert row["rate_limited"] is False
    assert Decimal(row["unattended_commit_limit"]) == 2500

  async def test_returns_null_for_a_key_with_no_ceiling_not_0(self, session: AsyncSession) -> None:
    _, key_hash = await seed_key(session, None)
    row = await validate_and_increment_api_key(session, key_hash)
    assert row is not None
    # The whole guard is written NULL-first: a 0 would read as a real ceiling and block every commit the key attempts.
    assert row["unattended_commit_limit"] is None

  async def test_records_a_ceiling_change_in_audit_log(self, session: AsyncSession) -> None:
    key_id, _ = await seed_key(session, None)
    await session.execute(text("UPDATE api_keys SET unattended_commit_limit = 10000 WHERE id = :id"), {"id": key_id})
    rows = (
      await session.execute(
        text("""
          SELECT action, old_state ->> 'unattended_commit_limit' AS old_limit, new_state ->> 'unattended_commit_limit' AS new_limit
            FROM audit_log
           WHERE table_name = 'api_keys' AND record_id = :id AND action = 'UPDATE'
           ORDER BY created_at, id
        """),
        {"id": key_id},
      )
    ).all()
    assert len(rows) == 1
    assert rows[0].old_limit is None
    assert Decimal(rows[0].new_limit) == 10000
