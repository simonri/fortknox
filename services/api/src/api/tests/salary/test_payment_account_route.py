"""Port of src/app/api/salary/payment-account/__tests__/route.test.ts (6 cases), on real cash accounts, bank connections
and verifikat."""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.models.user import User
from api.tests.salary.conftest import anonymous, insert_cash_account, insert_row, insert_run, salary_entry
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/salary/payment-account"
IBAN_1930 = "SE4550000000058398257466"
IBAN_1931 = "SE7150000000058391234567"


async def settings(session: AsyncSession, company: UUID, **values: Any) -> None:
  assignments = ", ".join(f"{k} = :{k}" for k in values)
  await session.execute(text(f"UPDATE company_settings SET {assignments} WHERE company_id = :c"), {**values, "c": company})


async def connected_1930(session: AsyncSession, company: UUID, user: User, bank_name: str, bic: str) -> UUID:
  """The primary 1930, connected to its bank."""
  await session.execute(text("DELETE FROM cash_accounts WHERE company_id = :c"), {"c": company})
  bank = {"company_id": company, "user_id": user.id, "bank_name": bank_name, "bic": bic, "status": "active", "provider": "enable_banking"}
  connection = await insert_row(session, "bank_connections", bank)
  return await insert_cash_account(session, company, name="Företagskonto", iban=IBAN_1930, bank_connection_id=connection)


async def test_returns_401_when_not_authenticated(app: FastAPI) -> None:
  assert (await anonymous(app, "GET", URL)).status_code == 401


async def test_returns_400_for_a_run_id_that_is_not_a_uuid(client: httpx.AsyncClient, company: UUID) -> None:
  assert (await client.get(URL, params={"run_id": "run-1"})).status_code == 400


async def test_returns_404_for_a_run_the_company_does_not_have(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  other = await insert_run(session, await make_company(session, user, active=False), user.id)
  response = await client.get(URL, params={"run_id": str(other)})
  assert response.status_code == 404
  assert response.json()["error"]["code"] == "SALARY_RUN_NOT_FOUND"


async def test_names_the_primary_bank_account_its_bank_instructions_and_nothing_missing(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  await settings(session, company, iban=IBAN_1931, bic="ESSESESS", salary_default_bank="swedbank")
  account = await connected_1930(session, company, user, "SEB", "ESSESESS")
  await insert_cash_account(session, company, name="Sparkonto", ledger_account="1931", is_primary=False, payee_iban=IBAN_1931)
  response = await client.get(URL)
  assert response.status_code == 200
  assert response.json()["data"] == {
    "account": {"cash_account_id": str(account), "name": "Företagskonto", "ledger_account": "1930", "iban_last4": "7466"},
    "basis": "primary",
    "missing": None,
    # The account's bank (SEB), not the stored pick: the file is uploaded there.
    "instruction_bank": "seb",
    "swedbank": False,
    "nordea": False,
  }


async def test_flags_a_nordea_account_whose_files_need_nordeas_signer_id(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  """crm#1530."""
  await connected_1930(session, company, user, "Nordea", "NDEASESS")
  data = (await client.get(URL)).json()["data"]
  assert (data["missing"], data["swedbank"], data["nordea"]) == (None, False, True)


async def test_answers_a_booked_runs_verifikat_account_and_says_when_it_lacks_an_iban(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  await settings(session, company, iban=IBAN_1931, bic="ESSESESS", salary_default_bank="nordea")
  await connected_1930(session, company, user, "SEB", "ESSESESS")
  salary_account = await insert_cash_account(session, company, name="Lönekonto", ledger_account="1940", is_primary=False)
  run_id = await insert_run(session, company, user.id, period_month=4)
  lines: list[tuple[str, Any, Any]] = [("7210", 26000, 0), ("2710", 0, 6000), ("1940", 0, 20000)]
  entry = await salary_entry(session, company, user.id, run_id, lines, description="Lön 2026-04", entry_date="2026-04-25")
  await session.execute(text("UPDATE salary_runs SET status = 'booked', salary_entry_id = :e WHERE id = :r"), {"e": entry, "r": run_id})
  response = await client.get(URL, params={"run_id": str(run_id)})
  assert response.status_code == 200
  assert response.json()["data"] == {
    "account": {"cash_account_id": str(salary_account), "name": "Lönekonto", "ledger_account": "1940", "iban_last4": None},
    "basis": "booked",
    "missing": "iban",
    # No IBAN names a bank: the stored pick is the fallback.
    "instruction_bank": "nordea",
    "swedbank": False,
    "nordea": False,
  }
