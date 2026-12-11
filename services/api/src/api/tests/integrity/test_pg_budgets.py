"""Port of tests/pg/budgets.pg.test.ts: budgets (accounted#134, part 1), migrations 20261031121100_budgets.sql and
20261031121200_budgets_redate_and_dimension_retention.sql.

The tables: one default per year (a new default takes it from the old one), a unique name per year, a budget stays in
its year and company, an archived budget is never the default and takes no amounts. A line is one amount per
resultatkonto, month and dimension tag, its month inside the year, its account in the kontoplan, its tag well formed,
never zero. The writer-role trigger: a writing member saves, a viewer cannot. Every write lands in the audit log. A
direct UPDATE of a year's dates refuses to leave a budget month outside it, and a dimension value or dimension a budget
line uses cannot be deleted. These run against the kept triggers and constraints.

The RPCs are python_service and not ported yet, so their cases are needs_stub:
- upsert_budget_lines, its preview and get_account_month_actuals: api.reports.budgets (reports.api.10);
- redate_fiscal_period: api.bookkeeping.fiscal_period_redate (bookkeeping, fiscal-year-service.ts);
- get_account_budget_line_counts: api.accounts.budget_line_counts (ledger, the prune route); get_account_usage_counts
  is ported (api.accounts.usage).
RLS for a session (withUserContext) is the CompanyScoped hook, company_scope (PLAN 4.2). Dropped: the preview's
`provolatile = 's'` (a SQL function's volatility; the Python preview has none, its "writes nothing" half stays).
"""

import json
from collections.abc import Awaitable
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.accounts.budget_line_counts import get_account_budget_line_counts
from api.accounts.usage import get_account_usage_counts
from api.bookkeeping.fiscal_period_redate import redate_fiscal_period
from api.companies.scoping import company_scope
from api.dimensions.ensure import ensure_company_dimensions
from api.models.platform import Budget, BudgetLine
from api.reports.budgets import get_account_month_actuals, upsert_budget_lines, upsert_budget_lines_preview
from api.tests.banking.pg_world import subset
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  insert_company,
  insert_company_member,
  insert_fiscal_period,
  insert_posted_journal_entry,
  insert_user,
  refused,
  scalar,
  seed_company,
  set_active_company,
)
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

UPSERT = pytest.mark.needs_stub("api.reports.budgets.upsert_budget_lines")
ACTUALS = pytest.mark.needs_stub("api.reports.budgets.get_account_month_actuals")
REDATE = pytest.mark.needs_stub("api.bookkeeping.fiscal_period_redate.redate_fiscal_period")
LINE_COUNTS = pytest.mark.needs_stub("api.accounts.budget_line_counts.get_account_budget_line_counts")

P_AND_L = ["3010", "4010", "5010", "6110", "8999"]


async def insert_accounts(session: AsyncSession, company_id: UUID, user_id: UUID, numbers: list[str] = P_AND_L) -> None:
  for n in numbers:
    cls = int(n[0])
    await session.execute(
      text("""
        INSERT INTO chart_of_accounts
          (user_id, company_id, account_number, account_name, account_class,
           account_group, account_type, normal_balance, plan_type, is_system_account)
        VALUES (:u, :c, :n, :name, :cls, :grp, :type, :nb, 'full_bas', false)
        ON CONFLICT (company_id, account_number) DO NOTHING
      """),
      {
        "u": user_id,
        "c": company_id,
        "n": n,
        "name": f"Konto {n}",
        "cls": cls,
        "grp": n[:2],
        "type": "asset" if cls == 1 else "revenue" if cls == 3 else "expense",
        "nb": "credit" if cls == 3 else "debit",
      },
    )


async def seed_budget_company(session: AsyncSession) -> Seeded:
  """A company with a 2026 calendar year and a kontoplan of resultatkonton."""
  seeded = await seed_company(session)
  await insert_accounts(session, seeded.company_id, seeded.user_id)
  return seeded


