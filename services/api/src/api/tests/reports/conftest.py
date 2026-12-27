"""Shared fixtures for the report route tests: the signed-in user's company with a 2026 räkenskapsår, and rows written past
the triggers, where Accounted's tests queued a mocked Supabase client."""

import json
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pypdfium2
import pytest
import pytest_asyncio
from api.closing import service as closing_service
from api.common.route_context import request_user
from api.models.user import User
from api.reports import service as report_service
from api.sie import service as sie_service
from api.tests.fixtures.accounted_opening_sql import use_accounted_opening_sql
from api.tests.fixtures.pg import insert_fiscal_period
from api.tests.parity.conftest import load_parity
from api.tests.tenancy.conftest import make_company
from api.tests.vat.conftest import accounted_sql as accounted_sql
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# One company over two räkenskapsår and what Accounted's generators answer on it (record_reports_api01.py).
RECORDED = load_parity("reports/company_reports.expected.json.gz").cases[0].result
DATA, REPORTS = RECORDED["data"], RECORDED["reports"]
YEARS = {row["name"]: row["id"] for row in DATA["periods"]}

# What the tables require beyond what a report reads.
REQUIRED: dict[str, dict[str, Any]] = {
  "chart_of_accounts": {"account_type": "asset", "normal_balance": "debit"},
  "customers": {"customer_type": "eu_business"},
  "invoices": {"vat_treatment": "reverse_charge", "vat_rate": 0},
  "suppliers": {"supplier_type": "swedish_business"},
  "invoice_write_offs": {"reason": "other", "evidence_document_id": "50000000-0000-4000-8000-000000000001"},
  "supplier_invoices": {"vat_treatment": "standard_25", "subtotal": 0, "vat_amount": 0},
}


def pdf_text(res: httpx.Response) -> str:
  """What a PDF answer prints, every run of space-like characters one space."""
  document = pypdfium2.PdfDocument(res.content)
  return " ".join(" ".join(page.get_textpage().get_text_bounded() for page in document).split())


