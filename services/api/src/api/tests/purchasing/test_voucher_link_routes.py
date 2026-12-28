"""Ports of src/app/api/supplier-invoices/[id]/voucher-candidates/__tests__/route.test.ts (6) and
[id]/link-to-voucher/__tests__/route.test.ts (7).

The TS mocked invoicing's findMatchingVouchersForSupplierInvoice, resolveSupplierSettlementSide and
linkSupplierInvoiceToVoucher; they are invoicing's (owner stubs until invoicing lands) and stay mocked here the same
way. The queued invoice rows are real rows."""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.invoices import service as invoices
from api.invoices.voucher_label import VoucherNumber
from api.models.user import User
from api.tests.banking.match_fakes import insert_supplier_invoice
from api.tests.ledger.conftest import anonymous
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

BANK_CREDIT = {"side": "bank_credit", "accountPrefix": "19", "entrySide": "credit"}
VALID_JE_UUID = "550e8400-e29b-41d4-a716-446655440001"


class Mocks:
  def __init__(self) -> None:
    self.find_calls: list[Any] = []
    self.find_answer: list[Any] = []
    self.side_calls: list[Any] = []
    self.link_calls: list[Any] = []
    self.link_answer: Any = None


@pytest.fixture
def mocks(monkeypatch: pytest.MonkeyPatch) -> Mocks:
  m = Mocks()

  async def find(session: Any, company_id: Any, invoice: Any, options: Any = None) -> Any:
    m.find_calls.append((company_id, invoice, options))
    return m.find_answer

  async def side(session: Any, company_id: Any, invoice_id: str) -> Any:
    m.side_calls.append((company_id, invoice_id))
    return BANK_CREDIT

  async def link(session: Any, user_id: Any, company_id: Any, params: Any) -> Any:
    m.link_calls.append((user_id, company_id, params))
    return m.link_answer

  monkeypatch.setattr(invoices, "find_matching_vouchers_for_supplier_invoice", find)
  monkeypatch.setattr(invoices, "resolve_supplier_settlement_side", side)
  monkeypatch.setattr(invoices, "link_supplier_invoice_to_voucher", link)
  return m


# ── GET /supplier-invoices/{id}/voucher-candidates ─────────────────────────────────────────────────────────────────


async def test_candidates_returns_401_without_a_session(app: FastAPI, mocks: Mocks) -> None:
  assert (await anonymous(app, "GET", f"/supplier-invoices/{uuid4()}/voucher-candidates")).status_code == 401
  assert mocks.find_calls == []


async def test_candidates_returns_404_when_the_invoice_is_not_in_the_company(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mocks: Mocks
) -> None:
  other = await make_company(session, user, name="Other AB", active=False)
  foreign = await insert_supplier_invoice(session, other, user.id)
  res = await client.get(f"/supplier-invoices/{foreign}/voucher-candidates")
  assert res.status_code == 404
  assert res.json()["error"]["code"] == "LINK_SI_VOUCHER_INVOICE_NOT_FOUND"
  assert mocks.find_calls == []


async def test_candidates_returns_the_candidates_with_the_side_that_was_searched_resolved_once(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mocks: Mocks
) -> None:
  invoice_id = await insert_supplier_invoice(session, company, user.id, status="registered")
  mocks.find_answer = [{"journal_entry_id": "je-1", "settlement_side": "bank_credit"}]
  res = await client.get(f"/supplier-invoices/{invoice_id}/voucher-candidates")
  assert res.status_code == 200
  data = res.json()["data"]
  assert data["settlement_side"] == "bank_credit"
  assert len(data["candidates"]) == 1
  assert mocks.side_calls == [(company, str(invoice_id))]
  # The matcher gets the resolved side instead of looking it up again, is asked for vouchers that pay several debts too
  # (a person picks here), and gets only the projected invoice fields.
  assert mocks.find_calls[0][2] == {"settlementSide": BANK_CREDIT, "includeShared": True}
  assert mocks.find_calls[0][1]["supplier"]["name"] == "Leverantor AB"
  assert "bankgiro" not in mocks.find_calls[0][1]


async def test_candidates_looks_up_a_verifikat_named_by_its_number(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mocks: Mocks
) -> None:
  invoice_id = await insert_supplier_invoice(session, company, user.id, status="registered")
  res = await client.get(f"/supplier-invoices/{invoice_id}/voucher-candidates?voucher=B-12")
  assert res.status_code == 200
  assert mocks.find_calls[0][2] == {"settlementSide": BANK_CREDIT, "includeShared": True, "voucher": VoucherNumber(series="B", number=12)}


async def test_candidates_answers_a_search_text_that_names_no_voucher_number_without_searching(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mocks: Mocks
) -> None:
  invoice_id = await insert_supplier_invoice(session, company, user.id, status="registered")
  res = await client.get(f"/supplier-invoices/{invoice_id}/voucher-candidates?voucher=hyra")
  assert res.status_code == 200
  assert res.json()["data"] == {"candidates": [], "settlement_side": "bank_credit"}
  assert mocks.find_calls == []


async def test_candidates_refuses_a_search_text_over_forty_characters(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mocks: Mocks
) -> None:
  invoice_id = await insert_supplier_invoice(session, company, user.id, status="registered")
  assert (await client.get(f"/supplier-invoices/{invoice_id}/voucher-candidates?voucher={'A' * 41}")).status_code == 400


