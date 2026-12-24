"""Shared fixtures for the salary route tests.

Accounted's route tests mocked requireAuth, getActiveCompanyId, requireWritePermission and a queued Supabase client.
Here requests run through the real routes against the migrated database: `client` authenticates as the test user,
`company` is that user's active company, and a queued Supabase result is the row a test inserts (a queued error is a
statement the database refuses: `refuse`). Owner-module stubs the routes reach are faked with their TS behavior.
"""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from itertools import count
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.common import fetch as fetch_module
from api.common.route_context import request_user
from api.events.bus import event_bus
from api.models.user import User
from api.onboarding import service as onboarding_service
from api.payment_files import service as payment_files_service
from api.public_v1 import service as public_v1
from api.reports import service as reports_service
from api.salary import book_run, tax_tables
from api.salary.personnummer import encrypt_personnummer
from api.tax import agi_period_filed, agi_period_runs
from api.tests.invoicing.owner_fakes import is_sandbox_company
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.salary import owner_fakes as salary_fakes
from api.tests.salary.owner_fakes import validate_swedish_account_checksum
from api.tests.tenancy.conftest import make_company
from api.tests.tenancy.owner_fakes import luhn_check_digit, luhn_validate, validate_bankgiro_number
from api.transactions.payments import payments_door
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.fixture(autouse=True)
def _owner_fakes(monkeypatch: pytest.MonkeyPatch) -> None:
  # purchasing: src/lib/bankgiro/luhn.ts luhnValidate (validatePersonnummer's checksum).
  fake_if_stubbed(monkeypatch, payment_files_service, "luhn_validate", luhn_validate)
  # purchasing: luhnCheckDigit (the LB utbetalningsnummer), validateBankgiroNumber (the LB sender) and
  # lib/bankgiro/account-number.ts validateSwedishAccountChecksum (the payment file's advisory check digit).
  fake_if_stubbed(monkeypatch, payment_files_service, "luhn_check_digit", luhn_check_digit)
  fake_if_stubbed(monkeypatch, payment_files_service, "validate_bankgiro_number", validate_bankgiro_number)
  fake_if_stubbed(monkeypatch, payment_files_service, "validate_swedish_account_checksum", validate_swedish_account_checksum)
  # reports: src/lib/reports/salary-journal.ts toSalaryJournalRow / salaryJournalTotals (the run underlag's rows).
  fake_if_stubbed(monkeypatch, reports_service, "to_salary_journal_row", salary_fakes.to_salary_journal_row)
  fake_if_stubbed(monkeypatch, reports_service, "salary_journal_totals", salary_fakes.salary_journal_totals)
  # public_api: src/lib/api/v1/check-period-lock.ts, an open period (test_book_run.py sets the locked verdict).
  fake_if_stubbed(monkeypatch, public_v1, "check_period_lock", _open_period)
  # tax: src/lib/deadlines/agi-period-filed.ts and agi-period-runs.ts (the AGI generator's reads of its month).
  fake_if_stubbed(monkeypatch, agi_period_filed, "agi_period_filed", salary_fakes.agi_period_filed)
  fake_if_stubbed(monkeypatch, agi_period_runs, "read_other_runs_paid_in_period", salary_fakes.read_other_runs_paid_in_period)
  fake_if_stubbed(monkeypatch, agi_period_runs, "agi_period_conflict_details", salary_fakes.agi_period_conflict_details)
  # banking: src/lib/payments/orders/switched-on.ts openPaymentsDoor, a company that may pay through the bank.
  fake_if_stubbed(monkeypatch, payments_door, "open_payments_door", salary_fakes.open_payments_door)
  # banking: src/lib/sandbox/guard.ts isSandboxCompany.
  fake_if_stubbed(monkeypatch, onboarding_service, "is_sandbox_company", is_sandbox_company)
  # reports: generateBookedVacationSpec, no employee's share known: the whole 2920/2940 balance is the unexplained rest.
  fake_if_stubbed(monkeypatch, reports_service, "generate_booked_vacation_spec", salary_fakes.generate_booked_vacation_spec)


async def _open_period(session: AsyncSession, company_id: Any, day: str) -> dict[str, Any]:
  return {"locked": False}