@dataclass
class Books:
  session: AsyncSession
  company_id: UUID
  user_id: UUID
  period_id: UUID
  _voucher: int = 0
  _types: dict[str, dict[str, str]] = field(default_factory=dict)

  async def insert(self, table: str, **columns: Any) -> str:
    """One row of the company, written past the triggers: stored states no door would write today."""
    if table not in self._types:
      rows = await self.session.execute(
        text("SELECT column_name, udt_name FROM information_schema.columns WHERE table_schema = 'public' AND table_name = :t"), {"t": table}
      )
      self._types[table] = {row.column_name: row.udt_name for row in rows}
    types = self._types[table]
    row = {"id": str(uuid4()), "company_id": self.company_id, "user_id": self.user_id, **columns}
    row = {k: v for k, v in row.items() if k in types or k in columns}
    params: dict[str, Any] = {}
    for name, value in row.items():
      if isinstance(value, str) and types[name] == "date":
        value = date.fromisoformat(value)
      elif isinstance(value, str) and types[name] == "timestamptz":
        value = datetime.fromisoformat(value)
      elif types[name] == "jsonb" and value is not None:
        value = json.dumps(value)
      params[name] = value
    values = ", ".join(f"CAST(:{n} AS jsonb)" if types[n] == "jsonb" else f":{n}" for n in params)
    await self.session.execute(text("SET LOCAL session_replication_role = replica"))
    await self.session.execute(text(f"INSERT INTO {table} ({', '.join(params)}) VALUES ({values})"), params)
    await self.session.execute(text("SET LOCAL session_replication_role = origin"))
    return str(row.get("id"))

  async def verifikat(self, entry_date: str, *lines: tuple[Any, ...], dimensions: dict[str, str] | None = None, **columns: Any) -> str:
    """A posted verifikat: its lines are (account, debit, credit), or with a dict of more columns last."""
    self._voucher += 1
    entry_id = await self.insert(
      "journal_entries",
      **{
        "fiscal_period_id": self.period_id,
        "entry_date": entry_date,
        "status": "posted",
        "source_type": "manual",
        "voucher_series": "A",
        "voucher_number": self._voucher,
        "description": "Verifikat",
        **columns,
      },
    )
    for account, debit, credit, *more in lines:
      stated = {"debit_amount": debit, "credit_amount": credit, "currency": "SEK", "dimensions": dimensions or {}}
      await self.insert("journal_entry_lines", journal_entry_id=entry_id, account_number=account, **{**stated, **(more[0] if more else {})})
    # The summaries were built by triggers the rows went past: read the journal lines instead.
    await self.session.execute(text("DELETE FROM ledger_account_days_companies WHERE company_id = :c"), {"c": self.company_id})
    return entry_id

  async def customer(self, name: str = "Acme AB") -> str:
    return await self.insert("customers", name=name, customer_type="swedish_business")

  async def invoice(self, customer_id: str, number: str, total: Any, **columns: Any) -> str:
    return await self.insert(
      "invoices",
      **{
        "customer_id": customer_id,
        "invoice_number": number,
        "invoice_date": "2026-05-01",
        "due_date": "2026-06-01",
        "currency": "SEK",
        "subtotal": total,
        "vat_amount": 0,
        "total": total,
        "paid_amount": 0,
        "vat_treatment": "standard_25",
        "vat_rate": 25,
        "status": "sent",
        "document_type": "invoice",
        **columns,
      },
    )

  async def accounts(self, **names: str) -> None:
    """Chart rows: k1930="Företagskonto"."""
    for key, name in names.items():
      number = key.removeprefix("k")
      await self.insert(
        "chart_of_accounts",
        account_number=number,
        account_name=name,
        account_class=int(number[0]),
        account_group=number[:2],
        account_type="asset",
        normal_balance="debit",
      )

  async def insert_chart(self, account: str, name: str, *, rate: str | None = None, treatment: str | None = None) -> None:
    """A chart row by name, with the Standard moms and momskod it was given."""
    await self.insert(
      "chart_of_accounts",
      account_number=account,
      account_name=name,
      account_class=int(account[0]),
      account_group=account[:2],
      account_type="expense",
      normal_balance="debit",
      default_vat_treatment=treatment,
      default_vat_rate=None if rate is None else Decimal(rate),
    )

  async def momskod(self, account: str, treatment: str, rate: Any = None) -> None:
    """A chart row with a momskod and Standard moms of its own."""
    await self.insert_chart(account, account, rate=None if rate is None else str(rate), treatment=treatment)

  async def settings(self, **columns: Any) -> None:
    await self.session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": self.company_id})
    await self.insert("company_settings", **{"company_name": "Testbolaget AB", "org_number": "5566778899", **columns})

  async def role(self, role: str) -> None:
    await self.session.execute(
      text("UPDATE company_members SET role = :r WHERE company_id = :c AND user_id = :u"), {"r": role, "c": self.company_id, "u": self.user_id}
    )


async def rebuild_summaries(books: Books) -> None:
  """The day summaries of the lines written past their triggers, and the company marked as built."""
  company = {"c": books.company_id}
  for table, keys in (
    ("ledger_account_days", ""),
    ("ledger_dimension_days", ", t.key AS dim_no, t.value AS code"),
  ):
    await books.session.execute(text(f"DELETE FROM {table} WHERE company_id = :c"), company)
    names = ", dim_no, code" if keys else ""
    # Only the account days carry each line's net amount, on the side it fell on.
    net = "" if keys else ", net_debit, net_credit"
    nets = "" if keys else ", sum(greatest(debit_amount - credit_amount, 0)), sum(greatest(credit_amount - debit_amount, 0))"
    tags = "CROSS JOIN LATERAL jsonb_each_text(l.dimensions) t" if keys else ""
    await books.session.execute(
      text(f"""
        INSERT INTO {table} (company_id, fiscal_period_id, account_number, entry_date{names}, debit, credit, line_count{net})
        SELECT company_id, fiscal_period_id, account_number, entry_date{names}, sum(debit_amount), sum(credit_amount), count(*){nets}
        FROM (SELECT e.company_id, e.fiscal_period_id, l.account_number, e.entry_date, l.debit_amount, l.credit_amount{keys}
              FROM journal_entries e JOIN journal_entry_lines l ON l.journal_entry_id = e.id {tags} WHERE e.company_id = :c) x
        GROUP BY company_id, fiscal_period_id, account_number, entry_date{names}
      """),
      company,
    )
  await books.session.execute(text("INSERT INTO ledger_account_days_companies (company_id) VALUES (:c) ON CONFLICT DO NOTHING"), company)