async def insert_budget(session: AsyncSession, c: Seeded, *, fiscal_period_id: UUID | None = None, name: str = "Budget 2026", is_default: bool = False) -> UUID:
  return (
    await session.execute(
      text("INSERT INTO budgets (company_id, user_id, fiscal_period_id, name, is_default) VALUES (:c, :u, :p, :name, :d) RETURNING id"),
      {"c": c.company_id, "u": c.user_id, "p": fiscal_period_id or c.fiscal_period_id, "name": name, "d": is_default},
    )
  ).scalar_one()


async def insert_line(
  session: AsyncSession,
  budget_id: UUID,
  company_id: UUID,
  *,
  account: str = "3010",
  month: str = "2026-01-01",
  dimensions: dict[str, str] | None = None,
  amount: Decimal | int | str = -1000,
) -> None:
  await session.execute(
    text("""
      INSERT INTO budget_lines (budget_id, company_id, account_number, month, dimensions, amount)
      VALUES (:b, :c, :a, CAST(CAST(:m AS text) AS date), CAST(:d AS jsonb), :amount)
    """),
    {"b": budget_id, "c": company_id, "a": account, "m": month, "d": json.dumps(dimensions or {}), "amount": Decimal(amount)},
  )


async def budget_defaults(session: AsyncSession, fiscal_period_id: UUID) -> dict[str, bool]:
  rows = await session.execute(text("SELECT name, is_default FROM budgets WHERE fiscal_period_id = :p"), {"p": fiscal_period_id})
  return {r.name: r.is_default for r in rows}


async def line_amounts(session: AsyncSession, budget_id: UUID) -> dict[str, Decimal]:
  rows = await session.execute(
    text("""
      SELECT account_number || '|' || to_char(month, 'YYYY-MM') || '|' || dimensions::text AS k, amount
        FROM budget_lines WHERE budget_id = :b
    """),
    {"b": budget_id},
  )
  return {r.k: Decimal(r.amount) for r in rows}


async def run(session: AsyncSession, sql: str, **params: Any) -> None:
  await session.execute(text(sql), params)


async def sqlstate_of(session: AsyncSession, call: Awaitable[Any]) -> str | None:
  """The call must fail; it runs in a savepoint, as the TS's SAVEPOINT ... ROLLBACK TO SAVEPOINT did."""
  try:
    async with session.begin_nested():
      await call
  except DBAPIError as e:
    cause = e.orig.__cause__ if e.orig is not None else None
    return getattr(cause, "sqlstate", None)
  except Exception as e:  # the port's own refusal, raised with the SQL's ERRCODE
    return getattr(e, "sqlstate", None) or getattr(e, "code", None)
  raise AssertionError("expected the call to be refused")


