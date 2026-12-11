"""Port of tests/pg/collection-connections.pg.test.ts: the collections connection (migration
20261012030100_collection_connections.sql).

One live row per company, an append-only event trail written by trigger, the lifecycle guard (an ended connection
stays ended and cannot end while work is open at the provider), the behandlingshistorik audit trigger, the sync state
seed, and the sandbox teardown (cleanup_sandbox_user stays SQL).

Accounted's RLS SELECT policies are the CompanyScoped hook (api.companies.scoping.company_scope, PLAN 4.2). Dropped
under PLAN 4.1 step 4 (no roles or grants in Fortknox): the 'write nothing' half of the members case (authenticated
had SELECT only) and the role_table_grants / has_function_privilege half of the grants case; its sync state seed row
and CHECK still run.

Writes are `step()`s, so rows the triggers write read back in write order (`created_at, xmin`), where the TS
ordered by `created_at, id` across transactions. Accounted's inRollback is a savepoint rolled back.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

import pytest
from api.companies.scoping import company_scope
from api.models.platform import CollectionConnection, CollectionConnectionEvent
from api.tests.fixtures.pg import Seeded, insert_company_member, insert_user, refused, scalar, seed_company, step
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_connection(
  session: AsyncSession, seeded: Seeded, *, state: str = "connecting", sub_status: str | None = "not_started", route: str = "connect"
) -> UUID:
  async with session.begin_nested():
    return (
      await session.execute(
        text("""
          INSERT INTO collection_connections
            (company_id, user_id, route, provider_ref, display_name, state, sub_status,
             catalogue_terms_version, consented_by, consented_at, ended_at)
          VALUES (:c, :u, :route, 'acme-inkasso', 'Acme Inkasso', :state, :sub, 'v1', :u, now(),
                  CASE WHEN :state = 'disconnected' THEN now() END)
          RETURNING id
        """),
        {"c": seeded.company_id, "u": seeded.user_id, "route": route, "state": state, "sub": sub_status},
      )
    ).scalar_one()


async def run(session: AsyncSession, sql: str, **params: Any) -> None:
  await step(session, text(sql), params)


async def events(session: AsyncSession, connection_id: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("""
      SELECT from_state, to_state, sub_status, health, reason, actor_user_id
        FROM collection_connection_events WHERE connection_id = :id ORDER BY created_at, xmin::text::bigint
    """),
    {"id": connection_id},
  )
  return [dict(r) for r in rows.mappings()]


async def audit_rows(session: AsyncSession, connection_id: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("""
      SELECT action, user_id, actor_type FROM audit_log
       WHERE table_name = 'collection_connections' AND record_id = :id ORDER BY created_at, xmin::text::bigint
    """),
    {"id": connection_id},
  )
  return [dict(r) for r in rows.mappings()]


@asynccontextmanager
async def rolled_back(session: AsyncSession) -> AsyncIterator[None]:
  """Accounted's inRollback: the block's writes and settings never outlive it."""
  nested = await session.begin_nested()
  try:
    yield
  finally:
    await nested.rollback()


class TestCollectionConnections:
  async def test_lets_members_read_their_own_company_only(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    id_a = await insert_connection(session, a)
    await insert_connection(session, b)

    member = await insert_user(session)
    await insert_company_member(session, a.company_id, member, "member")
    async with company_scope(session, member, a.company_id):
      assert list((await session.execute(select(CollectionConnection.id))).scalars()) == [id_a]
      assert (await session.execute(select(func.count()).select_from(CollectionConnectionEvent))).scalar_one() == 1

  async def test_seeds_the_one_sync_state_row(self, session: AsyncSession) -> None:
    assert list((await session.execute(text("SELECT id FROM collection_sync_state"))).scalars()) == [1]
    async with refused(session, "check"):
      await session.execute(text("INSERT INTO collection_sync_state (id) VALUES (2)"))

  async def test_keeps_one_live_connection_per_company_an_ended_one_makes_room_for_a_new_activation(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    first = await insert_connection(session, s)
    async with refused(session, "collection_connections_one_live"):
      await insert_connection(session, s)

    await run(
      session,
      "UPDATE collection_connections SET state = 'disconnected', sub_status = NULL, ended_at = now(), ended_by = :u WHERE id = :id",
      id=first,
      u=s.user_id,
    )
    second = await insert_connection(session, s)
    assert second != first

  async def test_enforces_the_row_shape(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with refused(session, "collection_connections_sub_status_shape"):
      await insert_connection(session, s, state="active", sub_status="in_review")
    connection_id = await insert_connection(session, s)
    bad = [
      ("UPDATE collection_connections SET late_interest_percent = 8 WHERE id = :id", "collection_connections_late_interest_pair"),
      ("UPDATE collection_connections SET ladder_mode = 'staged' WHERE id = :id", "collection_connections_ladder_enabled_by"),
      ("UPDATE collection_connections SET clearing_account = '168' WHERE id = :id", "clearing_account"),
      ("UPDATE collection_connections SET state = 'disconnected', sub_status = NULL WHERE id = :id", "collection_connections_ended_shape"),
      ("UPDATE collection_connections SET route = 'fake' WHERE id = :id", "keeps its company and route"),
    ]
    for sql, error in bad:
      async with refused(session, error):
        await session.execute(text(sql), {"id": connection_id})

  async def test_writes_one_event_per_change_of_state_sub_status_or_health_in_the_same_transaction(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    connection_id = await insert_connection(session, s)
    assert await events(session, connection_id) == [
      {"from_state": None, "to_state": "connecting", "sub_status": "not_started", "health": None, "reason": None, "actor_user_id": s.user_id},
    ]

    # Not a state change: no event.
    await run(session, "UPDATE collection_connections SET minimum_amount = 250, provider_status = 'raw', user_id = NULL WHERE id = :id", id=connection_id)
    assert len(await events(session, connection_id)) == 1

    # The system (user_id NULL) moves the activation on.
    await run(session, "UPDATE collection_connections SET sub_status = 'awaiting_terms', user_id = NULL WHERE id = :id", id=connection_id)
    await run(session, "UPDATE collection_connections SET health = 'degraded', health_cause = 'CONNECTOR_UNREACHABLE' WHERE id = :id", id=connection_id)
    await run(
      session,
      "UPDATE collection_connections SET state = 'active', sub_status = NULL, health = 'ok', activated_at = now() WHERE id = :id",
      id=connection_id,
    )
    assert (await events(session, connection_id))[1:] == [
      {"from_state": "connecting", "to_state": "connecting", "sub_status": "awaiting_terms", "health": None, "reason": None, "actor_user_id": None},
      {
        "from_state": "connecting",
        "to_state": "connecting",
        "sub_status": "awaiting_terms",
        "health": "degraded",
        "reason": "CONNECTOR_UNREACHABLE",
        "actor_user_id": None,
      },
      {"from_state": "connecting", "to_state": "active", "sub_status": None, "health": "ok", "reason": None, "actor_user_id": None},
    ]

    # Same transaction: a rolled-back change leaves no event behind.
    async with rolled_back(session):
      await session.execute(text("UPDATE collection_connections SET health = 'action_required' WHERE id = :id"), {"id": connection_id})
      assert await scalar(session, "SELECT count(*) FROM collection_connection_events WHERE connection_id = :id", id=connection_id) == 5
    assert len(await events(session, connection_id)) == 4

  async def test_keeps_the_event_trail_append_only_also_under_the_teardown_flag_for_a_real_company(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await run(session, "INSERT INTO company_settings (user_id, company_id, is_sandbox) VALUES (:u, :c, false)", u=s.user_id, c=s.company_id)
    connection_id = await insert_connection(session, s)
    async with refused(session, "append-only"):
      await session.execute(text("UPDATE collection_connection_events SET reason = 'x' WHERE connection_id = :id"), {"id": connection_id})
    async with refused(session, "append-only"):
      await session.execute(text("DELETE FROM collection_connection_events WHERE connection_id = :id"), {"id": connection_id})
    async with refused(session, "append-only"):
      await session.execute(text("SELECT set_config('gnubok.sandbox_cleanup', 'true', true)"))
      await session.execute(text("SELECT set_config('gnubok.allow_delete', 'true', true)"))
      await session.execute(text("DELETE FROM collection_connection_events WHERE connection_id = :id"), {"id": connection_id})

  async def test_an_ended_connection_stays_ended(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    connection_id = await insert_connection(session, s, state="disconnected", sub_status=None)
    async with refused(session, "cannot be reopened"):
      await session.execute(
        text("UPDATE collection_connections SET state = 'connecting', sub_status = 'not_started', ended_at = NULL WHERE id = :id"),
        {"id": connection_id},
      )

  async def test_refuses_to_end_a_connection_while_collection_obligation_counts_reports_open_work(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    connection_id = await insert_connection(session, s, state="active", sub_status=None)
    end = text("UPDATE collection_connections SET state = 'disconnected', ended_at = now(), ended_by = :u WHERE id = :id")

    counts = await session.execute(text("SELECT * FROM collection_obligation_counts(:c)"), {"c": s.company_id})
    assert [dict(r) for r in counts.mappings()] == [{"open_cases": 0, "unbooked_collected_payments": 0, "unbooked_settlements": 0}]

    # The tables that hold obligations arrive with later migrations, each of which replaces the function. Stand one
    # in, inside a rolled-back savepoint, to prove the trigger reads it.
    for cases, payments, settlements in [(1, 0, 0), (0, 1, 0), (0, 0, 1)]:
      async with rolled_back(session):
        await session.execute(
          text(f"""
            CREATE OR REPLACE FUNCTION public.collection_obligation_counts(p_company_id uuid)
            RETURNS TABLE (open_cases integer, unbooked_collected_payments integer, unbooked_settlements integer)
            LANGUAGE sql STABLE SET search_path = public AS $$ SELECT {cases}, {payments}, {settlements} $$
          """)
        )
        async with refused(session, "COLLECTIONS_DISCONNECT_BLOCKED"):
          await session.execute(end, {"id": connection_id, "u": s.user_id})

    await session.execute(end, {"id": connection_id, "u": s.user_id})
    assert await scalar(session, "SELECT state FROM collection_connections WHERE id = :id", id=connection_id) == "disconnected"

  async def test_audits_the_rules_and_the_lifecycle_in_behandlingshistorik_not_the_status_poll(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    connection_id = await insert_connection(session, s)
    assert await audit_rows(session, connection_id) == [{"action": "INSERT", "user_id": s.user_id, "actor_type": "user"}]

    # Status poll churn: not audited.
    await run(
      session,
      """UPDATE collection_connections
            SET provider_status = 'WaitingForApproval', sub_status = 'in_review', health = 'ok',
                last_success_at = now(), failures_in_row = 0, user_id = NULL
          WHERE id = :id""",
      id=connection_id,
    )
    assert len(await audit_rows(session, connection_id)) == 1

    # A rule an admin changes: audited and attributed to them.
    admin = await insert_user(session)
    await run(session, "UPDATE collection_connections SET clearing_account = '1688', user_id = :admin WHERE id = :id", id=connection_id, admin=admin)
    # Activation by the status poll: audited, no person behind it.
    await run(
      session,
      "UPDATE collection_connections SET state = 'active', sub_status = NULL, activated_at = now(), user_id = NULL WHERE id = :id",
      id=connection_id,
    )
    # The poll's NULL is the system's, never the last admin's.
    assert await audit_rows(session, connection_id) == [
      {"action": "INSERT", "user_id": s.user_id, "actor_type": "user"},
      {"action": "UPDATE", "user_id": admin, "actor_type": "user"},
      {"action": "UPDATE", "user_id": None, "actor_type": "system"},
    ]

  async def test_tears_down_with_a_sandbox_company_and_leaves_a_real_one_next_to_it_alone(self, session: AsyncSession) -> None:
    sandbox = await seed_company(session)
    await run(session, "INSERT INTO company_settings (user_id, company_id, is_sandbox) VALUES (:u, :c, true)", u=sandbox.user_id, c=sandbox.company_id)
    sandbox_connection = await insert_connection(session, sandbox, route="fake")
    await run(
      session,
      "UPDATE collection_connections SET sub_status = 'awaiting_terms', health = 'degraded', health_cause = 'x' WHERE id = :id",
      id=sandbox_connection,
    )

    real = await seed_company(session)
    await run(session, "INSERT INTO company_settings (user_id, company_id, is_sandbox) VALUES (:u, :c, false)", u=real.user_id, c=real.company_id)
    real_connection = await insert_connection(session, real)

    await session.execute(text("SELECT cleanup_sandbox_user(:u)"), {"u": sandbox.user_id})

    left = await scalar(
      session,
      """SELECT (SELECT count(*) FROM collection_connections WHERE company_id = :c)
              + (SELECT count(*) FROM collection_connection_events WHERE company_id = :c)""",
      c=sandbox.company_id,
    )
    assert left == 0
    assert len(await events(session, real_connection)) == 1
    assert await scalar(session, "SELECT count(*) FROM users WHERE id = :u", u=sandbox.user_id) == 0
