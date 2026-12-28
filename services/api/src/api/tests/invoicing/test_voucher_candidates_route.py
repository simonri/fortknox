"""Port of src/app/api/invoices/[id]/voucher-candidates/__tests__/route.test.ts (7): GET
/invoices/{id}/voucher-candidates. The matcher is the TS's mock: what it is asked for is what is asserted."""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.invoices import voucher_matching
from api.invoices.voucher_label import VoucherNumber
from api.models.user import User
from api.tests.invoicing.conftest import insert_invoice
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

INVOICE_ID = UUID("550e8400-e29b-41d4-a716-446655440000")
URL = f"/invoices/{INVOICE_ID}/voucher-candidates"


class Matcher:
  def __init__(self) -> None:
    self.asked: list[dict[str, Any]] = []
    self.answer: list[dict[str, Any]] = []

  async def __call__(self, _session: AsyncSession, _company_id: Any, _invoice: Any, **options: Any) -> list[dict[str, Any]]:
    self.asked.append({k: v for k, v in options.items() if v is not None})
    return self.answer


@pytest.fixture(autouse=True)
def find(monkeypatch: pytest.MonkeyPatch) -> Matcher:
  matcher = Matcher()
  monkeypatch.setattr(voucher_matching, "find_matching_vouchers_for_invoice", matcher)
  return matcher


async def test_returns_401_without_a_session(app: FastAPI, company: UUID, find: Matcher) -> None:
  assert (await anonymous(app, "GET", URL)).status_code == 401
  assert find.asked == []


async def test_returns_404_when_the_invoice_is_not_in_the_company(client: httpx.AsyncClient, company: UUID, find: Matcher) -> None:
  res = await client.get(URL)
  assert res.status_code == 404
  assert res.json()["error"]["code"] == "LINK_VOUCHER_INVOICE_NOT_FOUND"
  assert find.asked == []


async def test_returns_400_on_a_search_text_longer_than_any_voucher_number(client: httpx.AsyncClient, company: UUID, find: Matcher) -> None:
  assert (await client.get(URL, params={"voucher": "A" * 41})).status_code == 400
  assert find.asked == []


async def test_asks_the_matcher_for_vouchers_that_settle_several_invoices_too(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, find: Matcher
) -> None:
  """A person picks here (crm#1434)."""
  await insert_invoice(session, company, user.id, id=INVOICE_ID, status="sent", invoice_number="1")
  find.answer = [{"journal_entry_id": "je-1", "ar_credit_amount": 8000, "link_amount": 2000}]
  res = await client.get(URL)
  assert res.status_code == 200
  assert res.json()["data"]["candidates"] == find.answer
  assert find.asked == [{"include_shared": True}]


async def test_looks_up_a_verifikat_named_by_its_number_at_any_date(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, find: Matcher
) -> None:
  await insert_invoice(session, company, user.id, id=INVOICE_ID, status="sent", invoice_number="1")
  assert (await client.get(URL, params={"voucher": "A17"})).status_code == 200
  assert find.asked == [{"include_shared": True, "voucher": VoucherNumber(series="A", number=17)}]


async def test_answers_a_search_text_that_names_no_voucher_number_with_no_candidates_without_searching(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, find: Matcher
) -> None:
  await insert_invoice(session, company, user.id, id=INVOICE_ID, status="sent", invoice_number="1")
  res = await client.get(URL, params={"voucher": "kundförlust"})
  assert (res.status_code, res.json()) == (200, {"data": {"candidates": []}})
  assert find.asked == []


async def test_answers_a_settled_invoice_with_no_candidates_and_never_runs_the_matcher(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, find: Matcher
) -> None:
  await insert_invoice(session, company, user.id, id=INVOICE_ID, status="paid", invoice_number="1")
  res = await client.get(URL)
  assert (res.status_code, res.json()) == (200, {"data": {"candidates": [], "invoice_status": "paid"}})
  assert find.asked == []