class TestBudgets:
  async def test_keeps_one_default_per_year_a_budget_that_becomes_the_default_takes_it_from_the_other(self, session: AsyncSession) -> None:
    c = await seed_budget_company(session)
    await insert_budget(session, c, name="Budget 2026", is_default=True)
    await insert_budget(session, c, name="Prognos 1", is_default=True)
    assert await budget_defaults(session, c.fiscal_period_id) == {"Budget 2026": False, "Prognos 1": True}

    await run(session, "UPDATE budgets SET is_default = true WHERE fiscal_period_id = :p AND name = 'Budget 2026'", p=c.fiscal_period_id)
    assert await budget_defaults(session, c.fiscal_period_id) == {"Budget 2026": True, "Prognos 1": False}

  async def test_refuses_a_name_the_year_already_has_case_aside_and_a_name_with_surrounding_blanks(self, session: AsyncSession) -> None:
    c = await seed_budget_company(session)
    await insert_budget(session, c, name="Budget 2026")
    async with refused(session) as same_name:
      await insert_budget(session, c, name="budget 2026")
    assert same_name.sqlstate == "23505"
    async with refused(session) as blanks:
      await insert_budget(session, c, name=" Prognos ")
    assert blanks.sqlstate == "23514"
    # Another year may reuse the name.
    nxt = await insert_fiscal_period(session, c.user_id, c.company_id, period_start=date(2027, 1, 1), period_end=date(2027, 12, 31), name="2027")
    assert await insert_budget(session, c, fiscal_period_id=nxt, name="Budget 2026")

  async def test_never_makes_an_archived_budget_the_default(self, session: AsyncSession) -> None:
    c = await seed_budget_company(session)
    budget_id = await insert_budget(session, c, is_default=True)
    async with refused(session) as archived_default:
      await run(session, "UPDATE budgets SET archived_at = now() WHERE id = :id", id=budget_id)
    assert archived_default.sqlstate == "23514"
    await run(session, "UPDATE budgets SET archived_at = now(), is_default = false WHERE id = :id", id=budget_id)

  async def test_keeps_a_budget_in_its_year_and_only_in_a_year_of_its_own_company(self, session: AsyncSession) -> None:
    c = await seed_budget_company(session)
    budget_id = await insert_budget(session, c)
    nxt = await insert_fiscal_period(session, c.user_id, c.company_id, period_start=date(2027, 1, 1), period_end=date(2027, 12, 31), name="2027")
    async with refused(session, "kan inte flyttas"):
      await run(session, "UPDATE budgets SET fiscal_period_id = :p WHERE id = :id", p=nxt, id=budget_id)

    other = await seed_budget_company(session)
    async with refused(session) as foreign_year:
      await insert_budget(session, c, fiscal_period_id=other.fiscal_period_id)
    assert foreign_year.sqlstate == "23503"

  async def test_writes_the_audit_log_for_budgets_and_their_lines(self, session: AsyncSession) -> None:
    c = await seed_budget_company(session)
    budget_id = await insert_budget(session, c)
    await insert_line(session, budget_id, c.company_id)
    rows = await session.execute(
      text("SELECT table_name FROM audit_log WHERE company_id = :c AND table_name IN ('budgets', 'budget_lines') ORDER BY table_name"),
      {"c": c.company_id},
    )
    assert [r.table_name for r in rows] == ["budget_lines", "budgets"]


