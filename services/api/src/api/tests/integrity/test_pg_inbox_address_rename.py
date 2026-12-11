"""Port of tests/pg/inbox-address-rename.pg.test.ts: a renamed company gets an inbox address with its current name
without losing the mail its suppliers still send to the old one (Accounted migration 20261021001100).

rename_company_inbox is a python_service RPC purchasing ports with inbox-provisioning.ts; until then its cases run
against the stub in api.supplier_invoices.service (needs_stub). rotate_company_inbox is the purchasing port at the
previous pin: retiring the 'previous' addresses with the active one is the open purchasing delta, so that case holds
the code to the pin (behind_pin); its 'previous' row is inserted directly rather than by a rename, as the reset case
does. reset_company_for_migration is import_export's stub; the reset case waits for it, and a further case runs its
inbox half now: the kept company_inboxes_previous_follow_active trigger, fired by moving the active row. The kept
status CHECK is checked as in the TS. 'is executable by authenticated and service_role only' is dropped under PLAN
4.1 step 4 (EXECUTE grants; Fortknox has no database roles, and the trigger function is not callable as an RPC).

Accounted seeded each company in a transaction of its own, so the seeded address was older than the renamed one; here
the test is one transaction and created_at ties, so the seed dates the provisioned address a minute back.
"""

import re
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

import pytest
from api.migration_providers.service import reset_company_for_migration
from api.supplier_invoices.inbox_provisioning import rotate_company_inbox
from api.supplier_invoices.service import rename_company_inbox
from api.tests.fixtures.pg import Seeded, as_user, insert_company, insert_company_member, insert_user, refused, seed_company
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

RENAME = pytest.mark.needs_stub("api.supplier_invoices.service.rename_company_inbox")
RESET = pytest.mark.needs_stub("api.migration_providers.service.reset_company_for_migration")
ROTATION_AT_PIN = behind_pin("db_objects", "function:rotate_company_inbox", "rotate_company_inbox retires the previous addresses too")


async def inbox_rows(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("""
      SELECT local_part, status, deprecated_at::text AS deprecated_at FROM company_inboxes
      WHERE company_id = :c ORDER BY created_at, local_part
    """),
    {"c": company_id},
  )
  return [dict(row) for row in rows.mappings()]


async def seeded(session: AsyncSession) -> Seeded:
  world = await seed_company(session)
  await session.execute(text("UPDATE company_inboxes SET created_at = created_at - interval '1 minute' WHERE company_id = :c"), {"c": world.company_id})
  return world


async def rename_company(session: AsyncSession, company_id: UUID, name: str) -> None:
  await session.execute(text("UPDATE companies SET name = :n WHERE id = :c"), {"c": company_id, "n": name})


async def sql_state(session: AsyncSession, call: Callable[[], Awaitable[Any]]) -> str | None:
  """The SQLSTATE a call fails with, or None when it succeeds (the TS's savepoint helper)."""
  try:
    async with session.begin_nested():
      await call()
  except DBAPIError as err:
    state = getattr(err, "sqlstate", None) or getattr(getattr(err.orig, "__cause__", None), "sqlstate", None)
    return state or "unknown"
  return None


