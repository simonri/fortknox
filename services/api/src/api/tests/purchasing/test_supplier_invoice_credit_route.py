"""Port of src/app/api/supplier-invoices/[id]/credit/__tests__/route.test.ts (10): POST /supplier-invoices/{id}/credit
("Kreditera", #2980).

The original, its items, settings, the inbox item and the document are rows; the TS mocked
createSupplierCreditNoteEntry and cancelSchedulesForSource, so `credit_seams` stands in for them (the credit verifikat is a
real posted entry, so the link holds) and records the calls.
"""

from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.agent import service as agent
from api.bookkeeping import accruals_service
from api.bookkeeping import supplier_invoice_entries as entries
from api.bookkeeping.accruals_service import CancelSchedulesResult
from api.events.bus import event_bus
from api.models.user import User
from api.supplier_invoices import service as purchasing
from api.tests.banking.categorize_fakes import posted_entry, set_settings
from api.tests.banking.conftest import insert_document
from api.tests.ledger.conftest import anonymous
from api.tests.purchasing.si_fakes import insert_si, put, rows
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

INBOX_ITEM_ID = "44444444-4444-4444-8444-444444444444"


@dataclass
class CreditSeams:
  entry_calls: list[tuple[Any, ...]] = field(default_factory=list)
  entry_ids: list[str] = field(default_factory=list)
  cancel_calls: list[tuple[Any, ...]] = field(default_factory=list)


@pytest.fixture
def credit_seams(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, company: UUID, user: User) -> CreditSeams:
  c = CreditSeams()

  async def credit_entry(*args: Any) -> Any:
    c.entry_calls.append(args)
    entry_id = str(await posted_entry(session, company, user))
    c.entry_ids.append(entry_id)
    return {"id": entry_id}

  async def cancel(*args: Any, **kwargs: Any) -> CancelSchedulesResult:
    c.cancel_calls.append((args, kwargs))
    return CancelSchedulesResult(cancelled_schedules=0, reversed_entries=0, failed_reversals=0)

  async def emit(evt: Any, *args: Any, **kwargs: Any) -> None:
    pass

  monkeypatch.setattr(entries, "create_supplier_credit_note_entry", credit_entry)
  monkeypatch.setattr(accruals_service, "cancel_schedules_for_source", cancel)
  monkeypatch.setattr(event_bus, "emit", emit)
  return c


async def original(session: AsyncSession, company: UUID, user: User, *, method: str = "accrual", **overrides: Any) -> str:
  """The registered original (1 000 + 250 moms, dated 2026-09-01) with its legacy percent-shaped item, and the
  company's settings."""
  await set_settings(session, company, accounting_method=method)
  values: dict[str, Any] = {
    "status": "registered",
    "invoice_date": "2026-09-01",
    "due_date": "2026-10-01",
    "subtotal": 1000,
    "vat_amount": 250,
    "total": 1250,
    "remaining_amount": 1250,
    **overrides,
  }
  invoice = await insert_si(session, company, user.id, **values)
  # A legacy percent-shaped rate, from before supplier_invoice_items_vat_rate_fraction (NOT VALID, so old rows keep
  # it): the constraint is lifted for this insert only.
  await session.execute(text("ALTER TABLE supplier_invoice_items DROP CONSTRAINT supplier_invoice_items_vat_rate_fraction"))
  await put(
    session,
    "supplier_invoice_items",
    {
      "supplier_invoice_id": invoice,
      "sort_order": 0,
      "description": "Kontorsmaterial",
      "quantity": 1,
      "unit": "st",
      "unit_price": 1000,
      "line_total": 1000,
      "account_number": "5410",
      "vat_rate": 25,
      "vat_amount": 250,
    },
  )
  await session.execute(
    text("ALTER TABLE supplier_invoice_items ADD CONSTRAINT supplier_invoice_items_vat_rate_fraction CHECK (vat_rate >= 0 AND vat_rate <= 1) NOT VALID")
  )
  return invoice


def url(invoice_id: str) -> str:
  return f"/supplier-invoices/{invoice_id}/credit"


async def credit_notes(session: AsyncSession, original_id: str) -> list[dict[str, Any]]:
  return await rows(session, "SELECT * FROM supplier_invoices WHERE credited_invoice_id = :id", id=original_id)


async def test_returns_401_when_not_authenticated(app: FastAPI) -> None:
  assert (await anonymous(app, "POST", url(str(uuid4())))).status_code == 401


async def test_returns_400_for_a_malformed_body_without_touching_the_invoice(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, credit_seams: CreditSeams
) -> None:
  invoice = await original(session, company, user)
  assert (await client.post(url(invoice), content="{not json", headers={"Content-Type": "application/json"})).status_code == 400
  assert (await client.post(url(invoice), json={"amount": 100})).status_code == 400
  assert (await client.post(url(invoice), json={"credit_date": "18/9"})).status_code == 400
  assert await credit_notes(session, invoice) == []


async def test_returns_404_when_the_supplier_invoice_does_not_exist(client: httpx.AsyncClient, company: UUID) -> None:
  assert (await client.post(url(str(uuid4())))).status_code == 404


async def test_returns_409_when_the_supplier_invoice_is_already_credited(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, credit_seams: CreditSeams
) -> None:
  invoice = await original(session, company, user, status="credited")
  assert (await client.post(url(invoice))).status_code == 409