@pytest_asyncio.fixture
async def books(session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> Books:
  use_accounted_opening_sql(monkeypatch)
  company_id = await make_company(session, user, name="Testbolaget AB")
  made = Books(session, company_id, user.id, await insert_fiscal_period(session, user.id, company_id))
  await made.settings()
  return made


type AddSalary = Callable[..., Awaitable[str]]


@pytest.fixture
def add_salary(books: Books) -> AddSalary:
  """One employee's row on the booked run of a month; an employee is made the first time a name is seen."""
  employees: dict[str, str] = {}
  runs: dict[tuple[int, int], str] = {}

  async def add(name: str, gross: int, *, year: int = 2026, month: int = 8, status: str = "booked", employee: dict[str, Any] | None = None, **row: Any) -> str:
    first, last = name.split()
    if name not in employees:
      stored = {"first_name": first, "last_name": last, "personnummer": name, "personnummer_last4": "1234", "employment_start": "2020-01-01"}
      employees[name] = await books.insert("employees", **{**stored, "employment_type": "employee", **(employee or {})})
    if (year, month) not in runs:
      runs[year, month] = await books.insert("salary_runs", period_year=year, period_month=month, payment_date=f"{year}-{month:02d}-25", status=status)
    figures = {
      "gross_salary": gross,
      "tax_withheld": 100,
      "net_salary": gross - 100,
      "avgifter_amount": 10,
      "vacation_accrual": 5,
      "vacation_accrual_avgifter": 1,
    }
    stored = {"employment_degree": 100, "monthly_salary": gross, "salary_type": "monthly", "personnel_category": "tjansteman"}
    await books.insert(
      "salary_run_employees",
      salary_run_id=runs[year, month],
      employee_id=employees[name],
      **{**stored, **figures, **row},
    )
    return employees[name]

  return add


@pytest_asyncio.fixture
async def company(books: Books, accounted_sql: None) -> Books:
  # The opening-balance twins bring their own copy.
  await books.session.execute(text("DROP FUNCTION pg_temp.ledger_account_days_ready(uuid)"))
  await books.session.execute(text("DELETE FROM fiscal_periods WHERE id = :id"), {"id": books.period_id})
  for period in DATA["periods"]:
    await books.insert("fiscal_periods", **period)
  for entry in DATA["entries"]:
    await books.insert("journal_entries", **entry)
  for number, line in enumerate(DATA["lines"]):
    await books.insert("journal_entry_lines", currency="SEK", sort_order=number, **line)
  await books.session.execute(text("DELETE FROM ledger_account_days_companies WHERE company_id = :c"), {"c": books.company_id})
  # Seeded with every company.
  for table in ("dimension_values", "dimensions", "chart_of_accounts"):
    await books.session.execute(text(f"DELETE FROM {table} WHERE company_id = :c"), {"c": books.company_id})
  for table, rows in DATA["tables"].items():
    for row in rows:
      extra = {"account_group": row["account_number"][:2]} if table == "chart_of_accounts" else {}
      await books.insert(table, **{**REQUIRED.get(table, {}), **extra, **row})
  await books.session.flush()
  return books


@pytest.fixture
def no_tax_adjustments(monkeypatch: pytest.MonkeyPatch) -> None:
  """No skattemässiga justeringar (INK2S, the NE-bilaga's R13-R16): as Accounted's closed-year tests, which are about the books."""

  async def snapshot(*_: Any) -> dict[str, Any]:
    return {"nonDeductibleExpenses": 0, "nonTaxableIncome": 0}

  async def booked(*_: Any) -> dict[str, Any]:
    return {"nonDeductibleExpenses": 0, "nonTaxableIncome": 0, "items": []}

  monkeypatch.setattr(closing_service, "load_tax_adjustment_snapshot", snapshot)
  monkeypatch.setattr(report_service, "load_booked_tax_adjustments", booked)


@pytest.fixture(autouse=True)
def ledger_leases(monkeypatch: pytest.MonkeyPatch) -> list[str]:
  """The purposes the complete-ledger lease of a file export was taken for. The lease itself is import_export's (a stub until it
  lands), and the route wrapper's own tests cover it, as Accounted's did."""
  taken: list[str] = []

  async def with_sie_period_read(_session: Any, _company_id: Any, purpose: str, fn: Any) -> Any:
    taken.append(purpose)
    return await fn()

  monkeypatch.setattr(sie_service, "with_sie_period_read", with_sie_period_read)
  return taken


@pytest_asyncio.fixture
async def anonymous(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
  """A client with no signed-in user (requireAuth's 401)."""
  override = app.dependency_overrides.pop(request_user, None)
  async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anon:
    yield anon
  if override is not None:
    app.dependency_overrides[request_user] = override
