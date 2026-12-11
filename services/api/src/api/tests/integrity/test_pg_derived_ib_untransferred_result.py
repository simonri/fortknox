"""Port of tests/pg/derived-ib-untransferred-result.pg.test.ts: a derived opening balance carries a result that was
never moved to equity (migration 20261024140000), and only an entry dated on its year's first day is an IB verifikat
(migration 20261025120000).

A year that ended without a booked resultatavslut is read as if it had been closed: one line on the form's closing
account. A booked closing makes the line disappear, and an IB verifikat after it that already carries the result does
not count it twice.

compute_prior_opening_balances (import_export) and compute_object_closing_balances (closing) are python_service RPCs not
ported yet, so every case is needs_stub on their stubs, api.migration_providers.service and api.closing.service. The
TS's line path (the ledger summaries hidden, rolled back) is a savepoint that deletes the company's
ledger_account_days_companies row and is rolled back. A signed-in caller (withUserContext) is company_scope; a stranger
is a user of no company, whom the scope shows nothing.
"""

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from itertools import count
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.closing.service import compute_object_closing_balances
from api.companies.scoping import company_scope
from api.migration_providers.service import compute_prior_opening_balances
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  commit_checks,
  insert_company,
  insert_company_member,
  insert_fiscal_period,
  insert_lines,
  insert_posted_journal_entry,
  insert_user,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.needs_stub("api.migration_providers.service.compute_prior_opening_balances")]

_voucher_numbers = count(1)


class Books:
  def __init__(self, session: AsyncSession, user_id: UUID, company_id: UUID, years: dict[int, UUID]) -> None:
    self.session = session
    self.user_id = user_id
    self.company_id = company_id
    self.fy2024, self.fy2025, self.fy2026 = years[2024], years[2025], years[2026]

  async def post(self, fiscal_period_id: UUID, entry_date: date, lines: Sequence[Line], source_type: str = "manual") -> UUID:
    return await insert_posted_journal_entry(
      self.session,
      Seeded(self.user_id, self.company_id, fiscal_period_id),
      voucher_number=next(_voucher_numbers),
      entry_date=entry_date,
      source_type=source_type,
      lines=lines,
    )


async def books(session: AsyncSession, entity_type: str = "aktiebolag") -> Books:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id, entity_type=entity_type)
  await insert_company_member(session, company_id, user_id, "owner")
  years = {
    y: await insert_fiscal_period(session, user_id, company_id, period_start=date(y, 1, 1), period_end=date(y, 12, 31), name=str(y)) for y in (2024, 2025, 2026)
  }
  return Books(session, user_id, company_id, years)


def sale(amount: int, dimensions: dict[str, str] | None = None) -> list[Line]:
  return [Line("1930", debit_amount=amount, dimensions=dimensions or {}), Line("3001", credit_amount=amount, dimensions=dimensions or {})]


def lines(*rows: tuple[str, int, int]) -> list[Line]:
  return [Line(account, debit_amount=debit, credit_amount=credit) for account, debit, credit in rows]


def nets(rows: Sequence[dict[str, Any]]) -> dict[str, Decimal]:
  """Net (debit - credit) per account, rows that net to zero left out."""
  out: dict[str, Decimal] = {}
  for row in rows:
    net = Decimal(str(row["debit"])) - Decimal(str(row["credit"]))
    if net != 0:
      out[row["account_number"]] = net
  return out


async def opening_balance(session: AsyncSession, company_id: UUID, period_start: str, dimensions: dict[str, str] | None = None) -> list[dict[str, Any]]:
  """The derived IB as the summary path reads it (a built company), after checking that the line path (the summaries
  hidden, rolled back) agrees."""
  line_path = await session.begin_nested()
  await session.execute(text("DELETE FROM ledger_account_days_companies WHERE company_id = :c"), {"c": company_id})
  from_lines = await compute_prior_opening_balances(session, company_id, period_start, dimensions)
  await line_path.rollback()
  summary = await compute_prior_opening_balances(session, company_id, period_start, dimensions)
  assert nets(from_lines) == nets(summary), "line path"
  return summary


