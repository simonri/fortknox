"""Port of src/lib/reports/__tests__/data-status.test.ts, over the company's real rows where the TS routed a table double."""

from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from api.reports.data_status import build_range_data_status, build_report_data_status
from api.reports.repository import ReportRepository
from api.tests.reports.conftest import Books
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

# The last month end relative to NOW is 2026-08-31.
NOW = datetime(2026, 9, 26, 12, tzinfo=UTC)


class Company:
  def __init__(self, books: Books) -> None:
    self.books = books

  async def status(self, now: datetime = NOW, **window: str) -> dict[str, Any]:
    return await build_report_data_status(self.books.session, self.books.company_id, period_id=str(self.books.period_id), now=now, **window)

  async def range_status(self, start: str, end: str) -> dict[str, Any] | None:
    return await build_range_data_status(self.books.session, self.books.company_id, from_date=start, to_date=end, now=NOW)

  async def period(self, **columns: Any) -> None:
    await self.books.session.execute(text("SET LOCAL session_replication_role = replica"))
    await self.books.session.execute(
      text(f"UPDATE fiscal_periods SET {', '.join(f'{c} = :{c}' for c in columns)} WHERE id = :id"), {"id": self.books.period_id, **columns}
    )
    await self.books.session.execute(text("SET LOCAL session_replication_role = origin"))

  async def draft(self, day: str, **columns: Any) -> None:
    await self.books.verifikat(day, ("1930", 1, 0), ("3001", 0, 1), status="draft", **columns)

  async def unbooked(self, *days: str, **columns: Any) -> None:
    for day in days:
      await self.books.insert("transactions", **{"date": day, "description": "Kort", "amount": -100, "currency": "SEK", **columns})

  async def feeds(self, *connections: tuple[str, str | None]) -> None:
    """The company's bank connections are exactly these (status, last sync)."""
    await self.books.session.execute(text("DELETE FROM bank_connections WHERE company_id = :c"), {"c": self.books.company_id})
    for status, last_sync in connections:
      await self.books.insert("bank_connections", bank_name="Bank", provider="enable_banking", status=status, last_synced_at=last_sync)

  async def account(self, ledger: str = "1930", iban: str | None = "SE1", created_at: str = "2026-01-01T00:00:00+00:00") -> str:
    return await self.books.insert(
      "cash_accounts", name="Bank", iban=iban, currency="SEK", ledger_account=ledger, is_primary=False, enabled=True, created_at=created_at, source="manual"
    )

  async def sign(self, account: str, through: str) -> None:
    key = account if account == "skattekonto" else f"bank:{account}"
    await self.books.insert("account_reconciliations", account_key=key, through_date=through, signed_by=self.books.user_id)


@pytest_asyncio.fixture
async def company(books: Books) -> Company:
  await books.session.execute(text("DELETE FROM cash_accounts WHERE company_id = :c"), {"c": books.company_id})
  await books.settings(accounting_method="accrual")
  return Company(books)