@pytest.fixture(autouse=True)
def _skatteverket_offline(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
  """Tests never reach Skatteverket's tax table API: every fetch fails, so a 2026 table comes from the bundled
  fallback (as during an outage) and the in-memory cache starts and ends empty."""

  async def offline(url: str, init: Any = None) -> Any:
    raise OSError("network down")

  monkeypatch.setattr(fetch_module, "fetch", offline)
  tax_tables.clear_tax_table_cache()
  yield
  tax_tables.clear_tax_table_cache()


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  """Every event emitted through the bus (handlers still run)."""
  events: list[dict[str, Any]] = []
  original = event_bus.emit

  async def emit(evt: Any, *args: Any, **kwargs: Any) -> Any:
    events.append({"type": evt.type, "payload": evt.payload.to_wire()})
    return await original(evt, *args, **kwargs)

  monkeypatch.setattr(event_bus, "emit", emit)
  return events


@pytest.fixture
def posting(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
  """createSalaryRunEntries mocked at book_run's import site: records each call's run input, runs `hook(session, run)`
  if set, and answers `result` (or raises `error`)."""
  state: dict[str, Any] = {"calls": [], "result": None, "error": None, "hook": None}

  async def fake(session: AsyncSession, company_id: Any, user_id: Any, run: dict[str, Any]) -> dict[str, Any]:
    state["calls"].append(run)
    if state["hook"] is not None:
      await state["hook"](session, run)
    if state["error"] is not None:
      raise state["error"]
    return state["result"]

  monkeypatch.setattr(book_run, "create_salary_run_entries", fake)
  return state


async def journal_entry_ids(session: AsyncSession, user: User, company: UUID, n: int) -> list[str]:
  """n posted entries of another run, for the mocked posting to answer (the *_entry_id foreign keys need rows)."""
  other_run = await insert_run(session, company, user.id, period_month=1)
  return [str(await salary_entry(session, company, user.id, other_run, [("7210", 1, 0), ("1930", 0, 1)], voucher_number=100 + i)) for i in range(n)]


@pytest_asyncio.fixture
async def company(session: AsyncSession, user: User) -> UUID:
  """The test user's active company, which they own, with its company_settings row."""
  company_id = await make_company(session, user)
  await session.execute(
    text("INSERT INTO company_settings (user_id, company_id, company_name) VALUES (:u, :c, 'Acme AB') ON CONFLICT DO NOTHING"),
    {"u": user.id, "c": company_id},
  )
  return company_id


async def anonymous(app: FastAPI, method: str, url: str, **kwargs: Any) -> httpx.Response:
  """A request with no signed-in user (requireAuth's 401)."""
  override = app.dependency_overrides.pop(request_user)
  try:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anon:
      return await anon.request(method, url, **kwargs)
  finally:
    app.dependency_overrides[request_user] = override


async def as_viewer(session: AsyncSession, company_id: UUID, user: User) -> None:
  """requireWritePermission's refusal: the user is a viewer of the company."""
  await session.execute(text("UPDATE company_members SET role = 'viewer' WHERE company_id = :c AND user_id = :u"), {"c": company_id, "u": user.id})


async def refuse(
  session: AsyncSession,
  table: str,
  when: str = "BEFORE UPDATE OR INSERT OR DELETE",
  message: str = "boom",
  errcode: str | None = None,
  hint: str | None = None,
) -> None:
  """Make the database refuse every write to `table` (Accounted's queued `{ error: { code, message, hint } }`)."""
  options = ", ".join(f"{key} = '{value}'" for key, value in (("ERRCODE", errcode), ("HINT", hint)) if value)
  using = f" USING {options}" if options else ""
  name = f"refuse_{table}_{uuid4().hex[:8]}"
  await session.execute(
    text(f"CREATE OR REPLACE FUNCTION pg_temp.{name}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION '{message}'{using}; END $$")
  )
  await session.execute(text(f"CREATE TRIGGER {name} {when} ON {table} FOR EACH ROW EXECUTE FUNCTION pg_temp.{name}()"))


_FIRST_CREATED_AT = datetime(2026, 1, 1, 8, tzinfo=UTC)
_created = count()


def next_created_at() -> datetime:
  """A created_at after every one handed out before. A test's rows share one transaction, so their default (now()) ties,
  and ctid does not break the tie by insertion order: Postgres reuses the space of rolled-back rows on earlier pages."""
  return _FIRST_CREATED_AT + timedelta(seconds=next(_created))


async def insert_row(session: AsyncSession, table: str, values: dict[str, Any]) -> UUID:
  columns = list(values)
  return (
    await session.execute(text(f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join(':' + c for c in columns)}) RETURNING id"), values)
  ).scalar_one()


async def insert_employee(session: AsyncSession, company_id: UUID, user_id: UUID, *, personnummer: str = "190203040000", **values: Any) -> UUID:
  """An employee row; the personnummer is stored encrypted unless `raw_personnummer` is given."""
  raw = values.pop("raw_personnummer", None)
  return await insert_row(
    session,
    "employees",
    {
      "company_id": company_id,
      "user_id": user_id,
      "first_name": "Anna",
      "last_name": "Andersson",
      "personnummer": raw if raw is not None else encrypt_personnummer(personnummer),
      "personnummer_last4": personnummer[-4:],
      "employment_start": _date("2026-01-01"),
      **values,
    },
  )


def _date(value: str) -> Any:
  from datetime import date

  return date.fromisoformat(value)


async def insert_run(session: AsyncSession, company_id: UUID, user_id: UUID, *, period_year: int = 2026, period_month: int = 7, **values: Any) -> UUID:
  """A salary_runs row (draft unless `status` is given)."""
  return await insert_row(
    session,
    "salary_runs",
    {
      "company_id": company_id,
      "user_id": user_id,
      "period_year": period_year,
      "period_month": period_month,
      "payment_date": _date(values.pop("payment_date", f"{period_year}-{period_month:02d}-25")),
      **values,
    },
  )


async def insert_cash_account(session: AsyncSession, company_id: UUID, **values: Any) -> UUID:
  """A cash_accounts row; the seeded primary 1930 without an IBAN of its own unless given (makePayingCashAccount)."""
  return await insert_row(
    session,
    "cash_accounts",
    {
      "company_id": company_id,
      "name": "Företagskonto (SEK)",
      "ledger_account": "1930",
      "currency": "SEK",
      "enabled": True,
      "is_primary": True,
      "source": "manual",
      **values,
    },
  )


async def insert_run_employee(session: AsyncSession, company_id: UUID, run_id: UUID, employee_id: UUID, **values: Any) -> UUID:
  """A salary_run_employees row (monthly 30 000, full time unless given)."""
  return await insert_row(
    session,
    "salary_run_employees",
    {
      "salary_run_id": run_id,
      "employee_id": employee_id,
      "company_id": company_id,
      "employment_degree": 100,
      "monthly_salary": 30000,
      "salary_type": "monthly",
      "created_at": next_created_at(),
      **values,
    },
  )


async def insert_line_item(session: AsyncSession, company_id: UUID, run_employee_id: UUID, **values: Any) -> UUID:
  """A salary_line_items row on a run employee."""
  return await insert_row(
    session,
    "salary_line_items",
    {"salary_run_employee_id": run_employee_id, "company_id": company_id, "item_type": "other", "description": "Rad", "amount": 100, **values},
  )


async def rename_table(session: AsyncSession, table: str) -> None:
  """Make every statement on `table` fail (42P01): Accounted's queued read error."""
  await session.execute(text(f"ALTER TABLE {table} RENAME TO {table}_gone"))


async def skip_writes(session: AsyncSession, table: str, when: str = "BEFORE UPDATE") -> None:
  """A trigger that silently skips each write (the row vanished between read and write: zero rows answered)."""
  name = f"skip_{table}_{uuid4().hex[:8]}"
  await session.execute(text(f"CREATE OR REPLACE FUNCTION pg_temp.{name}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NULL; END $$"))
  await session.execute(text(f"CREATE TRIGGER {name} {when} ON {table} FOR EACH ROW EXECUTE FUNCTION pg_temp.{name}()"))


async def row(session: AsyncSession, table: str, row_id: UUID | str) -> dict[str, Any]:
  return dict((await session.execute(text(f"SELECT * FROM {table} WHERE id = :id"), {"id": row_id})).mappings().one())


async def count(session: AsyncSession, sql: str, **params: Any) -> int:
  return int((await session.execute(text(sql), params)).scalar_one())


async def salary_entry(
  session: AsyncSession,
  company_id: UUID,
  user_id: UUID,
  run_id: UUID,
  lines: list[tuple[str, Any, Any]],
  *,
  description: str = "Lön",
  voucher_series: str = "A",
  voucher_number: int = 1,
  entry_date: str = "2026-08-25",
  line_descriptions: list[str | None] | None = None,
) -> UUID:
  """A posted salary_payment verifikat of the run (accounts seeded, a 2026 fiscal period made if missing): a voucher
  the run booked, written as the engine leaves it (draft, then posted). `line_descriptions` label the lines in order."""
  from datetime import date

  from api.tests.ledger.conftest import insert_account, insert_entry, insert_period

  for number in {line[0] for line in lines}:
    exists = await count(session, "SELECT count(*) FROM chart_of_accounts WHERE company_id = :c AND account_number = :n", c=company_id, n=number)
    if not exists:
      await insert_account(session, company_id, user_id, number)
  period = (await session.execute(text("SELECT id FROM fiscal_periods WHERE company_id = :c ORDER BY period_start LIMIT 1"), {"c": company_id})).scalar()
  period = period or await insert_period(session, company_id, user_id)
  entry_id, _ = await insert_entry(
    session,
    company_id,
    user_id,
    period,
    lines,
    entry_date=date.fromisoformat(entry_date),
    status="draft",
    description=description,
    voucher_series=voucher_series,
    source_type="salary_payment",
  )
  await session.execute(
    text("UPDATE journal_entries SET source_id = :r, voucher_number = :n WHERE id = :id"), {"r": run_id, "n": voucher_number, "id": entry_id}
  )
  for sort_order, line_description in enumerate(line_descriptions or []):
    await session.execute(
      text("UPDATE journal_entry_lines SET line_description = :d WHERE journal_entry_id = :id AND sort_order = :s"),
      {"d": line_description, "id": entry_id, "s": sort_order},
    )
  await session.execute(text("UPDATE journal_entries SET status = 'posted' WHERE id = :id"), {"id": entry_id})
  return entry_id
