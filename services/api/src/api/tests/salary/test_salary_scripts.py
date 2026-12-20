"""salary.script.01: `api.cli salary import-tax-tables` and `recalculate-draft-run` (scripts/import-tax-tables.ts,
scripts/salary/recalculate-draft-run.ts).

TestParseLine ports scripts/__tests__/import-tax-tables.test.ts (5 cases). Accounted had no tests of the rest: the
import is pinned to the committed SKV 434 TXT (it must reproduce api.salary.tax_tables_fallback row for row), and the
recalculation is driven against the migrated database (its pure logic has test_recalculate_draft_run.py).
"""

from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from api.cli.salary import (
  ROOT,
  TAX_TABLE_OUTPUT,
  TAX_TABLE_SOURCE,
  Out,
  ParsedLine,
  ParsedTable,
  RecalculateOptions,
  TaxTableImportError,
  app,
  check_tables,
  committed_tax_table_years,
  emit_module,
  parse_content,
  parse_file,
  parse_line,
  parse_year,
  recalculate_options_error,
  run_recalculate_draft_run,
)
from api.models.user import User
from api.salary.tax_tables_fallback import FALLBACK_TAX_TABLES
from api.settings import settings
from api.tests.fixtures.database import _database_name
from api.tests.fixtures.pg import commit_checks
from api.tests.salary.conftest import insert_employee, insert_line_item, insert_row, insert_run, insert_run_employee, row
from sqlalchemy.ext.asyncio import AsyncSession
from typer.testing import CliRunner


def record(prefix: str, income_from: str, income_to: str, cols: tuple[str, ...] = ("100", "200", "300", "400", "500", "600")) -> str:
  """A fixed-width SKV 434 record: prefix(5) income_from(7) income_to(7) then six 5-char columns = 49 chars."""
  return prefix + income_from.rjust(7) + income_to.rjust(7) + "".join(c.rjust(5) for c in cols)


class TestParseLine:
  def test_parses_a_monthly_b_row(self) -> None:
    assert parse_line(record("30B29", "20001", "20200")) == ParsedLine(table=29, row=(20001, 20200, 100, 200, 300, 400, 500, 600, 0))

  def test_parses_a_monthly_percent_row_with_a_blank_open_ended_upper_bound(self) -> None:
    parsed = parse_line(record("30%29", "80001", "", ("32", "30", "32", "28", "33", "34")))
    assert parsed == ParsedLine(table=29, row=(80001, 0, 32, 30, 32, 28, 33, 34, 1))

  def test_throws_loudly_on_a_two_week_14b_row_instead_of_merging_it_into_monthly_data(self) -> None:
    with pytest.raises(TaxTableImportError, match="Two-week table row"):
      parse_line(record("14B29", "20001", "20200"))
    with pytest.raises(TaxTableImportError, match="Two-week table row"):
      parse_line(record("14%29", "80001", ""))

  def test_skips_rows_with_an_unknown_day_count_prefix(self) -> None:
    assert parse_line(record("90B29", "20001", "20200")) is None

  def test_skips_non_table_lines_headers_short_lines(self) -> None:
    assert parse_line("RUBRIK ALLMANNA TABELLER 2026") is None
    assert parse_line("") is None


class TestParseLineGuards:
  def test_strips_a_leading_bom(self) -> None:
    assert parse_line("﻿" + record("30B29", "1", "2000")) == ParsedLine(table=29, row=(1, 2000, 100, 200, 300, 400, 500, 600, 0))

  @pytest.mark.parametrize(
    ("line", "message"),
    [
      (record("30B29", "1", "2000", ("1x0", "0", "0", "0", "0", "0")), 'Malformed column value "1x0"'),
      (record("30B29", "1", "2000", ("", "0", "0", "0", "0", "0")), 'Malformed column value ""'),
      (record("30B29", "1", "", ("0", "0", "0", "0", "0", "0")), "Missing income boundary"),
      (record("30B29", "1a", "2000"), 'Malformed income boundary "1a"'),
      (record("30B29", "1", "2000", ("٣", "0", "0", "0", "0", "0")), 'Malformed column value "٣"'),
    ],
  )
  def test_fails_on_a_malformed_value_instead_of_reading_zero(self, line: str, message: str) -> None:
    with pytest.raises(TaxTableImportError, match=message):
      parse_line(line)

  def test_reads_the_table_number_as_parse_int_does(self) -> None:
    assert parse_line(record("30B9 ", "1", "2000")) == ParsedLine(table=9, row=(1, 2000, 100, 200, 300, 400, 500, 600, 0))
    assert parse_line(record("30Bxx", "1", "2000")) is None