class TestBudgetLines:
  async def test_takes_a_resultatkonto_month_inside_the_year_revenue_negative(self, session: AsyncSession) -> None:
    c = await seed_budget_company(session)
    budget_id = await insert_budget(session, c)
    await insert_line(session, budget_id, c.company_id, account="3010", month="2026-12-01", amount="-12345.67")
    assert await line_amounts(session, budget_id) == {"3010|2026-12|{}": Decimal("-12345.67")}

  async def test_refuses_a_month_outside_the_year_a_mid_month_date_a_balance_sheet_account_a_bad_tag_and_a_zero(self, session: AsyncSession) -> None:
    c = await seed_budget_company(session)
    budget_id = await insert_budget(session, c, name="Budget 2026")
    async with refused(session, 'utanför räkenskapsåret.*"Budget 2026"'):
      await insert_line(session, budget_id, c.company_id, month="2027-01-01")
    async with refused(session, "utanför räkenskapsåret"):
      await insert_line(session, budget_id, c.company_id, month="2025-12-01")
    for line in (
      {"month": "2026-03-15"},
      {"account": "1930"},
      {"dimensions": {"x": "P1"}},
      {"dimensions": {"6": "a{b"}},
      {"amount": 0},
    ):
      async with refused(session) as refusal:
        await insert_line(session, budget_id, c.company_id, **line)
      assert refusal.sqlstate == "23514", line

  async def test_refuses_an_account_outside_the_kontoplan(self, session: AsyncSession) -> None:
    c = await seed_budget_company(session)
    budget_id = await insert_budget(session, c)
    async with refused(session) as refusal:
      await insert_line(session, budget_id, c.company_id, account="3999")
    assert refusal.sqlstate == "23503"

  async def test_lets_a_first_year_that_starts_mid_month_own_its_start_month(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id, name="Nystart AB")
    await insert_company_member(session, company_id, user_id)
    await insert_accounts(session, company_id, user_id)
    fiscal_period_id = await insert_fiscal_period(session, user_id, company_id, period_start=date(2026, 3, 15), period_end=date(2026, 12, 31))
    budget_id = await insert_budget(session, Seeded(user_id, company_id, fiscal_period_id))
    await insert_line(session, budget_id, company_id, month="2026-03-01")
    async with refused(session, "utanför räkenskapsåret"):
      await insert_line(session, budget_id, company_id, month="2026-02-01")

  async def test_takes_no_new_or_changed_amounts_on_an_archived_budget(self, session: AsyncSession) -> None:
    c = await seed_budget_company(session)
    budget_id = await insert_budget(session, c)
    await insert_line(session, budget_id, c.company_id)
    await run(session, "UPDATE budgets SET archived_at = now() WHERE id = :id", id=budget_id)
    async with refused(session, "arkiverad"):
      await insert_line(session, budget_id, c.company_id, month="2026-02-01")
    async with refused(session, "arkiverad"):
      await run(session, "UPDATE budget_lines SET amount = -1 WHERE budget_id = :b", b=budget_id)

  async def test_is_one_cell_per_account_month_and_tag_the_tag_is_part_of_the_cell_key_order_aside(self, session: AsyncSession) -> None:
    c = await seed_budget_company(session)
    budget_id = await insert_budget(session, c)
    await insert_line(session, budget_id, c.company_id, account="5010")
    await insert_line(session, budget_id, c.company_id, account="5010", dimensions={"1": "K1", "6": "P1"})
    for dimensions in ({}, {"6": "P1", "1": "K1"}):
      async with refused(session) as refusal:
        await insert_line(session, budget_id, c.company_id, account="5010", dimensions=dimensions)
      assert refusal.sqlstate == "23505"

  async def test_goes_with_its_budget_and_with_its_account(self, session: AsyncSession) -> None:
    c = await seed_budget_company(session)
    budget_id = await insert_budget(session, c)
    await insert_line(session, budget_id, c.company_id, account="3010")
    await insert_line(session, budget_id, c.company_id, account="6110", amount=50)
    await run(session, "DELETE FROM chart_of_accounts WHERE company_id = :c AND account_number = '6110'", c=c.company_id)
    assert list(await line_amounts(session, budget_id)) == ["3010|2026-01|{}"]
    await run(session, "DELETE FROM budgets WHERE id = :id", id=budget_id)
    assert await scalar(session, "SELECT count(*) FROM budget_lines WHERE budget_id = :b", b=budget_id) == 0