async def test_normalizes_copied_item_storage_but_keeps_original_items_for_reversal(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, credit_seams: CreditSeams
) -> None:
  invoice = await original(session, company, user)
  res = await client.post(url(invoice))
  assert res.status_code == 200
  body = res.json()
  [credit] = await credit_notes(session, invoice)
  assert body["data"]["id"] == str(credit["id"])
  assert body["journal_entry_id"] == credit_seams.entry_ids[0]
  # The credit note rests at 'credited' from birth.
  assert credit["status"] == "credited"
  assert credit["is_credit_note"] is True
  assert credit["remaining_amount"] == 0
  assert credit["supplier_invoice_number"] == "KREDIT-LF-001"
  copied = await rows(session, "SELECT vat_rate FROM supplier_invoice_items WHERE supplier_invoice_id = :id", id=credit["id"])
  assert copied[0]["vat_rate"] == 0.25
  _, company_arg, user_arg, credit_arg, items_arg, supplier_type, supplier_name, payable_sek, posting = credit_seams.entry_calls[0]
  assert (company_arg, str(user_arg)) == (str(company), str(user.id))
  assert credit_arg["id"] == str(credit["id"])
  assert [i["vat_rate"] for i in items_arg] == [25]
  assert (supplier_type, supplier_name) == ("swedish_business", "Leverantör AB")
  # The original's payable, which the reversal must match, and what the door saw.
  assert payable_sek == 1250
  assert posting()["link_basis"]["link_basis"] == "user_created"


async def test_credits_from_an_inbox_credit_note_its_date_number_and_document(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, credit_seams: CreditSeams, monkeypatch: pytest.MonkeyPatch
) -> None:
  superseded: list[tuple[str, str, str]] = []

  async def reject_superseded(_session: Any, company_id: Any, inbox_item_id: Any, supplier_invoice_id: str) -> int:
    superseded.append((str(company_id), str(inbox_item_id), supplier_invoice_id))
    return 0

  monkeypatch.setattr(agent, "reject_superseded_inbox_conversions", reject_superseded)
  invoice = await original(session, company, user)
  document_id = await insert_document(session, company, user.id)
  await put(
    session,
    "invoice_inbox_items",
    {
      "id": INBOX_ITEM_ID,
      "user_id": user.id,
      "company_id": company,
      "status": "received",
      "source": "upload",
      "document_id": str(document_id),
      "extracted_data": {
        "documentKind": "credit_note",
        "invoice": {"invoiceNumber": "KF-9", "invoiceDate": "2026-09-15", "currency": "SEK", "creditedInvoiceNumber": "LF-001"},
        "totals": {"subtotal": -1000, "vatAmount": -250, "total": -1250},
      },
    },
  )
  res = await client.post(url(invoice), json={"inbox_item_id": INBOX_ITEM_ID})
  assert res.status_code == 200
  [credit] = await credit_notes(session, invoice)
  assert credit["supplier_invoice_number"] == "KF-9"
  assert str(credit["invoice_date"]) == "2026-09-15"
  assert str(credit["document_id"]) == str(document_id)
  item = await rows(session, "SELECT created_supplier_invoice_id FROM invoice_inbox_items WHERE id = :id", id=INBOX_ITEM_ID)
  assert item[0]["created_supplier_invoice_id"] == credit["id"]
  # The item's staged conversions must stop looking approvable.
  assert superseded == [(str(company), INBOX_ITEM_ID, str(credit["id"]))]


async def test_refuses_a_partial_credit_note_with_400_si_credit_partial(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, credit_seams: CreditSeams
) -> None:
  invoice = await original(session, company, user)
  await put(
    session,
    "invoice_inbox_items",
    {
      "id": INBOX_ITEM_ID,
      "user_id": user.id,
      "company_id": company,
      "status": "received",
      "source": "upload",
      "extracted_data": {"documentKind": "credit_note", "invoice": {"currency": "SEK"}, "totals": {"total": -250}},
    },
  )
  res = await client.post(url(invoice), json={"inbox_item_id": INBOX_ITEM_ID})
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "SI_CREDIT_PARTIAL"
  assert await credit_notes(session, invoice) == []
  assert credit_seams.entry_calls == []


async def test_refuses_an_invoice_without_rows_with_409_before_an_ankomstnummer_is_drawn(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, credit_seams: CreditSeams, monkeypatch: pytest.MonkeyPatch
) -> None:
  """A migrated header: the rows give nothing to reverse against its total."""
  drawn: list[Any] = []

  async def arrival(*args: Any) -> int:
    drawn.append(args)
    return 1

  monkeypatch.setattr(purchasing, "get_next_arrival_number", arrival)
  invoice = await original(session, company, user)
  await session.execute(text("DELETE FROM supplier_invoice_items WHERE supplier_invoice_id = :id"), {"id": invoice})
  res = await client.post(url(invoice))
  assert res.status_code == 409
  error = res.json()["error"]
  assert error["code"] == "SI_CREDIT_ROWS_MISMATCH"
  assert "Ingenting har bokförts" in error["message"]
  assert error["details"] == {"rows_payable_sek": 0, "invoice_payable_sek": 1250}
  assert drawn == []
  assert await credit_notes(session, invoice) == []
  assert credit_seams.entry_calls == []


async def test_skips_the_reversing_entry_under_kontantmetoden_while_the_original_is_unpaid(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, credit_seams: CreditSeams
) -> None:
  invoice = await original(session, company, user, method="cash", paid_amount=0)
  res = await client.post(url(invoice))
  assert res.status_code == 200
  assert credit_seams.entry_calls == []


async def test_reverses_under_kontantmetoden_once_the_payment_already_booked_the_expense(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, credit_seams: CreditSeams
) -> None:
  payment_entry = str(await posted_entry(session, company, user))
  invoice = await original(
    session, company, user, method="cash", status="paid", paid_amount=1250, remaining_amount=0, paid_at="2026-03-12", payment_journal_entry_id=payment_entry
  )
  res = await client.post(url(invoice))
  assert res.status_code == 200
  assert len(credit_seams.entry_calls) == 1