async def insert_misdated_entry(
  session: AsyncSession, user_id: UUID, company_id: UUID, fiscal_period_id: UUID, entry_date: date, entry_lines: Sequence[Line]
) -> None:
  """A verifikat dated outside its own year, as old imports left them. The date rule (20261024140200) refuses new ones,
  so the row is seeded with it off, inside the test's own transaction."""
  entry_id = uuid4()
  async with session.begin_nested():
    await session.execute(text("ALTER TABLE journal_entries DISABLE TRIGGER zz_enforce_entry_date_in_fiscal_period"))
    await session.execute(
      text("""
        INSERT INTO journal_entries
          (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description, source_type, status)
        VALUES (:id, :u, :c, :fp, 0, 'A', :d, 'Misdated', 'manual', 'draft')
      """),
      {"id": entry_id, "u": user_id, "c": company_id, "fp": fiscal_period_id, "d": entry_date},
    )
    await insert_lines(session, entry_id, entry_lines)
    await session.execute(text("UPDATE journal_entries SET status = 'posted' WHERE id = :id"), {"id": entry_id})
    # The deferred balance check must fire before the table can be altered again.
    await commit_checks(session)
    await session.execute(text("ALTER TABLE journal_entries ENABLE TRIGGER zz_enforce_entry_date_in_fiscal_period"))


class TestDerivedOpeningBalanceCarriesAnUntransferredResult:
  async def test_a_profit_left_on_the_result_accounts_opens_next_year_on_2099(self, session: AsyncSession) -> None:
    b = await books(session)
    await b.post(b.fy2025, date(2025, 6, 1), sale(1000))
    assert nets(await opening_balance(session, b.company_id, "2026-01-01")) == {"1930": 1000, "2099": -1000}

  async def test_a_loss_opens_as_a_debit_on_2099(self, session: AsyncSession) -> None:
    b = await books(session)
    await b.post(b.fy2025, date(2025, 3, 1), lines(("5010", 400, 0), ("1930", 0, 400)))
    assert nets(await opening_balance(session, b.company_id, "2026-01-01")) == {"1930": -400, "2099": 400}

  async def test_a_booked_closing_leaves_nothing_to_carry_our_resultatavslut_or_8999_against_2099(self, session: AsyncSession) -> None:
    closed = await books(session)
    await closed.post(closed.fy2025, date(2025, 6, 1), sale(1000))
    await closed.post(closed.fy2025, date(2025, 12, 31), lines(("3001", 1000, 0), ("2099", 0, 1000)), "year_end")
    assert nets(await opening_balance(session, closed.company_id, "2026-01-01")) == {"1930": 1000, "2099": -1000}

    omforing = await books(session)
    await omforing.post(omforing.fy2025, date(2025, 6, 1), sale(1000))
    await omforing.post(omforing.fy2025, date(2025, 12, 31), lines(("8999", 1000, 0), ("2099", 0, 1000)), "import")
    assert nets(await opening_balance(session, omforing.company_id, "2026-01-01")) == {"1930": 1000, "2099": -1000}

  async def test_carries_every_unclosed_year_and_a_disposition_booked_in_a_later_year_moves_its_share(self, session: AsyncSession) -> None:
    b = await books(session)
    await b.post(b.fy2024, date(2024, 6, 1), sale(500))
    # 2025: the stämma disposes of 2024's result, and 2025 earns 1000.
    await b.post(b.fy2025, date(2025, 5, 1), lines(("2099", 500, 0), ("2091", 0, 500)))
    await b.post(b.fy2025, date(2025, 6, 1), sale(1000))
    assert nets(await opening_balance(session, b.company_id, "2025-01-01")) == {"1930": 500, "2099": -500}
    assert nets(await opening_balance(session, b.company_id, "2026-01-01")) == {"1930": 1500, "2091": -500, "2099": -1000}

  async def test_an_ib_verifikat_after_the_unclosed_year_that_already_carries_its_result_does_not_count_it_twice(self, session: AsyncSession) -> None:
    b = await books(session)
    await b.post(b.fy2024, date(2024, 6, 1), sale(500))
    # The source system's IB for 2025: the 2024 result on 2099, no voucher behind it.
    await b.post(b.fy2025, date(2025, 1, 1), lines(("1930", 500, 0), ("2099", 0, 500)), "opening_balance")
    assert nets(await opening_balance(session, b.company_id, "2026-01-01")) == {"1930": 500, "2099": -500}

  async def test_only_years_that_ended_before_the_requested_start_are_carried(self, session: AsyncSession) -> None:
    b = await books(session)
    await b.post(b.fy2025, date(2025, 6, 1), sale(1000))
    assert nets(await opening_balance(session, b.company_id, "2025-01-01")) == {}

  async def test_a_line_dated_before_the_first_year_is_closed_with_the_first_year(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id)
    fy2025 = await insert_fiscal_period(session, user_id, company_id, period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), name="2025")
    await insert_fiscal_period(session, user_id, company_id, period_start=date(2026, 1, 1), period_end=date(2026, 12, 31), name="2026")
    await insert_misdated_entry(session, user_id, company_id, fy2025, date(2024, 12, 20), sale(100))
    await insert_posted_journal_entry(
      session, Seeded(user_id, company_id, fy2025), voucher_number=next(_voucher_numbers), entry_date=date(2025, 2, 1), lines=sale(200)
    )
    assert nets(await opening_balance(session, company_id, "2026-01-01")) == {"1930": 300, "2099": -300}

  @pytest.mark.parametrize(("form", "account"), [("enskild_firma", "2010"), ("ideell_forening", "2069"), ("ekonomisk_forening", "2099")])
  async def test_carries_it_on_the_forms_closing_account(self, session: AsyncSession, form: str, account: str) -> None:
    b = await books(session, form)
    await b.post(b.fy2025, date(2025, 6, 1), sale(1000))
    assert nets(await opening_balance(session, b.company_id, "2026-01-01")) == {"1930": 1000, account: -1000}

  @pytest.mark.needs_stub("api.closing.service.compute_object_closing_balances")
  async def test_is_company_level_a_projects_opening_balance_and_the_per_project_split_are_unchanged(self, session: AsyncSession) -> None:
    b = await books(session)
    await b.post(b.fy2025, date(2025, 6, 1), sale(1000, {"6": "P1"}))
    assert nets(await opening_balance(session, b.company_id, "2026-01-01", {"6": "P1"})) == {"1930": 1000}
    assert nets(await opening_balance(session, b.company_id, "2026-01-01")) == {"1930": 1000, "2099": -1000}

    result = await compute_object_closing_balances(session, b.company_id, b.fy2026, ["6"])
    assert [(r["account_number"], Decimal(str(r["net"]))) for r in result] == [("1930", 1000)]

  async def test_runs_for_an_authenticated_member_and_a_stranger_sees_nothing(self, session: AsyncSession) -> None:
    b = await books(session)
    await b.post(b.fy2025, date(2025, 6, 1), sale(1000))
    async with company_scope(session, b.user_id, b.company_id):
      own = await compute_prior_opening_balances(session, b.company_id, "2026-01-01")
    assert nets(own) == {"1930": 1000, "2099": -1000}

    stranger = await insert_user(session)
    async with company_scope(session, stranger, b.company_id):
      assert await compute_prior_opening_balances(session, b.company_id, "2026-01-01") == []


