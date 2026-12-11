"""Port of tests/pg/stockholm-today.pg.test.ts: public.stockholm_today() (Accounted migration
20261101120100_stockholm_today, kept SQL, sql_keep) is today in SQL, the twin of today_iso_stockholm. The functions'
own tests stand on a chosen day, each in its own file.

The session-date sweep keeps Accounted's list of functions that still read CURRENT_DATE, each with why. Four of them
are Python ports in Fortknox (python_service: redact_expired_invoice_delivery_pii, package_open_obligations,
save_bank_account_selection, delete_last_voucher), so no SQL function of theirs is left to read it: the sweep expects
the three that stayed SQL, and that none of the four exists in SQL.

The grants half of the signed-in case (anon may not EXECUTE, authenticated and service_role may) has no counterpart:
Fortknox has no database roles (PLAN 4.1 step 4). Its other half runs under as_user.
"""

import pytest
from api.tests.fixtures.pg import as_user, insert_user, scalar
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ON_THE_SESSION_DATE: dict[str, str] = {
  "block_document_deletion": "retention expiry, an enforcement trigger: the UTC date only holds on longer",
  "enforce_retention_journal_entries": "retention expiry, an enforcement trigger: the UTC date only holds on longer",
  "enforce_invoice_delivery_immutability": "retention expiry of delivery PII: the UTC date only holds on longer",
  "redact_expired_invoice_delivery_pii": "retention expiry of delivery PII, its cron runs at 03:15 UTC",
  "package_open_obligations": "an employment ended today still counts: the UTC date only holds on longer",
  "save_bank_account_selection": "mirrors the provider cursor, checked against UTC midnight in the Enable Banking handler",
  "delete_last_voucher": "one word left, once the open restatement of the function has landed",
}
PYTHON_PORTS = {"redact_expired_invoice_delivery_pii", "package_open_obligations", "save_bank_account_selection", "delete_last_voucher"}


class TestStockholmToday:
  @pytest.mark.parametrize("zone", ["UTC", "Pacific/Kiritimati", "Etc/GMT+12"])
  async def test_is_the_swedish_day_in_session_zone(self, session: AsyncSession, zone: str) -> None:
    async with session.begin_nested():
      await session.execute(text(f"SET LOCAL TIME ZONE '{zone}'"))
      row = (
        await session.execute(text("SELECT public.stockholm_today()::text AS today, (now() AT TIME ZONE 'Europe/Stockholm')::date::text AS swedish"))
      ).one()
      assert row.today == row.swedish

  async def test_differs_from_current_date_where_the_session_is_on_another_day(self, session: AsyncSession) -> None:
    # 26 hours apart, so never on one date: at least one is not on the Swedish day.
    dates: list[str] = []
    for zone in ("Pacific/Kiritimati", "Etc/GMT+12"):
      await session.execute(text(f"SET LOCAL TIME ZONE '{zone}'"))
      dates.append(await scalar(session, "SELECT CURRENT_DATE::text"))
    today = await scalar(session, "SELECT public.stockholm_today()::text")
    assert any(d != today for d in dates)

  async def test_runs_for_a_signed_in_user_whose_rpcs_read_it(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    async with as_user(session, user_id):
      assert await scalar(session, "SELECT public.stockholm_today()") is not None


class TestTheSessionDateInSql:
  async def test_is_read_only_by_the_functions_that_say_why(self, session: AsyncSession) -> None:
    rows = (
      (
        await session.execute(
          text(r"""
            SELECT DISTINCT p.proname
              FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
             WHERE n.nspname = 'public' AND p.prosrc ~* '\mcurrent_date\M'
             ORDER BY 1
          """)
        )
      )
      .scalars()
      .all()
    )
    assert list(rows) == sorted(set(ON_THE_SESSION_DATE) - PYTHON_PORTS)
    python_ported_in_sql = (
      (
        await session.execute(
          text("SELECT proname FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname = ANY(:names)"), {"names": list(PYTHON_PORTS)}
        )
      )
      .scalars()
      .all()
    )
    assert python_ported_in_sql == []
