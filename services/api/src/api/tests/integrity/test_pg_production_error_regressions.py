"""Port of tests/pg/production-error-regressions.pg.test.ts.

The two processing_event_types cases read the seeded catalog (0002_reference_data). get_account_period_activity is a
platform python_service RPC, ported as api.common.gl_lines.get_account_period_activity. get_vat_ruta_source_lines is
vat's; while tax's and invoicing's helpers of it are stubs, Accounted's own SQL answers for them (accounted_sql). The
covering-index case reads the catalog.

Accounted's local seedCompany here made a user, a company and a 2026 period without a membership; the calls run on
the bare pool, which is the trusted server path (no user).
"""

from datetime import date
from decimal import Decimal
from uuid import UUID

import pytest
from api.common.gl_lines import get_account_period_activity
from api.tests.fixtures.pg import Line, Seeded, insert_company, insert_fiscal_period, insert_posted_journal_entry, insert_user
from api.tests.vat.conftest import accounted_sql
from api.vat.service import get_vat_ruta_source_lines
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.types import Text

pytestmark = pytest.mark.asyncio
__all__ = ["accounted_sql"]


async def seed(session: AsyncSession) -> Seeded:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  return Seeded(user_id, company_id, await insert_fiscal_period(session, user_id, company_id))


async def insert_entry(session: AsyncSession, ctx: Seeded, voucher_number: int, entry_date: date, lines: list[tuple[str, int, int]]) -> UUID:
  return await insert_posted_journal_entry(
    session,
    ctx,
    voucher_number=voucher_number,
    entry_date=entry_date,
    description="Production regression test",
    source_type="manual",
    lines=[Line(account, debit_amount=debit, credit_amount=credit) for account, debit, credit in lines],
  )


async def event_types(session: AsyncSession, names: list[str]) -> list[str]:
  rows = await session.execute(
    text("SELECT event_type FROM processing_event_types WHERE event_type = ANY(:names) ORDER BY event_type").bindparams(
      bindparam("names", type_=ARRAY(Text()))
    ),
    {"names": names},
  )
  return list(rows.scalars())


class TestProductionErrorRegressions:
  async def test_registers_pending_operation_approved_in_the_processing_history_catalog(self, session: AsyncSession) -> None:
    assert await event_types(session, ["PendingOperationApproved"]) == ["PendingOperationApproved"]

  async def test_registers_the_whatsapp_channel_question_events_in_the_processing_history_catalog(self, session: AsyncSession) -> None:
    # appendQuestionHistory() swallows FK failures so the reply to the sender still goes out, so an unregistered type
    # is invisible outside the logs.
    assert await event_types(session, ["ChannelQuestionAsked", "ChannelQuestionAnswered", "ChannelQuestionExpired"]) == [
      "ChannelQuestionAnswered",
      "ChannelQuestionAsked",
      "ChannelQuestionExpired",
    ]

  async def test_aggregates_period_activity_and_excludes_a_specified_opening_entry(self, session: AsyncSession) -> None:
    ctx = await seed(session)
    opening_id = await insert_entry(session, ctx, 1, date(2026, 1, 1), [("1930", 1_000, 0), ("2010", 0, 1_000)])
    await insert_entry(session, ctx, 2, date(2026, 3, 15), [("1930", 250, 0), ("3001", 0, 250)])

    rows = await get_account_period_activity(session, ctx.company_id, date(2026, 1, 1), date(2026, 12, 31), ["1930", "3001"], opening_id)

    # The TS read debit::text and credit::text: '250' and '0'.
    assert [(row.account_number, row.debit, row.credit) for row in rows] == [
      ("1930", Decimal(250), Decimal(0)),
      ("3001", Decimal(0), Decimal(250)),
    ]
    assert [(format(row.debit, "f"), format(row.credit, "f")) for row in rows] == [("250", "0"), ("0", "250")]

  @pytest.mark.usefixtures("accounted_sql")
  async def test_pages_vat_source_lines_with_a_stable_entry_and_line_cursor(self, session: AsyncSession) -> None:
    ctx = await seed(session)
    await insert_entry(session, ctx, 1, date(2026, 3, 1), [("1930", 125, 0), ("2611", 0, 25), ("3001", 0, 100)])
    await insert_entry(session, ctx, 2, date(2026, 3, 2), [("1930", 250, 0), ("2611", 0, 50), ("3001", 0, 200)])

    # ruta_accounts / net_accounts are the settlement-shape detectors the drill-down gained in 20260828172003 so it
    # drops the same entries as the filed figure. Neither fixture here is settlement-shaped, so paging is unaffected.
    first = await get_vat_ruta_source_lines(session, ctx.company_id, date(2026, 3, 1), date(2026, 3, 31), ["2611"], ["2611"], ["2650", "1650"], limit=1)
    assert len(first) == 1
    assert first[0]["voucher_number"] == 1

    second = await get_vat_ruta_source_lines(
      session,
      ctx.company_id,
      date(2026, 3, 1),
      date(2026, 3, 31),
      ["2611"],
      ["2611"],
      ["2650", "1650"],
      first[0]["entry_date"],
      first[0]["voucher_number"],
      first[0]["journal_entry_id"],
      first[0]["line_id"],
      1,
    )
    assert len(second) == 1
    assert second[0]["voucher_number"] == 2

  async def test_installs_the_covering_indexes_used_by_the_timeout_fixes(self, session: AsyncSession) -> None:
    rows = await session.execute(
      text("""
        SELECT indexname
          FROM pg_indexes
         WHERE schemaname = 'public'
           AND indexname IN ('idx_audit_log_company_created_id', 'idx_journal_entries_company_posted_date_id')
         ORDER BY indexname
      """)
    )
    assert list(rows.scalars()) == ["idx_audit_log_company_created_id", "idx_journal_entries_company_posted_date_id"]
