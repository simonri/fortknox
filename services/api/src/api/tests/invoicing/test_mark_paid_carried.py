"""Port of src/app/api/invoices/[id]/mark-paid/__tests__/carried.test.ts (8): GET /invoices/{id}/mark-paid, what a payment
of the invoice clears on 1510, for the rows PaymentBookingDialog proposes.

The TS mocked bookInvoice and queued document_carried_sek's answer. Here the Bokför step runs for real (spied), its dry
run answering the TS's sale entry when it accepts the invoice: a sale that books the öresavrundning, which Bokför itself
does not produce from these rows. The ledger read runs against such a verifikat."""

from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.invoices import sale_first
from api.invoices.book_service import book_invoice
from api.models.user import User
from api.tests.invoicing.deferred_invoices import book_rounded_sale, deferring_company, entry_count, ore_invoice
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


ORE_SALE_LINES = [
  {"account_number": "1510", "debit_amount": 1000, "credit_amount": 0, "line_description": None},
  {"account_number": "3001", "debit_amount": 0, "credit_amount": 799.8, "line_description": None},
  {"account_number": "2611", "debit_amount": 0, "credit_amount": 199.95, "line_description": None},
  {"account_number": "3740", "debit_amount": 0, "credit_amount": 0.25, "line_description": "Öresavrundning"},
]


@pytest.fixture
def bokfor(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
  """The dry_run flag of every Bokför call."""
  calls: list[bool] = []

  async def spy(session: AsyncSession, **kwargs: Any) -> Any:
    calls.append(kwargs["dry_run"])
    outcome = await book_invoice(session, **kwargs)
    if outcome.ok and outcome.dry_run:
      outcome.preview["journal_entry"] = {**outcome.preview["journal_entry"], "lines": ORE_SALE_LINES}
    return outcome

  monkeypatch.setattr(sale_first, "book_invoice", spy)
  return calls


async def carried(client: httpx.AsyncClient, invoice_id: Any) -> Any:
  res = await client.get(f"/invoices/{invoice_id}/mark-paid")
  assert res.status_code == 200, res.text
  assert list(res.json()["data"]) == ["carried_sek"]
  return res.json()["data"]["carried_sek"]


async def test_returns_401_without_a_session(app: FastAPI, bokfor: list[bool]) -> None:
  assert (await anonymous(app, "GET", f"/invoices/{uuid4()}/mark-paid")).status_code == 401
  assert bokfor == []


async def test_returns_404_when_the_invoice_is_not_in_the_company(client: httpx.AsyncClient, company: UUID, bokfor: list[bool]) -> None:
  res = await client.get(f"/invoices/{uuid4()}/mark-paid")
  assert res.status_code == 404
  assert res.json()["error"]["code"] == "INVOICE_PAID_NOT_FOUND"
  assert bokfor == []


async def test_answers_what_the_sale_booked_first_leaves_on_1510_not_the_reskontra_and_writes_nothing(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch, bokfor: list[bool]
) -> None:
  await deferring_company(session, monkeypatch, company, user)
  inv = await ore_invoice(session, company, user)
  assert await carried(client, inv) == 1000
  # Only the Bokför step's dry run: nothing is booked.
  assert bokfor == [True]
  assert await entry_count(session, company) == 0


async def test_answers_what_the_ledger_carries_for_an_invoice_booked_at_issue(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch, bokfor: list[bool]
) -> None:
  await deferring_company(session, monkeypatch, company, user)
  inv = await ore_invoice(session, company, user)
  await book_rounded_sale(session, company, user, inv)
  assert await carried(client, inv) == 1000
  assert bokfor == []


async def test_answers_the_ledger_not_the_sale_plan_for_a_foreign_invoice_booked_first(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch, bokfor: list[bool]
) -> None:
  await deferring_company(session, monkeypatch, company, user)
  inv = await ore_invoice(session, company, user, currency="EUR", exchange_rate=Decimal(11), total=Decimal(100), remaining_amount=Decimal(100))
  assert await carried(client, inv) is None
  assert bokfor == []


async def test_asks_the_ledger_when_a_concurrent_bokfor_booked_the_sale_since_the_row_was_read(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  await deferring_company(session, monkeypatch, company, user)
  inv = await ore_invoice(session, company, user)

  async def booked_in_between(s: AsyncSession, **kwargs: Any) -> Any:
    await book_rounded_sale(s, company, user, inv)
    outcome = await book_invoice(s, **kwargs)
    assert outcome.code == "INVOICE_BOOK_ALREADY_BOOKED"
    return outcome

  monkeypatch.setattr(sale_first, "book_invoice", booked_in_between)
  assert await carried(client, inv) == 1000


async def test_answers_null_when_the_bokfor_step_would_refuse_the_sale(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch, bokfor: list[bool]
) -> None:
  # A part-paid invoice cannot be booked by Bokför; the payment itself is refused with its code.
  await deferring_company(session, monkeypatch, company, user)
  inv = await ore_invoice(session, company, user, status="partially_paid", paid_amount=Decimal(100), remaining_amount=Decimal("899.75"))
  assert await carried(client, inv) is None
  assert bokfor == [True]


async def test_answers_null_for_a_company_that_books_invoices_at_issue(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch, bokfor: list[bool]
) -> None:
  await deferring_company(session, monkeypatch, company, user, defer=False)
  inv = await ore_invoice(session, company, user)
  assert await carried(client, inv) is None
  assert bokfor == []