class TestParseYear:
  @pytest.mark.parametrize(
    ("raw", "message"),
    [
      (None, "Missing --year argument"),
      ("", "Missing --year argument"),
      ("abc", "Invalid year: abc"),
      ("1999", "Invalid year: 1999"),
      ("2101", "Invalid year: 2101"),
    ],
  )
  def test_refuses(self, raw: str | None, message: str) -> None:
    with pytest.raises(TaxTableImportError, match=f"^{message}$"):
      parse_year(raw)

  def test_reads_the_year_as_parse_int_does(self) -> None:
    assert parse_year("2026x") == 2026


class TestImportTaxTables:
  @pytest.mark.parametrize("year", [2026, 2027])
  def test_the_committed_txt_reproduces_the_bundled_fallback_row_for_row(self, year: int) -> None:
    tables = parse_file(ROOT / TAX_TABLE_SOURCE.format(year=year))
    assert {t.table_number: tuple(t.rows) for t in tables} == FALLBACK_TAX_TABLES[year]
    check_tables(tables)

  def test_emits_the_bundled_module_with_every_committed_year(self) -> None:
    assert committed_tax_table_years() == [2026, 2027]
    emitted = emit_module({year: parse_file(ROOT / TAX_TABLE_SOURCE.format(year=year)) for year in committed_tax_table_years()})
    assert emitted == (ROOT / TAX_TABLE_OUTPUT).read_text(encoding="utf-8")
    assert "Rows: 7966 across tables 29, 30, 31, 32, 33, 34, 35, 36, 37, 38, 39, 40, 41, 42" in emitted

  def test_groups_per_table_sorted_by_income_and_table(self) -> None:
    content = "\r\n".join([record("30B30", "201", "300"), "", record("30%29", "80001", ""), record("30B29", "1", "200"), "header"])
    assert parse_content(content) == [
      ParsedTable(29, [(1, 200, 100, 200, 300, 400, 500, 600, 0), (80001, 0, 100, 200, 300, 400, 500, 600, 1)]),
      ParsedTable(30, [(201, 300, 100, 200, 300, 400, 500, 600, 0)]),
    ]

  def test_refuses_no_rows_and_a_table_without_both_sections(self) -> None:
    with pytest.raises(TaxTableImportError, match="No rows parsed"):
      check_tables([])
    with pytest.raises(TaxTableImportError, match="^Table 30: expected both B-rows and %-rows, got 0/1 percent rows$"):
      check_tables(parse_content("\n".join([record("30B29", "1", "200"), record("30%29", "80001", ""), record("30B30", "1", "200")])))

  def test_the_command_writes_the_module(self, tmp_path: Path) -> None:
    source = tmp_path / "in.txt"
    source.write_text("\n".join([record("30B29", "1", "200"), record("30%29", "80001", "")]), encoding="utf-8")
    output = tmp_path / "out.py"
    result = CliRunner().invoke(app, ["import-tax-tables", "--year", "2027", "--input", str(source), "--output", str(output)])
    assert result.exit_code == 0, result.output
    assert "Parsed 1 tables (29), 2 rows total (1 percent rows)" in result.output
    namespace: dict[str, Any] = {}
    exec(output.read_text(encoding="utf-8"), namespace)
    assert namespace["FALLBACK_TAX_TABLES"] == {2027: {29: ((1, 200, 100, 200, 300, 400, 500, 600, 0), (80001, 0, 100, 200, 300, 400, 500, 600, 1))}}
    assert namespace["FALLBACK_TAX_TABLE_YEARS"] == frozenset({2027})

  def test_the_command_refuses_a_missing_year_or_input(self, tmp_path: Path) -> None:
    result = CliRunner().invoke(app, ["import-tax-tables"])
    assert (result.exit_code, "Missing --year argument" in result.output) == (1, True)
    result = CliRunner().invoke(app, ["import-tax-tables", "--year", "2026", "--input", str(tmp_path / "nope.txt"), "--output", str(tmp_path / "o.py")])
    assert result.exit_code == 1
    assert not (tmp_path / "o.py").exists()


# ── recalculate-draft-run ─────────────────────────────────────────────────────────────────────────────────────────

C = "11111111-1111-4111-8111-111111111111"
R = "22222222-2222-4222-8222-222222222222"


