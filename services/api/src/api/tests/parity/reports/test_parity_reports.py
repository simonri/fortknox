"""The pure parts of the reports against Node (docs/port/tools/parity/record_reports_api01.py, and record_reports_kpi.py). The
generators over a company in the database are compared in tests/reports/test_db_parity_company_reports.py."""

import asyncio
import io
import re
from collections import defaultdict
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from dataclasses import asdict
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from api.common.js_error import error_message
from api.common.js_json import to_js_value
from api.money import from_double
from api.reports import (
  archive_csv,
  archive_readme,
  cash_flow_evidence,
  cash_flow_tax,
  class_8_groups,
  date_range,
  dimension_pnl,
  general_ledger_rows,
  income_statement,
  kassaflodesanalys,
  kpi,
  kpi_aggregates,
  ledger_as_of,
  monthly_breakdown,
  periodisk_sammanstallning_csv,
  reskontra_payments,
  salary_journal,
  sie_export,
  systemdokumentation,
  vacation_liability,
  vat_declaration,
  vat_eskd_file,
  vat_manual_filing,
  vat_revenue_accounts,
  xlsx_export,
)
from api.tests.parity.conftest import UNDEFINED, ParityFixture, Throws, load_parity, parity_diff
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from starlette.datastructures import QueryParams

type Load = Callable[[str], ParityFixture]
type Assert = Callable[..., None]

COMPANY = UUID("c0000000-0000-4000-8000-000000000001")


def exact(value: Any) -> Any:
  """The port's value with each double as the Decimal of its shortest digits, which is how the recording reads."""
  match value:
    case bool():
      return value
    case float():
      return from_double(value)
    case dict():
      return {key: exact(v) for key, v in value.items()}
    case list() | tuple():
      return [exact(v) for v in value]
  return value


def decimals(row: Mapping[str, Any]) -> dict[str, Any]:
  """A row as the database reads it: its amounts Decimal."""
  return {key: Decimal(v) if isinstance(v, int) and not isinstance(v, bool) and key != "account_class" else v for key, v in row.items()}


class Mappings(list[dict[str, Any]]):
  def all(self) -> list[dict[str, Any]]:
    return self

  def first(self) -> dict[str, Any] | None:
    return self[0] if self else None


class Rows:
  """A session answering every read with the same rows."""

  def __init__(self, rows: list[dict[str, Any]]) -> None:
    self.rows = rows

  async def execute(self, *_args: Any) -> Any:
    return SimpleNamespace(mappings=lambda: Mappings(self.rows))


class TestCashFlow:
  @staticmethod
  def answer(monkeypatch: pytest.MonkeyPatch, period: dict[str, Any], entries: list[dict[str, Any]]) -> None:
    equity = {"2099"}
    closing = [
      e["id"]
      for e in entries
      if e["entry_date"] == period["period_end"] and {line["account_number"] for line in e["lines"]} & equity and e["status"] == "posted"
    ]
    rows: dict[str, dict[str, Any]] = defaultdict(lambda: defaultdict(Decimal))
    for entry in entries:
      if entry["id"] in closing:
        continue
      when = "opening" if entry["id"] == period["opening_balance_entry_id"] else "period"
      for line in entry["lines"]:
        for side in ("debit", "credit"):
          rows[line["account_number"]][f"{when}_{side}"] += Decimal(line[side])
    balance = [
      {
        "account_number": account,
        **{f"{when}_{side}": row[f"{when}_{side}"] for when in ("opening", "period") for side in ("debit", "credit")},
        **{f"closing_{side}": row[f"opening_{side}"] + row[f"period_{side}"] for side in ("debit", "credit")},
      }
      for account, row in sorted(rows.items())
    ]

    async def trial_balance(*_args: Any, **options: Any) -> dict[str, Any]:
      assert options == {"closing_entry": "exclude-final"}
      return {"rows": balance}

    async def closing_ids(*_args: Any) -> list[str]:
      return closing

    async def entry_lines(_session: Any, *, filter_entries: Any, **_columns: Any) -> list[dict[str, Any]]:
      left_out = {*closing, period["opening_balance_entry_id"]}
      return [
        {
          "journal_entry_id": e["id"],
          "account_number": line["account_number"],
          "debit_amount": line["debit"],
          "credit_amount": line["credit"],
          "entry": {"id": e["id"], "reverses_id": e["reverses_id"]},
        }
        for e in entries
        if e["id"] not in left_out
        for line in e["lines"]
      ]

    async def fiscal_period(*_args: Any) -> dict[str, Any]:
      return period

    monkeypatch.setattr(kassaflodesanalys, "generate_trial_balance", trial_balance)
    monkeypatch.setattr(kassaflodesanalys.closing, "result_closing_entry_ids", closing_ids)
    monkeypatch.setattr(kassaflodesanalys.ReportRepository, "fiscal_period", fiscal_period)
    monkeypatch.setattr(cash_flow_tax, "fetch_entry_lines", entry_lines)
    monkeypatch.setattr(cash_flow_evidence, "fetch_entry_lines", entry_lines)

  def test_four_hundred_generated_years(self, monkeypatch: pytest.MonkeyPatch, parity_fixture: Load, assert_parity: Assert) -> None:
    def cash_flow(period: dict[str, Any], entries: list[dict[str, Any]], extra: list[str]) -> dict[str, Any]:
      self.answer(monkeypatch, period, entries)
      session: Any = SimpleNamespace(begin_nested=nullcontext)
      try:
        report = asyncio.run(kassaflodesanalys.generate_kassaflodesanalys_with_statement(session, COMPANY, period["id"], extra_likvida_medel_accounts=extra))
      except cash_flow_tax.CashFlowTaxAllocationError as error:
        return {"refused": error.code}
      return {"report": report}

    assert_parity(cash_flow, parity_fixture("reports/cash_flow.expected.json.gz"), signed_zero=False)


