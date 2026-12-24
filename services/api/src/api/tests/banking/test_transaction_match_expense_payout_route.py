"""Port of src/app/api/transactions/[id]/match-expense-payout/__tests__/route.test.ts (10): POST
/transactions/{id}/match-expense-payout.

The route runs purchasing's matchExpensePayout over the seams the TS test mocked (createPayoutBatch,
resolveSettlementAccount), recorded by `Seams`. The fetched transaction and the verifikat that already book it are
inserted rows.
"""

from dataclasses import dataclass, field
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.expenses import claim_actions, claims_service
from api.models.user import User
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.banking.conftest import insert_cash_account, insert_transaction, replica
from api.tests.ledger.conftest import anonymous
from api.tests.port_manifest import behind_pin
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TVL_SQL = """
  INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
  VALUES (:u, :c, :t, :je, :amount, 'bank_line')
"""

CLAIM_A = "22222222-2222-4222-8222-222222222222"
CLAIM_B = "33333333-3333-4333-8333-333333333333"


@dataclass
class Seams:
  settlement_account: str = "1930"
  batch_answer: dict[str, Any] = field(
    default_factory=lambda: {"ok": True, "batch_id": "batch-1", "journal_entry_id": "je-1", "voucher_number": 12, "total_sek": 1596, "claim_count": 2}
  )
  batch_calls: list[Any] = field(default_factory=list)
  resolve_calls: list[Any] = field(default_factory=list)


@pytest.fixture
def seams(monkeypatch: pytest.MonkeyPatch) -> Seams:
  """The TS test's mocks on the seams of purchasing's matchExpensePayout: createPayoutBatch, resolveSettlementAccount."""
  s = Seams()

  async def create_payout_batch(_session: Any, company_id: Any, user_id: Any, input_: dict[str, Any]) -> Any:
    s.batch_calls.append((str(company_id), str(user_id), input_))
    answer = s.batch_answer
    if not answer["ok"]:
      return claims_service.Failure(answer["code"])
    return {k: v for k, v in answer.items() if k != "ok"}

  async def resolve_settlement_account(_session: Any, company_id: Any, cash_account_id: Any, _log: Any) -> str:
    s.resolve_calls.append((str(company_id), str(cash_account_id)))
    return s.settlement_account

  monkeypatch.setattr(claims_service, "create_payout_batch", create_payout_batch)
  monkeypatch.setattr(claim_actions, "resolve_settlement_account", resolve_settlement_account)
  return s


async def tx(session: AsyncSession, company: UUID, user: User, **columns: Any) -> tuple[UUID, UUID]:
  existing = (await session.execute(text("SELECT id FROM cash_accounts WHERE company_id = :c"), {"c": company})).scalar()
  ca = existing or await insert_cash_account(session, company)
  async with replica(session):
    t = await insert_transaction(session, company, user.id, amount=columns.pop("amount", -1596), tx_date=date(2026, 9, 10), cash_account_id=ca, **columns)
  return t, ca


def post(client: httpx.AsyncClient, tx_id: Any, body: Any = None) -> Any:
  return client.post(f"/transactions/{tx_id}/match-expense-payout", json={"claim_ids": [CLAIM_A, CLAIM_B]} if body is None else body)


class TestMatchExpensePayout:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, seams: Seams) -> None:
    assert (await anonymous(app, "POST", f"/transactions/{uuid4()}/match-expense-payout", json={"claim_ids": [CLAIM_A]})).status_code == 401
    assert seams.batch_calls == []

  async def test_returns_400_on_an_invalid_body(self, client: httpx.AsyncClient, company: UUID, seams: Seams) -> None:
    assert (await post(client, uuid4(), {"claim_ids": []})).status_code == 400
    assert seams.batch_calls == []

  async def test_returns_404_when_the_transaction_is_not_in_the_company(self, client: httpx.AsyncClient, company: UUID, seams: Seams) -> None:
    res = await post(client, uuid4())
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "TX_CATEGORIZE_TX_NOT_FOUND"

  async def test_refuses_an_income_row(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams) -> None:
    t, _ = await tx(session, company, user, amount=1596)
    res = await post(client, t)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "EXPENSE_PAYOUT_MATCH_NOT_EXPENSE"
    assert seams.batch_calls == []

  async def test_refuses_a_non_sek_row(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams) -> None:
    t, _ = await tx(session, company, user, currency="EUR")
    assert (await post(client, t)).json()["error"]["code"] == "EXPENSE_PAYOUT_MATCH_CURRENCY"

  async def test_refuses_a_row_that_is_already_booked(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams) -> None:
    t, _ = await tx(session, company, user, journal_entry_id=await posted_entry(session, company, user))
    res = await post(client, t)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "EXPENSE_PAYOUT_MATCH_TX_ALREADY_LINKED"

    bulk, _ = await tx(session, company, user)
    async with replica(session):
      await session.execute(
        text(TVL_SQL.replace(":amount", "1596")),
        {"u": user.id, "c": company, "t": bulk, "je": await posted_entry(session, company, user)},
      )
    assert (await post(client, bulk)).json()["error"]["code"] == "EXPENSE_PAYOUT_MATCH_TX_ALREADY_LINKED"
    assert seams.batch_calls == []

  @behind_pin("files", "src/lib/expenses/expense-claim-actions.ts", "matchExpensePayout refuses an ignored row with BANK_ROW_IGNORED")
  async def test_refuses_an_ignored_row_before_anything_posts(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    t, _ = await tx(session, company, user, is_ignored=True)
    assert (await post(client, t)).json()["error"]["code"] == "BANK_ROW_IGNORED"
    assert seams.batch_calls == []

  async def test_books_the_payout_from_the_bank_row_its_date_its_cash_account_linked_in_the_rpc(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    t, ca = await tx(session, company, user)
    seams.settlement_account = "1920"
    res = await post(client, t)
    assert res.status_code == 200
    body = res.json()
    assert (body["success"], body["journal_entry_id"], body["batch_id"], body["category"]) == (True, "je-1", "batch-1", "expense_other")
    assert seams.resolve_calls == [(str(company), str(ca))]
    assert seams.batch_calls == [
      (str(company), str(user.id), {"claim_ids": [CLAIM_A, CLAIM_B], "payout_date": "2026-09-10", "cash_account": "1920", "transaction_id": str(t)})
    ]

  async def test_maps_an_amount_mismatch_onto_the_structured_envelope(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    t, _ = await tx(session, company, user)
    seams.batch_answer = {"ok": False, "code": "TX_AMOUNT_MISMATCH"}
    res = await post(client, t)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "EXPENSE_PAYOUT_MATCH_AMOUNT"

  async def test_maps_service_refusals_onto_their_user_facing_message_and_status(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    t, _ = await tx(session, company, user)
    seams.batch_answer = {"ok": False, "code": "ALREADY_PAID"}
    res = await post(client, t)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "EXPENSE_PAYOUT_ALREADY_PAID"
    assert "redan utbetalt" in res.json()["error"]["message"]