class TestBudgetsUnderRlsAndTheWriterRole:
  @UPSERT
  async def test_a_writing_member_saves_a_viewer_cannot_write_and_an_outsider_sees_nothing(self, session: AsyncSession) -> None:
    c = await seed_budget_company(session)
    await set_active_company(session, c.user_id, c.company_id)
    budget_id = await insert_budget(session, c)
    await insert_line(session, budget_id, c.company_id)

    async with company_scope(session, c.user_id, c.company_id):
      created = await session.execute(
        text("INSERT INTO budgets (company_id, user_id, fiscal_period_id, name) VALUES (:c, :u, :p, 'Prognos') RETURNING id"),
        {"c": c.company_id, "u": c.user_id, "p": c.fiscal_period_id},
      )
      assert len(created.all()) == 1
      saved = await upsert_budget_lines(session, budget_id, [{"account_number": "4010", "month": "2026-02-01", "amount": 200}])
      assert subset(saved, {"ok": True, "inserted": 1})

    viewer = await insert_user(session)
    await insert_company_member(session, c.company_id, viewer, "viewer")
    await set_active_company(session, viewer, c.company_id)
    async with company_scope(session, viewer, c.company_id):
      assert len((await session.execute(select(Budget.id).where(Budget.id == budget_id))).all()) == 1
      viewer_insert = session.execute(
        text("INSERT INTO budgets (company_id, user_id, fiscal_period_id, name) VALUES (:c, :u, :p, 'Nej')"),
        {"c": c.company_id, "u": viewer, "p": c.fiscal_period_id},
      )
      assert await sqlstate_of(session, viewer_insert) == "42501"
      viewer_save = upsert_budget_lines(session, budget_id, [{"account_number": "4010", "month": "2026-03-01", "amount": 200}])
      assert await sqlstate_of(session, viewer_save) == "42501"
      # A save that only removes a cell: RLS would filter the DELETE to nothing, so the writer refuses up front
      # instead of counting it.
      viewer_remove = upsert_budget_lines(session, budget_id, [{"account_number": "3010", "month": "2026-01-01", "amount": 0}])
      assert await sqlstate_of(session, viewer_remove) == "42501"
    assert subset(await line_amounts(session, budget_id), {"3010|2026-01|{}": Decimal(-1000)})

    outsider = await seed_budget_company(session)
    await set_active_company(session, outsider.user_id, outsider.company_id)
    async with company_scope(session, outsider.user_id, outsider.company_id):
      assert (await session.execute(select(BudgetLine.id).where(BudgetLine.budget_id == budget_id))).all() == []
      answer = await upsert_budget_lines_preview(session, budget_id, [{"account_number": "3010", "month": "2026-01-01", "amount": -1}])
      assert subset(answer, {"ok": False, "code": "BUDGET_NOT_FOUND"})


