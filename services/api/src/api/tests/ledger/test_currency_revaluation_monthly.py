"""Port of src/lib/bookkeeping/__tests__/currency-revaluation-monthly.test.ts (4 cases) against
api.currency.revaluation_monthly. The settings, the fiscal period and an earlier revaluation are real rows; the
preview, the exposure scope and the posting port (create_journal_entry, reverse_entry here) are fakes, as the TS
mocked them."""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping import engine
from api.bookkeeping import service as bookkeeping_service
from api.currency import revaluation
from api.currency.revaluation import ClosingRateUnavailableError
from api.currency.revaluation_monthly import MonthlyRevaluationError, assert_month_end_inside_period, execute_monthly_currency_revaluation, is_month_end
from api.models.user import User
from api.tests.ledger.conftest import insert_entry, insert_period
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

PREVIEW: dict[str, Any] = {
  "items": [{"type": "receivable", "source_id": "i1"}],
  "lines": [
    {"account_number": "1510", "debit_amount": 500, "credit_amount": 0},
    {"account_number": "3960", "debit_amount": 0, "credit_amount": 500},
  ],
  "closingRates": {"EUR": 11.5},
  "totalGain": 500,
  "totalLoss": 0,
  "netEffect": 500,
  "unconvertedFx": [],
  "unconvertedFxCount": 0,
  "missingClosingRates": [],
}


class Port:
  """postingPort.postJournalEntry / reverseJournalEntry and the preview, as vi.fn()s."""

  def __init__(self) -> None:
    self.previews: list[dict[str, Any]] = []
    self.preview_calls: list[tuple[Any, ...]] = []
    self.posted: list[dict[str, Any]] = []
    self.reversed: list[tuple[Any, ...]] = []

  async def scope(self, _session: Any, _company_id: Any) -> str:
    return "all"

  async def preview(self, session: Any, company_id: Any, closing_date: str, *, scope: Any = None) -> dict[str, Any]:
    self.preview_calls.append((company_id, closing_date, scope))
    return self.previews.pop(0) if self.previews else PREVIEW

  async def post(self, _session: Any, _company_id: Any, _user_id: Any, input_: dict[str, Any]) -> dict[str, Any]:
    self.posted.append(input_)
    return {"id": "reval-1"}

  async def reverse(self, _session: Any, _company_id: Any, _user_id: Any, entry_id: str, reversal_date: str | None = None) -> dict[str, Any]:
    self.reversed.append((entry_id, reversal_date))
    return {"id": "storno-1"}


@pytest.fixture
def port(monkeypatch: pytest.MonkeyPatch) -> Port:
  fake = Port()
  monkeypatch.setattr(revaluation, "require_fx_exposure_scope", fake.scope)
  monkeypatch.setattr(revaluation, "preview_currency_revaluation", fake.preview)
  monkeypatch.setattr(bookkeeping_service, "create_journal_entry", fake.post)
  monkeypatch.setattr(engine, "reverse_entry", fake.reverse)
  return fake


async def enable(session: AsyncSession, company: UUID, on: bool = True) -> None:
  await session.execute(
    text(
      """
      INSERT INTO company_settings (company_id, fx_revaluation_monthly) VALUES (:c, :on)
      ON CONFLICT (company_id) DO UPDATE SET fx_revaluation_monthly = EXCLUDED.fx_revaluation_monthly
      """
    ),
    {"on": on, "c": company},
  )


class TestMonthEnds:
  def test_knows_a_month_end_and_refuses_the_balansdag_and_dates_outside_the_year(self) -> None:
    assert is_month_end("2026-02-28") is True
    assert is_month_end("2028-02-28") is False
    assert is_month_end("2026-06-15") is False
    assert_month_end_inside_period("2026-06-30", "2026-01-01", "2026-12-31")
    with pytest.raises(MonthlyRevaluationError):
      assert_month_end_inside_period("2026-12-31", "2026-01-01", "2026-12-31")
    with pytest.raises(MonthlyRevaluationError):
      assert_month_end_inside_period("2025-12-31", "2026-01-01", "2026-12-31")


@pytest.mark.asyncio
class TestExecuteMonthlyCurrencyRevaluation:
  async def test_posts_the_month_end_revaluation_and_reverses_it_on_the_first_day_of_the_next_month(
    self, session: AsyncSession, company: UUID, user: User, port: Port
  ) -> None:
    await enable(session, company)
    period = await insert_period(session, company, user.id)

    result = await execute_monthly_currency_revaluation(session, company, period, "2026-06-30", user.id)

    assert result is not None
    assert result["entry"] == {"id": "reval-1"}
    assert result["reversal"] == {"id": "storno-1"}
    assert port.preview_calls[0][1] == "2026-06-30"
    posted = port.posted[0]
    assert posted["entry_date"] == "2026-06-30"
    assert posted["source_type"] == "currency_revaluation"
    assert posted["lines"] == PREVIEW["lines"]
    assert port.reversed == [("reval-1", "2026-07-01")]

  async def test_refuses_while_the_option_is_off_and_a_second_run_for_the_same_month_end(
    self, session: AsyncSession, company: UUID, user: User, port: Port
  ) -> None:
    period = await insert_period(session, company, user.id)
    await enable(session, company, on=False)
    with pytest.raises(MonthlyRevaluationError) as off:
      await execute_monthly_currency_revaluation(session, company, period, "2026-06-30", user.id)
    assert off.value.code == "FX_MONTHLY_REVALUATION_NOT_ENABLED"

    await enable(session, company)
    # A reversed revaluation of the month end counts as much as a posted one.
    entry, _ = await insert_entry(
      session, company, user.id, period, [("1510", 500, 0), ("3960", 0, 500)], entry_date=date(2026, 6, 30), source_type="currency_revaluation"
    )
    await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": entry})
    with pytest.raises(MonthlyRevaluationError) as exists:
      await execute_monthly_currency_revaluation(session, company, period, "2026-06-30", user.id)
    assert exists.value.code == "FX_MONTHLY_REVALUATION_EXISTS"
    assert port.posted == []

  async def test_refuses_rather_than_estimate_a_missing_rate_and_books_nothing_without_open_items(
    self, session: AsyncSession, company: UUID, user: User, port: Port
  ) -> None:
    await enable(session, company)
    period = await insert_period(session, company, user.id)

    port.previews.append({**PREVIEW, "missingClosingRates": [{"currency": "EUR", "date": "2026-06-30"}]})
    with pytest.raises(ClosingRateUnavailableError):
      await execute_monthly_currency_revaluation(session, company, period, "2026-06-30", user.id)
    port.previews.append({**PREVIEW, "items": [], "lines": []})
    assert await execute_monthly_currency_revaluation(session, company, period, "2026-06-30", user.id) is None
    assert port.posted == []
