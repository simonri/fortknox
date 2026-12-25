"""The generator against the database: what a regeneration inherits, the replacement (port of the SQL function
replace_system_tax_deadlines) and the nightly passes. The schedule itself is held against Accounted by the tax parity
fixtures; the original deadline-generator tests are ported by tax.api.03."""

from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.models.user import User
from api.reports import service as reports
from api.tax import deadline_generator
from api.tax.deadline_generator import (
  SessionOpener,
  read_deadline_settings,
  regenerate_tax_deadlines_for_user,
  replace_system_tax_deadlines,
  to_deadline_settings,
)
from api.tests.tax.conftest import Clock, Database, utc
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FILED_AT = "2026-11-02T08:00:00Z"
MONTHLY = {"f_skatt": True, "vat_registered": True, "moms_period": "monthly", "fiscal_year_start_month": 1}


async def with_settings(db: Database, company_id: UUID, **values: Any) -> UUID:
  await db.session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": company_id})
  await db.settings(company_id, **values)
  return company_id


async def regenerate(session: AsyncSession, company_id: UUID) -> dict[str, int]:
  settings = (await read_deadline_settings(session, company_id)).first
  assert settings is not None
  return await regenerate_tax_deadlines_for_user(session, company_id, to_deadline_settings(settings))


@pytest_asyncio.fixture
async def monthly(db: Database, company: UUID, clock: Clock) -> UUID:
  return await with_settings(db, company, **MONTHLY)


async def row_of(db: Database, company_id: UUID, tax_type: str, period: str) -> dict[str, Any]:
  [row] = [r for r in await db.rows("deadlines", company_id) if (r["tax_deadline_type"], r["tax_period"]) == (tax_type, period)]
  return row


class TestRegenerate:
  async def test_keeps_what_the_user_put_on_a_pending_row(self, session: AsyncSession, db: Database, monthly: UUID) -> None:
    await regenerate(session, monthly)
    before = await row_of(db, monthly, "moms_monthly", "2026-10")
    customer = await db.customer(monthly)
    await session.execute(
      text(
        """
            UPDATE deadlines SET notes = 'ring Skatteverket', priority = 'critical', due_time = '08:15', status = 'in_progress',
                   customer_id = CAST(:k AS uuid) WHERE id = :id
          """
      ),
      {"k": customer, "id": before["id"]},
    )
    await regenerate(session, monthly)
    after = await row_of(db, monthly, "moms_monthly", "2026-10")
    assert after["id"] != before["id"]
    assert (after["notes"], after["priority"], str(after["due_time"]), after["status"], str(after["customer_id"])) == (
      "ring Skatteverket",
      "critical",
      "08:15:00",
      "in_progress",
      customer,
    )
    assert after["linked_report_period"] == {"year": 2026, "month": 10}
    assert after["reminder_offsets"] == [14, 7, 1, 0]

  async def test_never_replaces_a_filed_or_dismissed_row_nor_the_users_own(self, session: AsyncSession, db: Database, monthly: UUID) -> None:
    filed = await db.system_deadline(monthly, "moms_monthly", "2026-10", "2026-12-14", is_completed=True, completed_at=FILED_AT)
    dismissed = await db.system_deadline(monthly, "f_skatt", "2026-12", "2026-12-14", dismissed_at=FILED_AT)
    own = await db.deadline(monthly)
    await regenerate(session, monthly)
    assert str((await row_of(db, monthly, "moms_monthly", "2026-10"))["id"]) == filed
    assert str((await row_of(db, monthly, "f_skatt", "2026-12"))["id"]) == dismissed
    assert await db.one("deadlines", own) is not None

  async def test_deletes_an_obligation_the_settings_no_longer_produce(self, session: AsyncSession, db: Database, monthly: UUID) -> None:
    await regenerate(session, monthly)
    await session.execute(text("UPDATE company_settings SET vat_registered = false WHERE company_id = :c"), {"c": monthly})
    await regenerate(session, monthly)
    assert not [key for key in await db.deadlines(monthly) if key.startswith("moms")]

  async def test_leaves_another_company_alone(self, session: AsyncSession, db: Database, user: User, monthly: UUID) -> None:
    other = await make_company(session, user, name="Annat AB", active=False)
    foreign = await db.system_deadline(other, "moms_monthly", "2026-10", "2026-12-14")
    await regenerate(session, monthly)
    assert [str(row["id"]) for row in await db.rows("deadlines", other)] == [foreign]