@UPSERT
class TestUpsertBudgetLines:
  async def test_saves_the_cells_and_counts_what_changed_0_removes_a_cell(self, session: AsyncSession) -> None:
    c = await seed_budget_company(session)
    budget_id = await insert_budget(session, c)
    first = await upsert_budget_lines(
      session,
      budget_id,
      [
        {"account_number": "3010", "month": "2026-01-01", "amount": -1000},
        {"account_number": "5010", "month": "2026-01-01", "amount": 300},
        {"account_number": "5010", "month": "2026-01-01", "dimensions": {"6": "P1"}, "amount": 100},
      ],
    )
    assert subset(first, {"ok": True, "inserted": 3, "updated": 0, "deleted": 0, "unchanged": 0})

    second = await upsert_budget_lines(
      session,
      budget_id,
      [
        {"account_number": "3010", "month": "2026-01-01", "amount": -1100},
        {"account_number": "5010", "month": "2026-01-01", "amount": 300},
        {"account_number": "5010", "month": "2026-01-01", "dimensions": {"6": "P1"}, "amount": 0},
        {"account_number": "6110", "month": "2026-02-01", "amount": Decimal("12.345")},
      ],
    )
    assert subset(second, {"ok": True, "inserted": 1, "updated": 1, "deleted": 1, "unchanged": 1})
    assert await line_amounts(session, budget_id) == {
      "3010|2026-01|{}": Decimal(-1100),
      "5010|2026-01|{}": Decimal(300),
      "6110|2026-02|{}": Decimal("12.35"),
    }

  async def test_the_preview_answers_the_same_counts_and_writes_nothing(self, session: AsyncSession) -> None:
    c = await seed_budget_company(session)
    budget_id = await insert_budget(session, c)
    answer = await upsert_budget_lines_preview(session, budget_id, [{"account_number": "3010", "month": "2026-01-01", "amount": -1000}])
    assert subset(answer, {"ok": True, "inserted": 1})
    assert await line_amounts(session, budget_id) == {}

  async def test_refuses_the_whole_save_when_one_cell_is_wrong_and_names_it(self, session: AsyncSession) -> None:
    c = await seed_budget_company(session)
    budget_id = await insert_budget(session, c)
    good = {"account_number": "3010", "month": "2026-01-01", "amount": -1000}

    assert await upsert_budget_lines(session, budget_id, [good, {"account_number": "3999", "month": "2026-01-01", "amount": 5}]) == {
      "ok": False,
      "code": "BUDGET_ACCOUNT_NOT_FOUND",
      "account_numbers": ["3999"],
    }
    outside = await upsert_budget_lines(session, budget_id, [good, {"account_number": "5010", "month": "2027-01-01", "amount": 5}])
    assert subset(
      outside,
      {"ok": False, "code": "BUDGET_MONTH_OUTSIDE_YEAR", "months": ["2027-01-01"], "period_start": "2026-01-01", "period_end": "2026-12-31"},
    )
    assert subset(await upsert_budget_lines(session, budget_id, [good, good]), {"ok": False, "code": "BUDGET_LINES_DUPLICATE"})
    assert subset(
      await upsert_budget_lines(session, budget_id, [{"account_number": "3010", "month": "januari", "amount": 1}]),
      {"ok": False, "code": "VALIDATION_ERROR"},
    )
    # What the table CHECKs refuse, the preview refuses first, so the dry run and the save agree: a balance sheet
    # account even when it is in the kontoplan, NaN, and a malformed tag.
    await insert_accounts(session, c.company_id, c.user_id, ["1930"])
    assert subset(
      await upsert_budget_lines_preview(session, budget_id, [{"account_number": "1930", "month": "2026-01-01", "amount": 5}]),
      {"ok": False, "code": "VALIDATION_ERROR", "account_numbers": ["1930"]},
    )
    assert subset(
      await upsert_budget_lines(session, budget_id, [{"account_number": "3010", "month": "2026-01-01", "amount": "NaN"}]),
      {"ok": False, "code": "VALIDATION_ERROR"},
    )
    assert subset(
      await upsert_budget_lines(session, budget_id, [{"account_number": "3010", "month": "2026-01-01", "dimensions": {"x": "P1"}, "amount": 5}]),
      {"ok": False, "code": "VALIDATION_ERROR"},
    )
    assert await line_amounts(session, budget_id) == {}

    await run(session, "UPDATE budgets SET archived_at = now() WHERE id = :id", id=budget_id)
    assert subset(await upsert_budget_lines(session, budget_id, [good]), {"ok": False, "code": "BUDGET_ARCHIVED"})
    assert subset(await upsert_budget_lines(session, uuid4(), [good]), {"ok": False, "code": "BUDGET_NOT_FOUND"})


async def seed_actuals(session: AsyncSession) -> Seeded:
  c = await seed_budget_company(session)

  async def post(voucher_number: int, entry_date: date, lines: tuple[Line, ...], source_type: str = "manual") -> None:
    await insert_posted_journal_entry(session, c, voucher_number=voucher_number, entry_date=entry_date, source_type=source_type, lines=lines)

  await post(1, date(2026, 1, 15), (Line("1930", debit_amount=10000), Line("3010", credit_amount=10000)))
  await post(
    2,
    date(2026, 2, 10),
    (
      Line("5010", debit_amount=3000),
      Line("6110", debit_amount=500, dimensions={"6": "P1"}),
      Line("6110", debit_amount=200, dimensions={"6": "P1", "1": "K1"}),
      Line("1930", credit_amount=3700),
    ),
  )
  # The resultatavslut: left out, as the resultatrapport leaves it out.
  await post(3, date(2026, 12, 31), (Line("3010", debit_amount=10000), Line("8999", credit_amount=10000)), "year_end")
  return c


async def actuals(
  session: AsyncSession, company_id: UUID, period_id: UUID, from_: date | None = None, to: date | None = None, dims: dict[str, str] | None = None
) -> list[str]:
  rows = await get_account_month_actuals(session, company_id, period_id, from_, to, dims)
  return [f"{r['account_number']} {r['month'].strftime('%Y-%m')} {Decimal(r['amount']).normalize():f}" for r in rows]