class TestDerivedOpeningBalanceReadsAnIbVerifikatOnlyOnItsYearsFirstDay:
  """Bank reconciliation's "Märk som IB" re-tagged mid-year verifikat as opening_balance until 20261006121003 closed
  that door."""

  async def test_a_loan_repayment_marked_as_ib_mid_year_still_reaches_next_year(self, session: AsyncSession) -> None:
    b = await books(session)
    await b.post(b.fy2025, date(2025, 1, 1), lines(("1930", 500, 0), ("2840", 0, 500)), "opening_balance")
    await b.post(b.fy2025, date(2025, 3, 10), lines(("2840", 210, 0), ("1930", 0, 210)), "opening_balance")
    assert nets(await opening_balance(session, b.company_id, "2026-01-01")) == {"1930": 290, "2840": -290}

  async def test_a_bank_fee_marked_as_ib_mid_year_counts_in_that_years_result(self, session: AsyncSession) -> None:
    b = await books(session)
    await b.post(b.fy2025, date(2025, 1, 1), lines(("1930", 500, 0), ("2081", 0, 500)), "opening_balance")
    await b.post(b.fy2025, date(2025, 4, 1), lines(("6570", 100, 0), ("1930", 0, 100)), "opening_balance")
    assert nets(await opening_balance(session, b.company_id, "2026-01-01")) == {"1930": 400, "2081": -500, "2099": 100}
