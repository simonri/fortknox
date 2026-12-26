"""scripts/repair-result-appropriation.ts as api.closing.result_repair_sweep and `api.cli closing
repair-result-appropriation`, against the database. Accounted had no test of the script itself, only of the assessment
and the posting it calls (tests/bookkeeping/test_result_appropriation_repair.py)."""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.cli.closing import ACTOR_LABEL, app
from api.closing import result_repair_sweep as sweep
from api.closing.result_repair_sweep import RepairTotals, print_summary, sweep_historical_result_repairs
from api.common.db import DBContext, set_session_context
from api.tests.bookkeeping.engine_fakes import insert_accounts
from api.tests.bookkeeping.journal_fixtures import entry
from api.tests.fixtures.pg import Line, Seeded, commit_checks, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from typer.testing import CliRunner


class Out:
  def __init__(self) -> None:
    self.logs: list[str] = []
    self.errs: list[str] = []
    self.commits = 0


async def opened_year(session: AsyncSession, *, amount: str = "125000.00", other: str | None = None) -> tuple[Seeded, UUID]:
  """An aktiebolag's open 2026 whose opening balance left last year's result on 2099 (credit = profit)."""
  s = await seed_company(session)
  await session.execute(
    text(
      "INSERT INTO company_settings (user_id, company_id, entity_type) VALUES (:u, :c, 'aktiebolag')"
      + " ON CONFLICT (company_id) DO UPDATE SET entity_type = 'aktiebolag'"
    ),
    {"u": s.user_id, "c": s.company_id},
  )
  await insert_accounts(session, s.company_id, s.user_id, "1930", "2098", "2099")

  async def book(number: int, source_type: str, value: str) -> UUID:
    return await entry(
      session,
      s,
      number=number,
      series="A",
      entry_date="2026-01-01",
      source_type=source_type,
      description="Verifikat",
      lines=(Line("1930", debit_amount=value), Line("2099", credit_amount=value)),
    )

  opening = await book(1, "opening_balance", amount)
  if other is not None:
    await book(2, "manual", other)
  await session.execute(text("UPDATE fiscal_periods SET opening_balance_entry_id = :e WHERE id = :p"), {"e": opening, "p": s.fiscal_period_id})
  return s, opening


async def run(session: AsyncSession, out: Out, *, commit: bool = False, company: Any = None, period: Any = None, user: Any = None) -> RepairTotals:
  async def checkpoint() -> None:
    out.commits += 1
    await commit_checks(session)

  await set_session_context(session, DBContext(actor_type="system", actor_label=ACTOR_LABEL))
  return await sweep_historical_result_repairs(
    session,
    commit=commit,
    company_id=str(company) if company else None,
    period_id=str(period) if period else None,
    user_id=str(user) if user else None,
    checkpoint=checkpoint,
    log=out.logs.append,
    err=out.errs.append,
  )


async def appropriations(session: AsyncSession, s: Seeded) -> list[Any]:
  sql = "SELECT id::text, status, voucher_series, voucher_number, user_id FROM journal_entries WHERE company_id = :c AND source_type = 'result_appropriation'"
  return list((await session.execute(text(sql), {"c": s.company_id})).all())


