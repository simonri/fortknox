"""Port of tests/pg/fx-revaluation-monthly-setting.pg.test.ts: company_settings.fx_revaluation_monthly, the monthly
currency revaluation option (20261027180105)."""

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def test_exists_is_not_null_and_defaults_to_false_so_no_company_changes_on_deploy(session: AsyncSession) -> None:
  rows = (
    (
      await session.execute(
        text("""
          SELECT is_nullable, column_default, data_type
            FROM information_schema.columns
           WHERE table_schema = 'public' AND table_name = 'company_settings' AND column_name = 'fx_revaluation_monthly'
        """)
      )
    )
    .mappings()
    .all()
  )
  assert [dict(r) for r in rows] == [{"is_nullable": "NO", "column_default": "false", "data_type": "boolean"}]
