"""Port of tests/pg/categorization-templates-rules-ladder.pg.test.ts (migration 20260907121500): the
categorization_templates_sync_mode trigger keeps `mode` and `is_active` in step in both directions, and the mode
CHECK keeps the ladder closed."""

import secrets
from typing import Any
from uuid import UUID

import pytest
from api.tests.fixtures.pg import refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_template(session: AsyncSession, company_id: UUID, **overrides: Any) -> Any:
  cols: dict[str, Any] = {
    "company_id": company_id,
    "counterparty_name": f"acme {secrets.token_hex(3)}",
    "debit_account": "6540",
    "credit_account": "1930",
    **overrides,
  }
  keys = list(cols)
  return (
    (
      await session.execute(
        text(f"""
          INSERT INTO categorization_templates ({", ".join(keys)}) VALUES ({", ".join(f":{k}" for k in keys)})
          RETURNING id, mode, is_active, paused_at, corrections
        """),
        cols,
      )
    )
    .mappings()
    .one()
  )


async def read_template(session: AsyncSession, template_id: UUID) -> Any:
  return (
    (await session.execute(text("SELECT mode, is_active, paused_at, corrections FROM categorization_templates WHERE id = :id"), {"id": template_id}))
    .mappings()
    .one()
  )


async def update(session: AsyncSession, sql: str, template_id: UUID) -> None:
  await session.execute(text(sql), {"id": template_id})


class TestCategorizationTemplatesRulesLadder:
  async def test_a_new_template_proposes_with_zero_corrections(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    row = await insert_template(session, s.company_id)
    assert row["mode"] == "propose"
    assert row["is_active"] is True
    assert row["paused_at"] is None
    assert row["corrections"] == 0

  async def test_soft_deleting_through_is_active_reads_as_paused(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    row = await insert_template(session, s.company_id)
    await update(session, "UPDATE categorization_templates SET is_active = false WHERE id = :id", row["id"])
    after = await read_template(session, row["id"])
    assert after["mode"] == "paused"
    assert after["is_active"] is False
    assert after["paused_at"] is not None

  async def test_pausing_through_mode_stops_the_engine_from_matching_resuming_restarts_it(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    row = await insert_template(session, s.company_id)
    await update(session, "UPDATE categorization_templates SET mode = 'paused' WHERE id = :id", row["id"])
    after = await read_template(session, row["id"])
    assert after["is_active"] is False
    assert after["paused_at"] is not None

    await update(session, "UPDATE categorization_templates SET mode = 'propose' WHERE id = :id", row["id"])
    after = await read_template(session, row["id"])
    assert after["is_active"] is True
    assert after["paused_at"] is None

  async def test_re_activating_a_soft_deleted_template_puts_it_back_on_the_ladder_as_propose(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    row = await insert_template(session, s.company_id, is_active=False)
    assert row["mode"] == "paused"
    await update(session, "UPDATE categorization_templates SET is_active = true WHERE id = :id", row["id"])
    after = await read_template(session, row["id"])
    assert after["mode"] == "propose"
    assert after["paused_at"] is None

  async def test_rejects_modes_outside_the_ladder(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with refused(session, "categorization_templates_mode_check"):
      await insert_template(session, s.company_id, mode="manual")
