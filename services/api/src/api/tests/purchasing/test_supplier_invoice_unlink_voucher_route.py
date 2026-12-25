"""Port of src/app/api/supplier-invoices/[id]/unlink-voucher/__tests__/route.test.ts (6). The unlink itself is
invoicing.api.27's and mocked, as the TS mocked it."""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.invoices import supplier_voucher_unlink
from api.models.user import User
from api.tests.ledger.conftest import anonymous
from api.tests.purchasing.conftest import set_role
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

INVOICE, PAYMENT, VOUCHER = (str(uuid4()) for _ in range(3))
URL = f"/supplier-invoices/{INVOICE}/unlink-voucher"


class Unlink:
  def __init__(self) -> None:
    self.outcome: dict[str, Any] = {"ok": False, "code": "UNLINK_SI_VOUCHER_DB_ERROR"}
    self.calls: list[Any] = []

  async def __call__(self, _session: Any, user_id: Any, company_id: Any, params: Any) -> dict[str, Any]:
    self.calls.append((user_id, company_id, params))
    return self.outcome


@pytest.fixture
def unlink(monkeypatch: pytest.MonkeyPatch) -> Unlink:
  fake = Unlink()
  monkeypatch.setattr(supplier_voucher_unlink, "unlink_supplier_invoice_from_voucher", fake)
  return fake


async def test_returns_401_when_not_authenticated_and_unlinks_nothing(app: FastAPI, unlink: Unlink) -> None:
  assert (await anonymous(app, "POST", URL, json={"payment_id": PAYMENT})).status_code == 401
  assert unlink.calls == []


async def test_returns_403_for_a_viewer(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, unlink: Unlink) -> None:
  await set_role(session, company, user.id, "viewer")
  assert (await client.post(URL, json={"payment_id": PAYMENT})).status_code == 403
  assert unlink.calls == []


async def test_returns_400_when_payment_id_is_missing_or_not_a_uuid(client: httpx.AsyncClient, company: UUID, unlink: Unlink) -> None:
  for body in ({}, {"payment_id": "not-a-uuid"}):
    assert (await client.post(URL, json=body)).status_code == 400
  assert unlink.calls == []


async def test_returns_404_when_the_payment_row_is_not_on_the_invoice(client: httpx.AsyncClient, company: UUID, unlink: Unlink) -> None:
  unlink.outcome = {"ok": False, "code": "UNLINK_SI_VOUCHER_NOT_FOUND"}
  res = await client.post(URL, json={"payment_id": PAYMENT})
  assert (res.status_code, res.json()["error"]["code"]) == (404, "UNLINK_SI_VOUCHER_NOT_FOUND")


async def test_maps_a_refusal_to_409_with_a_swedish_message_that_names_the_way_out(client: httpx.AsyncClient, company: UUID, unlink: Unlink) -> None:
  unlink.outcome = {"ok": False, "code": "UNLINK_SI_VOUCHER_PAYMENT_VOUCHER", "details": {"source_type": "supplier_invoice_paid"}}
  res = await client.post(URL, json={"payment_id": PAYMENT})
  error = res.json()["error"]
  assert (res.status_code, error["code"], error["details"]) == (409, "UNLINK_SI_VOUCHER_PAYMENT_VOUCHER", {"source_type": "supplier_invoice_paid"})
  assert "Makulera verifikationen" in error["message"]


@pytest.mark.parametrize(
  "code",
  [
    "UNLINK_SI_VOUCHER_NOT_A_LINK",
    "UNLINK_SI_VOUCHER_SETOFF",
    "UNLINK_SI_VOUCHER_SETTLEMENT_EVIDENCE",
    "UNLINK_SI_VOUCHER_FOREIGN_CURRENCY",
    "UNLINK_SI_VOUCHER_INVOICE_NOT_SETTLED",
    "UNLINK_SI_VOUCHER_CUTOFF_ALREADY_POSTED",
  ],
)
async def test_answers_each_refusal_as_a_409_under_its_own_code(client: httpx.AsyncClient, company: UUID, unlink: Unlink, code: str) -> None:
  unlink.outcome = {"ok": False, "code": code}
  res = await client.post(URL, json={"payment_id": PAYMENT})
  assert (res.status_code, res.json()["error"]["code"]) == (409, code)
  assert len(res.json()["error"]["message"]) > 20


async def test_returns_200_with_the_restored_invoice_state(client: httpx.AsyncClient, company: UUID, user: User, unlink: Unlink) -> None:
  unlink.outcome = {
    "ok": True,
    "result": {
      "paymentId": PAYMENT,
      "journalEntryId": VOUCHER,
      "unlinkedAmount": 1250,
      "invoiceStatus": "approved",
      "paidAmount": 0,
      "remainingAmount": 1250,
      "documentOnVoucher": False,
    },
  }
  res = await client.post(URL, json={"payment_id": PAYMENT})
  assert res.status_code == 200
  assert res.json()["data"] == {
    "payment_id": PAYMENT,
    "journal_entry_id": VOUCHER,
    "unlinked_amount": 1250,
    "invoice_status": "approved",
    "paid_amount": 0,
    "remaining_amount": 1250,
    "document_on_voucher": False,
  }
  assert unlink.calls == [(user.id, company, {"supplierInvoiceId": INVOICE, "paymentId": PAYMENT})]