async def summaries_ready(session: AsyncSession, company_id: UUID, ready: bool) -> None:
  if ready:
    await run(session, "INSERT INTO ledger_account_days_companies (company_id) VALUES (:c) ON CONFLICT DO NOTHING", c=company_id)
  else:
    await run(session, "DELETE FROM ledger_account_days_companies WHERE company_id = :c", c=company_id)


@ACTUALS
class TestGetAccountMonthActuals:
  async def test_reads_the_summaries_and_the_lines_alike_debit_minus_credit_without_the_year_end_chain(self, session: AsyncSession) -> None:
    c = await seed_actuals(session)
    await summaries_ready(session, c.company_id, True)
    expected = ["3010 2026-01 -10000", "5010 2026-02 3000", "6110 2026-02 700"]
    assert await actuals(session, c.company_id, c.fiscal_period_id) == expected

    await summaries_ready(session, c.company_id, False)
    assert await actuals(session, c.company_id, c.fiscal_period_id) == expected

  async def test_filters_one_dimension_value_or_several_and_a_window_of_whole_months_on_both_paths(self, session: AsyncSession) -> None:
    c = await seed_actuals(session)
    for ready in (True, False):
      await summaries_ready(session, c.company_id, ready)
      assert await actuals(session, c.company_id, c.fiscal_period_id, dims={"6": "P1"}) == ["6110 2026-02 700"], f"ready {ready}"
      assert await actuals(session, c.company_id, c.fiscal_period_id, dims={"6": "P1", "1": "K1"}) == ["6110 2026-02 200"], f"ready {ready}"
      assert await actuals(session, c.company_id, c.fiscal_period_id, date(2026, 2, 1), date(2026, 2, 28)) == [
        "5010 2026-02 3000",
        "6110 2026-02 700",
      ], f"ready {ready}"

  async def test_answers_nothing_for_a_year_of_another_company(self, session: AsyncSession) -> None:
    c = await seed_actuals(session)
    other = await seed_budget_company(session)
    assert await actuals(session, other.company_id, c.fiscal_period_id) == []


class TestRedateFiscalPeriodAndBudgets:
  @REDATE
  async def test_refuses_a_re_date_that_leaves_a_budget_month_outside_the_year_naming_the_budget_in_the_dry_run_too(self, session: AsyncSession) -> None:
    c = await seed_budget_company(session)
    budget_id = await insert_budget(session, c, name="Budget 2026")
    await insert_line(session, budget_id, c.company_id, month="2026-12-01")

    for dry_run in (True, False):
      result = await redate_fiscal_period(session, c.company_id, c.fiscal_period_id, None, date(2026, 11, 30), None, dry_run, c.user_id)
      assert subset(result, {"ok": False, "code": "FISCAL_PERIOD_DATES_BLOCKED"})
      blocker = next((b for b in result["blockers"] if b["code"] == "budget_months_outside"), None)
      assert blocker is not None
      assert '"Budget 2026"' in blocker["message_sv"]
    assert await scalar(session, "SELECT period_end::text FROM fiscal_periods WHERE id = :p", p=c.fiscal_period_id) == "2026-12-31"

  @REDATE
  async def test_moves_the_year_when_every_budget_month_stays_inside_it(self, session: AsyncSession) -> None:
    c = await seed_budget_company(session)
    budget_id = await insert_budget(session, c)
    await insert_line(session, budget_id, c.company_id, month="2026-11-01")
    result = await redate_fiscal_period(session, c.company_id, c.fiscal_period_id, None, date(2026, 11, 30), None, False, c.user_id)
    assert subset(result, {"ok": True, "changed": True})

  async def test_refuses_a_direct_update_of_the_dates_too(self, session: AsyncSession) -> None:
    c = await seed_budget_company(session)
    budget_id = await insert_budget(session, c, name="Budget 2026")
    await insert_line(session, budget_id, c.company_id, month="2026-12-01")
    async with refused(session, 'Budget "Budget 2026" har belopp för månader utanför'):
      await run(session, "UPDATE fiscal_periods SET period_end = '2026-11-30' WHERE id = :p", p=c.fiscal_period_id)


