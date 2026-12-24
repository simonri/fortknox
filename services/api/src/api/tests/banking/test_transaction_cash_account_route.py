"""Port of src/app/api/transactions/[id]/cash-account/__tests__/route.test.ts (25): PATCH
/transactions/{id}/cash-account (move an unbooked transaction to another cash account).

The TS queued Supabase answers per query. Here the route runs against the database: the fetched transaction is a
row the case inserts (booked/matched references written with FK enforcement off), the tvl pre-check hit is a
transaction_voucher_links row, an UPDATE payload is the stored row, and the race cases change the row at the point
the TS queued the second answer.
"""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.cash_accounts import service as cash_service
from api.models.user import User
from api.tests.banking.conftest import cash_account, insert_cash_account, insert_transaction, refuse, replica
from api.tests.ledger.conftest import anonymous
from api.transactions import manage
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CA_1 = UUID("11111111-1111-4111-8111-111111111111")
CA_2 = UUID("22222222-2222-4222-8222-222222222222")


def move(client: httpx.AsyncClient, tx_id: Any, body: Any) -> Any:
  return client.patch(f"/transactions/{tx_id}/cash-account", json=body)


async def movable_tx(session: AsyncSession, company: UUID, user: User, *, source: dict[str, Any] | None = None, **overrides: Any) -> UUID:
  """A movable staging row: unbooked, unmatched, on ca-1 (1930, or as `source` says)."""
  await insert_cash_account(session, company, **{"id": CA_1, "ledger_account": "1930", **(source or {})})
  async with replica(session):
    return await insert_transaction(session, company, user.id, cash_account_id=CA_1, **overrides)


async def target(session: AsyncSession, company: UUID, **columns: Any) -> UUID:
  return await insert_cash_account(session, company, **{"id": CA_2, "ledger_account": "1931", **columns})


async def tx_cash_account(session: AsyncSession, tx_id: UUID) -> Any:
  return (await session.execute(text("SELECT cash_account_id FROM transactions WHERE id = :id"), {"id": tx_id})).scalar_one()