class TestDates:
  def test_the_report_window(self, parity_fixture: Load, assert_parity: Assert) -> None:
    def parsed(query: str, period: dict[str, str]) -> dict[str, Any]:
      try:
        found = date_range.parse_report_date_range(QueryParams(query), period)
      except date_range.DateRangeError as error:
        return {"ok": False, "error": str(error)}
      return {"ok": True, "range": {"fromDate": found.from_date, "toDate": found.to_date}}

    assert_parity(parsed, parity_fixture("reports/date_range.expected.json.gz"))

  def test_the_ledgers_as_of_date(self, parity_fixture: Load, assert_parity: Assert) -> None:
    fixture = parity_fixture("reports/ledger_as_of.expected.json.gz")
    assert_parity(ledger_as_of.parse_ledger_as_of_date, fixture, args=lambda args: [args[0] if isinstance(args[0], str | int) else None, args[1]])

  def test_the_vat_period_of_a_declaration(self) -> None:
    for case in load_parity("reports/period_dates.expected.json.gz").cases:
      periods, *asked = case.args
      session: Any = Rows(sorted(periods, key=lambda p: p["period_start"]))
      if isinstance(case.result, Throws):
        with pytest.raises(Exception) as refused:
          asyncio.run(vat_declaration.resolve_period_dates(session, COMPANY, *asked))
        assert error_message(refused.value) == case.result.message
      else:
        assert asyncio.run(vat_declaration.resolve_period_dates(session, COMPANY, *asked)) == case.result, asked


class TestLedgers:
  def test_what_an_invoice_owed_on_a_day(self, parity_fixture: Load, assert_parity: Assert) -> None:
    def outstanding(invoice: Any, total: Any, live: Any, facts: list[Any], credited_after: list[str], as_of: str) -> dict[str, Any]:
      payments = reskontra_payments.payments_as_of_from_facts(facts)
      dated = reskontra_payments.PaymentsAsOf(payments.paid_through, payments.has_rows, set(credited_after))
      return exact(reskontra_payments.resolve_outstanding_as_of(invoice, Decimal(total), Decimal(live), dated, as_of))

    assert_parity(outstanding, parity_fixture("reports/outstanding.expected.json.gz"))


class TestLedgerRows:
  def test_the_rows_of_every_sort_and_search(self, parity_fixture: Load, assert_parity: Assert) -> None:
    def arranged(rows: list[dict[str, Any]], sort: str | None, search: str) -> dict[str, Any]:
      placed = [{**row, "position": position} for position, row in enumerate(rows)]
      made = general_ledger_rows.arrange_ledger_rows(placed, sort=general_ledger_rows.parse_ledger_row_sort(sort), search=search)
      return {"positions": [row["position"] for row in made.rows], "matched": made.matched}

    assert_parity(arranged, parity_fixture("reports/ledger_rows.expected.json.gz"))