class TestBuildReportDataStatus:
  async def test_an_open_period_is_preliminary_and_unbooked_rows_are_counted_over_the_range(self, company: Company) -> None:
    await company.period(name="2026")
    await company.unbooked(*(f"2026-03-{day:02}" for day in range(1, 13)))
    status = await company.status(from_date="2026-03-01", to_date="2026-03-31")
    assert status["range"] == {"from": "2026-03-01", "to": "2026-03-31"}
    assert status["period"] == {"period_id": str(company.books.period_id), "name": "2026", "status": "open", "lock_date": None}
    assert (status["unbooked_transactions"], status["preliminary"], status["computed_at"]) == (12, True, "2026-09-26T12:00:00.000Z")
    assert status["caveats"] == [
      "Period 2026 is open: these figures can still change.",
      "12 bank transaction(s) dated 2026-03-01 to 2026-03-31 have no verifikat yet, so they are not in these figures.",
    ]

  async def test_every_read_is_the_companys_and_the_drafts_are_the_ranges(self, company: Company) -> None:
    other = {"company_id": uuid4()}
    for day in ("2026-02-28", "2026-03-01", "2026-03-31", "2026-04-01"):
      await company.draft(day)
      await company.unbooked(day)
    await company.books.verifikat("2026-03-10", ("1930", 1, 0), ("3001", 0, 1))
    await company.draft("2026-03-10", **other)
    await company.unbooked("2026-03-10", **other)
    await company.books.insert("bank_connections", bank_name="Bank", provider="x", status="error", last_synced_at="2026-01-01T00:00:00+00:00", **other)
    await company.books.insert("account_reconciliations", account_key="skattekonto", through_date="2026-01-31", signed_by=company.books.user_id, **other)
    await company.account()
    status = await company.status(from_date="2026-03-01", to_date="2026-03-31")
    assert (status["draft_entries"], status["unbooked_transactions"]) == (2, 2)
    assert status["bank"] == {"feed_status": None, "last_sync_at": None, "stale": False, "reconciled_through": None}
    # Another company's sign-off is no adoption here.
    assert not [c for c in status["caveats"] if "reconciliation" in c]
    refused = await build_report_data_status(company.books.session, uuid4(), period_id=str(company.books.period_id), now=NOW)
    assert refused == {"unavailable": True, "reason": "fiscal period read failed: not found"}

  async def test_the_range_defaults_to_the_periods_own(self, company: Company) -> None:
    for day in ("2025-12-31", "2026-01-01", "2026-12-31", "2027-01-01"):
      await company.draft(day)
      await company.unbooked(day)
    status = await company.status()
    assert status["range"] == {"from": "2026-01-01", "to": "2026-12-31"}
    assert (status["draft_entries"], status["unbooked_transactions"]) == (2, 2)

  async def test_a_range_behind_the_company_lock_date_is_locked_and_final_when_nothing_is_missing(self, company: Company) -> None:
    await company.books.settings(accounting_method="accrual", bookkeeping_locked_through="2026-06-30")
    status = await company.status(to_date="2026-03-31")
    assert (status["period"]["status"], status["period"]["lock_date"]) == ("locked", "2026-06-30")
    assert (status["preliminary"], status["caveats"]) == (False, [])

  async def test_lock_date_is_a_date_when_the_period_carries_a_timestamp(self, company: Company) -> None:
    await company.period(locked_at=datetime(2027, 1, 15, 10, 22, 33, 123000, tzinfo=UTC))
    locked = await company.status()
    assert (locked["period"]["status"], locked["period"]["lock_date"]) == ("locked", "2027-01-15")
    await company.period(is_closed=True, locked_at=datetime(2027, 2, 1, 8, tzinfo=UTC))
    closed = await company.status()
    assert (closed["period"]["status"], closed["period"]["lock_date"], closed["preliminary"]) == ("closed", "2027-02-01", False)

  async def test_a_locked_period_stays_preliminary_while_drafts_remain(self, company: Company) -> None:
    await company.period(locked_at=datetime(2027, 1, 15, tzinfo=UTC))
    await company.draft("2026-05-01")
    await company.draft("2026-05-02")
    status = await company.status()
    assert (status["period"]["status"], status["draft_entries"], status["preliminary"]) == ("locked", 2, True)
    assert "2 draft entries in the range are not posted and not included." in status["caveats"]

  async def test_the_cash_method_is_stated_in_words_true_for_every_report(self, company: Company) -> None:
    await company.books.settings(accounting_method="cash")
    status = await company.status()
    assert status["accounting_method"] == "cash"
    assert (
      "Cash method (kontantmetoden): invoices are booked when paid; unpaid customer and supplier invoices enter the books only"
      + " through the year-end (bokslut) entries."
    ) in status["caveats"]

  async def test_no_scan_for_missing_underlag(self, company: Company) -> None:
    await company.books.verifikat("2026-05-01", ("1930", 1, 0), ("3001", 0, 1))
    status = await company.status()
    assert "missing_underlag" not in status
    assert not [c for c in status["caveats"] if "underlag" in c.lower()]

  async def test_a_read_error_comes_back_as_unavailable(self, company: Company, monkeypatch: pytest.MonkeyPatch) -> None:
    async def failing(repository: ReportRepository, *_args: Any) -> None:
      await repository.session.execute(text("SELECT 1 / 0"))

    with monkeypatch.context() as patched:
      patched.setattr(ReportRepository, "fiscal_period", failing)
      assert await company.status() == {"unavailable": True, "reason": "fiscal period read failed: division by zero"}
    with monkeypatch.context() as patched:
      patched.setattr("api.transactions.unbooked.count_unbooked_bank_transactions", AsyncMock(side_effect=RuntimeError("anchor lookup failed")))
      assert await company.status() == {"unavailable": True, "reason": "anchor lookup failed"}
    # The session is still usable after the failed statement.
    assert "unavailable" not in await company.status()


