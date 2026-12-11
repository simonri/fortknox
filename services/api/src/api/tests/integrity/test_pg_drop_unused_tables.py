"""Port of tests/pg/drop-unused-tables.pg.test.ts (migration 20261012100400).

Six never-used tables, the prod-only journal_entry_lines.cost_center_id/project_id columns and the retired bookkeeping
digest are gone, and account erasure, which used to delete from extension_toggles, still runs. Fortknox never created
the six tables or the digest; the erasure runs against the kept SQL function erase_user_personal_data.
"""

from uuid import uuid4

import pytest
from api.tests.fixtures.pg import insert_user, refused, scalar
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.types import Text

pytestmark = pytest.mark.asyncio

DROPPED_TABLES = [
  "tax_table_rates",
  "extension_toggles",
  "metered_events",
  "connector_peppol_submissions",
  "cost_centers",
  "projects",
]


async def columns_of(session: AsyncSession, table: str) -> list[str]:
  rows = await session.execute(
    text("SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' AND table_name = :t"),
    {"t": table},
  )
  return list(rows.scalars())


class TestDropUnusedTables:
  async def test_drops_the_six_tables(self, session: AsyncSession) -> None:
    rows = await session.execute(
      text("SELECT name, to_regclass('public.' || name)::text AS reg FROM unnest(:names) AS name").bindparams(
        bindparam("names", type_=ARRAY(Text()))
      ),
      {"names": DROPPED_TABLES},
    )
    assert [row.name for row in rows if row.reg is not None] == []

  async def test_keeps_the_live_text_dimension_columns_on_journal_entry_lines(self, session: AsyncSession) -> None:
    cols = await columns_of(session, "journal_entry_lines")
    assert {"cost_center", "project"} <= set(cols)
    assert "cost_center_id" not in cols
    assert "project_id" not in cols

  async def test_removes_the_digest_toggle_its_dedup_index_and_its_notification_type(self, session: AsyncSession) -> None:
    assert "email_digest_enabled" not in await columns_of(session, "notification_settings")
    assert await scalar(session, "SELECT to_regclass('public.idx_notification_log_bookkeeping_digest_dedup')::text") is None

    user_id = await insert_user(session)
    async with refused(session, match="notification_log_notification_type_check"):
      await session.execute(
        text("""
          INSERT INTO public.notification_log (user_id, notification_type, reference_id, days_before)
          VALUES (:u, 'bookkeeping_digest', :r, 0)
        """),
        {"u": user_id, "r": uuid4()},
      )

  async def test_still_erases_an_account_end_to_end(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    await session.execute(text("INSERT INTO public.notification_settings (user_id) VALUES (:u)"), {"u": user_id})
    await session.execute(text("SELECT public.erase_user_personal_data(:u)"), {"u": user_id})
    assert await scalar(session, "SELECT count(*)::int FROM public.notification_settings WHERE user_id = :u", u=user_id) == 0

    definition = await scalar(session, "SELECT pg_get_functiondef('public.erase_user_personal_data(uuid)'::regprocedure)")
    assert "extension_toggles" not in definition