class TestGrouping:
  def test_class_8_blocks(self, parity_fixture: Load, assert_parity: Assert) -> None:
    def blocks(accounts: list[str]) -> dict[str, Any]:
      split = class_8_groups.split_class8(accounts, lambda a: a)
      return {
        "of": [class_8_groups.class8_group_of(a).key for a in accounts],
        "blocks": [{"group": camel(asdict(group)), "items": list(items)} for group, items in split],
      }

    def camel(group: dict[str, Any]) -> dict[str, Any]:
      names = {"total_label": "totalLabel", "above_result_after_financial": "aboveResultAfterFinancial"}
      return {names.get(key, key): value for key, value in group.items()}

    assert_parity(blocks, parity_fixture("reports/class_8.expected.json.gz"))

  def test_the_measures_of_the_dimension_matrix(self, parity_fixture: Load, assert_parity: Assert) -> None:
    def measured(report: Any, measure: Any) -> Any:
      return exact(dimension_pnl.dimension_pnl_measure(report, measure))

    assert_parity(measured, parity_fixture("reports/dimension_pnl_measure.expected.json.gz"), signed_zero=False)


class TestKpi:
  def test_the_figures_of_a_trial_balance(self, parity_fixture: Load, assert_parity: Assert) -> None:
    def figures(rows: list[dict[str, Any]], accounts: list[str]) -> dict[str, Any]:
      rows = [decimals(row) for row in rows]
      statement = income_statement.build_income_statement_from_rows(rows)  # type: ignore[arg-type]
      return {
        "gross_margin": kpi.calculate_gross_margin(statement),
        "expense_ratio": kpi.calculate_expense_ratio(statement),
        "cash_position": kpi.calculate_cash_position(rows),
        "cash_position_of": kpi.calculate_cash_position(rows, accounts),
        "vat_liability": kpi.calculate_vat_liability(rows),
        "vat_liability_of": kpi.calculate_vat_liability(rows, accounts),
      }

    assert_parity(figures, parity_fixture("reports/kpi_figures.expected.json.gz"), signed_zero=False)

  def test_the_largest_suppliers_and_the_payment_days(self, parity_fixture: Load, assert_parity: Assert) -> None:
    def both(rows: list[dict[str, Any]], totals: dict[str, Any]) -> dict[str, Any]:
      return exact({"suppliers": kpi.aggregate_top_suppliers(rows), "days": kpi.average_payment_days(totals)})

    assert_parity(both, parity_fixture("reports/suppliers_and_days.expected.json.gz"), signed_zero=False)

  def test_the_months(self, parity_fixture: Load, assert_parity: Assert) -> None:
    def months(start: str, end: str, buckets: list[dict[str, Any]]) -> dict[str, Any]:
      return monthly_breakdown.assemble_monthly_breakdown(
        start, end, [{**b, "income": Decimal(b["income"]), "expenses": Decimal(b["expenses"])} for b in buckets]
      )

    assert_parity(months, parity_fixture("reports/months.expected.json.gz"), signed_zero=False)

  def test_the_trial_balance_rows_of_the_aggregates(self, parity_fixture: Load, assert_parity: Assert) -> None:
    def rows(ob: list[Any], prior: list[Any] | None, period: list[Any], chart: list[dict[str, Any]]) -> list[Any]:
      opening = kpi_aggregates.build_opening_balances({"ob": ob}, prior)
      return list(kpi_aggregates.build_trial_balance_rows(opening, period, {a["account_number"]: a for a in chart}))

    assert_parity(rows, parity_fixture("reports/kpi_balance_rows.expected.json.gz"), signed_zero=False)


def test_the_salary_journals_rows_and_totals(parity_fixture: Load, assert_parity: Assert) -> None:
  def journal(employees: list[dict[str, Any]]) -> dict[str, Any]:
    rows = [salary_journal.to_salary_journal_row(e["sre"], e["run"]) for e in employees]
    return exact({"rows": rows, "totals": salary_journal.salary_journal_totals(rows), "groups": salary_journal.salary_journal_group_totals(rows)})

  assert_parity(journal, parity_fixture("reports/salary_journal.expected.json.gz"), signed_zero=False)