class TestRecalculateFlags:
  @pytest.mark.parametrize("args", [[], ["--company", C], ["--run", R], ["--company", "--apply", "--run", R]])
  def test_refuses_without_both_ids(self, args: list[str]) -> None:
    result = CliRunner().invoke(app, ["recalculate-draft-run", *args])
    assert result.exit_code == 1
    assert "--company <uuid> and --run <uuid> are both required: this script never sweeps." in result.output

  def test_refuses_a_non_uuid(self) -> None:
    assert recalculate_options_error("acme", R) == ["--company must be a uuid, got: acme"]
    assert recalculate_options_error(C, "run-1") == ["--run must be a uuid, got: run-1"]
    assert recalculate_options_error(C, R) is None
    result = CliRunner().invoke(app, ["recalculate-draft-run", "--company", f" {C} ", "--run", "x"])
    assert (result.exit_code, "--run must be a uuid, got: x" in result.output) == (1, True)


class TestRecalculateCommand:
  def test_runs_end_to_end_against_the_settings_target(self, tmp_path: Path, worker_id: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The command's own path (settings, engine, system-actor context, read): a missing run is refused by name."""
    database = _database_name(worker_id)
    env = tmp_path / "target.env"
    target = {
      "FORTKNOX_POSTGRES_USER": settings.POSTGRES_USER,
      "FORTKNOX_POSTGRES_PASSWORD": settings.POSTGRES_PASSWORD,
      "FORTKNOX_POSTGRES_HOST": settings.POSTGRES_HOST,
      "FORTKNOX_POSTGRES_PORT": str(settings.POSTGRES_PORT),
      "FORTKNOX_POSTGRES_DB": database,
    }
    env.write_text("".join(f"{k}={v}\n" for k, v in target.items()), encoding="utf-8")
    monkeypatch.setenv("FORTKNOX_POSTGRES_DB", database)
    result = CliRunner().invoke(app, ["recalculate-draft-run", "--company", C, "--run", R, "--env", str(env)])
    assert result.exit_code == 1, result.output
    assert "REFUSED: No such salary run." in result.output


class Capture:
  def __init__(self) -> None:
    self.lines: list[str] = []
    self.errors: list[str] = []
    self.commits = 0

  @property
  def out(self) -> Out:
    return Out(log=self.lines.append, err=self.errors.append)

  @property
  def text(self) -> str:
    return "\n".join(self.lines)


async def recalc(session: AsyncSession, company: UUID, run_id: UUID, cap: Capture, *, apply: bool = False, acknowledged: bool = False) -> int:
  async def checkpoint() -> None:
    cap.commits += 1
    await commit_checks(session)

  options = RecalculateOptions(company_id=str(company), run_id=str(run_id), apply=apply, acknowledged=acknowledged)
  return await run_recalculate_draft_run(session, options, target="postgresql://test", out=cap.out, checkpoint=checkpoint)


async def draft(session: AsyncSession, company: UUID, user: User, **run: Any) -> tuple[UUID, UUID, UUID]:
  """A draft July 2026 run with one monthly employee (30 000 kr, table 33 column 1)."""
  run_id = await insert_run(session, company, user.id, **run)
  eid = await insert_employee(session, company, user.id, personnummer="199001011234", monthly_salary=30000, tax_table_number=33, tax_column=1)
  sre = await insert_run_employee(session, company, run_id, eid)
  await insert_line_item(session, company, sre, item_type="monthly_salary", description="Grundlön", amount=1, sort_order=0)
  return run_id, eid, sre


async def workaround_rows(session: AsyncSession, company: UUID, sre: UUID) -> None:
  """The benefit-payment workaround in the prod shape (test_recalculate_draft_run.py): a car benefit, the employee's
  payment for it, and a bruttolöneavdrag of exactly that amount."""
  await insert_line_item(session, company, sre, item_type="benefit_car", description="Bilförmån", amount=6664, sort_order=1)
  await insert_line_item(session, company, sre, item_type="net_deduction_benefit_payment", description="Nettolöneavdrag bil", amount=-6664, sort_order=2)
  await insert_line_item(
    session, company, sre, item_type="gross_deduction_other", description="Bilförmån justering", amount=-6664, is_gross_deduction=True, sort_order=3
  )


@pytest.mark.asyncio
class TestRecalculateDraftRun:
  async def test_refuses_a_missing_run(self, session: AsyncSession, company: UUID) -> None:
    cap = Capture()
    assert await recalc(session, company, UUID(R), cap) == 1
    assert cap.errors == ["REFUSED: No such salary run."]

  async def test_refuses_a_run_of_another_company(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, _, _ = await draft(session, company, user)
    cap = Capture()
    assert await recalc(session, UUID(C), run_id, cap) == 1
    assert cap.errors == ["REFUSED: The salary run does not belong to the company given with --company."]

  async def test_refuses_a_run_past_draft(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, _, _ = await draft(session, company, user, status="approved")
    cap = Capture()
    assert await recalc(session, company, run_id, cap, apply=True) == 1
    assert cap.errors == ['REFUSED: The salary run has status "approved". Only a draft run is recalculated by this script.']
    assert cap.lines == []

  async def test_a_dry_run_prints_the_stored_rows_and_writes_nothing(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, eid, sre = await draft(session, company, user)
    await insert_row(
      session,
      "employee_recurring_lines",
      {
        "employee_id": eid,
        "company_id": company,
        "user_id": user.id,
        "item_type": "net_deduction_union",
        "description": "Fackavgift",
        "amount": -450,
        "valid_from": _d("2026-01-01"),
      },
    )
    cap = Capture()
    assert await recalc(session, company, run_id, cap) == 0
    assert cap.commits == 0
    assert "Mode         : DRY RUN (no writes)" in cap.lines
    assert f"Salary run   : {run_id} (2026-07, payout 2026-07-25, status draft)" in cap.lines
    assert "\nAnna Andersson" in cap.lines
    assert "    total_gross                         0" in cap.lines
    assert "    gross_salary                  0" in cap.lines
    assert any(line.startswith("    monthly_salary") and "hand-entered" in line for line in cap.lines)
    assert f"    {'net_deduction_union'.ljust(32)} {'-450'.rjust(12)}  2026-01-01 to open  Fackavgift" in cap.lines
    assert cap.lines[-2:] == ["DRY RUN: nothing was written.", "Re-run with --apply to recalculate."]
    assert (await row(session, "salary_run_employees", sre))["gross_salary"] == 0

  async def test_flags_the_workaround_and_refuses_apply_until_acknowledged(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, _, sre = await draft(session, company, user)
    await workaround_rows(session, company, sre)
    cap = Capture()
    assert await recalc(session, company, run_id, cap) == 0
    flagged = [line for line in cap.lines if line.startswith("    !! FLAGGED")]
    assert len(flagged) == 1 and "gross_deduction_other" in flagged[0]
    assert cap.lines[-1].startswith("1 row(s) FLAGGED above. 1 payslip row(s) look like the pre-fix workaround")

    cap = Capture()
    assert await recalc(session, company, run_id, cap, apply=True) == 1
    assert cap.errors[0].startswith("REFUSED: 1 payslip row(s) look like the pre-fix workaround")
    assert cap.errors[0].endswith("re-run with --acknowledge-gross-deduction.")
    assert cap.commits == 0
    assert (await row(session, "salary_runs", run_id))["total_gross"] == 0

  async def test_apply_recalculates_and_commits(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, _, sre = await draft(session, company, user)
    cap = Capture()
    assert await recalc(session, company, run_id, cap, apply=True) == 0
    assert cap.commits == 1
    assert (await row(session, "salary_runs", run_id))["total_gross"] == 30000
    assert (await row(session, "salary_run_employees", sre))["gross_salary"] == 30000
    after = cap.lines[cap.lines.index("  After:") :]
    assert "    total_gross                     30000" in after
    assert "    gross_salary              30000" in cap.lines
    assert cap.lines[-1] == f"\nDone. Recalculated 1 payslip(s) on draft run {run_id}."

  async def test_an_empty_roster_recalculates_to_zero_totals(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id)
    cap = Capture()
    assert await recalc(session, company, run_id, cap, apply=True) == 0
    assert "\nThe salary run has no payslips: an empty roster. Recalculating writes all-zero run totals." in cap.lines
    assert cap.commits == 1
    assert "No calculation warnings." in cap.lines
    assert cap.lines[-1] == f"\nDone. Recalculated 0 payslip(s) on draft run {run_id}."

  async def test_a_failed_calculation_reports_and_does_not_commit(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id, period_year=2030, period_month=1)
    cap = Capture()
    assert await recalc(session, company, run_id, cap, apply=True) == 1
    assert cap.errors == ["Calculation failed: SALARY_PAYROLL_CONFIG_MISSING", '{\n  "paymentYear": 2030\n}']
    assert cap.commits == 0


def _d(value: str) -> Any:
  from datetime import date

  return date.fromisoformat(value)
