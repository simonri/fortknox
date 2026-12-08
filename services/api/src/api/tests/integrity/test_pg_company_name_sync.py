"""Port of tests/pg/company-name-sync.pg.test.ts (20261015201209_sync_company_name_from_settings.sql, crm#1209).

The company's name lives on company_settings.company_name (what Inställningar edits) and on companies.name (what the
inbox address, payslips, AGI and payment files read). The company_settings_sync_company_name trigger
(sync_company_name_from_settings, kept SQL) carries a rename across. Pinned here:

- run: a rename through the settings row, as the owner, renames the company too and leaves the active inbox address as
  it is; a blank or NULL settings name never overwrites companies.name; inserting a settings row brings
  companies.name along; a save that carries an unchanged name writes nothing to companies when they agree, and heals
  a row that had drifted; "Skapa ny inkorgsadress" (api.supplier_invoices.service.rotate_company_inbox) slugs the
  current name.
- needs_stub: the migration reset's replacement takes the settings name, on import_export's
  api.migration_providers.service.reset_company_for_migration.
- dropped (2 cases and the backfill halves of a third): "backfill: syncs a drifted company ... idempotent", "backfill:
  leaves archived companies and blank settings names alone" and the backfill run in "never touches a migration reset
  source" replay the migration's one-time UPDATE over rows written before the trigger existed. Fortknox starts with
  the trigger in its schema and ships no backfill (as test_pg_kontantmetod_cutoff_unique).
"""

import re
from uuid import UUID

import pytest
from api.migration_providers.service import reset_company_for_migration
from api.supplier_invoices.service import rotate_company_inbox
from api.tests.fixtures.pg import as_user, insert_company, insert_company_member, insert_user, seed_company, step
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_settings(session: AsyncSession, user_id: UUID, company_id: UUID, company_name: str | None) -> None:
  await session.execute(
    text("""
      INSERT INTO company_settings (user_id, company_id, entity_type, company_name, org_number, onboarding_complete, onboarding_step)
      VALUES (:u, :c, 'aktiebolag', :n, '5590000001', true, 4)
    """),
    {"u": user_id, "c": company_id, "n": company_name},
  )


async def drift_company_name(session: AsyncSession, company_id: UUID, stale_name: str) -> None:
  """Simulate the pre-migration state: companies.name left behind."""
  await session.execute(text("UPDATE companies SET name = :n WHERE id = :c"), {"c": company_id, "n": stale_name})


async def company_row(session: AsyncSession, company_id: UUID) -> tuple[str, str]:
  """The name and the row version (ctid, xmin): a write, even in this transaction, makes a new version."""
  row = (await session.execute(text("SELECT name, ctid::text || '/' || xmin::text AS version FROM companies WHERE id = :c"), {"c": company_id})).one()
  return row.name, row.version


async def company_name(session: AsyncSession, company_id: UUID) -> str:
  return (await company_row(session, company_id))[0]


async def inbox_addresses(session: AsyncSession, company_id: UUID) -> list[tuple[str, str]]:
  rows = await session.execute(text("SELECT local_part, status FROM company_inboxes WHERE company_id = :c ORDER BY created_at, local_part"), {"c": company_id})
  return [(r.local_part, r.status) for r in rows]


class TestCompanyNameSync:
  async def test_a_rename_by_the_owner_renames_the_company_and_keeps_the_inbox_address(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_settings(session, s.user_id, s.company_id, "Test AB")
    inbox_before = await inbox_addresses(session, s.company_id)
    assert len(inbox_before) == 1
    assert re.fullmatch(r"test-ab-[a-z0-9]{4}", inbox_before[0][0])

    async with as_user(session, s.user_id):
      updated = (
        await session.execute(text("UPDATE company_settings SET company_name = 'Nytt Namn AB' WHERE company_id = :c RETURNING company_id"), {"c": s.company_id})
      ).all()
      assert len(updated) == 1
      assert await company_name(session, s.company_id) == "Nytt Namn AB"
      assert await inbox_addresses(session, s.company_id) == inbox_before

  async def test_never_overwrites_companies_name_with_a_blank_or_null_settings_name(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_settings(session, s.user_id, s.company_id, None)
    assert await company_name(session, s.company_id) == "Test AB"

    async with as_user(session, s.user_id):
      await session.execute(text("UPDATE company_settings SET company_name = '   ' WHERE company_id = :c"), {"c": s.company_id})
      assert await company_name(session, s.company_id) == "Test AB"
      await session.execute(text("UPDATE company_settings SET company_name = NULL WHERE company_id = :c"), {"c": s.company_id})
      assert await company_name(session, s.company_id) == "Test AB"

  async def test_brings_companies_name_along_when_the_settings_row_is_inserted(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id, name="Mitt företag")
    await insert_company_member(session, company_id, user_id, "owner")

    await insert_settings(session, user_id, company_id, "Registrerat Namn AB")

    assert await company_name(session, company_id) == "Registrerat Namn AB"

  async def test_writes_nothing_to_companies_when_an_unchanged_name_is_saved_and_heals_a_drifted_row(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_settings(session, s.user_id, s.company_id, "Samma Namn AB")
    before = await company_row(session, s.company_id)
    assert before[0] == "Samma Namn AB"

    async with as_user(session, s.user_id):
      # The settings form sends every field on every save. Its own subtransaction: a write would leave a new xmin too.
      await step(session, text("UPDATE company_settings SET company_name = 'Samma Namn AB', city = 'Uppsala' WHERE company_id = :c"), {"c": s.company_id})
      # No new row version: the companies row was neither written nor locked.
      assert await company_row(session, s.company_id) == before

    await drift_company_name(session, s.company_id, "Gammalt Namn AB")
    async with as_user(session, s.user_id):
      await session.execute(text("UPDATE company_settings SET company_name = 'Samma Namn AB' WHERE company_id = :c"), {"c": s.company_id})
      assert await company_name(session, s.company_id) == "Samma Namn AB"

  async def test_a_new_inbox_address_after_a_rename_carries_the_current_name(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_settings(session, s.user_id, s.company_id, "Test AB")

    async with as_user(session, s.user_id):
      await session.execute(text("UPDATE company_settings SET company_name = 'Forthright Öst AB' WHERE company_id = :c"), {"c": s.company_id})
      row = await rotate_company_inbox(session, s.company_id)
    assert row["status"] == "active"
    assert re.fullmatch(r"forthright-ost-ab-[a-z0-9]{4}", row["local_part"])

  @pytest.mark.needs_stub("api.migration_providers.service.reset_company_for_migration")
  async def test_a_migration_reset_replacement_takes_the_settings_name(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_settings(session, s.user_id, s.company_id, "Reset AB")
    await drift_company_name(session, s.company_id, "Före Omstart AB")

    async with as_user(session, s.user_id):
      result = await reset_company_for_migration(
        session,
        s.company_id,
        confirmed_name="Reset AB",
        reason="The first migration used the wrong fiscal periods.",
        confirm_no_filed_declarations=True,
        confirm_retained_archive=True,
      )
    assert result["ok"] is True
    # The replacement row is created from the stale companies.name; its settings copy brings the current name along.
    assert await company_name(session, result["replacement_company_id"]) == "Reset AB"
    assert await company_name(session, s.company_id) == "Före Omstart AB"