class TestTheKontoplanSeesBudgetLines:
  @LINE_COUNTS
  async def test_counts_budget_lines_per_account_apart_from_the_journal_usage_count(self, session: AsyncSession) -> None:
    c = await seed_budget_company(session)
    budget_id = await insert_budget(session, c)
    await insert_line(session, budget_id, c.company_id, account="4010", month="2026-01-01", amount=10)
    await insert_line(session, budget_id, c.company_id, account="4010", month="2026-02-01", amount=10)

    counts = await get_account_budget_line_counts(session, c.company_id)
    assert [(r["account_number"], int(r["budget_line_count"])) for r in counts] == [("4010", 2)]
    usage = await get_account_usage_counts(session, c.company_id)
    assert [r for r in usage if r["account_number"] == "4010"] == []


async def project_dimension(session: AsyncSession, company_id: UUID) -> UUID:
  await ensure_company_dimensions(session, company_id)
  return await scalar(session, "SELECT id FROM dimensions WHERE company_id = :c AND sie_dim_no = 6", c=company_id)


async def insert_value(session: AsyncSession, company_id: UUID, dimension_id: UUID, code: str) -> None:
  await run(
    session,
    "INSERT INTO dimension_values (company_id, dimension_id, code, name) VALUES (:c, :d, :code, :code)",
    c=company_id,
    d=dimension_id,
    code=code,
  )


class TestDimensionRetentionCoversBudgetLines:
  async def test_refuses_deleting_a_value_or_a_dimension_a_budget_line_uses_naming_the_budget_an_unused_value_goes(self, session: AsyncSession) -> None:
    c = await seed_budget_company(session)
    project = await project_dimension(session, c.company_id)
    region = await scalar(
      session,
      """INSERT INTO dimensions (company_id, sie_dim_no, name, resets_annually, is_system, sort_order)
         VALUES (:c, 20, 'Region', false, false, 30) RETURNING id""",
      c=c.company_id,
    )
    for dimension_id, code in ((project, "P1"), (project, "P2"), (region, "R1")):
      await insert_value(session, c.company_id, dimension_id, code)
    budget_id = await insert_budget(session, c, name="Budget 2026")
    await insert_line(session, budget_id, c.company_id, dimensions={"6": "P1", "20": "R1"})

    async with refused(session, 'Värdet "P1" används i budgeten "Budget 2026"'):
      await run(session, "DELETE FROM dimension_values WHERE company_id = :c AND code = 'P1'", c=c.company_id)
    async with refused(session, r'Dimensionen 20 \(Region\) används i budgeten "Budget 2026"'):
      await run(session, "DELETE FROM dimensions WHERE id = :id", id=region)
    await run(session, "DELETE FROM dimension_values WHERE company_id = :c AND code = 'P2'", c=c.company_id)

  async def test_stands_aside_inside_the_destructive_window_of_a_reset_or_an_undo_and_the_line_keeps_its_tag(self, session: AsyncSession) -> None:
    c = await seed_budget_company(session)
    project = await project_dimension(session, c.company_id)
    await insert_value(session, c.company_id, project, "P1")
    budget_id = await insert_budget(session, c)
    await insert_line(session, budget_id, c.company_id, dimensions={"6": "P1"})

    # The operator and sandbox-teardown override, transaction-local as the TS's set_config(..., true).
    await run(session, "SELECT set_config('gnubok.allow_delete', 'true', true)")
    await run(session, "DELETE FROM dimension_values WHERE company_id = :c AND code = 'P1'", c=c.company_id)
    await run(session, "SELECT set_config('gnubok.allow_delete', '', true)")
    assert list(await line_amounts(session, budget_id)) == ['3010|2026-01|{"6": "P1"}']
