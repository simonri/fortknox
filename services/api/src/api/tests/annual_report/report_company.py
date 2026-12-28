"""A company whose årsredovisning api.annual_report.build_data builds: its settings, years, narrative and verifikat in Postgres,
the parts other modules still stub (the trial balances, the kassaflödesanalys, the registers in Avtal och åtaganden, the SIE
parser) and the asset register planted. The port of makeSupabase and plantStandardReports in Accounted's
arsredovisning-k3.test.ts."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.annual_report.build_data import build_arsredovisning_data
from api.annual_report.trial_balance import TrialBalancePair
from api.models.closing import ArsredovisningNarrative
from api.models.tenancy import CompanySettings
from api.tests.fixtures.pg import Line, Seeded, insert_company, insert_company_member, insert_fiscal_period, insert_posted_journal_entry, insert_user
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

type Row = dict[str, Any]


def tb_row(account: str, name: str, *, opening: float = 0, debit: float = 0, credit: float = 0) -> Row:
  """A row as the trial balance reports it: the year opens with `opening` (net debit), `debit` and `credit` move it, the closing
  follows."""
  closing = opening + debit - credit
  return {
    "account_number": account,
    "account_name": name,
    "account_class": int(account[0]),
    "opening_debit": max(opening, 0),
    "opening_credit": max(-opening, 0),
    "period_debit": debit,
    "period_credit": credit,
    "closing_debit": max(closing, 0),
    "closing_credit": max(-closing, 0),
  }


def closing_row(account: str, name: str, debit: float, credit: float, *, opening_credit: float = 0) -> Row:
  """A row with the closing sums alone (they need not be a net) and no movement."""
  return {**tb_row(account, name), "opening_credit": opening_credit, "closing_debit": debit, "closing_credit": credit}


# A legacy 2240/8940 pair: opening 50 000, change 20 600, closing 70 600.
STANDARD_ROWS = [tb_row("2240", "Uppskjuten skatteskuld", opening=-50_000, credit=20_600), tb_row("8940", "Uppskjuten skatt", debit=20_600)]

CASH_FLOW = {
  "fiscal_period_id": "fp1",
  "period_start": "2025-01-01",
  "period_end": "2025-12-31",
  "lopande": {"resultat_efter_finansiella_poster": 300_000, "total": 300_000},
  "investerings": {"total": 0},
  "finansierings": {"total": 0},
  "total_cash_flow": 300_000,
  "unclassified_accounts": [],
  "reconciliation": {"opening_cash_1xxx": 300_000, "closing_cash_1xxx": 600_000, "is_reconciled": True},
}


@dataclass
class ReportCompany:
  """`trial_balance(year name, closing_entry)` and the other plants may be replaced before a build."""

  session: AsyncSession
  user_id: UUID
  company_id: UUID
  # The year's name -> its id.
  periods: dict[str, UUID]
  trial_balance: Callable[[str, str], Sequence[Mapping[str, Any]]] = lambda _year, _closing_entry: STANDARD_ROWS
  assets: list[Row] = field(default_factory=list)
  register_texts: dict[str, Any] | None = None
  cash_flow_error: Exception | None = None
  # The ParsedSIEFile of an archived file, by storage path.
  sie_files: dict[str, Row] = field(default_factory=dict)
  trial_balance_calls: list[tuple[str, str]] = field(default_factory=list)
  cash_flow_calls: int = 0
  register_calls: list[str] = field(default_factory=list)

  def plant_rows(self, *rows: Row) -> None:
    self.trial_balance = lambda _year, _closing_entry: rows

  def plant_pairs(self, pairs: Mapping[str, TrialBalancePair]) -> None:
    self.trial_balance = lambda year, closing_entry: pairs[year].full if closing_entry == "include" else pairs[year].pre_closing

  async def set_framework(self, framework: str, *, source: str = "election", change_reason: str | None = None, year: str = "2025") -> None:
    await self.session.execute(
      text("""
        UPDATE fiscal_period_frameworks SET framework = :framework, source = :source, change_reason = :reason, decided_at = now()
        WHERE company_id = :c AND fiscal_period_id = :p
      """),
      {"c": self.company_id, "p": self.periods[year], "framework": framework, "source": source, "reason": change_reason},
    )

  async def write_narrative(self, year: str = "2025", **fields: Any) -> None:
    self.session.add(ArsredovisningNarrative(company_id=self.company_id, user_id=self.user_id, fiscal_period_id=self.periods[year], **fields))
    await self.session.flush()

  async def post(
    self,
    voucher_number: int,
    entry_date: str,
    *lines: tuple[str, int, int],
    description: str = "Verifikat",
    source_type: str = "manual",
    reverses_id: UUID | None = None,
  ) -> UUID:
    day = date.fromisoformat(entry_date)
    return await insert_posted_journal_entry(
      self.session,
      Seeded(self.user_id, self.company_id, self.periods[str(day.year)]),
      voucher_number=voucher_number,
      entry_date=day,
      description=description,
      lines=[Line(account, debit, credit) for account, debit, credit in lines],
      source_type=source_type,
      reverses_id=reverses_id,
    )

  async def reverse(self, voucher_number: int, entry_date: str, original: UUID, *lines: tuple[str, int, int]) -> None:
    storno = await self.post(voucher_number, entry_date, *lines, source_type="storno", reverses_id=original)
    await self.session.execute(text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :s WHERE id = :id"), {"id": original, "s": storno})

  async def build(self, year: str = "2025") -> Any:
    self.session.expire_all()
    return await build_arsredovisning_data(self.session, self.company_id, self.periods[year])


async def make_report_company(
  session: AsyncSession,
  monkeypatch: pytest.MonkeyPatch,
  framework: str = "k2",
  *,
  years: Mapping[str, tuple[str, str]] | None = None,
  entity_type: str = "aktiebolag",
  **settings: Any,
) -> ReportCompany:
  """`years`: name -> (start, end), oldest first; the calendar year 2025 alone by default. `settings`: company_settings columns."""
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id, name="Testbolaget AB", entity_type=entity_type)
  await insert_company_member(session, company_id, user_id)
  await session.execute(text("UPDATE companies SET accounting_framework = :framework WHERE id = :id"), {"framework": framework, "id": company_id})
  session.add(
    CompanySettings(
      **{"company_id": company_id, "user_id": user_id, "company_name": "Testbolaget AB", "org_number": "556677-8899", "entity_type": entity_type, **settings}
    )
  )
  await session.flush()
  periods = {
    name: await insert_fiscal_period(session, user_id, company_id, name=name, period_start=date.fromisoformat(start), period_end=date.fromisoformat(end))
    for name, (start, end) in (years or {"2025": ("2025-01-01", "2025-12-31")}).items()
  }
  company = ReportCompany(session, user_id, company_id, periods)
  names = {str(period_id): name for name, period_id in periods.items()}

  async def generate_trial_balance(_session: Any, _company_id: Any, fiscal_period_id: str, *, closing_entry: str, chart: Any) -> Row:
    company.trial_balance_calls.append((names[fiscal_period_id], closing_entry))
    return {"rows": list(company.trial_balance(names[fiscal_period_id], closing_entry)), "totalDebit": 0, "totalCredit": 0, "isBalanced": True}

  async def generate_kassaflodesanalys(*_args: Any) -> Row:
    company.cash_flow_calls += 1
    if company.cash_flow_error:
      raise company.cash_flow_error
    return CASH_FLOW

  async def list_assets(*_args: Any) -> list[Row]:
    return company.assets

  async def load_register_note_texts(_session: Any, _company_id: Any, balance_date: str) -> Row | None:
    company.register_calls.append(balance_date)
    return company.register_texts

  async def read_sie_job_source(_session: Any, job: Any) -> str:
    if job.file_storage_path not in company.sie_files:
      raise RuntimeError("Importens arkivfil kunde inte läsas.")
    return job.file_storage_path

  monkeypatch.setattr("api.reports.service.generate_trial_balance", generate_trial_balance)
  monkeypatch.setattr("api.reports.service.generate_kassaflodesanalys", generate_kassaflodesanalys)
  monkeypatch.setattr("api.closing.service.list_assets", list_assets)
  monkeypatch.setattr("api.corporate.service.load_register_note_texts", load_register_note_texts)
  monkeypatch.setattr("api.sie.service.read_sie_job_source", read_sie_job_source)
  monkeypatch.setattr("api.sie.service.parse_sie_file", lambda path: company.sie_files[path])
  monkeypatch.setattr("api.sie.service.apply_sie_fiscal_year", lambda _parsed, _period: None)
  monkeypatch.setattr(
    "api.sie.service.get_effective_opening_balances",
    lambda parsed: {"balances": [b for b in parsed["openingBalances"] if b["yearIndex"] == 0], "derivedFromPriorYearUB": False},
  )
  return company


def note(data: Any, title: str) -> Any:
  """The note with the title, None when the report has none."""
  return next((entry for entry in data["noter"] if entry["title"] == title), None)


def warnings_starting(data: Any, prefix: str) -> list[str]:
  return [warning for warning in data["warnings"] if warning.startswith(prefix)]


def ties_to_the_books(data: Any) -> bool:
  """No fault, and no warning about the anläggningsnot."""
  return "errors" not in data and not warnings_starting(data, "Anläggningsnoten")