def feed_caveats(status: dict[str, Any]) -> list[str]:
  return [c for c in status["caveats"] if "bank feed" in c.lower()]


class TestBankFeedFreshness:
  async def test_only_active_error_and_expired_connections_are_read(self, company: Company) -> None:
    for state in ("active", "error", "expired"):
      await company.feeds((state, "2026-09-26T06:00:00+00:00"))
      assert (await company.status())["bank"]["feed_status"] == ("active" if state == "active" else "stopped")

  async def test_with_active_connections_the_oldest_sync_decides(self, company: Company) -> None:
    await company.feeds(("active", "2026-09-26T06:00:00+00:00"), ("active", "2026-09-20T08:00:00+00:00"))
    stale = await company.status()
    assert stale["bank"] == {"feed_status": "active", "last_sync_at": "2026-09-20T08:00:00+00:00", "stale": True, "reconciled_through": None}
    assert feed_caveats(stale) == ["A bank feed last synced 2026-09-20: its transactions after that date are not imported yet."]

    await company.feeds(("active", "2026-09-26T06:00:00+00:00"))
    fresh = await company.status()
    assert (fresh["bank"]["feed_status"], fresh["bank"]["stale"], feed_caveats(fresh)) == ("active", False, [])

    await company.feeds(("active", "2026-09-20T08:00:00+00:00"))
    earlier = await company.status(to_date="2026-06-30")
    assert (earlier["bank"]["stale"], feed_caveats(earlier)) == (False, [])

  async def test_an_active_feed_is_stale_only_past_36_hours(self, company: Company) -> None:
    for last_sync, stale in (("2026-09-25T00:00:00+00:00", False), ("2026-09-24T23:59:59+00:00", True)):
      await company.feeds(("active", last_sync))
      assert (await company.status())["bank"]["stale"] is stale

  async def test_an_active_connection_wins_over_an_expired_one(self, company: Company) -> None:
    await company.feeds(("expired", "2026-08-01T05:00:00+00:00"), ("active", "2026-09-26T06:00:00+00:00"))
    status = await company.status()
    assert (status["bank"]["feed_status"], status["bank"]["last_sync_at"]) == ("active", "2026-09-26T06:00:00+00:00")
    assert feed_caveats(status) == []

  async def test_only_error_or_expired_connections_name_the_stopped_feed_from_its_newest_sync(self, company: Company) -> None:
    await company.feeds(("expired", "2026-07-10T05:00:00+00:00"), ("error", "2026-08-12T05:00:00+00:00"), ("error", None))
    status = await company.status()
    assert status["bank"] == {"feed_status": "stopped", "last_sync_at": "2026-08-12T05:00:00+00:00", "stale": True, "reconciled_through": None}
    assert feed_caveats(status) == [
      "The bank feed has stopped syncing (last synced 2026-08-12): transactions after that date are not imported unless added another way."
    ]

    # A feed that stopped hours ago is still stopped: no 36 h grace.
    await company.feeds(("error", "2026-09-26T06:00:00+00:00"))
    recent = await company.status()
    assert (recent["bank"]["feed_status"], recent["bank"]["stale"]) == ("stopped", True)
    assert feed_caveats(recent)[0].startswith("The bank feed has stopped syncing (last synced 2026-09-26)")

    # A range that ends before the last sync lost nothing.
    await company.feeds(("expired", "2026-08-12T05:00:00+00:00"))
    earlier = await company.status(to_date="2026-06-30")
    assert (earlier["bank"]["stale"], feed_caveats(earlier)) == (False, [])

  async def test_a_feed_that_never_synced_is_not_called_stale(self, company: Company) -> None:
    await company.feeds(("active", None))
    status = await company.status()
    assert status["bank"] == {"feed_status": "active", "last_sync_at": None, "stale": False, "reconciled_through": None}
    assert feed_caveats(status) == []

  async def test_revoked_and_pending_selection_connections_are_ignored(self, company: Company) -> None:
    await company.feeds(("revoked", "2026-05-01T05:00:00+00:00"), ("pending_selection", None))
    status = await company.status()
    assert status["bank"] == {"feed_status": None, "last_sync_at": None, "stale": False, "reconciled_through": None}
    assert feed_caveats(status) == []


def signoff_caveats(status: dict[str, Any]) -> list[str]:
  return [c for c in status["caveats"] if "reconciliation" in c.lower()]


