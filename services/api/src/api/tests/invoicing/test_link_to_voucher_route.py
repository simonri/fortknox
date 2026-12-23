"""Port of src/app/api/invoices/[id]/link-to-voucher/__tests__/route.test.ts (7): POST /invoices/{id}/link-to-voucher,
plus GET /invoices/{id}/voucher-candidates (no TS route test; two cases pin the route's own branches).

The TS mocked linkInvoiceToVoucher; here the shared helper is spied (to assert the route's call) or runs for real
against a posted voucher the test inserts (the link_invoice_to_voucher RPC is ported, api.invoices.voucher_matching).
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.invoices import voucher_matching
from api.invoices.voucher_matching import LinkOutcome
from api.models.user import User
from api.tests.fixtures.pg import Line, Seeded, insert_fiscal_period, insert_posted_journal_entry
from api.tests.invoicing.conftest import insert_invoice, invoice_row
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

INVOICE_ID = UUID("6a8c2e0b-1f9d-4c3e-8a71-2b5d9e4f0c11")
JE = "11111111-1111-4111-8111-111111111111"


def spy_link(monkeypatch: pytest.MonkeyPatch, outcome: Any = None) -> list[tuple[Any, ...]]:
  calls: list[tuple[Any, ...]] = []
  real = voucher_matching.link_invoice_to_voucher

  async def spy(session: AsyncSession, user_id: Any, company_id: Any, **kwargs: Any) -> Any:
    calls.append((user_id, company_id, kwargs))
    if outcome is not None:
      return outcome
    return await real(session, user_id, company_id, **kwargs)

  monkeypatch.setattr(voucher_matching, "link_invoice_to_voucher", spy)
  return calls


async def seeded(session: AsyncSession, company: UUID, user: User) -> Seeded:
  period = (
    await session.execute(text("SELECT id FROM fiscal_periods WHERE company_id = :c AND DATE '2026-05-10' BETWEEN period_start AND period_end"), {"c": company})
  ).scalar_one_or_none()
  return Seeded(user.id, company, period or await insert_fiscal_period(session, user.id, company))


async def payment_voucher(session: AsyncSession, s: Seeded, amount: Decimal, description: str = "Inbetalning") -> UUID:
  """A posted voucher crediting 1510 (the receipt that clears the receivable)."""
  return await insert_posted_journal_entry(
    session,
    s,
    voucher_number=(
      await session.execute(text("SELECT coalesce(max(voucher_number), 0) + 1 FROM journal_entries WHERE company_id = :c"), {"c": s.company_id})
    ).scalar_one(),
    entry_date=date(2026, 5, 10),
    description=description,
    lines=(Line("1930", debit_amount=amount), Line("1510", credit_amount=amount)),
  )


async def test_returns_401_when_not_authenticated(app: FastAPI, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
  calls = spy_link(monkeypatch)
  assert (await anonymous(app, "POST", f"/invoices/{INVOICE_ID}/link-to-voucher", json={"journal_entry_id": JE})).status_code == 401
  assert calls == []


async def test_returns_400_without_a_journal_entry_id(client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
  calls = spy_link(monkeypatch)
  res = await client.post(f"/invoices/{INVOICE_ID}/link-to-voucher", json={})
  assert res.status_code == 400
  assert calls == []


async def test_refuses_a_quote_before_the_rpc(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  # An offert carries no receivable.
  await insert_invoice(session, company, user.id, id=INVOICE_ID, document_type="quote", quote_status="open")
  calls = spy_link(monkeypatch)
  res = await client.post(f"/invoices/{INVOICE_ID}/link-to-voucher", json={"journal_entry_id": JE})
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "MATCH_INVOICE_NOT_INVOICE_TYPE"
  assert calls == []


async def test_links_a_real_invoice_through_the_shared_helper(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  await insert_invoice(session, company, user.id, id=INVOICE_ID, status="sent", invoice_number="F001", remaining_amount=Decimal(12500), paid_amount=0)
  voucher = await payment_voucher(session, await seeded(session, company, user), Decimal(12500))
  calls = spy_link(monkeypatch)

  res = await client.post(f"/invoices/{INVOICE_ID}/link-to-voucher", json={"journal_entry_id": str(voucher)})
  assert res.status_code == 200
  assert calls == [(user.id, company, {"invoice_id": str(INVOICE_ID), "journal_entry_id": str(voucher), "notes": None, "amount": None})]
  data = res.json()["data"]
  assert data["invoice_status"] == "paid"
  assert data["payment_amount"] == 12500
  assert data["remaining_amount"] == 0
  assert data["journal_entry_id"] == str(voucher)
  row = await invoice_row(session, INVOICE_ID)
  assert row["status"] == "paid"
  assert row["paid_amount"] == Decimal(12500)


async def test_a_refusal_without_details_leaves_the_key_out_of_the_body(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  await insert_invoice(session, company, user.id, id=INVOICE_ID, status="sent", invoice_number="F001", remaining_amount=Decimal(12500), paid_amount=0)
  res = await client.post(f"/invoices/{INVOICE_ID}/link-to-voucher", json={"journal_entry_id": JE})
  assert res.json()["error"]["code"] == "LINK_VOUCHER_VOUCHER_NOT_FOUND"
  assert "details" not in res.json()["error"]


# crm#1434: one verifikat that settles several invoices is linked with each invoice's share.
async def test_passes_a_stated_share_to_the_helper_and_answers_with_what_the_verifikat_has_left(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  await insert_invoice(session, company, user.id, id=INVOICE_ID, status="sent", invoice_number="F001")
  result = {
    "paymentId": "pay-1",
    "invoiceStatus": "paid",
    "paidAmount": 1500,
    "remainingAmount": 0,
    "paymentAmount": 1500,
    "journalEntryId": JE,
    "reconciledTransactionId": None,
    "saleJournalEntryId": None,
    "voucherRemaining": 4573,
  }
  calls = spy_link(monkeypatch, LinkOutcome(ok=True, result=result))
  res = await client.post(f"/invoices/{INVOICE_ID}/link-to-voucher", json={"journal_entry_id": JE, "amount": 1500})
  assert res.status_code == 200, res.text
  assert calls == [(user.id, company, {"invoice_id": str(INVOICE_ID), "journal_entry_id": JE, "notes": None, "amount": 1500})]
  data = res.json()["data"]
  assert (data["payment_amount"], data["voucher_remaining"]) == (1500, 4573)
  assert "sale_journal_entry_id" not in data


async def test_returns_400_for_a_share_that_is_not_a_positive_number(client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
  calls = spy_link(monkeypatch, LinkOutcome(ok=False, code="LINK_VOUCHER_DB_ERROR"))
  for amount in (0, -5, "1500"):
    res = await client.post(f"/invoices/{INVOICE_ID}/link-to-voucher", json={"journal_entry_id": JE, "amount": amount})
    assert res.status_code == 400, amount
  assert calls == []


async def test_maps_a_refusal_of_the_share_to_its_registered_status(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  await insert_invoice(session, company, user.id, id=INVOICE_ID, status="sent", invoice_number="F001")
  details = {"amount": 1500, "available": 1000, "ar_credit": 6073, "already_linked": 5073}
  spy_link(monkeypatch, LinkOutcome(ok=False, code="LINK_VOUCHER_AMOUNT_EXCEEDS_VOUCHER", details=details))
  res = await client.post(f"/invoices/{INVOICE_ID}/link-to-voucher", json={"journal_entry_id": JE, "amount": 1500})
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "LINK_VOUCHER_AMOUNT_EXCEEDS_VOUCHER"


async def test_voucher_candidates_returns_no_candidates_for_an_invoice_that_is_not_open(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  await insert_invoice(session, company, user.id, id=INVOICE_ID, status="draft")
  res = await client.get(f"/invoices/{INVOICE_ID}/voucher-candidates")
  assert res.status_code == 200
  assert res.json()["data"] == {"candidates": [], "invoice_status": "draft"}


async def test_voucher_candidates_ranks_the_exact_amount_voucher_with_the_customer_name(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  await insert_invoice(
    session, company, user.id, id=INVOICE_ID, status="sent", invoice_number="F001", remaining_amount=Decimal(12500), paid_amount=0, due_date=date(2026, 5, 12)
  )
  s = await seeded(session, company, user)
  exact = await payment_voucher(session, s, Decimal(12500), "Inbetalning Test AB")
  await payment_voucher(session, s, Decimal(12450), "Inbetalning okänd")
  await payment_voucher(session, s, Decimal(500), "Annan betalning")

  res = await client.get(f"/invoices/{INVOICE_ID}/voucher-candidates")
  assert res.status_code == 200
  candidates = res.json()["data"]["candidates"]
  assert [c["ar_credit_amount"] for c in candidates] == [12500, 12450]
  assert candidates[0]["journal_entry_id"] == str(exact)
  # Exact amount + customer (0.95) plus the date bump, capped below the reference score.
  assert candidates[0]["confidence"] == 0.989
  assert candidates[0]["match_reason"] == "Exakt belopp (12 500,00 SEK) och kundnamn matchar"
  assert candidates[1]["match_reason"] == "Belopp nära (±1%)"
  assert candidates[0]["period_locked"] is False