async def test_candidates_answers_a_settled_invoice_with_no_candidates_and_never_runs_the_matcher(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mocks: Mocks
) -> None:
  invoice_id = await insert_supplier_invoice(session, company, user.id, status="paid", remaining_amount=0, paid_amount=1000)
  res = await client.get(f"/supplier-invoices/{invoice_id}/voucher-candidates")
  assert res.status_code == 200
  assert res.json()["data"] == {"candidates": [], "invoice_status": "paid", "settlement_side": "bank_credit"}
  assert mocks.find_calls == []


# ── POST /supplier-invoices/{id}/link-to-voucher ───────────────────────────────────────────────────────────────────


def linked(**over: Any) -> dict[str, Any]:
  result = {
    "paymentId": "sip-1",
    "invoiceStatus": "paid",
    "paidAmount": 1000,
    "remainingAmount": 0,
    "paymentAmount": 1000,
    "journalEntryId": VALID_JE_UUID,
    "reconciledTransactionId": None,
    **over,
  }
  return {"ok": True, "result": result}


async def test_link_returns_400_when_journal_entry_id_is_missing(client: httpx.AsyncClient, company: UUID, mocks: Mocks) -> None:
  assert (await client.post(f"/supplier-invoices/{uuid4()}/link-to-voucher", json={})).status_code == 400
  assert mocks.link_calls == []


async def test_link_returns_200_with_the_linked_payment_payload_on_success(client: httpx.AsyncClient, company: UUID, user: User, mocks: Mocks) -> None:
  invoice_id = str(uuid4())
  mocks.link_answer = {
    "ok": True,
    "result": {
      "paymentId": "sip-1",
      "invoiceStatus": "paid",
      "paidAmount": 1000,
      "remainingAmount": 0,
      "paymentAmount": 1000,
      "journalEntryId": VALID_JE_UUID,
    },
  }
  res = await client.post(f"/supplier-invoices/{invoice_id}/link-to-voucher", json={"journal_entry_id": VALID_JE_UUID})
  assert res.status_code == 200
  data = res.json()["data"]
  assert (data["invoice_status"], data["paid_amount"], data["remaining_amount"], data["payment_id"], data["journal_entry_id"]) == (
    "paid",
    1000,
    0,
    "sip-1",
    VALID_JE_UUID,
  )
  assert mocks.link_calls == [(user.id, company, {"supplierInvoiceId": invoice_id, "journalEntryId": VALID_JE_UUID, "notes": None, "amount": None})]


async def test_link_passes_a_stated_share_to_the_link_and_answers_with_what_the_voucher_has_left(
  client: httpx.AsyncClient, company: UUID, mocks: Mocks
) -> None:
  mocks.link_answer = linked(paidAmount=1250, paymentAmount=1250, voucherRemaining=4000)
  res = await client.post(f"/supplier-invoices/{uuid4()}/link-to-voucher", json={"journal_entry_id": VALID_JE_UUID, "amount": 1250})
  assert res.status_code == 200
  assert mocks.link_calls[0][2]["amount"] == 1250
  assert res.json()["data"]["payment_amount"] == 1250
  assert res.json()["data"]["voucher_remaining"] == 4000


async def test_link_without_a_share_the_link_is_called_without_one(client: httpx.AsyncClient, company: UUID, mocks: Mocks) -> None:
  mocks.link_answer = linked(voucherRemaining=0)
  await client.post(f"/supplier-invoices/{uuid4()}/link-to-voucher", json={"journal_entry_id": VALID_JE_UUID})
  assert mocks.link_calls[0][2]["amount"] is None


@pytest.mark.parametrize("amount", [0, -1250, "1250"])
async def test_link_returns_400_for_a_share_that_is_no_positive_number_and_never_calls_the_link(
  client: httpx.AsyncClient, company: UUID, mocks: Mocks, amount: Any
) -> None:
  res = await client.post(f"/supplier-invoices/{uuid4()}/link-to-voucher", json={"journal_entry_id": VALID_JE_UUID, "amount": amount})
  assert res.status_code == 400
  assert mocks.link_calls == []


async def test_link_maps_the_refusal_of_a_share_larger_than_the_voucher_has_left(client: httpx.AsyncClient, company: UUID, mocks: Mocks) -> None:
  mocks.link_answer = {
    "ok": False,
    "code": "LINK_SI_VOUCHER_AMOUNT_EXCEEDS_VOUCHER",
    "details": {"amount": 1250, "available": 750, "ap_debit": 5250, "already_linked": 4500},
  }
  res = await client.post(f"/supplier-invoices/{uuid4()}/link-to-voucher", json={"journal_entry_id": VALID_JE_UUID, "amount": 1250})
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "LINK_SI_VOUCHER_AMOUNT_EXCEEDS_VOUCHER"
  # User-facing errors are Swedish.
  assert "verifikationen har kvar" in res.json()["error"]["message"]


async def test_link_maps_a_structured_failure_code_to_the_correct_http_status(client: httpx.AsyncClient, company: UUID, mocks: Mocks) -> None:
  mocks.link_answer = {"ok": False, "code": "LINK_SI_VOUCHER_NO_AP_DEBIT", "details": {"source_type": "opening_balance"}}
  res = await client.post(f"/supplier-invoices/{uuid4()}/link-to-voucher", json={"journal_entry_id": VALID_JE_UUID})
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "LINK_SI_VOUCHER_NO_AP_DEBIT"
