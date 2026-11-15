"""Port of tests/pg/bfl-retention-expiry.pg.test.ts: fiscal_periods.retention_expires_at (BFL 7 kap. 2 §)."""

from datetime import date

import pytest
from api.tests.fixtures.pg import insert_company, insert_fiscal_period, insert_user, scalar
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

EXPIRY = "SELECT retention_expires_at FROM fiscal_periods WHERE id = :id"


async def _company(session: AsyncSession):
  user_id = await insert_user(session)
  return user_id, await insert_company(session, user_id)


class TestBflRetentionExpiry:
  async def test_runs_the_corrected_retention_trigger_after_the_original_migration_017_trigger(self, session: AsyncSession) -> None:
    rows = await session.execute(
      text("""
        SELECT t.tgname, pg_get_triggerdef(t.oid) FROM pg_trigger t
        WHERE t.tgrelid = 'public.fiscal_periods'::regclass AND NOT t.tgisinternal
          AND t.tgname IN ('calculate_retention_expiry', 'zz_set_bfl_retention_expiry', 'enforce_period_start_day')
        ORDER BY t.tgname
      """)
    )
    assert [tuple(r) for r in rows] == [
      (
        "calculate_retention_expiry",
        "CREATE TRIGGER calculate_retention_expiry BEFORE INSERT OR UPDATE ON public.fiscal_periods FOR EACH ROW EXECUTE FUNCTION calculate_retention_expiry()",
      ),
      (
        "enforce_period_start_day",
        "CREATE TRIGGER enforce_period_start_day BEFORE INSERT OR UPDATE OF company_id, period_start ON public.fiscal_periods FOR EACH ROW EXECUTE FUNCTION enforce_first_of_month_for_subsequent_periods()",
      ),
      (
        "zz_set_bfl_retention_expiry",
        "CREATE TRIGGER zz_set_bfl_retention_expiry BEFORE INSERT OR UPDATE ON public.fiscal_periods FOR EACH ROW EXECUTE FUNCTION set_bfl_retention_expiry()",
      ),
    ]

  async def test_retains_a_fiscal_year_through_the_end_of_the_seventh_following_calendar_year(self, session: AsyncSession) -> None:
    user_id, company_id = await _company(session)
    period_id = await insert_fiscal_period(
      session, user_id, company_id, period_start=date(2025, 7, 1), period_end=date(2026, 6, 30), name="2025/2026"
    )
    assert await scalar(session, EXPIRY, id=period_id) == date(2034, 1, 1)

  async def test_recalculates_the_first_allowed_deletion_date_when_an_open_period_end_changes(self, session: AsyncSession) -> None:
    user_id, company_id = await _company(session)
    period_id = await insert_fiscal_period(session, user_id, company_id)
    await session.execute(text("UPDATE fiscal_periods SET period_end = '2027-03-31' WHERE id = :id"), {"id": period_id})
    assert await scalar(session, EXPIRY, id=period_id) == date(2035, 1, 1)

  async def test_does_not_restore_the_old_expiry_calculation_on_unrelated_updates(self, session: AsyncSession) -> None:
    user_id, company_id = await _company(session)
    period_id = await insert_fiscal_period(
      session, user_id, company_id, period_start=date(2025, 7, 1), period_end=date(2026, 6, 30), name="2025/2026"
    )
    await session.execute(text("UPDATE fiscal_periods SET name = 'Updated 2025/2026' WHERE id = :id"), {"id": period_id})
    assert await scalar(session, EXPIRY, id=period_id) == date(2034, 1, 1)

  async def test_allows_retention_backfills_when_a_historical_mid_month_start_is_unchanged(self, session: AsyncSession) -> None:
    user_id, company_id = await _company(session)
    historical = await insert_fiscal_period(
      session, user_id, company_id, period_start=date(2025, 10, 20), period_end=date(2025, 12, 31), name="Historical period"
    )
    # Adding an earlier period makes the existing mid-month row match the historical state that used to abort
    # unrelated fiscal-period updates.
    await insert_fiscal_period(session, user_id, company_id, period_start=date(2024, 1, 1), period_end=date(2024, 12, 31), name="Earlier period")
    await session.execute(
      text("UPDATE fiscal_periods SET retention_expires_at = make_date(extract(year FROM period_end)::integer + 8, 1, 1) WHERE id = :id"),
      {"id": historical},
    )
    assert await scalar(session, EXPIRY, id=historical) == date(2033, 1, 1)
