"""reports.script.01: `api.cli reports reconcile` (scripts/reconcile-reports.ts). Accounted had no tests of the script. The recorded
fixtures (record_reports_reconcile.py) hold what the script itself wrote for changed copies of its report books, compared byte for
byte; the rest drives the command."""

import json
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.cli import reports as cli
from api.cli.reports import ReadOnlyDatabase, ReconcileOptions, read_only_database, run_reconcile
from api.cli.reports import reconcile_company as checks
from api.cli.reports.reconcile_output import csv_cell, summarize
from api.cli.reports.reconcile_vat import vat_periods
from api.settings import settings
from api.tests.fixtures.accounted_opening_sql import _create as create_opening_sql
from api.tests.fixtures.database import get_database_url
from api.tests.parity.conftest import ParityCase, load_parity
from api.tests.reports.conftest import Books
from api.tests.reports.ledger_rows import store_ledger
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from typer.testing import CliRunner

COMPANIES = load_parity("reports/reconcile_company.expected.json.gz").cases
SUMMARIES = load_parity("reports/reconcile_summary.expected.json.gz").cases


async def _store(books: Books, scenario: dict[str, Any], tables: dict[str, Any]) -> dict[str, str]:
  """The scenario's rows as the test company's; the fixture's id of every UUID."""
  company = {"c": books.company_id}
  await books.session.execute(
    text("UPDATE companies SET entity_type = :form, name = :name, org_number = '5566778899' WHERE id = :c"),
    {**company, "form": scenario["form"], "name": 'Bolaget "Åre", AB'},
  )
  period = scenario.get("momsPeriod")
  await books.settings(entity_type=scenario["form"], moms_period=period, vat_registered=period is not None, accounting_method="accrual")
  for table in ("chart_of_accounts", "fiscal_periods"):
    await books.session.execute(text(f"DELETE FROM {table} WHERE company_id = :c"), company)
  ids = await store_ledger(books, tables)
  for row in tables["kontantmetod_cutoff_entries"]:
    await books.insert(
      "kontantmetod_cutoff_entries",
      kind=row["kind"],
      journal_entry_id=ids[row["journal_entry_id"]],
      fiscal_period_id=ids["fp-2025"],
    )
  return {uuid: name for name, uuid in ids.items()} | {str(books.company_id): "co-books"}


@pytest.fixture
def database(books: Books) -> ReadOnlyDatabase:
  """The test's own transaction, read-only while the command has it."""

  @asynccontextmanager
  async def session() -> AsyncIterator[Any]:
    await create_opening_sql(books.session)
    savepoint = await books.session.begin_nested()
    await books.session.execute(text("SET LOCAL transaction_read_only = on"))
    try:
      yield books.session
    finally:
      await savepoint.rollback()

  return ReadOnlyDatabase(session, lambda: 0)


async def _run(books: Books, database: ReadOnlyDatabase, out: Path, **options: Any) -> dict[str, Any]:
  """The company's result file as data."""
  await run_reconcile(database, ReconcileOptions(out_dir=out, companies=[books.company_id], concurrency=1, **options))
  return json.loads((out / "companies" / f"{books.company_id}.json").read_text())


