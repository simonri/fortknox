"""Ports of two api_keys schema smokes against the migrated database.

tests/pg/api-keys-sod-ack-and-agent-write.pg.test.ts (migration 20260619140000): the two SoD-acknowledgement
columns, their paired-NULL CHECK, and the migration's agent:write grandfather UPDATE (re-run here; it must stay
idempotent and leave NULL-scope and revoked keys alone). Translated: sod_acknowledged_by references `users`, Fortknox's
counterpart of auth.users (PLAN 4.1 step 2).

tests/pg/api-keys-unbound.pg.test.ts (migration 20260826090000): a key minted before the user's first company exists
carries company_id NULL, and the lazy bind heals exactly that row. Translated: the company comes from the fixtures
(a company and its owner membership) in place of tenancy's create_company_for_user RPC, which is not under test.
"""

import hashlib
from datetime import datetime
from uuid import UUID, uuid4

import pytest
from api.tests.auth.api_key_pg import insert_api_key
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_user, refused, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

GRANDFATHER = """
  UPDATE api_keys
     SET scopes = array_append(scopes, 'agent:write')
   WHERE id = ANY(CAST(:ids AS uuid[]))
     AND revoked_at IS NULL
     AND scopes IS NOT NULL
     AND NOT ('agent:write' = ANY(scopes))
"""


async def scopes_of(session: AsyncSession, key_id: UUID) -> list[str] | None:
  return await scalar(session, "SELECT scopes FROM api_keys WHERE id = :k", k=key_id)


class TestApiKeysSodAckColumnsAndAgentWriteGrandfathering:
  async def test_exposes_sod_acknowledged_at_and_sod_acknowledged_by_with_the_expected_shape(self, session: AsyncSession) -> None:
    rows = await session.execute(
      text("""
        SELECT column_name, data_type FROM information_schema.columns
         WHERE table_schema = 'public' AND table_name = 'api_keys' AND column_name IN ('sod_acknowledged_at', 'sod_acknowledged_by')
         ORDER BY column_name
      """)
    )
    by_name = {r.column_name: r.data_type for r in rows}
    assert by_name["sod_acknowledged_at"] == "timestamp with time zone"
    assert by_name["sod_acknowledged_by"] == "uuid"

  async def test_sod_acknowledged_by_references_users_id(self, session: AsyncSession) -> None:
    foreign_table = await scalar(
      session,
      """
      SELECT c.confrelid::regclass::text
        FROM pg_constraint c
        JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)
       WHERE c.conrelid = 'public.api_keys'::regclass AND c.contype = 'f' AND a.attname = 'sod_acknowledged_by'
      """,
    )
    assert foreign_table == "users"

  async def test_accepts_a_write_that_records_the_sod_acknowledgement(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    key_id, _ = await insert_api_key(session, seeded.user_id, seeded.company_id, scopes=["invoices:write", "pending_operations:approve"])

    await session.execute(text("UPDATE api_keys SET sod_acknowledged_at = now(), sod_acknowledged_by = :u WHERE id = :k"), {"k": key_id, "u": seeded.user_id})

    row = (await session.execute(text("SELECT sod_acknowledged_at, sod_acknowledged_by FROM api_keys WHERE id = :k"), {"k": key_id})).one()
    assert isinstance(row.sod_acknowledged_at, datetime)
    assert row.sod_acknowledged_by == seeded.user_id

  async def test_rejects_a_partial_sod_acknowledgement_paired_null_check(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    key_id, _ = await insert_api_key(session, seeded.user_id, seeded.company_id, scopes=["invoices:write", "pending_operations:approve"])

    # Timestamp without acknowledger: the audit pair must be both-or-neither.
    async with refused(session) as without_by:
      await session.execute(text("UPDATE api_keys SET sod_acknowledged_at = now() WHERE id = :k"), {"k": key_id})
    assert without_by.sqlstate == "23514"  # check_violation

    # Acknowledger without timestamp: equally rejected.
    async with refused(session) as without_at:
      await session.execute(text("UPDATE api_keys SET sod_acknowledged_by = :u WHERE id = :k"), {"k": key_id, "u": seeded.user_id})
    assert without_at.sqlstate == "23514"

  async def test_grandfather_update_adds_agent_write_to_scoped_non_revoked_keys_idempotent(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    # A pre-migration key created with an explicit scope list but WITHOUT agent:write.
    key_id, _ = await insert_api_key(session, seeded.user_id, seeded.company_id, scopes=["transactions:read", "reports:read"])

    for _ in range(2):
      await session.execute(text(GRANDFATHER), {"ids": [key_id]})

    scopes = await scopes_of(session, key_id)
    assert scopes is not None and "agent:write" in scopes
    assert scopes.count("agent:write") == 1

  async def test_leaves_null_scopes_and_revoked_keys_untouched(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    null_key, _ = await insert_api_key(session, seeded.user_id, seeded.company_id, scopes=None)
    revoked_key, _ = await insert_api_key(session, seeded.user_id, seeded.company_id, scopes=["transactions:read"], revoked=True)

    await session.execute(text(GRANDFATHER), {"ids": [null_key, revoked_key]})

    assert await scopes_of(session, null_key) is None
    assert await scopes_of(session, revoked_key) == ["transactions:read"]


class TestApiKeysUnboundInsert:
  async def test_accepts_a_key_with_no_company_binding(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    key_hash = hashlib.sha256(str(uuid4()).encode()).hexdigest()
    inserted = (
      await session.execute(
        text("""
          INSERT INTO api_keys (user_id, company_id, key_hash, key_prefix, name, scopes)
          VALUES (:u, NULL, :h, 'gnubok_sk_test', 'MCP-klient (OAuth)', ARRAY['companies:read'])
          RETURNING id, company_id
        """),
        {"u": user_id, "h": key_hash},
      )
    ).one()
    assert inserted.company_id is None

    # The lazy bind heals exactly the unbound row.
    company_id = await insert_company(session, user_id, name="Bind AB")
    await insert_company_member(session, company_id, user_id, "owner")
    await session.execute(text("UPDATE api_keys SET company_id = :c WHERE id = :k AND company_id IS NULL"), {"c": company_id, "k": inserted.id})
    assert await scalar(session, "SELECT company_id FROM api_keys WHERE id = :k", k=inserted.id) == company_id