@pytest.mark.asyncio
class TestSweep:
  async def test_a_dry_run_lists_every_companys_safe_and_reviewed_periods_and_writes_nothing(self, session: AsyncSession) -> None:
    safe, _ = await opened_year(session, amount="42500.50")
    review, _ = await opened_year(session, other="100.00")
    skipped = await seed_company(session)
    await session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": skipped.company_id})
    out = Out()
    totals = await run(session, out)

    (name,) = (await session.execute(text("SELECT name FROM fiscal_periods WHERE id = :p"), {"p": safe.fiscal_period_id})).one()
    assert out.logs == [
      "Scanning 3 company(ies)...\n",
      f"  SAFE {safe.company_id} / {name} ({safe.fiscal_period_id}): profit 42500.5 kr, 2099 D 42500.5 / 2098 K 42500.5",
    ]
    assert out.errs == [
      f"  REVIEW {review.company_id} / {name} ({review.fiscal_period_id}): "
      + "current 2099 differs from the explicit opening amount (opening 2099=125000, current 2099=125100, other 2099 entries=1)"
    ]
    assert totals == RepairTotals(companies_scanned=3, periods_scanned=3, safe=1, manual_review=1, skipped=1)
    assert await appropriations(session, safe) == []
    assert out.commits == 0

  async def test_closed_and_locked_periods_are_not_listed(self, session: AsyncSession) -> None:
    s, _ = await opened_year(session)
    await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :p"), {"p": s.fiscal_period_id})
    assert await run(session, Out(), company=s.company_id) == RepairTotals(companies_scanned=1)

  async def test_a_period_outside_the_scope_is_left_alone(self, session: AsyncSession) -> None:
    s, _ = await opened_year(session)
    assert (await run(session, Out(), company=s.company_id, period=uuid4())).periods_scanned == 0
    assert (await run(session, Out(), company=s.company_id, period=s.fiscal_period_id)).safe == 1

  async def test_commit_posts_the_reviewed_period_under_the_named_user_once(self, session: AsyncSession) -> None:
    s, _ = await opened_year(session)
    out = Out()
    totals = await run(session, out, commit=True, company=s.company_id, period=s.fiscal_period_id, user=s.user_id)
    assert (totals.safe, totals.posted, totals.failed) == (1, 1, 0)
    assert out.commits == 1
    ((entry_id, status, series, number, user_id),) = await appropriations(session, s)
    assert (status, user_id) == ("posted", s.user_id)
    assert out.logs[-1] == f"    posted {series}{number} ({entry_id})"

    again = await run(session, Out(), commit=True, company=s.company_id, period=s.fiscal_period_id, user=s.user_id)
    assert (again.skipped, again.posted) == (1, 0)
    assert len(await appropriations(session, s)) == 1

  async def test_commit_refuses_a_user_outside_the_company(self, session: AsyncSession) -> None:
    s, _ = await opened_year(session)
    outsider = await seed_company(session)
    out = Out()
    totals = await run(session, out, commit=True, company=s.company_id, period=s.fiscal_period_id, user=outsider.user_id)
    assert (totals.posted, totals.failed) == (0, 1)
    assert "FAILED to post: User " in out.errs[0]
    assert await appropriations(session, s) == []

  async def test_a_period_that_changed_since_the_assessment_is_not_posted(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s, _ = await opened_year(session)
    assess = sweep.assess_historical_result_repair

    async def then_booked(session: AsyncSession, company_id: Any, period_id: Any) -> Any:
      assessment = await assess(session, company_id, period_id)
      await entry(
        session,
        s,
        number=2,
        series="A",
        entry_date="2026-01-02",
        source_type="manual",
        description="Verifikat",
        lines=(Line("1930", debit_amount=1), Line("2099", credit_amount=1)),
      )
      return assessment

    monkeypatch.setattr(sweep, "assess_historical_result_repair", then_booked)
    out = Out()
    totals = await run(session, out, commit=True, company=s.company_id, period=s.fiscal_period_id, user=s.user_id)
    assert (totals.safe, totals.posted, totals.revalidation_blocked) == (1, 0, 1)
    assert out.errs[0].startswith("    NOT POSTED after revalidation: current 2099 differs")

  async def test_one_failing_company_does_not_stop_the_sweep(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    broken, _ = await opened_year(session)
    good, _ = await opened_year(session)
    assess = sweep.assess_historical_result_repair

    async def fails_for_one(session: AsyncSession, company_id: Any, period_id: Any) -> Any:
      if company_id == str(broken.company_id):
        await session.execute(text("SELECT 1 / 0"))
      return await assess(session, company_id, period_id)

    monkeypatch.setattr(sweep, "assess_historical_result_repair", fails_for_one)
    out = Out()
    totals = await run(session, out)
    assert (totals.failed, totals.safe) == (1, 1)
    assert out.errs[0].endswith("FAILED to assess: division by zero")
    assert str(good.company_id) in out.logs[-1]

  async def test_an_invalid_company_id_is_a_counted_failure(self, session: AsyncSession) -> None:
    out = Out()
    assert await run(session, out, company="nope") == RepairTotals(companies_scanned=1, failed=1)
    assert out.errs == ['  nope: FAILED to list periods: invalid input syntax for type uuid: "nope"']


class TestCommand:
  def invoke(self, *args: str) -> Any:
    return CliRunner().invoke(app, ["repair-result-appropriation", *args])

  @pytest.mark.parametrize(
    ("args", "message"),
    [
      (["--period-id", "p"], "--period-id requires --company-id"),
      (["--commit", "--company-id", "c"], "--commit requires --company-id, --period-id, and --user-id"),
      (["--company-id", "c", "--period-id", "p", "--user-id", "--commit"], "--user-id requires a value"),
    ],
  )
  def test_refuses_a_wrong_scope_before_connecting(self, args: list[str], message: str) -> None:
    result = self.invoke(*args)
    assert result.exit_code == 1
    assert message in result.output
    assert "Database" not in result.output

  @pytest.mark.parametrize(("commit", "hint"), [(True, False), (False, True)])
  def test_the_summary_names_the_mode(self, commit: bool, hint: bool) -> None:
    lines: list[str] = []
    print_summary(lines.append, RepairTotals(posted=1), commit=commit)
    assert "Posted              : 1" in lines
    assert f"Mode                : {'COMMIT' if commit else 'DRY RUN'}" in lines
    assert ("Commit mode requires one reviewed" in lines[-1]) is hint