@pytest.mark.asyncio
@pytest.mark.parametrize("case", COMPANIES, ids=lambda case: case.args[0]["key"])
async def test_a_companys_result_is_accounteds(books: Books, database: ReadOnlyDatabase, tmp_path: Path, case: ParityCase) -> None:
  names = await _store(books, case.args[0], case.result["tables"])
  await _run(books, database, tmp_path)
  written = (tmp_path / "companies" / f"{books.company_id}.json").read_text()
  named = re.sub(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", lambda uuid: names.get(uuid[0], uuid[0]), written)
  assert re.sub(r'"ms":\d+,"requests":\d+\}$', '"ms":0,"requests":0}', named) == case.result["json"]


def test_the_scenarios_reach_every_check() -> None:
  found = {(f["check"], cause) for case in COMPANIES for f in json.loads(case.result["json"])["findings"] for cause in f["cause"].split("+")}
  # The saldobalans and the huvudbok, and the resultaträkning and the ledger, read the same rows here.
  assert {check for check, _ in found} == {
    "ledger_balance",
    "bs_vs_tb",
    "br_vs_bs",
    "rr_vs_is",
    "result_vs_equity",
    "continuity",
    "vat_vs_26xx",
    "entry_outside_year",
  }
  assert len(found) >= 28


@pytest.mark.parametrize("case", SUMMARIES, ids=["every-scenario", "nothing", "sorting"])
def test_the_summary_files_are_accounteds(tmp_path: Path, case: ParityCase) -> None:
  (tmp_path / "companies").mkdir()
  for name, content in case.args[0].items():
    (tmp_path / "companies" / name).write_text(content)
  result = CliRunner().invoke(cli.app, ["reconcile", "--out", str(tmp_path), "--summarize-only"])
  assert result.exit_code == 0, result.output
  assert result.output == case.result["summary"] + "\n"
  assert (tmp_path / "summary.md").read_text() == case.result["summary"]
  assert (tmp_path / "findings.csv").read_text() == case.result["findings"]


def test_a_csv_cell_is_quoted_only_when_it_must_be() -> None:
  assert [csv_cell(value) for value in ("Bolaget AB", 'A "B", C', "a\nb", True, {"a": 1})] == ["Bolaget AB", '"A ""B"", C"', '"a\nb"', "true", '"{""a"":1}"']


class TestReportsThatDisagree:
  """What the generators under test never do: each check still names it."""

  CLEAN = next(case for case in COMPANIES if case.args[0]["key"] == "clean-ef")

  async def _findings(self, books: Books, database: ReadOnlyDatabase, out: Path) -> list[dict[str, Any]]:
    await _store(books, self.CLEAN.args[0], self.CLEAN.result["tables"])
    findings = (await _run(books, database, out))["findings"]
    return [f for f in findings if f["check"] != "result_vs_equity"]

  @pytest.mark.asyncio
  async def test_a_huvudbok_line_the_saldobalans_lacks(self, books: Books, database: ReadOnlyDatabase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    generate = checks.generate_general_ledger

    async def with_a_drifted_total(*args: Any) -> dict[str, Any]:
      ledger = await generate(*args)
      account = next(a for a in ledger["accounts"] if a["account_number"] == "5010")
      account["total_debit"] += 7
      account["lines"][0]["debit"] += 7
      return ledger

    monkeypatch.setattr(checks, "generate_general_ledger", with_a_drifted_total)
    findings = await self._findings(books, database, tmp_path)
    assert [(f["check"], f["amount"]) for f in findings] == [("tb_vs_gl", 7), ("is_vs_ledger", 7)] * 3
    assert findings[0]["detail"] == {"accounts": [{"account": "5010", "debit": -7}], "count": 1}
    assert findings[1]["detail"]["accounts"] == [{"account": "5010", "expected": 3007, "reported": 3000}]

  @pytest.mark.asyncio
  async def test_a_report_that_fails_is_a_finding_and_the_rest_still_runs(
    self, books: Books, database: ReadOnlyDatabase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def broken(session: Any, *_: Any) -> None:
      await session.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(checks, "generate_balansrapport", broken)
    monkeypatch.setattr(checks, "validate_balance_continuity", broken)
    monkeypatch.setattr(checks, "check_vat", broken)
    findings = await self._findings(books, database, tmp_path)
    assert {f["check"] for f in findings} == {"report_error"}
    assert [f["cause"] for f in findings] == ["report_threw"] * 3 + ["continuity_check_threw"] * 2 + ["vat_threw"]
    assert {f["detail"]["message"] for f in findings} == {"division by zero"}

  @pytest.mark.asyncio
  async def test_a_company_that_cannot_be_read_is_a_finding(
    self, books: Books, database: ReadOnlyDatabase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def broken(*_: Any) -> None:
      raise RuntimeError("no chart")

    monkeypatch.setattr(checks, "fetch_trial_balance_chart", broken)
    assert await self._findings(books, database, tmp_path) == [
      {"period_id": "", "period": "", "check": "report_error", "cause": "company_threw", "amount": 0, "detail": {"message": "no chart"}}
    ]


class TestTheRun:
  @pytest.fixture
  def own_connections(self, worker_id: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The command opens its own connections from the settings, which name the dev database (CI's is empty)."""
    monkeypatch.setattr(settings, "POSTGRES_DB", get_database_url(worker_id).rsplit("/", 1)[1])

  @pytest.mark.asyncio
  async def test_resumes_past_companies_with_a_result(self, books: Books, database: ReadOnlyDatabase, tmp_path: Path) -> None:
    earlier = await _run(books, database, tmp_path)
    assert earlier == {
      "company": {
        "id": str(books.company_id),
        "name": "Testbolaget AB",
        "org_number": earlier["company"]["org_number"],
        "entity_type": earlier["company"]["entity_type"],
        "archived": False,
        "sandbox": False,
        "migration_reset_source": False,
        "moms_period": earlier["company"]["moms_period"],
        "vat_registered": earlier["company"]["vat_registered"],
        "accounting_method": earlier["company"]["accounting_method"],
      },
      "periods": [],
      "findings": [],
      "ms": 0,
      "requests": 0,
    }
    # A verifikat since then: read only when the company is redone.
    await books.verifikat("2026-03-01", ("1930", 100, 0), ("3001", 0, 90))
    assert await _run(books, database, tmp_path) == earlier
    redone = await _run(books, database, tmp_path, force=True)
    assert [(f["check"], f["cause"], f["amount"]) for f in redone["findings"]] == [("ledger_balance", "period_entries_unbalanced", 10)]
    assert "| ledger_balance | period_entries_unbalanced | 1 | 1 | 1 | 10.00 | 10.00 |" in (tmp_path / "summary.md").read_text()

  @pytest.mark.asyncio
  async def test_a_company_that_is_no_live_one_is_counted_apart(self, books: Books, database: ReadOnlyDatabase, tmp_path: Path) -> None:
    await books.verifikat("2026-03-01", ("1930", 100, 0), ("3001", 0, 90))
    await books.settings(is_sandbox=True)
    await books.session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": books.company_id})
    await books.insert(
      "company_migration_resets",
      source_company_id=books.company_id,
      replacement_company_id=uuid4(),
      reason="Bytt till en ny import efter ägarens godkännande",
      confirmation_snapshot={},
      source_counts={},
    )
    company = (await _run(books, database, tmp_path))["company"]
    assert (company["archived"], company["sandbox"], company["migration_reset_source"]) == (True, True, True)
    assert "| 1 | 1 | 0 | 10.00 | 10.00 |" in summarize(tmp_path)

  @pytest.mark.asyncio
  async def test_limit_takes_the_first_companies(self, books: Books, database: ReadOnlyDatabase, tmp_path: Path) -> None:
    others = [UUID(int=n) for n in (1, 2)]
    for other in others:
      await books.session.execute(
        text("INSERT INTO companies (id, name, entity_type, created_by) VALUES (:id, 'Annat AB', 'aktiebolag', :u)"), {"id": other, "u": books.user_id}
      )
    await run_reconcile(database, ReconcileOptions(out_dir=tmp_path, companies=[books.company_id, *others], limit=2, concurrency=1))
    assert sorted(path.stem for path in (tmp_path / "companies").iterdir()) == [str(other) for other in others]

  @pytest.mark.asyncio
  @pytest.mark.usefixtures("own_connections")
  async def test_the_database_refuses_every_write(self) -> None:
    async with read_only_database(settings, 1) as database:
      for _ in range(2):
        async with database.session() as session:
          await session.execute(text("SELECT count(*) FROM companies"))
          sent = database.requests()
          with pytest.raises(DBAPIError, match="read-only transaction"):
            await session.execute(text("UPDATE companies SET name = name"))
          assert database.requests() == sent + 1

  @pytest.mark.parametrize(
    ("args", "message"),
    [(["--company", f"{uuid4()},nope"], "--company must be a uuid"), (["--env-file", "/nowhere/prod.env"], "Cannot read settings file: /nowhere/prod.env")],
  )
  def test_refuses_bad_flags(self, tmp_path: Path, args: list[str], message: str) -> None:
    result = CliRunner().invoke(cli.app, ["reconcile", "--out", str(tmp_path), *args])
    assert result.exit_code == 1
    assert message in result.output

  @pytest.mark.usefixtures("own_connections")
  def test_runs_as_a_command(self, tmp_path: Path) -> None:
    """Against the test database as it stands, over a company it does not hold."""
    result = CliRunner().invoke(cli.app, ["reconcile", "--out", str(tmp_path), "--company", str(uuid4())])
    assert result.exit_code == 0, result.output
    assert f"/{settings.POSTGRES_DB} (read-only)" in result.output
    assert "0 companies, 0 to run, concurrency 3" in result.output
    assert "Companies checked: 0. Fiscal years checked: 0. Findings: 0." in result.output


def test_a_brutet_ar_gets_the_calendar_quarters_it_touches() -> None:
  """And none before it, whatever a verifikat in it is dated."""
  years = [{"period_start": "2024-05-01", "period_end": "2025-04-30"}]
  made = vat_periods("quarterly", years, ["2025-05-31", "2024-02-01", "2024-05-02", "2024-12-31", "2024-04-01"])
  assert [(p.start, p.end) for p in made] == [("2024-04-01", "2024-06-30"), ("2024-10-01", "2024-12-31"), ("2025-04-01", "2025-06-30")]
  assert made[0].label == "quarterly 2024-04-01..2024-06-30"
  assert vat_periods("monthly", years, []) == []