class TestReplaceSystemTaxDeadlines:
  def row(self, company_id: UUID, **over: Any) -> dict[str, Any]:
    base = {"company_id": str(company_id), "title": "Moms", "due_date": "2026-12-14", "deadline_type": "tax", "source": "system"}
    return {**base, "priority": "normal", "status": "upcoming", "is_completed": False, "tax_deadline_type": "moms_monthly", "tax_period": "2026-10", **over}

  async def replace(self, session: AsyncSession, company_id: UUID, rows: list[dict[str, Any]]) -> dict[str, int]:
    return await replace_system_tax_deadlines(session, company_id, rows, from_date="2026-11-17", to_date="2027-12-31")

  async def test_replaces_the_pending_rows_of_the_window_only(self, session: AsyncSession, db: Database, company: UUID) -> None:
    replaced = await db.system_deadline(company, "moms_monthly", "2026-10", "2026-12-14")
    kept = [
      await db.system_deadline(company, "moms_monthly", "2026-09", "2026-11-16"),
      await db.system_deadline(company, "f_skatt", "2028-01", "2028-01-12"),
      await db.system_deadline(company, "f_skatt", "2026-12", "2026-12-14", is_completed=True),
    ]
    assert await self.replace(session, company, [self.row(company)]) == {"created": 1, "deleted": 1}
    assert await db.one("deadlines", replaced) is None
    assert all([await db.one("deadlines", row) for row in kept])

  async def test_an_empty_set_clears_the_window(self, session: AsyncSession, db: Database, company: UUID) -> None:
    await db.system_deadline(company, "moms_monthly", "2026-10", "2026-12-14")
    assert await self.replace(session, company, []) == {"created": 0, "deleted": 1}

  async def test_refuses_another_companys_row_and_a_users_own(self, session: AsyncSession, db: Database, user: User, company: UUID) -> None:
    other = await make_company(session, user, name="Annat AB", active=False)
    for row in (self.row(other), self.row(company, source="user")):
      with pytest.raises(ValueError, match="must be a system deadline of company"):
        await self.replace(session, company, [row])

  async def test_a_failed_insert_leaves_the_previous_rows(self, session: AsyncSession, db: Database, company: UUID) -> None:
    previous = await db.system_deadline(company, "moms_monthly", "2026-10", "2026-12-14")
    with pytest.raises(DBAPIError):
      async with session.begin_nested():
        await self.replace(session, company, [self.row(company, status="not a status")])
    assert await db.one("deadlines", previous) is not None