class TestInboxAddressRename:
  @RENAME
  async def test_turns_the_active_address_into_a_previous_one_and_mints_one_with_the_current_name(self, session: AsyncSession) -> None:
    world = await seeded(session)
    [original] = await inbox_rows(session, world.company_id)
    assert re.fullmatch(r"test-ab-[a-z0-9]{4}", original["local_part"])
    await rename_company(session, world.company_id, "Nytt Namn Öst AB")

    async with as_user(session, world.user_id):
      row = await rename_company_inbox(session, world.company_id)
      assert row["status"] == "active"
      assert row["slug_seed"] == "nytt-namn-ost-ab"
      assert re.fullmatch(r"nytt-namn-ost-ab-[a-z0-9]{4}", row["local_part"])

      assert await inbox_rows(session, world.company_id) == [
        {"local_part": original["local_part"], "status": "previous", "deprecated_at": None},
        {"local_part": row["local_part"], "status": "active", "deprecated_at": None},
      ]

  @RENAME
  async def test_refuses_when_the_address_already_carries_the_company_name(self, session: AsyncSession) -> None:
    world = await seeded(session)
    before = await inbox_rows(session, world.company_id)

    async with as_user(session, world.user_id):
      assert await sql_state(session, lambda: rename_company_inbox(session, world.company_id)) == "PT409"
      assert await inbox_rows(session, world.company_id) == before

  @RENAME
  async def test_refuses_a_company_without_an_active_address(self, session: AsyncSession) -> None:
    world = await seeded(session)
    await rename_company(session, world.company_id, "Annat Namn AB")
    await session.execute(text("UPDATE company_inboxes SET status = 'deprecated', deprecated_at = now() WHERE company_id = :c"), {"c": world.company_id})

    async with as_user(session, world.user_id):
      assert await sql_state(session, lambda: rename_company_inbox(session, world.company_id)) == "P0002"

  @RENAME
  async def test_refuses_members_below_admin_and_outsiders(self, session: AsyncSession) -> None:
    world = await seeded(session)
    await rename_company(session, world.company_id, "Annat Namn AB")
    member = await insert_user(session)
    await insert_company_member(session, world.company_id, member, "member")
    outsider = await insert_user(session)
    before = await inbox_rows(session, world.company_id)

    for user_id in (member, outsider):
      async with as_user(session, user_id):
        assert await sql_state(session, lambda: rename_company_inbox(session, world.company_id)) == "42501"
    assert await inbox_rows(session, world.company_id) == before

  @ROTATION_AT_PIN
  async def test_rotation_retires_the_previous_addresses_together_with_the_active_one(self, session: AsyncSession) -> None:
    world = await seeded(session)
    await session.execute(
      text("""
        INSERT INTO company_inboxes (company_id, local_part, slug_seed, status)
        VALUES (:c, 'tidigare-namn-ab-' || substr(md5(random()::text), 1, 4), 'tidigare-namn-ab', 'previous')
      """),
      {"c": world.company_id},
    )

    async with as_user(session, world.user_id):
      renamed = await inbox_rows(session, world.company_id)
      row = await rotate_company_inbox(session, world.company_id)

      after = await inbox_rows(session, world.company_id)
      assert [r["local_part"] for r in after if r["status"] == "active"] == [row["local_part"]]
      for earlier in renamed:
        now = next(r for r in after if r["local_part"] == earlier["local_part"])
        assert now["status"] == "deprecated"
        assert now["deprecated_at"] is not None
      assert not any(r["status"] == "previous" for r in after)

  @RESET
  async def test_moves_the_previous_addresses_with_the_active_one_in_a_migration_reset(self, session: AsyncSession) -> None:
    world = await seeded(session)
    # A rename kept an earlier address; the display name the reset asks for stays 'Test AB'.
    await session.execute(
      text("""
        INSERT INTO company_inboxes (company_id, local_part, slug_seed, status)
        VALUES (:c, 'tidigare-namn-ab-' || substr(md5(random()::text), 1, 4), 'tidigare-namn-ab', 'previous')
      """),
      {"c": world.company_id},
    )
    before = await inbox_rows(session, world.company_id)
    assert sorted(r["status"] for r in before) == ["active", "previous"]

    async with as_user(session, world.user_id):
      result = await reset_company_for_migration(
        session,
        world.company_id,
        confirmed_name="Test AB",
        reason="The first migration used the wrong fiscal periods.",
        confirm_no_filed_declarations=True,
        confirm_retained_archive=True,
      )
    assert result["ok"] is True
    replacement_id = result["replacement_company_id"]

    assert await inbox_rows(session, world.company_id) == []
    moved = await inbox_rows(session, replacement_id)
    assert sorted((r["local_part"], r["status"]) for r in moved) == sorted((r["local_part"], r["status"]) for r in before)

  async def test_the_previous_addresses_follow_the_active_one_to_another_company(self, session: AsyncSession) -> None:
    world = await seeded(session)
    await session.execute(
      text("""
        INSERT INTO company_inboxes (company_id, local_part, slug_seed, status)
        VALUES (:c, 'tidigare-namn-ab-' || substr(md5(random()::text), 1, 4), 'tidigare-namn-ab', 'previous'),
               (:c, 'gammal-ab-' || substr(md5(random()::text), 1, 4), 'gammal-ab', 'deprecated')
      """),
      {"c": world.company_id},
    )
    before = await inbox_rows(session, world.company_id)
    replacement = await insert_company(session, world.user_id)
    await session.execute(text("DELETE FROM company_inboxes WHERE company_id = :r"), {"r": replacement})

    await session.execute(
      text("UPDATE company_inboxes SET company_id = :r WHERE company_id = :c AND status = 'active'"), {"c": world.company_id, "r": replacement}
    )

    moved = await inbox_rows(session, replacement)
    assert sorted((r["local_part"], r["status"]) for r in moved) == sorted((r["local_part"], r["status"]) for r in before if r["status"] != "deprecated")
    assert [r["status"] for r in await inbox_rows(session, world.company_id)] == ["deprecated"]

  async def test_accepts_previous_as_a_status_and_still_refuses_an_unknown_one(self, session: AsyncSession) -> None:
    world = await seeded(session)
    insert = text("""
      INSERT INTO company_inboxes (company_id, local_part, slug_seed, status)
      VALUES (:c, 'status-check-' || substr(md5(random()::text), 1, 6), 'status-check', :s)
    """)
    async with session.begin_nested():
      await session.execute(insert, {"c": world.company_id, "s": "previous"})
    async with refused(session) as refusal:
      await session.execute(insert, {"c": world.company_id, "s": "alias"})
    assert refusal.sqlstate == "23514"
