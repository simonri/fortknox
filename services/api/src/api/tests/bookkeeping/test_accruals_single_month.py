"""Port of lib/bookkeeping/accruals/__tests__/single-month.test.ts (5, new at f55bc8614).

Periodisering over one calendar month: an October invoice whose cost (or revenue) belongs to November only. The
schedule carries one installment of the whole amount, released on 1 November; a period lying only in the invoice month
is the one shape that moves nothing. The schedule, its month and the release run against the real database."""

from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from api.bookkeeping.accruals_compute import InstallmentPlan, accrual_covers_only_invoice_month, compute_installments, invoice_month_only_accrual_rows
from api.bookkeeping.accruals_service import AccrualScheduleSpec, create_accrual_schedule, post_due_installments
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs, insert_accounts
from api.tests.fixtures.pg import Seeded, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class TestAccrualCoversOnlyInvoiceMonth:
  def test_is_true_only_when_the_whole_period_lies_in_the_invoice_month(self) -> None:
    assert accrual_covers_only_invoice_month("2026-10-15", "2026-10-01", "2026-10-31") is True
    assert accrual_covers_only_invoice_month("2026-10-15", "2026-10-15", "2026-10-20") is True
    # November only on an October invoice: the case periodisering exists for.
    assert accrual_covers_only_invoice_month("2026-10-15", "2026-11-01", "2026-11-30") is False
    # Reaching into the next month by a day still defers half.
    assert accrual_covers_only_invoice_month("2026-10-15", "2026-10-31", "2026-11-30") is False
    # Same month number, another year.
    assert accrual_covers_only_invoice_month("2026-10-15", "2027-10-01", "2027-10-31") is False

  def test_names_the_0_based_rows_at_fault_and_skips_rows_without_a_full_period(self) -> None:
    rows = [
      SimpleNamespace(accrual_period_start="2026-11-01", accrual_period_end="2026-11-30"),
      SimpleNamespace(),
      SimpleNamespace(accrual_period_start="2026-10-01", accrual_period_end="2026-10-31"),
      SimpleNamespace(accrual_period_start="2026-10-01", accrual_period_end=None),
    ]
    assert invoice_month_only_accrual_rows("2026-10-15", rows) == [2]


async def november_rent(session: AsyncSession) -> tuple[Seeded, str]:
  """Lokalhyra november on an October supplier invoice, its registration verifikat dated on the invoice date."""
  s = await seed_company(session)
  await insert_accounts(session, s.company_id, s.user_id, "1790", "5010", "1930")
  # An expense schedule names its supplier invoice (CHECK); the invoice itself is not what these cases read.
  await session.execute(text("ALTER TABLE accrual_schedules DROP CONSTRAINT IF EXISTS accrual_schedules_supplier_invoice_id_fkey"))
  spec = AccrualScheduleSpec(
    direction="expense",
    supplier_invoice_id=str(uuid4()),
    balance_account="1790",
    target_account="5010",
    total_amount_sek=5000,
    period_start="2026-11-01",
    period_end="2026-11-30",
    description="Lokalhyra november",
  )
  schedule = await create_accrual_schedule(session, s.company_id, s.user_id, spec, posting_floor_date="2026-10-15", post_catch_up=False)
  return s, schedule["id"]


class TestOneMonthPeriodiseringOnAnOctoberInvoice:
  @pytest.fixture(autouse=True)
  def _owners(self, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_engine_owner_stubs(monkeypatch)

  def test_plans_a_single_installment_of_the_whole_amount_for_november(self) -> None:
    assert compute_installments(5000, "2026-11-01", "2026-11-30") == [InstallmentPlan("2026-11-01", Decimal(5000))]

  @pytest.mark.asyncio
  async def test_creates_the_schedule_with_one_month_and_one_installment(self, session: AsyncSession) -> None:
    _, schedule_id = await november_rent(session)
    schedule = (
      await session.execute(
        text("SELECT months, period_start, period_end, total_amount FROM accrual_schedules WHERE id = CAST(:s AS uuid)"), {"s": schedule_id}
      )
    ).one()
    assert tuple(schedule) == (1, date(2026, 11, 1), date(2026, 11, 30), Decimal(5000))
    months = await session.execute(
      text("SELECT period_month, amount, status FROM accrual_schedule_installments WHERE schedule_id = CAST(:s AS uuid)"), {"s": schedule_id}
    )
    assert [tuple(m) for m in months] == [(date(2026, 11, 1), Decimal(5000), "pending")]

  @pytest.mark.asyncio
  async def test_releases_the_whole_amount_on_1_november_dr_cost_cr_17xx(self, session: AsyncSession) -> None:
    s, _ = await november_rent(session)
    # Extra: nothing is due while October lasts.
    assert (await post_due_installments(session, s.company_id, user_id=s.user_id, today="2026-10-31")).posted == 0
    result = await post_due_installments(session, s.company_id, user_id=s.user_id, today="2026-11-01")
    assert (result.posted, result.failed) == (1, 0)
    lines = await session.execute(
      text("""
        SELECT e.entry_date, l.account_number, l.debit_amount, l.credit_amount
          FROM journal_entries e JOIN journal_entry_lines l ON l.journal_entry_id = e.id
         WHERE e.company_id = :c ORDER BY l.sort_order
      """),
      {"c": s.company_id},
    )
    # The period month wins over the October posting floor.
    november = date(2026, 11, 1)
    assert [tuple(line) for line in lines] == [(november, "5010", Decimal(5000), Decimal(0)), (november, "1790", Decimal(0), Decimal(5000))]