class TestTheNightlyPasses:
  async def test_the_repair_converges_and_a_failing_company_stops_nobody(
    self, open_session: SessionOpener, db: Database, user: User, monthly: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    other = await with_settings(db, await make_company(db.session, user, name="Annat AB", active=False), **MONTHLY)
    generate = deadline_generator.generate_tax_deadlines_for_user

    async def failing_for_one(session: AsyncSession, company_id: Any, *args: Any) -> dict[str, int]:
      if str(company_id) == str(monthly):
        raise RuntimeError("boom")
      return await generate(session, company_id, *args)

    with monkeypatch.context() as patched:
      patched.setattr(deadline_generator, "generate_tax_deadlines_for_user", failing_for_one)
      first = await deadline_generator.backfill_missing_tax_deadlines(open_session)
    assert (first.companies_scanned, first.companies_repaired, first.companies_not_reached) == (2, 1, 0)
    assert await db.deadlines(monthly) == {} and await db.deadlines(other)
    second = await deadline_generator.backfill_missing_tax_deadlines(open_session)
    assert (second.companies_repaired, second.total_created) == (1, len(await db.deadlines(monthly)))
    assert (await deadline_generator.backfill_missing_tax_deadlines(open_session)).companies_repaired == 0

  async def test_a_row_the_schedule_no_longer_produces_is_repaired(self, open_session: SessionOpener, db: Database, monthly: UUID) -> None:
    await deadline_generator.backfill_missing_tax_deadlines(open_session)
    await db.system_deadline(monthly, "moms_quarterly", "2026-Q4", "2027-02-12")
    assert (await deadline_generator.backfill_missing_tax_deadlines(open_session)).companies_repaired == 1
    assert "moms_quarterly:2026-Q4" not in await db.deadlines(monthly)

  async def test_no_company_is_started_after_the_time_budget(self, open_session: SessionOpener, db: Database, user: User, monthly: UUID) -> None:
    await with_settings(db, await make_company(db.session, user, name="Annat AB", active=False), **MONTHLY)
    spent = deadline_generator.now_ms() - 1
    repair = await deadline_generator.backfill_missing_tax_deadlines(open_session, deadline=spent)
    annual = await deadline_generator.generate_new_year_deadlines(open_session, deadline=spent)
    assert (repair.companies_repaired, repair.companies_not_reached) == (0, 2)
    assert (annual.users_processed, annual.companies_not_reached) == (0, 2)
    assert await db.deadlines(monthly) == {}

  async def test_the_annual_pass_generates_for_every_company(self, open_session: SessionOpener, db: Database, user: User, monthly: UUID) -> None:
    other = await with_settings(db, await make_company(db.session, user, name="Annat AB", active=False), **MONTHLY)
    annual = await deadline_generator.generate_new_year_deadlines(open_session)
    counts = [len(await db.deadlines(company_id)) for company_id in (monthly, other)]
    assert (annual.users_processed, annual.total_created) == (2, sum(counts)) and all(counts)


class TestTheEuTradePass:
  YEARLY = {"f_skatt": False, "vat_registered": True, "moms_period": "yearly", "vat_has_eu_trade": False, "fiscal_year_start_month": 1}

  @pytest.fixture
  def books(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Each company's rutor for every period; the reads in `order`."""
    state: dict[str, Any] = {"rutor": {}, "order": []}

    async def load(_session: Any, company_id: Any, _start: str, end: str) -> dict[str, Any]:
      state["order"].append((str(company_id), end))
      answer = state["rutor"].get(str(company_id), {})
      if isinstance(answer, Exception):
        raise answer
      return {"rutor": answer}

    monkeypatch.setattr(reports, "load_vat_declaration_ledger", load)
    monkeypatch.setattr(reports, "has_eu_trade", lambda rutor: bool(rutor.get("ruta21")))
    return state

  async def test_moves_the_helarsmoms_to_the_earlier_date_once_the_books_show_eu_trade(
    self, open_session: SessionOpener, db: Database, company: UUID, books: dict[str, Any], clock: Clock
  ) -> None:
    await with_settings(db, company, **self.YEARLY)
    await deadline_generator.backfill_missing_tax_deadlines(open_session)
    before = await db.deadlines(company)
    quiet = await deadline_generator.align_yearly_vat_deadlines_with_books(open_session)
    assert (quiet.companies_checked, quiet.companies_moved) == (1, 0)
    assert await db.deadlines(company) == before

    books["rutor"][str(company)] = {"ruta21": 448}
    clock.at("2027-01-10T09:00:00Z")
    await deadline_generator.backfill_missing_tax_deadlines(open_session)
    later = (await db.deadlines(company))["moms_yearly:2026"]
    moved = await deadline_generator.align_yearly_vat_deadlines_with_books(open_session)
    assert (moved.companies_checked, moved.companies_moved, moved.companies_not_reached) == (1, 1, 0)
    assert (await db.deadlines(company))["moms_yearly:2026"] == "2027-02-26" < later
    # Recorded for good: the period is not read again and the repair agrees with the moved row.
    reads = len(books["order"])
    await deadline_generator.align_yearly_vat_deadlines_with_books(open_session)
    assert [end for _, end in books["order"][reads:]].count("2026-12-31") == 0
    assert (await deadline_generator.backfill_missing_tax_deadlines(open_session)).companies_repaired == 0

  async def test_the_books_read_longest_ago_come_first_and_a_failed_read_goes_to_the_back(
    self, open_session: SessionOpener, db: Database, user: User, company: UUID, books: dict[str, Any], clock: Clock
  ) -> None:
    await with_settings(db, company, **self.YEARLY)
    never_read = await with_settings(db, await make_company(db.session, user, name="Annat AB", active=False), **self.YEARLY)
    for end in ("2025-12", "2026-12", "2027-12"):
      row = {"company_id": company, "fiscal_year_end": end, "has_eu_trade": False, "checked_at": utc("2026-11-16T03:00:00Z")}
      await db.insert("vat_eu_trade_fiscal_years", **row)
    books["rutor"][str(never_read)] = RuntimeError("statement timeout")
    result = await deadline_generator.align_yearly_vat_deadlines_with_books(open_session)
    assert (result.companies_checked, result.companies_moved) == (2, 0)
    assert list(dict.fromkeys(c for c, _ in books["order"])) == [str(never_read), str(company)]
    checked = await db.rows("vat_eu_trade_fiscal_years", never_read, "has_eu_trade", "fiscal_year_end")
    assert checked and not any(row["has_eu_trade"] for row in checked)

  async def test_reads_nothing_for_other_filers_or_a_spent_budget(
    self, open_session: SessionOpener, db: Database, monthly: UUID, books: dict[str, Any]
  ) -> None:
    assert (await deadline_generator.align_yearly_vat_deadlines_with_books(open_session)).companies_checked == 0
    await with_settings(db, monthly, **self.YEARLY)
    spent = await deadline_generator.align_yearly_vat_deadlines_with_books(open_session, deadline=deadline_generator.now_ms() - 1)
    assert (spent.companies_checked, books["order"]) == (0, [])