class TestFiles:
  def test_the_cells_formats_and_widths_of_a_workbook(self) -> None:
    for case in load_parity("reports/workbook.expected.json.gz").cases:
      name, columns, rows = case.args
      columns = [{**column, "format": None if column["format"] is UNDEFINED else column["format"]} for column in columns]
      rows = [[value.date() if isinstance(value, datetime) else value for value in row] for row in rows]
      spec = {"name": name, "columns": columns, "rows": rows, "map_row": lambda row: row}
      sheet = load_workbook(io.BytesIO(asyncio.run(xlsx_export.report_to_workbook([spec])))).worksheets[0]
      cells = {cell.coordinate: cell for line in sheet.iter_rows() for cell in line if cell.value is not None}
      wanted = {ref: cell for ref, cell in case.result["cells"].items() if cell["v"] != ""}
      assert sheet.title == case.result["sheet"]
      assert cells.keys() == wanted.keys()
      for ref, cell in wanted.items():
        value = cells[ref].value
        if isinstance(value, datetime | date):
          value = (value - datetime(1899, 12, 30)).days  # type: ignore[operator]
        assert exact(value) == cell["v"], ref
        assert cells[ref].number_format.replace("\\", "") == cell["z"].replace("\\", ""), ref
      widths = [round(sheet.column_dimensions[get_column_letter(n + 1)].width) for n in range(len(columns))]
      assert widths == case.result["widths"], columns

  def test_the_csv_of_a_register(self) -> None:
    for case in load_parity("reports/workbook_csv.expected.json.gz").cases:
      columns, rows = case.args
      rows = [[None if value is UNDEFINED else value for value in row] for row in rows]
      spec = {"name": "Register", "columns": columns, "rows": rows, "map_row": lambda row: row}
      assert asyncio.run(xlsx_export.report_to_workbook([spec], book_type="csv")).decode() == case.result, case.args

  def test_the_names_of_the_files(self, parity_fixture: Load, assert_parity: Assert) -> None:
    def names(slug: str, company: str, day: str) -> dict[str, str]:
      return {"xlsx": xlsx_export.xlsx_filename(slug, company, day), "csv": xlsx_export.export_filename(slug, company, day, "csv")}

    assert_parity(names, parity_fixture("reports/filenames.expected.json.gz"))

  def test_the_periodisk_sammanstallning_csv(self, parity_fixture: Load, assert_parity: Assert) -> None:
    def csv(report: dict[str, Any], filer: dict[str, str]) -> dict[str, Any]:
      names = {"organizationNumber": "organization_number", "contactName": "contact_name", "contactPhone": "contact_phone", "contactEmail": "contact_email"}
      try:
        built = periodisk_sammanstallning_csv.build_periodisk_sammanstallning_csv(report, {names[key]: value for key, value in filer.items()})
      except periodisk_sammanstallning_csv.PsCsvBuildError as error:
        return {"refused": error.reason, "message": str(error)}
      return {"filename": built.filename, "content": built.content.decode("latin-1")}

    assert_parity(csv, parity_fixture("reports/ps_csv.expected.json.gz"))

  def test_the_momsdeklaration_as_it_is_filed(self, parity_fixture: Load, assert_parity: Assert) -> None:
    def filing(rutor: dict[str, Any], options: dict[str, str]) -> dict[str, Any]:
      try:
        xml: Any = vat_eskd_file.build_eskd_file(rutor, options)
      except ValueError as error:
        xml = {"refused": str(error)}
      return {"filed": vat_manual_filing.build_filed_amounts(rutor), "rows": vat_manual_filing.build_manual_filing_rows(rutor), "xml": xml}

    # An amount under a krona truncates to -0 there; JSON and the file write both as 0.
    assert_parity(filing, parity_fixture("reports/vat_filing.expected.json.gz"), signed_zero=False)

  def test_the_archives_readmes(self, parity_fixture: Load, assert_parity: Assert) -> None:
    def readmes(params: dict[str, Any]) -> dict[str, str]:
      names = {re.sub("([A-Z])", r"_\1", key).lower(): value for key, value in params.items()}
      return {
        "archive": archive_readme.build_archive_readme(**names),
        "folder": archive_readme.build_drive_folder_readme(**{key: names[key] for key in ("company_name", "org_number", "generated_at", "app_name")}),
      }

    assert_parity(readmes, parity_fixture("reports/archive_readmes.expected.json.gz"))

  def test_the_archives_csv_files(self, parity_fixture: Load, assert_parity: Assert) -> None:
    def files(report: dict[str, Any]) -> dict[str, str]:
      return {
        "trialBalance": archive_csv.trial_balance_to_csv(report),
        "incomeStatement": archive_csv.income_statement_to_csv(report),
        "balanceSheet": archive_csv.balance_sheet_to_csv(report),
        "generalLedger": archive_csv.general_ledger_to_csv(report),
      }

    assert_parity(files, parity_fixture("reports/archive_csv.expected.json.gz"))

  def test_the_systemdokumentation(self, parity_fixture: Load) -> None:
    names = {"cashPartialPayments": "cash_partial_payments", "customerLoss": "customer_loss", "counterpartySetoff": "counterparty_setoff"}
    names |= {"collections": "collection_settlement", "collectionSettlement": "collection_settlement"}

    def report(facts: dict[str, Any]) -> dict[str, Any]:
      return systemdokumentation.build_systemdokumentation(
        {
          **facts,
          "cash_accounts": facts["cashAccounts"],
          "api_keys": facts["apiKeys"],
          "dimensions": [d["name"] for d in facts["dimensions"]],
          "connections": {key for key, on in facts["connections"].items() if on},
          "switched_rules": {side: {names[key] for key, on in flags.items() if on} for side, flags in facts["switchedRules"].items()},
          "env": {re.sub("([A-Z])", r"_\1", key).lower(): value for key, value in facts["env"].items()},
        }
      )

    # Two texts name what Fortknox runs on instead, and the product is Fortknox.
    renamed = {
      "databasfunktionen commit_journal_entry": "programmets bokföringsfunktion (commit_entry)",
      "Supabase Storage (krypterad)": "Objektlagring (S3-kompatibel)",
      "Accounteds egna": "Accounteds egna",
      "Accounted": "Fortknox",
    }

    def ours(value: Any) -> Any:
      if isinstance(value, str):
        return re.sub("|".join(map(re.escape, renamed)), lambda m: renamed[m[0]], value)
      if isinstance(value, dict):
        return {key: ours(item) for key, item in value.items()}
      return [ours(item) for item in value] if isinstance(value, list) else value

    for case in parity_fixture("reports/systemdokumentation.expected.json.gz").cases:
      assert parity_diff(report(*case.args), ours(case.result)) == []

  def test_the_booked_semesterskuld(self, parity_fixture: Load, assert_parity: Assert, monkeypatch: pytest.MonkeyPatch) -> None:
    def spec(recorded: dict[str, list[dict[str, Any]]], as_of: str) -> dict[str, Any]:
      # The salary module computes in doubles.
      tables = to_js_value(recorded)

      async def read(_session: Any, statement: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        """The rows the statement selects: its windows are Postgres' (tests/reports/test_vacation_liability.py)."""
        table = next(name for name in tables if f"FROM {name}" in statement)
        if table == "salary_run_employees":
          slips = [{**row, "salary_run_id": row["salary_run"]["id"], "payment_date": row["salary_run"]["payment_date"]} for row in tables[table]]
          return [row for row in slips if (params["after"] or "") < row["payment_date"] <= as_of]
        if table == "employee_opening_balances":
          return [row for row in tables[table] if row["cutover_date"] <= as_of]
        if table == "vacation_liability_remeasurements":
          return [{**row, "run_status": (row["salary_run"] or {}).get("status"), "entry_status": row["journal_entry"]["status"]} for row in tables[table]]
        return tables[table]

      async def basis(*_args: Any) -> str:
        return tables["company_settings"][0]["salary_vacation_year_basis"]

      monkeypatch.setattr(vacation_liability, "_required", read)
      monkeypatch.setattr(vacation_liability, "_optional", read)
      monkeypatch.setattr(vacation_liability, "get_vacation_year_basis", basis)
      booked = asyncio.run(vacation_liability.generate_booked_vacation_spec(None, COMPANY, as_of))  # type: ignore[arg-type]
      camelized = vacation_liability._camelized
      return exact({**camelized(booked), "rows": [camelized(row) for row in booked["rows"]], "totals": camelized(booked["totals"])})

    assert_parity(spec, parity_fixture("reports/vacation_spec.expected.json.gz"))

  def test_code_page_437(self, parity_fixture: Load, assert_parity: Assert) -> None:
    assert_parity(lambda content: list(sie_export.encode_sie_to_cp437(content)), parity_fixture("reports/cp437.expected.json.gz"))


def test_the_rutor_of_the_companys_own_accounts() -> None:
  for case in load_parity("reports/vat_figures.expected.json.gz").cases:
    chart, totals, losses = case.args
    read = [row for row in sorted(chart, key=lambda r: r["account_number"]) if row["account_class"] in (2, 3, 4, 5, 6)]
    dynamic = asyncio.run(vat_revenue_accounts.fetch_dynamic_vat_accounts(Rows(read), COMPANY))  # type: ignore[arg-type]
    recorded = {**case.result["dynamic"]}
    own = {key: exact(dynamic[key]) for key in recorded}  # type: ignore[literal-required]
    assert parity_diff(own, recorded) == [], chart
    assert parity_diff(vat_declaration.rutor_from_totals(totals, dynamic), case.result["rutor"], signed_zero=False) == []
    adjusted = vat_declaration.customer_loss_vat_adjustment(losses)
    names = {"recovered_net": "recoveredNet"}
    assert parity_diff({names.get(k, k): v for k, v in adjusted.items()}, case.result["losses"], signed_zero=False) == []