class TestBankReconciliation:
  async def test_silent_for_a_company_that_never_signed_anything_off(self, company: Company) -> None:
    await company.account()
    status = await company.status()
    assert (status["bank"]["reconciled_through"], signoff_caveats(status)) == (None, [])

  async def test_flags_a_signoff_behind_the_last_month_end_before_today(self, company: Company) -> None:
    await company.sign(await company.account(), "2026-07-31")
    status = await company.status()
    assert status["bank"]["reconciled_through"] == "2026-07-31"
    assert signoff_caveats(status) == ["Bank reconciliation is signed off only through 2026-07-31."]

  async def test_the_last_month_end_is_read_on_the_swedish_calendar(self, company: Company) -> None:
    await company.sign(await company.account(), "2026-07-31")
    # 00:30 on 1 September in Sweden.
    status = await company.status(now=datetime(2026, 8, 31, 22, 30, tzinfo=UTC))
    assert signoff_caveats(status) == ["Bank reconciliation is signed off only through 2026-07-31."]

  async def test_a_current_year_report_is_measured_against_the_last_month_end(self, company: Company) -> None:
    await company.sign(await company.account(), "2026-08-31")
    status = await company.status()
    assert (status["range"]["to"], status["bank"]["reconciled_through"]) == ("2026-12-31", "2026-08-31")
    assert signoff_caveats(status) == []

  async def test_a_past_range_is_measured_against_its_own_end(self, company: Company) -> None:
    account = await company.account()
    await company.sign(account, "2026-02-28")
    assert signoff_caveats(await company.status(to_date="2026-03-31")) == ["Bank reconciliation is signed off only through 2026-02-28."]
    await company.sign(account, "2026-06-30")
    assert signoff_caveats(await company.status(to_date="2026-03-31")) == []

  async def test_names_an_unsigned_bank_account_once_the_company_signs_off_elsewhere(self, company: Company) -> None:
    await company.account()
    await company.sign("skattekonto", "2026-08-31")
    status = await company.status()
    assert status["bank"]["reconciled_through"] is None
    assert signoff_caveats(status) == ["At least one bank account has no reconciliation sign-off."]

  async def test_the_earliest_signoff_across_live_accounts_a_reconnect_duplicate_counting_once(self, company: Company) -> None:
    await company.sign(await company.account("1930", "SE1"), "2026-08-31")
    await company.sign(await company.account("1931", None, "2026-02-01T00:00:00+00:00"), "2026-07-31")
    # The reconnect duplicate of 1930: no ledger history, so the older row keeps the account; never signed off.
    await company.account("1932", "SE1", "2026-05-01T00:00:00+00:00")
    assert (await company.status())["bank"]["reconciled_through"] == "2026-07-31"

  async def test_nothing_for_a_company_with_no_bank_account(self, company: Company) -> None:
    await company.sign("skattekonto", "2026-08-31")
    status = await company.status()
    assert (status["bank"]["reconciled_through"], signoff_caveats(status)) == (None, [])


class TestBuildRangeDataStatus:
  """A momsperiod."""

  async def test_builds_the_status_over_the_range_on_the_period_that_holds_it(self, company: Company) -> None:
    await company.books.insert("fiscal_periods", name="Annan", period_start="2026-01-01", period_end="2026-12-31", company_id=uuid4())
    status = await company.range_status("2026-07-01", "2026-09-30")
    assert status is not None
    assert status["range"] == {"from": "2026-07-01", "to": "2026-09-30"}
    assert (status["period"]["period_id"], status["period"]["status"], status["preliminary"]) == (str(company.books.period_id), "open", True)

  async def test_not_preliminary_for_a_closed_year_with_nothing_left_to_book(self, company: Company) -> None:
    await company.period(is_closed=True, locked_at=datetime(2027, 3, 1, tzinfo=UTC))
    status = await company.range_status("2026-01-01", "2026-12-31")
    assert status is not None
    assert (status["period"]["status"], status["preliminary"]) == ("closed", False)

  async def test_none_when_the_range_starts_before_the_period_holding_its_end(self, company: Company) -> None:
    assert await company.range_status("2025-12-01", "2026-02-28") is None

  async def test_none_when_no_period_holds_the_range(self, company: Company) -> None:
    assert await company.range_status("2027-01-01", "2027-03-31") is None

  async def test_a_failed_period_read_comes_back_as_unavailable(self, company: Company) -> None:
    status = await company.range_status("2026-07-01", "no date")
    assert status is not None
    assert status["unavailable"] is True
    assert status["reason"].startswith('fiscal period read failed: invalid input syntax for type date: "no date"')