class TestMoveCashAccount:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "PATCH", "/transactions/tx-1/cash-account", json={"account_number": "1931"})).status_code == 401

  @pytest.mark.parametrize("account_number", ["4000", "193", "19301", "abcd", ""])
  async def test_returns_400_for_a_non_19xx_account_number(self, client: httpx.AsyncClient, company: UUID, account_number: str) -> None:
    assert (await move(client, uuid4(), {"account_number": account_number})).status_code == 400

  async def test_returns_400_when_account_number_is_missing(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await move(client, uuid4(), {})).status_code == 400

  async def test_returns_404_when_the_transaction_is_not_found(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await move(client, uuid4(), {"account_number": "1931"})
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "TX_CATEGORIZE_TX_NOT_FOUND"

  @pytest.mark.parametrize("column", ["journal_entry_id", "invoice_id", "supplier_invoice_id"])
  async def test_returns_409_when_booked_or_matched_to_an_invoice_or_supplier_invoice(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, column: str
  ) -> None:
    tx = await movable_tx(session, company, user, **{column: uuid4()})
    await target(session, company)
    res = await move(client, tx, {"account_number": "1931"})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "TRANSACTION_MOVE_BOOKED"
    assert await tx_cash_account(session, tx) == CA_1

  async def test_returns_409_when_anchored_via_transaction_voucher_links(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    tx = await movable_tx(session, company, user)
    await target(session, company)
    async with replica(session):
      await session.execute(
        text("INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount) VALUES (:u, :c, :t, :je, 100)"),
        {"u": user.id, "c": company, "t": tx, "je": uuid4()},
      )
    res = await move(client, tx, {"account_number": "1931"})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "TRANSACTION_MOVE_BOOKED"

  async def test_returns_404_when_the_account_is_not_one_of_the_company_cash_accounts(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    tx = await movable_tx(session, company, user)
    res = await move(client, tx, {"account_number": "1959"})
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "TRANSACTION_MOVE_UNKNOWN_ACCOUNT"

  async def test_returns_400_when_the_transaction_currency_does_not_match_the_target_account(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    tx = await movable_tx(session, company, user, currency="EUR")
    await target(session, company)
    res = await move(client, tx, {"account_number": "1931"})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "TRANSACTION_MOVE_CURRENCY_MISMATCH"

  @pytest.mark.parametrize(
    ("source", "columns"),
    [({"ledger_account": "2890", "kind": "card"}, {}), ({}, {"ledger_account": "2890", "kind": "card"})],
    ids=["card-row-to-bank-account", "bank-row-to-company-card"],
  )
  async def test_returns_400_when_a_row_would_move_between_a_card_and_a_bank_account(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, source: dict[str, Any], columns: dict[str, Any]
  ) -> None:
    tx = await movable_tx(session, company, user, source=source)
    await target(session, company, **columns)
    res = await move(client, tx, {"account_number": columns.get("ledger_account", "1931")})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "TRANSACTION_MOVE_KIND_MISMATCH"
    assert await tx_cash_account(session, tx) == CA_1

  async def test_returns_400_for_a_ledger_that_is_neither_a_bank_nor_a_card_account(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await move(client, uuid4(), {"account_number": "2893"})).status_code == 400

  async def test_moves_a_movable_transaction_to_the_target_account(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    tx = await movable_tx(session, company, user)
    await target(session, company)
    res = await move(client, tx, {"account_number": "1931"})
    assert res.status_code == 200
    assert res.json()["data"] == {"id": str(tx), "cash_account_id": str(CA_2)}
    assert await tx_cash_account(session, tx) == CA_2

  async def test_returns_409_when_the_row_is_booked_between_read_and_write(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    tx = await movable_tx(session, company, user)
    await target(session, company)
    real = manage.reenable_if_unused

    async def booked_meanwhile(*args: Any) -> bool:
      async with replica(session):
        await session.execute(text("UPDATE transactions SET journal_entry_id = :je WHERE id = :id"), {"je": uuid4(), "id": tx})
      return await real(*args)

    monkeypatch.setattr(manage, "reenable_if_unused", booked_meanwhile)
    res = await move(client, tx, {"account_number": "1931"})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "TRANSACTION_MOVE_BOOKED"
    assert await tx_cash_account(session, tx) == CA_1


class TestDisabledTargetAccount:
  async def test_turns_a_disabled_account_no_bank_connection_holds_back_on_before_the_move(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    tx = await movable_tx(session, company, user)
    await target(session, company, enabled=False)
    res = await move(client, tx, {"account_number": "1931"})
    assert res.status_code == 200
    assert (await cash_account(session, CA_2) or {})["enabled"] is True
    assert await tx_cash_account(session, tx) == CA_2

  async def test_leaves_a_disabled_account_a_bank_connection_holds_alone(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    tx = await movable_tx(session, company, user)
    async with replica(session):
      await target(session, company, enabled=False, bank_connection_id=uuid4(), source="enable_banking")
    res = await move(client, tx, {"account_number": "1931"})
    assert res.status_code == 200
    assert (await cash_account(session, CA_2) or {})["enabled"] is False

  async def test_answers_409_and_moves_nothing_when_the_disabled_target_is_an_invoice_payee(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    tx = await movable_tx(session, company, user)
    async with replica(session):
      await target(session, company, enabled=False, invoice_payee=True)
    res = await move(client, tx, {"account_number": "1931"})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "CASH_ACCOUNT_DISABLED_PAYEE"
    assert (await cash_account(session, CA_2) or {})["enabled"] is False
    assert await tx_cash_account(session, tx) == CA_1

  async def test_moves_nothing_when_the_re_enable_matches_no_row(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    tx = await movable_tx(session, company, user)
    await target(session, company, enabled=False)
    real = cash_service.reenable_if_unused

    # A bank connection claims the account between the read and the guarded UPDATE.
    async def claimed(session_: AsyncSession, company_id: Any, row: Any) -> bool:
      async with replica(session):
        await session.execute(text("UPDATE cash_accounts SET bank_connection_id = :b WHERE id = :id"), {"b": uuid4(), "id": CA_2})
      return await real(session_, company_id, row)

    monkeypatch.setattr(manage, "reenable_if_unused", claimed)
    res = await move(client, tx, {"account_number": "1931"})
    assert res.status_code >= 500
    assert await tx_cash_account(session, tx) == CA_1

  async def test_moves_nothing_when_the_re_enable_fails(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    tx = await movable_tx(session, company, user)
    await target(session, company, enabled=False)
    async with refuse(session, "cash_accounts", "UPDATE", "rls denied"):
      res = await move(client, tx, {"account_number": "1931"})
    assert res.status_code >= 500
    assert await tx_cash_account(session, tx) == CA_1


OWN = "SE1250000000012345678901"
OTHER = "SE9850000000098765432109"


async def feed_row(session: AsyncSession, company: UUID, user: User, own_account: dict[str, Any]) -> UUID:
  """A row Enable Banking fetched for OWN, moved to ca-1 since."""
  return await movable_tx(session, company, user, source=own_account, external_id=f"eb_{OWN}_2026-10-01_-39900_0")


class TestABankFeedRowOntoAnotherBankAccount:
  """crm#1498: a company moved its företagskonto's bank rows onto the 1930 row of its second account, then swapped the
  two accounts' ledger accounts in the bank picker; the moved rows stayed with the other account and booked on 1935."""

  async def test_answers_409_naming_the_row_s_own_account_and_moves_nothing(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    tx = await feed_row(session, company, user, {"ledger_account": "1935", "iban": "SE12 5000 0000 0123 4567 8901"})
    await target(session, company, ledger_account="1930", iban=OTHER)
    res = await move(client, tx, {"account_number": "1930"})
    assert res.status_code == 409
    error = res.json()["error"]
    assert error["code"] == "TRANSACTION_MOVE_OTHER_BANK_ACCOUNT"
    assert error["message"] == (
      "Transaktionen hämtades från bankkontot som slutar på 8901 och bokförs på dess konto 1935. Flytta den dit, eller byt "
      + "bokföringskonto för hela bankkontot under Inställningar → Kopplingar, så följer dess obokförda transaktioner med."
    )
    assert error["details"] == {"origin_ledger_account": "1935", "origin_iban_last4": "8901"}
    assert await tx_cash_account(session, tx) == CA_1

  @pytest.mark.parametrize("iban", [OWN, None], ids=["its-own-account", "an-account-without-an-iban"])
  async def test_moves_the_row_back_onto_its_own_account_or_onto_one_without_an_iban(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, iban: str | None
  ) -> None:
    # Without an IBAN on the target, the row's own account is one of the company's: the target alone decides.
    tx = await feed_row(session, company, user, {"ledger_account": "1935", "iban": OTHER if iban else OWN})
    await target(session, company, ledger_account="1930", iban=iban)
    res = await move(client, tx, {"account_number": "1930"})
    assert res.status_code == 200
    assert await tx_cash_account(session, tx) == CA_2

  async def test_moves_the_row_when_its_own_account_is_not_one_of_the_company_s_cash_accounts(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    tx = await feed_row(session, company, user, {"ledger_account": "1935"})
    await target(session, company, ledger_account="1930", iban=OTHER)
    assert (await move(client, tx, {"account_number": "1930"})).status_code == 200
    assert await tx_cash_account(session, tx) == CA_2

  async def test_moves_a_bank_file_row_no_feed_origin_as_before(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    tx = await movable_tx(session, company, user, source={"ledger_account": "1935", "iban": OWN}, external_id="seb_2026-10-01_-399_0")
    await target(session, company, ledger_account="1930", iban=OTHER)
    assert (await move(client, tx, {"account_number": "1930"})).status_code == 200
    assert await tx_cash_account(session, tx) == CA_2
