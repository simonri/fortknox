"""Port of tests/pg/collection-settlement-resolution.pg.test.ts: a way out of possible_duplicate for a collections
payout (migration 20261021120300_collection_settlement_duplicate_resolution.sql).

A payout marked handled elsewhere carries its reason, who and when; a confirmation that it is not a duplicate carries
who and when; and the kept audit_collection_settlement_decision trigger writes each decision to audit_log with the
person, whatever path made it, and nothing for ordinary booking churn. Accounted's service-role writes are the
session's own statements with no user context.

Dropped under PLAN 4.1 step 4 (no roles or grants in Fortknox): 'keeps the trigger function out of reach of signed-in
roles' (has_function_privilege for anon and authenticated).
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.pg import Seeded, refused, seed_company, step
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def update(session: AsyncSession, sql: str, **params: Any) -> None:
  await step(session, text(sql), params)


async def held_payout(session: AsyncSession) -> tuple[Seeded, UUID]:
  seed = await seed_company(session)
  connection_id = (
    await session.execute(
      text("""
        INSERT INTO collection_connections
          (company_id, user_id, route, provider_ref, display_name, state,
           catalogue_terms_version, consented_by, consented_at, activated_at, ladder_mode)
        VALUES (:c, :u, 'connect', 'acme-inkasso', 'Acme Inkasso', 'active', 'v1', :u, now(), now(), 'off')
        RETURNING id
      """),
      {"c": seed.company_id, "u": seed.user_id},
    )
  ).scalar_one()
  settlement_id = (
    await session.execute(
      text("""
        INSERT INTO collection_settlements
          (company_id, connection_id, provider_settlement_ref, payment_date, amount, currency, provider_status_ok,
           status, needs_mapping_reason)
        VALUES (:c, :conn, :ref, '2026-07-05', 875, 'SEK', true, 'needs_mapping', 'possible_duplicate')
        RETURNING id
      """),
      {"c": seed.company_id, "conn": connection_id, "ref": f"stl-{uuid4()}"},
    )
  ).scalar_one()
  return seed, settlement_id


async def audit_rows(session: AsyncSession, record_id: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("SELECT user_id, actor_id, action, table_name, description, new_state FROM audit_log WHERE record_id = :id ORDER BY created_at"),
    {"id": record_id},
  )
  return [dict(r) for r in rows.mappings()]


class TestPossibleDuplicateResolution:
  async def test_marks_a_payout_handled_elsewhere_only_with_a_reason_who_and_when_and_audits_it_with_the_person(self, session: AsyncSession) -> None:
    seed, settlement_id = await held_payout(session)
    async with refused(session, "collection_settlements_ignored_shape"):
      await session.execute(text("UPDATE collection_settlements SET status = 'ignored' WHERE id = :id"), {"id": settlement_id})
    async with refused(session, "ignored_reason"):
      await session.execute(
        text("UPDATE collection_settlements SET status = 'ignored', ignored_reason = '   ', ignored_by = :u, ignored_at = now() WHERE id = :id"),
        {"id": settlement_id, "u": seed.user_id},
      )
    assert await audit_rows(session, settlement_id) == []

    await update(
      session,
      "UPDATE collection_settlements SET status = 'ignored', ignored_reason = 'Bokförd för hand', ignored_by = :u, ignored_at = now() WHERE id = :id",
      id=settlement_id,
      u=seed.user_id,
    )
    audit = await audit_rows(session, settlement_id)
    assert len(audit) == 1
    row = audit[0]
    assert row["user_id"] == seed.user_id
    assert row["actor_id"] == seed.user_id
    assert row["action"] == "UPDATE"
    assert row["table_name"] == "collection_settlements"
    assert row["description"] == "Collections payout marked as handled elsewhere: Bokförd för hand"
    assert row["new_state"]["status"] == "ignored"
    assert row["new_state"]["ignored_reason"] == "Bokförd för hand"
    assert row["new_state"]["amount"] == 875

  async def test_confirms_not_a_duplicate_only_with_who_and_when_audits_it_once_and_nothing_for_other_updates(self, session: AsyncSession) -> None:
    seed, settlement_id = await held_payout(session)
    async with refused(session, "collection_settlements_duplicate_cleared_shape"):
      await session.execute(text("UPDATE collection_settlements SET duplicate_cleared_by = :u WHERE id = :id"), {"id": settlement_id, "u": seed.user_id})

    await update(session, "UPDATE collection_settlements SET booking_lease_until = now() + interval '1 minute' WHERE id = :id", id=settlement_id)
    assert await audit_rows(session, settlement_id) == []

    await update(
      session,
      "UPDATE collection_settlements SET duplicate_cleared_by = :u, duplicate_cleared_at = now() WHERE id = :id",
      id=settlement_id,
      u=seed.user_id,
    )
    await update(session, "UPDATE collection_settlements SET booking_lease_until = NULL WHERE id = :id", id=settlement_id)
    audit = await audit_rows(session, settlement_id)
    assert len(audit) == 1
    assert audit[0]["user_id"] == seed.user_id
    assert audit[0]["description"] == "Collections payout confirmed as not a duplicate of a voucher booked by hand"
