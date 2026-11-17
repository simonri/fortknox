"""Port of src/lib/packs/__tests__/sync.test.ts (7 cases) against api.bookkeeping.packs.sync_system_packs, on the real
booking_template_library table.

The TS fed a mocked Supabase the system rows and recorded the inserts, updates and deletes. Here each case first
replaces the reference data's system rows with the case's own (inside the test's transaction), runs the sync, and reads
what the table holds afterwards; the audit_log rows the table's audit trigger writes count the writes.
"""

import json
from typing import Any
from uuid import uuid4

import pytest
from api.bookkeeping.packs import load_packs, pack_to_library_row, sync_system_packs
from api.tests.fixtures.pg import scalar
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def system_rows(session: AsyncSession, rows: list[dict[str, Any]]) -> None:
  """The system rows the case starts from (the reference data's are removed first)."""
  await session.execute(text("DELETE FROM booking_template_library WHERE is_system = true"))
  for row in rows:
    await session.execute(
      text("""
        INSERT INTO booking_template_library (id, name, description, category, entity_type, is_system, lines, pack_slug, is_active)
        VALUES (CAST(:id AS uuid), :name, :description, :category, :entity_type, true, CAST(:lines AS jsonb), :pack_slug, :is_active)
      """),
      {**row, "lines": json.dumps(row["lines"])},
    )


async def writes(session: AsyncSession) -> dict[str, int]:
  """The audited writes to booking_template_library since the case began (INSERT/UPDATE/DELETE)."""
  rows = (
    await session.execute(
      text("SELECT action, count(*) FROM audit_log WHERE table_name = 'booking_template_library' AND created_at >= now() GROUP BY action")
    )
  ).all()
  return {str(action): int(count) for action, count in rows}


def matching_rows() -> list[dict[str, Any]]:
  """Rows that exactly match what the packs want."""
  return [
    {"id": str(uuid4()), "pack_slug": p.pack.meta.slug, **{k: v for k, v in pack_to_library_row(p.pack).items() if k != "is_system"}, "is_active": True}
    for p in load_packs().packs
  ]


def orphan(slug: str | None, *, active: bool, name: str = "x") -> dict[str, Any]:
  return {"id": str(uuid4()), "pack_slug": slug, "name": name, "description": "", "category": "other", "entity_type": "all", "lines": [], "is_active": active}


class TestSyncSystemPacks:
  async def test_inserts_packs_that_have_no_row_yet(self, session: AsyncSession) -> None:
    await system_rows(session, [])
    r = await sync_system_packs(session, dry_run=True)
    assert r.errors == []
    assert len(r.inserted) > 0
    assert r.updated == []
    # dry_run: nothing written.
    assert await scalar(session, "SELECT count(*) FROM booking_template_library WHERE is_system") == 0

  async def test_is_idempotent_a_database_already_matching_the_packs_produces_no_writes(self, session: AsyncSession) -> None:
    await system_rows(session, [])
    planned = await sync_system_packs(session, dry_run=True)
    await system_rows(session, matching_rows())
    before = await writes(session)
    r = await sync_system_packs(session)
    assert len(r.unchanged) == len(planned.inserted)
    assert (r.inserted, r.updated, r.retired) == ([], [], [])
    assert await writes(session) == before

  async def test_updates_a_row_whose_content_drifted_from_its_pack(self, session: AsyncSession) -> None:
    rows = matching_rows()
    rows[0]["description"] = "stale text that no pack says"
    await system_rows(session, rows)
    r = await sync_system_packs(session)
    assert r.updated == [rows[0]["pack_slug"]]
    assert await scalar(session, "SELECT description FROM booking_template_library WHERE id = CAST(:id AS uuid)", id=rows[0]["id"]) != rows[0]["description"]
    changed = await scalar(
      session, "SELECT count(*) FROM audit_log WHERE table_name = 'booking_template_library' AND action = 'UPDATE' AND created_at >= now()"
    )
    assert changed == 1

  async def test_retires_an_orphan_rather_than_deleting_it_to_protect_usage_history(self, session: AsyncSession) -> None:
    rows = matching_rows()
    gone = orphan("a-pack-that-no-longer-exists", active=True, name="Gammal mall")
    await system_rows(session, [*rows, gone])
    before = await writes(session)
    r = await sync_system_packs(session)
    assert r.retired == ["a-pack-that-no-longer-exists"]
    # booking_template_usage.template_id is ON DELETE CASCADE: deleting would wipe every company's usage of it.
    assert await scalar(session, "SELECT is_active FROM booking_template_library WHERE id = CAST(:id AS uuid)", id=gone["id"]) is False
    after = await writes(session)
    assert after.get("DELETE", 0) == before.get("DELETE", 0)
    assert after.get("UPDATE", 0) == before.get("UPDATE", 0) + 1

  async def test_does_not_re_retire_an_already_inactive_orphan(self, session: AsyncSession) -> None:
    await system_rows(session, [orphan("gone", active=False)])
    r = await sync_system_packs(session, dry_run=True)
    assert r.retired == []

  async def test_refuses_to_write_anything_when_the_catalogue_is_empty(self, session: AsyncSession) -> None:
    # A packs/ directory that did not make it into the deploy must never read as "retire every system template".
    await system_rows(session, [])
    r = await sync_system_packs(session, root="/nonexistent-root")
    assert "refusing to retire" in r.errors[0]
    assert r.inserted == []
    assert await scalar(session, "SELECT count(*) FROM booking_template_library WHERE is_system") == 0

  async def test_ignores_system_rows_that_carry_no_slug(self, session: AsyncSession) -> None:
    await system_rows(session, [orphan(None, active=True, name="Oadopterad")])
    r = await sync_system_packs(session, dry_run=True)
    assert r.retired == []
