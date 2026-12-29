"""POST /import/bank-file/check-duplicates: the advisory duplicate preview the wizard calls after every (re-)parse (port
of src/app/api/import/bank-file/check-duplicates/__tests__/route.test.ts)."""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.models.user import User
from api.sie.bank_file.parser import generate_external_id
from api.tests.import_export.conftest import insert_transaction
from api.tests.parties.conftest import anonymous, insert_row
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

URL = "/import/bank-file/check-duplicates"
TX: dict[str, Any] = {"date": "2024-06-15", "description": "ICA Maxi Solna", "amount": -250.0, "currency": "SEK"}
COOP = {**TX, "description": "Coop Stockholm", "amount": -99.5}


@pytest.mark.asyncio
class TestCheckDuplicates:
  async def test_answers_401_when_unauthenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "POST", URL, json={"transactions": [TX], "format": "lunar"})).status_code == 401

  async def test_answers_400_when_transactions_or_format_is_missing(self, client: httpx.AsyncClient, company: UUID) -> None:
    for body in ({"transactions": [TX]}, {"format": "lunar"}, {"transactions": [], "format": "lunar"}):
      assert (await client.post(URL, json=body)).status_code == 400

  async def test_answers_400_for_an_unknown_format(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(URL, json={"transactions": [TX], "format": "not_a_bank"})).status_code == 400

  async def test_answers_400_over_the_20000_row_cap(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(URL, json={"transactions": [TX] * 20001, "format": "lunar"})).status_code == 400

  async def test_flags_a_row_whose_external_id_is_stored(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    """The stored id is what execute derived from the same row, and nothing else about the stored row matches."""
    stored = generate_external_id(TX, "lunar", 0)
    assert stored == "lunar_a7a4a35810ec5d6c"
    await insert_transaction(session, company, user.id, description="Something else", amount=-1, external_id=stored)

    response = await client.post(URL, json={"transactions": [TX, COOP], "format": "lunar"})

    assert response.status_code == 200
    assert response.json()["data"] == {"duplicate_row_indexes": [0], "duplicate_count": 1, "by_reason": {"external_id": 1, "content_bridge": 0}}

  async def test_flags_a_cross_channel_twin_worded_differently(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    """Gated on the channel tag execute stamps ('csv_<format>')."""
    connection = await insert_row(session, "bank_connections", {"company_id": company, "user_id": user.id, "bank_name": "Swedbank", "status": "active"})
    await insert_transaction(
      session,
      company,
      user.id,
      description="Bg 5050-1055 OCR 12345",
      original_description="Bg 5050-1055 OCR 12345",
      import_source="enable_banking",
      bank_connection_id=connection,
      external_id="eb_scope_2024-06-15_-25000_0",
    )

    response = await client.post(URL, json={"transactions": [TX], "format": "lunar"})

    assert response.json()["data"] == {"duplicate_row_indexes": [0], "duplicate_count": 1, "by_reason": {"external_id": 0, "content_bridge": 1}}

  async def test_flags_a_stored_row_with_the_same_content(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_transaction(session, company, user.id, original_description=TX["description"], import_source="enable_banking", external_id="eb_1")

    response = await client.post(URL, json={"transactions": [TX, {**TX, "description": "Coop Stockholm"}], "format": "lunar"})

    assert response.status_code == 200
    assert response.json()["data"] == {"duplicate_row_indexes": [0], "duplicate_count": 1, "by_reason": {"external_id": 0, "content_bridge": 1}}

  async def test_answers_400_for_a_settlement_account_outside_class_19(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(URL, json={"transactions": [TX], "format": "lunar", "settlement_account": "2440"})).status_code == 400


@pytest.mark.parametrize(("settlement_account", "duplicates"), [("1931", [0]), ("1930", [])])
@pytest.mark.asyncio
async def test_guards_accounts_as_execute_does(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, settlement_account: str, duplicates: list[int]
) -> None:
  """crm#1204: the wizard sends the ledger of the file's own account. A feed row of the same bank account is this file's
  duplicate, one of another account is not."""
  connection = await insert_row(session, "bank_connections", {"company_id": company, "user_id": user.id, "bank_name": "Swedbank", "status": "active"})
  accounts = {
    ledger: await insert_row(
      session,
      "cash_accounts",
      {
        "company_id": company,
        "ledger_account": ledger,
        "iban": iban,
        "currency": "SEK",
        "enabled": True,
        "bank_connection_id": connection,
        "source": "enable_banking",
      },
    )
    for ledger, iban in (("1930", "SE5580000832799876543210"), ("1931", "SE1280000832791234567890"))
  }
  await insert_transaction(
    session,
    company,
    user.id,
    original_description=TX["description"],
    import_source="enable_banking",
    bank_connection_id=connection,
    cash_account_id=accounts["1931"],
    external_id="eb_1",
  )

  response = await client.post(URL, json={"transactions": [TX], "format": "swedbank", "settlement_account": settlement_account})

  assert response.status_code == 200
  assert response.json()["data"]["duplicate_row_indexes"] == duplicates
