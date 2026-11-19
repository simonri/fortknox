"""Port of src/app/api/transactions/batch-match-invoices/__tests__/route.test.ts (5): POST
/transactions/batch-match-invoices.

The TS mocked getBestInvoiceMatch and loadOpenRotRutPayoutRequests (lib/invoices); they are replaced the same way
here. The fetched income rows are inserted rows, the recorded match the row's potential_invoice_id.
"""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.invoices import service as invoices
from api.models.user import User
from api.tests.banking.conftest import fetch_row, insert_transaction, replica, set_role
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture
def matcher(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
  state: dict[str, Any] = {"answer": None, "calls": []}

  async def get_best_invoice_match(session: Any, company_id: Any, transaction: Any, min_confidence: float = 0.80) -> Any:
    state["calls"].append((company_id, transaction, min_confidence))
    return state["answer"]

  async def load_open_rot_rut_payout_requests(session: Any, company_id: Any) -> list[Any]:
    return []

  monkeypatch.setattr(invoices, "get_best_invoice_match", get_best_invoice_match)
  monkeypatch.setattr(invoices, "load_open_rot_rut_payout_requests", load_open_rot_rut_payout_requests)
  return state


async def invoice(session: AsyncSession, company: UUID, user: User) -> UUID:
  """An invoice the suggestion pointer can name (its other columns do not matter here)."""
  async with replica(session):
    return (
      await session.execute(
        text("""
          INSERT INTO invoices (user_id, company_id, invoice_number, invoice_date, due_date, total)
          VALUES (:u, :c, '1', '2026-03-01', '2026-03-31', 12500) RETURNING id
        """),
        {"u": user.id, "c": company},
      )
    ).scalar_one()


def run(client: httpx.AsyncClient) -> Any:
  return client.post("/transactions/batch-match-invoices")


class TestBatchMatchInvoices:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    res = await anonymous(app, "POST", "/transactions/batch-match-invoices")
    assert res.status_code == 401
    assert res.json() == {"error": "Unauthorized"}

  async def test_returns_403_when_the_caller_is_a_viewer(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, matcher: dict[str, Any]
  ) -> None:
    await set_role(session, company, user.id, "viewer")
    assert (await run(client)).status_code == 403
    assert matcher["calls"] == []

  async def test_calls_the_invoice_matcher_with_company_id_and_records_the_match(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, matcher: dict[str, Any]
  ) -> None:
    t = await insert_transaction(session, company, user.id, amount=12500)
    inv = await invoice(session, company, user)
    matcher["answer"] = {"invoice": {"id": str(inv)}, "confidence": 0.9}
    res = await run(client)
    assert res.status_code == 200
    assert res.json() == {"processed": 1, "matched": 1}
    # The matcher's 2nd arg is the company id: the bug passed user.id, which matches no invoices.company_id.
    company_arg, row, threshold = matcher["calls"][0]
    assert (company_arg, row["id"], threshold) == (str(company), str(t), 0.5)
    assert company_arg != str(user.id)
    assert (await fetch_row(session, "transactions", t))["potential_invoice_id"] == inv

  async def test_returns_matched_0_when_no_invoice_meets_the_confidence_threshold(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, matcher: dict[str, Any]
  ) -> None:
    await insert_transaction(session, company, user.id, amount=12500)
    res = await run(client)
    assert res.status_code == 200
    assert res.json() == {"processed": 1, "matched": 0}

  async def test_returns_500_when_the_transaction_fetch_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, matcher: dict[str, Any]
  ) -> None:
    # The TS queued `{ error: { message: 'boom' } }` for the fetch; here the fetch itself fails.
    await session.execute(text("ALTER TABLE transactions RENAME COLUMN potential_invoice_id TO potential_invoice_id_gone"))
    res = await run(client)
    assert res.status_code == 500
    assert res.json()["error"] == "Failed to fetch transactions"
