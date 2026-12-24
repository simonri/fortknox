"""Port of src/lib/vat/__tests__/kontantmetod-cutoff-vat-facts.test.ts. The rows are real; the assessment itself is
bookkeeping's and answers what each case sets, as the TS suite mocked it."""

from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import kontantmetod_cutoff
from api.tests.vat.conftest import Filer, MakeFiler
from api.vat.filing_settings_repository import KontantmetodCutoffFactsRepository
from api.vat.kontantmetod_cutoff_vat_facts import fetch_kontantmetod_cutoff_vat_facts
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

QUIET = {"incompleteYearEnds": [], "legacyCutoffPeriodEnds": []}
UNAVAILABLE = {**QUIET, "unavailable": True}


@dataclass
class Assessment:
  complete: bool


class Assessments:
  def __init__(self) -> None:
    self.complete = False
    self.error: Exception | None = None
    self.calls: list[tuple[Any, ...]] = []

  async def assess(self, session: Any, company_id: Any, period: dict[str, Any], next_period_id: str | None, entity_type: str) -> Assessment:
    self.calls.append((company_id, period["id"], next_period_id, entity_type))
    if self.error:
      raise self.error
    return Assessment(self.complete)


@pytest.fixture
def assessments(monkeypatch: pytest.MonkeyPatch) -> Assessments:
  assessments = Assessments()
  monkeypatch.setattr(kontantmetod_cutoff, "assess_kontantmetod_cutoff", assessments.assess)
  return assessments


async def year_2026(filer: Filer) -> str:
  await filer.years(("2026-01-01", "2026-12-31"))
  return str((await filer.session.execute(text("SELECT id FROM fiscal_periods WHERE company_id = :c"), {"c": filer.company_id})).scalar_one())


async def facts(filer: Filer, start: str, end: str) -> Any:
  return await fetch_kontantmetod_cutoff_vat_facts(filer.session, filer.company_id, start, end)


async def marker(filer: Filer, period_id: UUID, kind: str, entry_date: str, status: str) -> None:
  """An aggregate cut-off verifikat an older version booked, with its marker, written past the triggers."""
  ids = {"c": filer.company_id, "u": filer.user_id, "p": period_id, "e": uuid4()}
  await filer.session.execute(text("SET LOCAL session_replication_role = replica"))
  await filer.session.execute(
    text("""
      INSERT INTO journal_entries (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description, source_type, status)
      VALUES (:e, :u, :c, :p, :n, 'A', :d, 'Kontantmetod', 'manual', :s)
    """),
    {**ids, "n": uuid4().int % 100_000 + 1, "d": date.fromisoformat(entry_date), "s": status},
  )
  await filer.session.execute(
    text("INSERT INTO kontantmetod_cutoff_entries (company_id, fiscal_period_id, journal_entry_id, kind) VALUES (:c, :p, :e, :k)"),
    {"c": ids["c"], "p": period_id, "e": ids["e"], "k": kind},
  )
  await filer.session.execute(text("SET LOCAL session_replication_role = origin"))


async def test_returns_nothing_for_a_company_that_does_not_use_kontantmetoden(make_filer: MakeFiler, assessments: Assessments) -> None:
  filer = await make_filer(accounting_method="accrual")
  await year_2026(filer)
  assert await facts(filer, "2026-10-01", "2026-12-31") is None
  assert assessments.calls == []


async def test_lists_an_open_year_ending_inside_the_period_whose_cutoff_is_incomplete(make_filer: MakeFiler, assessments: Assessments) -> None:
  filer = await make_filer(accounting_method="cash")
  year = await year_2026(filer)
  assert await facts(filer, "2026-10-01", "2026-12-31") == {**QUIET, "incompleteYearEnds": [{"fiscal_period_id": year, "period_end": "2026-12-31"}]}
  assert assessments.calls == [(filer.company_id, year, None, "aktiebolag")]


async def test_is_silent_without_a_year_end_with_a_complete_cutoff_or_a_closed_year(make_filer: MakeFiler, assessments: Assessments) -> None:
  filer = await make_filer(accounting_method="cash")
  await year_2026(filer)
  assert await facts(filer, "2026-07-01", "2026-09-30") == QUIET
  assert assessments.calls == []

  assessments.complete = True
  assert await facts(filer, "2026-10-01", "2026-12-31") == QUIET
  assert len(assessments.calls) == 1

  assessments.complete = False
  await filer.session.execute(text("SET LOCAL session_replication_role = replica"))
  await filer.session.execute(text("UPDATE fiscal_periods SET is_closed = true WHERE company_id = :c"), {"c": filer.company_id})
  await filer.session.execute(text("SET LOCAL session_replication_role = origin"))
  assert await facts(filer, "2026-10-01", "2026-12-31") == QUIET
  assert len(assessments.calls) == 1


async def test_names_a_legacy_cutoff_whose_verifikat_fall_inside_the_period(make_filer: MakeFiler, assessments: Assessments) -> None:
  filer = await make_filer(accounting_method="cash")
  assessments.complete = True
  year = UUID(await year_2026(filer))
  await marker(filer, year, "receivable_reversal", "2026-01-01", "posted")
  await marker(filer, year, "payable", "2025-12-31", "posted")
  await marker(filer, year, "payable_reversal", "2026-02-01", "reversed")
  assert (await facts(filer, "2026-01-01", "2026-03-31"))["legacyCutoffPeriodEnds"] == ["2025-12-31"]
  assert (await facts(filer, "2025-10-01", "2025-12-31"))["legacyCutoffPeriodEnds"] == ["2025-12-31"]
  assert (await facts(filer, "2026-04-01", "2026-06-30"))["legacyCutoffPeriodEnds"] == []


async def test_never_raises_a_failed_read_comes_back_as_unavailable(make_filer: MakeFiler, assessments: Assessments, monkeypatch: pytest.MonkeyPatch) -> None:
  filer = await make_filer(accounting_method="cash")
  await year_2026(filer)
  assessments.error = RuntimeError("timeout")
  assert await facts(filer, "2026-10-01", "2026-12-31") == UNAVAILABLE

  async def fail(repository: KontantmetodCutoffFactsRepository, start: str, end: str) -> Any:
    await repository.session.execute(text("SELECT 1 / 0"))

  assessments.error = None
  monkeypatch.setattr(KontantmetodCutoffFactsRepository, "list_fiscal_years_ending_in", fail)
  assert await facts(filer, "2026-10-01", "2026-12-31") == UNAVAILABLE
  assert (await filer.session.execute(text("SELECT 1"))).scalar_one() == 1
