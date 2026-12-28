"""Port of tests/pg/reminders-automatic-mode.pg.test.ts (3 cases): automatic reminders (migration
20261027120300_reminders_automatic_mode.sql). Only the system sets company_settings.reminders_automatic_at/by, and turning
reminders off turns automatic off with them. `withUserContext` is `as_user` (the app.* session context)."""

from datetime import datetime
from uuid import UUID

import pytest
from api.tests.fixtures.pg import Seeded, as_user, seed_company, set_active_company, step
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def seed_settings(session: AsyncSession) -> Seeded:
  seeded = await seed_company(session)
  await step(
    session,
    text("INSERT INTO company_settings (user_id, company_id, send_invoice_reminders) VALUES (:u, :c, true)"),
    {"u": seeded.user_id, "c": seeded.company_id},
  )
  return seeded


async def set_automatic(session: AsyncSession, seeded: Seeded) -> None:
  await step(
    session,
    text("UPDATE company_settings SET reminders_automatic_at = now(), reminders_automatic_by = :u WHERE company_id = :c"),
    {"u": seeded.user_id, "c": seeded.company_id},
  )


async def turn_reminders_off(session: AsyncSession, seeded: Seeded) -> None:
  await step(session, text("UPDATE company_settings SET send_invoice_reminders = false WHERE company_id = :c"), {"c": seeded.company_id})


async def automatic_of(session: AsyncSession, seeded: Seeded) -> tuple[datetime | None, UUID | None]:
  row = await session.execute(
    text("SELECT reminders_automatic_at, reminders_automatic_by FROM company_settings WHERE company_id = :c"), {"c": seeded.company_id}
  )
  at, by = row.one()
  return at, by


class TestRemindersAutomaticAt:
  async def test_is_set_by_the_system_and_cleared_when_reminders_are_turned_off(self, session: AsyncSession) -> None:
    seeded = await seed_settings(session)
    await set_automatic(session, seeded)
    at, by = await automatic_of(session, seeded)
    assert at is not None
    assert by == seeded.user_id

    await turn_reminders_off(session, seeded)
    assert await automatic_of(session, seeded) == (None, None)

  async def test_stays_off_while_reminders_are_off(self, session: AsyncSession) -> None:
    seeded = await seed_settings(session)
    await turn_reminders_off(session, seeded)
    await set_automatic(session, seeded)
    assert await automatic_of(session, seeded) == (None, None)

  async def test_ignores_a_members_own_write_to_it(self, session: AsyncSession) -> None:
    seeded = await seed_settings(session)
    await set_active_company(session, seeded.user_id, seeded.company_id)
    async with as_user(session, seeded.user_id, seeded.company_id):
      await set_automatic(session, seeded)
      assert await automatic_of(session, seeded) == (None, None)
