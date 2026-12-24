"""Port of src/app/api/supplier-invoices/__tests__/route.test.ts (81): GET and POST /supplier-invoices.

The TS answered each table from a queue and read the writes back from the mock's recorded calls; here the supplier,
settings, documents and inbox items are rows, the registration writes real rows, and the assertions read them back.
The mocked owner functions (registration entry, claims writer, document link, storno, Riksbanken) are `Seams`
(si_fakes). A queued PostgREST error (the list's DB error, the items insert, a non-23505 insert) is a failing
statement the case patches in.
"""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.accounts.ops import DbResult
from api.common.dates import today_iso_stockholm
from api.expenses.claims_service import Failure
from api.models.user import User
from api.supplier_invoices import create as create_service
from api.supplier_invoices import invoice_endpoints
from api.supplier_invoices.rpc_common import RpcRaise
from api.tests.banking.categorize_fakes import posted_entry, set_settings
from api.tests.banking.conftest import replica
from api.tests.banking.test_payments_batch_service import insert_active_batch
from api.tests.ledger.conftest import anonymous
from api.tests.port_manifest import behind_pin
from api.tests.purchasing.si_fakes import (
  DOCUMENT_UUID,
  EMPLOYEE_UUID,
  INBOX_UUID,
  VALID_UUID,
  VALID_UUID_2,
  Seams,
  add_attest_policy,
  insert_payment_order,
  insert_si,
  put,
  rows,
  seams,
  stub_registration,
)
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio
__all__ = ["seams"]

BASE = "/supplier-invoices"
AWAITS_CREATE = behind_pin("files", "src/lib/supplier-invoices/create.ts", "the registration service is at the old pin")


def body(**overrides: Any) -> dict[str, Any]:
  return {
    "supplier_id": VALID_UUID,
    "supplier_invoice_number": "LF-001",
    "invoice_date": "2024-06-01",
    "due_date": "2024-07-01",
    "items": [{"description": "Material", "quantity": 10, "unit_price": 800, "account_number": "4010", "vat_rate": 0.25}],
    **overrides,
  }


async def inserted_invoice(session: AsyncSession, company: UUID) -> dict[str, Any] | None:
  found = await rows(session, "SELECT * FROM supplier_invoices WHERE company_id = :c ORDER BY created_at DESC LIMIT 1", c=company)
  return found[0] if found else None


async def inserted_items(session: AsyncSession, invoice_id: Any) -> list[dict[str, Any]]:
  return await rows(session, "SELECT * FROM supplier_invoice_items WHERE supplier_invoice_id = :i ORDER BY sort_order", i=invoice_id)


def assert_refused(res: httpx.Response, reason: str, says: str) -> None:
  """SI_CREATE_INVALID_INPUT naming the rule that refused it, in its own Swedish sentence."""
  assert res.status_code == 400
  error = res.json()["error"]
  assert (error["code"], error["details"]["reason"]) == ("SI_CREATE_INVALID_INPUT", reason)
  assert says in error["message"]


async def count(session: AsyncSession, company: UUID) -> int:
  return int((await session.execute(text("SELECT count(*) FROM supplier_invoices WHERE company_id = :c"), {"c": company})).scalar_one())


def failing_insert(monkeypatch: pytest.MonkeyPatch, table: str, error: Exception) -> None:
  real = create_service.insert_rows

  async def insert(session: Any, t: str, values: Any, **kwargs: Any) -> DbResult:
    if t == table:
      return DbResult(rows=[], error=error)  # type: ignore[arg-type]
    return await real(session, t, values, **kwargs)

  monkeypatch.setattr(create_service, "insert_rows", insert)


# ── GET /supplier-invoices ────────────────────────────────────────────────────────────────────────────────────────


async def test_get_returns_401_when_not_authenticated(app: FastAPI) -> None:
  res = await anonymous(app, "GET", BASE)
  assert res.status_code == 401


async def test_get_returns_supplier_invoices_list(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  a = await insert_si(session, company, user.id, supplier_invoice_number="A")
  b = await insert_si(session, company, user.id, supplier_invoice_number="B", due_date="2024-08-01")
  res = await client.get(BASE)
  assert res.status_code == 200
  data = res.json()["data"]
  assert [d["id"] for d in data] == [a, b]
  assert data[0]["supplier"]["name"] == "Leverantör AB"
  assert set(data[0]["supplier"]) == {"id", "name"}
  assert [(d["open_payment"], d["waits_for_attest"]) for d in data] == [(None, False), (None, False)]


async def test_get_applies_status_filter(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  registered = await insert_si(session, company, user.id, status="registered")
  await insert_si(session, company, user.id, status="paid", supplier_invoice_number="P")
  res = await client.get(BASE, params={"status": "registered"})
  assert res.status_code == 200
  assert [d["id"] for d in res.json()["data"]] == [registered]


async def listed(client: httpx.AsyncClient, **params: str) -> dict[str, dict[str, Any]]:
  res = await client.get(BASE, params=params)
  assert res.status_code == 200
  return {row["supplier_invoice_number"]: row for row in res.json()["data"]}


async def test_get_marks_each_unsettled_invoice_with_the_payment_instruction_that_already_covers_it(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  """crm#1243"""
  numbers = {"bank": "registered", "file": "approved", "rejected": "approved", "paid": "paid"}
  ids = {number: await insert_si(session, company, user.id, status=status, supplier_invoice_number=number) for number, status in numbers.items()}
  batch = await insert_active_batch(session, company, user.id, ids["file"])
  cancelled = await insert_active_batch(session, company, user.id, ids["rejected"])
  async with replica(session):
    await session.execute(text("UPDATE supplier_payment_batches SET created_at = '2026-10-01T08:00:00Z' WHERE id = :id"), {"id": batch})
    await session.execute(text("UPDATE supplier_payment_batches SET status = 'cancelled' WHERE id = :id"), {"id": cancelled})
  at_the_bank = {"status": "accepted", "provider": "open_payments", "created_at": datetime(2026, 10, 15, 13, 54, 35, tzinfo=UTC)}
  order = await insert_payment_order(session, company, user, ids["bank"], **at_the_bank)

  asked: list[list[str]] = []
  real = invoice_endpoints.load_open_payment_instructions

  async def load(session: AsyncSession, company_id: Any, invoice_ids: Any) -> Any:
    asked.append(list(invoice_ids))
    return await real(session, company_id, invoice_ids)

  monkeypatch.setattr(invoice_endpoints, "load_open_payment_instructions", load)
  found = await listed(client, status="all")
  order_row = {"id": order, "status": "accepted", "created_at": "2026-10-15T13:54:35+00:00", "provider_status": None, "provider_error_code": None}
  assert found["bank"]["open_payment"] == {"batch": None, "payment_order": order_row}
  assert found["file"]["open_payment"] == {"batch": {"id": batch, "created_at": "2026-10-01T08:00:00+00:00"}, "payment_order": None}
  assert found["rejected"]["open_payment"] is None
  assert found["paid"]["open_payment"] is None
  # Only the unsettled invoices are asked about.
  assert [set(i) for i in asked] == [{ids["bank"], ids["file"], ids["rejected"]}]


async def test_get_returns_500_when_the_payment_instructions_cannot_be_read(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  await insert_si(session, company, user.id, status="approved")
  await session.execute(text("ALTER TABLE payment_orders RENAME COLUMN provider_status TO provider_status_hidden"))
  res = await client.get(BASE)
  assert res.status_code == 500
  assert res.json()["error"]["code"] == "INTERNAL_ERROR"


ATTESTED = {"approved_at": datetime(2026, 10, 20, 9, tzinfo=UTC)}
UPCOMING = {"due_date": date(2099, 1, 1)}


async def test_get_status_approved_lists_every_attested_unpaid_invoice_the_overdue_ones_included(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  """#207: attested is the attest mark, not the stored status."""
  for number, status, extra in (
    ("approved", "approved", ATTESTED),
    ("unmarked", "approved", {}),
    ("overdue", "overdue", ATTESTED),
    ("unattested", "registered", {}),
    ("aged", "overdue", {}),
    ("part", "partially_paid", ATTESTED),
    ("paid", "paid", ATTESTED),
  ):
    await insert_si(session, company, user.id, status=status, supplier_invoice_number=number, **extra)
  assert set(await listed(client, status="approved")) == {"approved", "unmarked", "overdue"}


async def test_get_status_overdue_is_computed_from_the_due_date_and_what_is_left_so_a_part_paid_invoice_is_listed(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  today = date.fromisoformat(today_iso_stockholm())
  for number, status, extra in (
    ("part", "partially_paid", {"remaining_amount": Decimal(6000)}),
    ("before-the-flip", "registered", {}),
    ("flipped", "overdue", {}),
    ("yesterday", "approved", {"due_date": today - timedelta(days=1)}),
    ("today", "approved", {"due_date": today}),
    ("moved", "overdue", UPCOMING),
    ("nothing-left", "partially_paid", {"remaining_amount": Decimal("0.00")}),
    ("disputed", "disputed", {}),
    ("paid", "paid", {}),
  ):
    await insert_si(session, company, user.id, status=status, supplier_invoice_number=number, **extra)
  assert set(await listed(client, status="overdue")) == {"part", "before-the-flip", "flipped", "yesterday"}


async def test_get_every_other_status_filter_reads_the_stored_status(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  stored = ("registered", "paid", "partially_paid", "disputed", "credited", "reversed")
  for status in stored:
    await insert_si(session, company, user.id, status=status, supplier_invoice_number=status, **ATTESTED)
  for status in stored:
    assert set(await listed(client, status=status)) == {status}


async def test_get_reads_the_statuses_a_payment_may_be_made_in_for_to_pay_one_the_supplier_debits_itself_left_out(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  for status in ("registered", "approved", "partially_paid", "overdue", "paid", "disputed", "credited", "reversed"):
    await insert_si(session, company, user.id, status=status, supplier_invoice_number=status)
  await insert_si(session, company, user.id, status="approved", supplier_invoice_number="debited", auto_debit=True)
  assert set(await listed(client, status="to_pay")) == {"registered", "approved", "partially_paid", "overdue"}


async def test_get_reads_only_what_is_not_settled_for_unsettled(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  for status in ("registered", "disputed", "paid", "credited", "reversed"):
    await insert_si(session, company, user.id, status=status, supplier_invoice_number=status)
  assert set(await listed(client, status="unsettled")) == {"registered", "disputed"}


async def test_get_lists_for_to_pay_exactly_what_waits_to_be_paid(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  """to_pay is the Att betala tab, row for row: an unattested invoice is to pay unless the attest policy holds it; what
  the bank has, a credit note and one with nothing left are not."""
  await set_settings(session, company, accounting_method="accrual")
  await add_attest_policy(session, company, [user], threshold_amount=Decimal(10000))
  await insert_si(session, company, user.id, supplier_invoice_number="unattested", total=Decimal(9000))
  await insert_si(session, company, user.id, supplier_invoice_number="held", total=Decimal(12500))
  bank = await insert_si(session, company, user.id, supplier_invoice_number="bank", status="approved", **ATTESTED)
  await insert_payment_order(session, company, user, bank, status="accepted", provider="open_payments")
  await insert_si(session, company, user.id, supplier_invoice_number="ticked", status="approved", bank_entered_at=datetime.now(UTC), **ATTESTED, **UPCOMING)
  await insert_si(session, company, user.id, supplier_invoice_number="credit", status="credited", is_credit_note=True, **ATTESTED)
  await insert_si(session, company, user.id, supplier_invoice_number="nothing-left", status="partially_paid", remaining_amount=Decimal(0), **ATTESTED)
  assert set(await listed(client, status="to_pay")) == {"unattested"}

  # An unreadable policy must not fail the whole list: nothing reads as held.
  await session.execute(text("ALTER TABLE company_attest_policies RENAME TO company_attest_policies_hidden"))
  assert set(await listed(client, status="to_pay")) == {"unattested", "held"}


async def test_get_says_on_each_unsettled_invoice_whether_the_attest_policy_holds_it(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  await set_settings(session, company, accounting_method="accrual")
  await add_attest_policy(session, company, [user], threshold_amount=Decimal(10000))
  await insert_si(session, company, user.id, supplier_invoice_number="held", total=Decimal(12500))
  await insert_si(session, company, user.id, supplier_invoice_number="free", total=Decimal(9000))
  await insert_si(session, company, user.id, supplier_invoice_number="settled", status="paid", total=Decimal(12500))
  found = await listed(client, status="all")
  assert {number: row["waits_for_attest"] for number, row in found.items()} == {"held": True, "free": False, "settled": False}


async def test_get_applies_supplier_id_filter(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await stub_registration(session, company, user)
  mine = await insert_si(session, company, user.id, supplier_id=VALID_UUID)
  await insert_si(session, company, user.id, supplier_invoice_number="other")
  res = await client.get(BASE, params={"status": "all", "supplier_id": VALID_UUID})
  assert res.status_code == 200
  assert [d["id"] for d in res.json()["data"]] == [mine]


async def test_get_returns_500_on_database_error(client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
  async def failing(*args: Any, **kwargs: Any) -> DbResult:
    return DbResult(rows=[], error=RpcRaise("DB error", "XX000"))

  monkeypatch.setattr(invoice_endpoints, "attempt", failing)
  res = await client.get(BASE)
  assert res.status_code == 500
  assert res.json()["error"]["code"] == "INTERNAL_ERROR"


# ── POST /supplier-invoices ───────────────────────────────────────────────────────────────────────────────────────


async def test_post_returns_401_when_not_authenticated(app: FastAPI) -> None:
  res = await anonymous(app, "POST", BASE, json={"supplier_id": VALID_UUID, "items": []})
  assert res.status_code == 401


async def test_post_returns_400_when_vat_rate_is_percent_shaped(client: httpx.AsyncClient, company: UUID, seams: Seams) -> None:
  res = await client.post(
    BASE,
    json=body(
      supplier_invoice_number="LF-PERCENT", items=[{"description": "Material", "quantity": 1, "unit_price": 1000, "account_number": "4010", "vat_rate": 25}]
    ),
  )
  assert res.status_code == 400
  assert res.json()["type"] == "validation_error"
  assert any(e["field"] == "items.0.vat_rate" for e in res.json()["errors"])
  assert seams.entry_calls == []


async def test_post_returns_404_when_supplier_not_found(client: httpx.AsyncClient, company: UUID, seams: Seams) -> None:
  res = await client.post(
    BASE, json=body(supplier_id=VALID_UUID_2, items=[{"description": "Material", "quantity": 1, "unit_price": 8000, "account_number": "4010"}])
  )
  assert res.status_code == 404
  assert res.json()["error"]["code"] == "SUPPLIER_NOT_FOUND"


async def test_post_returns_404_for_an_archived_supplier(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams) -> None:
  await stub_registration(session, company, user, supplier={"archived_at": "2024-01-01T00:00:00Z"})
  res = await client.post(BASE, json=body(supplier_invoice_number="LF-ARCH"))
  assert res.status_code == 404
  assert res.json()["error"]["code"] == "SUPPLIER_NOT_FOUND"
  assert seams.arrival_calls == 0


async def test_post_creates_supplier_invoice_with_items_and_arrival_number(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  await stub_registration(session, company, user, arrival=5)
  res = await client.post(BASE, json=body())
  assert res.status_code == 200
  data = res.json()["data"]
  assert data["registration_journal_entry_id"] == seams.entry_ids[0]
  assert len(seams.entry_calls) == 1
  invoice = await inserted_invoice(session, company)
  assert invoice is not None
  assert invoice["arrival_number"] == 5
  assert str(invoice["registration_journal_entry_id"]) == seams.entry_ids[0]


async def test_post_derives_vat_rate_0_from_vat_treatment_exempt(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  await stub_registration(session, company, user, arrival=6)
  res = await client.post(
    BASE,
    json=body(
      supplier_invoice_number="LF-EXEMPT",
      vat_treatment="exempt",
      items=[{"description": "Bankavgift", "quantity": 1, "unit_price": 1000, "account_number": "6570"}],
    ),
  )
  assert res.status_code == 200
  invoice = await inserted_invoice(session, company)
  assert invoice is not None
  assert invoice["vat_treatment"] == "exempt"
  assert invoice["vat_amount"] == 0
  assert invoice["total"] == 1000
  items = await inserted_items(session, invoice["id"])
  assert items[0]["vat_rate"] == 0
  assert items[0]["vat_amount"] == 0


async def test_post_registers_without_booking_when_defer_invoice_booking_is_on(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  await stub_registration(session, company, user, settings={"accounting_method": "accrual", "defer_invoice_booking": True})
  res = await client.post(BASE, json=body(supplier_invoice_number="LF-002"))
  assert res.status_code == 200
  assert res.json()["data"]
  assert seams.entry_calls == []
  assert res.json()["data"]["registration_journal_entry_id"] is None


async def test_post_stores_an_uploaded_document_and_links_it_to_the_registration_entry(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  from api.tests.banking.conftest import insert_document

  await stub_registration(session, company, user, arrival=6)
  document_id = await insert_document(session, company, user.id)
  res = await client.post(
    BASE,
    json=body(
      document_id=str(document_id),
      supplier_invoice_number="LF-DOCUMENT",
      items=[{"description": "Service", "quantity": 1, "unit_price": 1000, "account_number": "6200"}],
    ),
  )
  assert res.status_code == 200
  data = res.json()["data"]
  assert data["document_id"] == str(document_id)
  assert data["registration_journal_entry_id"] == seams.entry_ids[0]
  invoice = await inserted_invoice(session, company)
  assert invoice is not None
  assert str(invoice["document_id"]) == str(document_id)
  assert seams.link_calls == [
    (seams.link_calls[0][0], str(company), str(document_id), seams.entry_ids[0], {"link_basis": "user_created", "link_evidence": None})
  ]


async def _credited_underlag(session: AsyncSession, company: UUID, user: User) -> str:
  """An invoice registered from the document, booked (its verifikat keeps the document), then credited."""
  from api.tests.banking.conftest import insert_document

  await stub_registration(session, company, user, arrival=8)
  booked, credit_entry = await posted_entry(session, company, user), await posted_entry(session, company, user)
  document_id = str(await insert_document(session, company, user.id, journal_entry_id=booked))
  original = await insert_si(
    session, company, user.id, status="credited", supplier_invoice_number="LF-WRONG", document_id=document_id, registration_journal_entry_id=str(booked)
  )
  await insert_si(
    session,
    company,
    user.id,
    status="credited",
    is_credit_note=True,
    credited_invoice_id=original,
    supplier_invoice_number="LF-WRONG-K",
    registration_journal_entry_id=str(credit_entry),
  )
  return document_id


def _again_body(document_id: str) -> dict[str, Any]:
  items = [{"description": "Service", "quantity": 1, "unit_price": 1000, "account_number": "6200"}]
  return body(document_id=document_id, supplier_invoice_number="LF-AGAIN", items=items)


@AWAITS_CREATE
async def test_the_underlag_of_a_credited_invoice_is_registered_again_and_the_new_verifikat_gets_a_copy(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, monkeypatch: pytest.MonkeyPatch
) -> None:
  from api.documents import link_document
  from api.tests.banking.conftest import insert_document

  document_id = await _credited_underlag(session, company, user)
  copy_id = str(await insert_document(session, company, user.id))
  copies: list[tuple[Any, ...]] = []

  async def copy(*args: Any, **kwargs: Any) -> Any:
    copies.append((args, kwargs))
    return {"ok": True, "document": {"id": copy_id}, "source_document_id": document_id, "reused": False}

  monkeypatch.setattr(link_document, "link_document_copy_to_voucher", copy)
  res = await client.post(BASE, json=_again_body(document_id))
  assert res.status_code == 200
  assert len(copies) == 1
  assert document_id in str(copies[0])
  assert seams.entry_ids[0] in str(copies[0])
  # The original stays on the credited verifikat.
  assert seams.link_calls == []
  assert res.json()["data"]["document_id"] == copy_id
  again = await rows(session, "SELECT document_id FROM supplier_invoices WHERE supplier_invoice_number = 'LF-AGAIN'")
  assert [str(r["document_id"]) for r in again] == [copy_id]


@AWAITS_CREATE
async def test_a_live_invoice_on_the_same_document_still_refuses_it_as_used(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  document_id = await _credited_underlag(session, company, user)
  live_entry = await posted_entry(session, company, user)
  await insert_si(
    session,
    company,
    user.id,
    status="approved",
    supplier_invoice_number="LF-LIVE",
    document_id=document_id,
    registration_journal_entry_id=str(live_entry),
  )
  before = await count(session, company)
  res = await client.post(BASE, json=_again_body(document_id))
  assert res.status_code == 400
  assert res.json()["error"]["details"]["reason"] == "document_already_used"
  assert await count(session, company) == before


async def test_post_rejects_a_document_that_is_missing_or_outside_the_active_company(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  await stub_registration(session, company, user)
  res = await client.post(
    BASE,
    json=body(
      document_id=DOCUMENT_UUID,
      supplier_invoice_number="LF-INVALID-DOCUMENT",
      items=[{"description": "Service", "quantity": 1, "unit_price": 1000, "account_number": "6200"}],
    ),
  )
  assert_refused(res, "document_unavailable", "Underlaget hittades inte")
  assert seams.entry_calls == []
  assert seams.link_calls == []


async def test_post_emits_supplier_invoice_registered_event(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams) -> None:
  await stub_registration(session, company, user)
  res = await client.post(BASE, json=body())
  assert res.status_code == 200
  registered = [e for e in seams.events if e.type == "supplier_invoice.registered"]
  assert len(registered) == 1
  assert registered[0].payload.user_id == str(user.id)


async def test_post_skips_registration_entry_for_cash_method(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams) -> None:
  await stub_registration(session, company, user, settings={"accounting_method": "cash"}, arrival=6)
  res = await client.post(
    BASE, json=body(supplier_invoice_number="LF-002", items=[{"description": "Service", "quantity": 1, "unit_price": 5000, "account_number": "6200"}])
  )
  assert res.status_code == 200
  assert res.json()["data"]["registration_journal_entry_id"] is None
  assert seams.entry_calls == []


async def test_post_rolls_back_on_items_insertion_failure(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, monkeypatch: pytest.MonkeyPatch
) -> None:
  await stub_registration(session, company, user, arrival=7)
  failing_insert(monkeypatch, "supplier_invoice_items", RpcRaise("Items insert failed", "XX000"))
  res = await client.post(
    BASE, json=body(supplier_invoice_number="LF-003", items=[{"description": "Test", "quantity": 1, "unit_price": 1000, "account_number": "4010"}])
  )
  assert res.status_code == 500
  assert res.json()["error"]["code"] == "SI_CREATE_FAILED"
  # Nothing was booked, so the parent row is removed, not left as an orphan.
  assert await count(session, company) == 0
  assert seams.entry_calls == []


async def test_post_rolls_back_and_returns_no_fiscal_period_outside_every_period(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  await stub_registration(session, company, user, arrival=9)
  seams.entry_answer = None
  res = await client.post(
    BASE,
    json=body(
      supplier_invoice_number="LF-NOFY",
      invoice_date="2099-06-01",
      due_date="2099-07-01",
      items=[{"description": "Material", "quantity": 1, "unit_price": 8000, "account_number": "4010"}],
    ),
  )
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "SI_CREATE_NO_FISCAL_PERIOD"
  assert len(seams.entry_calls) == 1
  assert await count(session, company) == 0


async def test_post_returns_409_with_credit_chain_on_duplicate_number_for_credited_original(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, monkeypatch: pytest.MonkeyPatch
) -> None:
  await stub_registration(session, company, user, arrival=8)
  existing = await insert_si(session, company, user.id, supplier_id=VALID_UUID, supplier_invoice_number="LF-DUP", status="credited")
  credit = await insert_si(
    session, company, user.id, supplier_id=VALID_UUID, supplier_invoice_number="LF-DUP-K", is_credit_note=True, credited_invoice_id=existing, status="credited"
  )
  # The insert answers the unique-index violation; the lookup then finds the credited original and its credit note.
  failing_insert(
    monkeypatch, "supplier_invoices", RpcRaise('duplicate key value violates unique constraint "idx_supplier_invoices_company_supplier_number"', "23505")
  )
  res = await client.post(
    BASE, json=body(supplier_invoice_number="LF-DUP", items=[{"description": "Test", "quantity": 1, "unit_price": 1000, "account_number": "4010"}])
  )
  assert res.status_code == 409
  error = res.json()["error"]
  assert error["code"] == "SI_CREATE_DUPLICATE_INVOICE_NUMBER"
  assert error["details"]["existing"] == {
    "id": existing,
    "supplier_invoice_number": "LF-DUP",
    "status": "credited",
    "credit_note_id": credit,
    "paid_at": None,
    "remaining_amount": 12500,
    "voucher": None,
  }
  # Details are snake_case on both doors since the service unification.
  assert error["details"]["supplier_id"] == VALID_UUID
  assert error["details"]["supplier_invoice_number"] == "LF-DUP"


async def test_post_returns_409_without_credit_note_id_when_existing_invoice_is_not_credited(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  await stub_registration(session, company, user, arrival=9)
  existing = await insert_si(session, company, user.id, supplier_id=VALID_UUID, supplier_invoice_number="LF-DUP-2", status="approved")
  res = await client.post(
    BASE, json=body(supplier_invoice_number="LF-DUP-2", items=[{"description": "Test", "quantity": 1, "unit_price": 1000, "account_number": "4010"}])
  )
  assert res.status_code == 409
  error = res.json()["error"]
  assert error["code"] == "SI_CREATE_DUPLICATE_INVOICE_NUMBER"
  assert error["details"]["existing"]["id"] == existing
  assert error["details"]["existing"]["status"] == "approved"
  assert error["details"]["existing"]["credit_note_id"] is None


async def test_post_returns_409_saying_whether_the_original_is_paid_and_the_verifikat_it_is_booked_on(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  await stub_registration(session, company, user, arrival=12)
  registration, payment = await posted_entry(session, company, user), await posted_entry(session, company, user)
  existing = await insert_si(
    session,
    company,
    user.id,
    supplier_id=VALID_UUID,
    supplier_invoice_number="LF-PAID",
    status="paid",
    paid_at=datetime(2026, 10, 28, 9, 12, tzinfo=UTC),
    remaining_amount=Decimal(0),
    registration_journal_entry_id=str(registration),
    payment_journal_entry_id=str(payment),
  )
  res = await client.post(
    BASE, json=body(supplier_invoice_number="LF-PAID", items=[{"description": "Test", "quantity": 1, "unit_price": 1000, "account_number": "4010"}])
  )
  assert res.status_code == 409
  # The registration's verifikat.
  entry = (await rows(session, "SELECT voucher_series, voucher_number FROM journal_entries WHERE id = :id", id=registration))[0]
  assert res.json()["error"]["details"]["existing"] == {
    "id": existing,
    "supplier_invoice_number": "LF-PAID",
    "status": "paid",
    "credit_note_id": None,
    "paid_at": "2026-10-28T09:12:00+00:00",
    "remaining_amount": 0,
    "voucher": {"journal_entry_id": str(registration), "label": f"{entry['voucher_series']}{entry['voucher_number']}"},
  }


async def test_post_returns_generic_409_when_existing_row_lookup_races_to_nothing(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, monkeypatch: pytest.MonkeyPatch
) -> None:
  await stub_registration(session, company, user, arrival=10)
  failing_insert(
    monkeypatch, "supplier_invoices", RpcRaise('duplicate key value violates unique constraint "idx_supplier_invoices_company_supplier_number"', "23505")
  )
  res = await client.post(
    BASE, json=body(supplier_invoice_number="LF-RACE", items=[{"description": "Test", "quantity": 1, "unit_price": 1000, "account_number": "4010"}])
  )
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "SI_CREATE_DUPLICATE_INVOICE_NUMBER"
  assert res.json()["error"]["details"]["existing"] is None


async def test_post_falls_through_to_500_for_non_23505_insert_errors(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, monkeypatch: pytest.MonkeyPatch
) -> None:
  await stub_registration(session, company, user, arrival=11)
  failing_insert(monkeypatch, "supplier_invoices", RpcRaise("NOT NULL violation", "23502"))
  res = await client.post(
    BASE, json=body(supplier_invoice_number="LF-OTHER", items=[{"description": "Test", "quantity": 1, "unit_price": 1000, "account_number": "4010"}])
  )
  assert res.status_code == 500
  assert res.json()["error"]["code"] == "SI_CREATE_FAILED"


# ── Privately paid = utlägg ─────────────────────────────────────────────────────────────────────────────────────────


def privately_paid_body(**overrides: Any) -> dict[str, Any]:
  return {
    "supplier_id": VALID_UUID,
    "supplier_invoice_number": "KVITTO-001",
    "invoice_date": "2024-06-01",
    "due_date": "2024-06-01",
    "paid_with_private_funds": True,
    "items": [{"description": "Kontorsmaterial", "quantity": 1, "unit_price": 400, "account_number": "6110", "vat_rate": 0.25}],
    **overrides,
  }


async def set_entity(session: AsyncSession, company: UUID, entity_type: str) -> None:
  await session.execute(text("UPDATE companies SET entity_type = :e WHERE id = :c"), {"e": entity_type, "c": company})


async def test_books_a_privately_paid_invoice_as_the_owners_utlagg_ab_2893(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  await stub_registration(session, company, user, supplier={"name": "Pressbyrån"}, arrival=12)
  await set_entity(session, company, "aktiebolag")
  res = await client.post(BASE, json=privately_paid_body())
  assert res.status_code == 200
  data = res.json()["data"]
  claim_entry = seams.entry_ids[0]
  assert data["payment_journal_entry_id"] == claim_entry
  assert data["registration_journal_entry_id"] is None
  assert data["expense_claim"]["claimant_name"] == "Ägare"
  assert data["expense_claim"]["liability_account"] == "2893"
  assert seams.entry_calls == []

  _, company_arg, user_arg, claim = seams.claim_calls[0]
  assert company_arg == str(company)
  assert str(user_arg) == str(user.id)
  assert claim["expense_date"] == "2024-06-01"
  assert claim["amount"] == 500
  assert claim["vat_amount"] == 100
  assert claim["currency"] == "SEK"
  assert claim["expense_account"] == "6110"
  assert claim["claimant_name"] == "Ägare"
  assert "employee_id" not in claim
  assert "document_id" not in claim
  assert "KVITTO-001" in claim["description"]
  assert "ankomstnr 12" in claim["description"]
  by_account = seams.lines_by_account()
  assert by_account["6110"]["debit_amount"] == 400
  assert by_account["2641"]["debit_amount"] == 100
  assert by_account["2893"]["credit_amount"] == 500
  assert "2440" not in by_account

  invoice = await inserted_invoice(session, company)
  assert invoice is not None
  assert invoice["status"] == "paid"
  assert invoice["paid_with_private_funds"] is True
  assert invoice["remaining_amount"] == 0
  payments = await rows(session, "SELECT * FROM supplier_invoice_payments WHERE supplier_invoice_id = :i", i=invoice["id"])
  assert len(payments) == 1
  assert str(payments[0]["journal_entry_id"]) == claim_entry
  assert payments[0]["amount"] == 500
  assert (payments[0]["link_basis"], payments[0]["link_evidence"]) == ("user_created", None)
  assert seams.link_calls == []


async def test_a_privately_paid_invoice_stands_when_its_payment_row_cannot_be_written(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  # Not in the TS suite: the claim's verifikat is the payment, so the refused row is logged and the invoice kept.
  await stub_registration(session, company, user, supplier={"name": "Pressbyrån"}, arrival=12)
  await set_entity(session, company, "aktiebolag")
  await session.execute(text("ALTER TABLE supplier_invoice_payments ADD CONSTRAINT refuse_payment CHECK (false) NOT VALID"))
  with capture_logs() as logs:
    res = await client.post(BASE, json=privately_paid_body())
  assert res.status_code == 200
  invoice = await inserted_invoice(session, company)
  assert invoice is not None
  assert str(invoice["payment_journal_entry_id"]) == seams.entry_ids[0]
  assert await rows(session, "SELECT id FROM supplier_invoice_payments WHERE supplier_invoice_id = :i", i=invoice["id"]) == []
  [logged] = [entry for entry in logs if entry["event"] == "privately paid invoice: payment row not written"]
  assert logged["log_level"] == "error"
  assert logged["invoiceId"] == str(invoice["id"])
  assert "refuse_payment" in logged["error"]


async def test_enskild_firma_owner_claim_is_an_egen_insattning_on_2018_and_the_typed_name_travels(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  await stub_registration(session, company, user, settings={"accounting_method": "cash"}, arrival=13)
  await set_entity(session, company, "enskild_firma")
  seams.claim_answer = {"liability_account": "2018", "claimant_name": "Anna Ek"}
  res = await client.post(
    BASE,
    json=privately_paid_body(
      supplier_invoice_number="KVITTO-002",
      claimant_name="  Anna Ek  ",
      items=[{"description": "Lunch klient", "quantity": 1, "unit_price": 200, "account_number": "5810", "vat_rate": 0.12}],
    ),
  )
  assert res.status_code == 200
  assert res.json()["data"]["expense_claim"]["liability_account"] == "2018"
  claim = seams.claim_input()
  assert claim["claimant_name"] == "Anna Ek"
  by_account = seams.lines_by_account()
  assert by_account["2018"]["credit_amount"] == 224
  assert "2893" not in by_account


async def test_an_employee_paid_claim_on_2820_with_employee_id(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  await stub_registration(session, company, user, arrival=14)
  await set_entity(session, company, "aktiebolag")
  await put(
    session,
    "employees",
    {
      "id": EMPLOYEE_UUID,
      "user_id": user.id,
      "company_id": company,
      "first_name": "Erik",
      "last_name": "Berg",
      "personnummer": "198001011234",
      "personnummer_last4": "1234",
      "employment_start": "2024-01-01",
    },
  )
  seams.claim_answer = {"liability_account": "2820", "claimant_name": "Erik Berg"}
  res = await client.post(BASE, json=privately_paid_body(employee_id=EMPLOYEE_UUID, claimant_name="never used for an employee"))
  assert res.status_code == 200
  assert res.json()["data"]["expense_claim"]["claimant_name"] == "Erik Berg"
  claim = seams.claim_input()
  assert claim["employee_id"] == EMPLOYEE_UUID
  assert "claimant_name" not in claim
  by_account = seams.lines_by_account()
  assert by_account["2820"]["credit_amount"] == 500
  assert "2893" not in by_account


async def test_returns_404_when_the_employee_is_not_the_companys(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  await stub_registration(session, company, user)
  await set_entity(session, company, "aktiebolag")
  res = await client.post(BASE, json=privately_paid_body(employee_id=EMPLOYEE_UUID))
  assert res.status_code == 404
  assert res.json()["error"]["code"] == "EMPLOYEE_NOT_FOUND"
  assert seams.arrival_calls == 0
  assert seams.claim_calls == []


async def test_privately_paid_inbox_document_is_the_underlag_and_the_item_is_stamped(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  from api.tests.banking.conftest import insert_document

  await stub_registration(session, company, user, arrival=15)
  await set_entity(session, company, "aktiebolag")
  document_id = await insert_document(session, company, user.id)
  await session.execute(
    text("INSERT INTO invoice_inbox_items (id, user_id, company_id, document_id, status) VALUES (:id, :u, :c, :d, 'received')"),
    {"id": INBOX_UUID, "u": user.id, "c": company, "d": document_id},
  )
  res = await client.post(BASE, json=privately_paid_body(inbox_item_id=INBOX_UUID))
  assert res.status_code == 200
  claim = seams.claim_input()
  assert claim["document_id"] == str(document_id)
  assert claim["inbox_item_id"] == INBOX_UUID
  invoice = await inserted_invoice(session, company)
  assert invoice is not None
  assert str(invoice["document_id"]) == str(document_id)
  item = await rows(session, "SELECT created_supplier_invoice_id FROM invoice_inbox_items WHERE id = :id", id=INBOX_UUID)
  assert item[0]["created_supplier_invoice_id"] == invoice["id"]
  assert seams.link_calls == []


async def received_item(session: AsyncSession, company: UUID, user: User) -> str:
  """An unbooked inbox item with its document; answers the document's id."""
  from api.tests.banking.conftest import insert_document

  document_id = await insert_document(session, company, user.id)
  await session.execute(
    text("INSERT INTO invoice_inbox_items (id, user_id, company_id, document_id, status) VALUES (:id, :u, :c, :d, 'received')"),
    {"id": INBOX_UUID, "u": user.id, "c": company, "d": document_id},
  )
  return str(document_id)


@pytest.fixture
def decisions(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
  """recordInboxDecision's calls: (snapshot, booking, user, checks)."""
  from api.agent import service as agent

  calls: list[tuple[Any, ...]] = []

  async def record(_session: Any, *args: Any) -> None:
    calls.append(args)

  monkeypatch.setattr(agent, "record_inbox_decision", record)
  return calls


@AWAITS_CREATE
async def test_a_privately_paid_inbox_document_records_its_decision_with_the_checks_it_passed(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, decisions: list[tuple[Any, ...]]
) -> None:
  await stub_registration(session, company, user, arrival=15)
  await set_entity(session, company, "aktiebolag")
  document_id = await received_item(session, company, user)
  res = await client.post(BASE, json=privately_paid_body(inbox_item_id=INBOX_UUID))
  assert res.status_code == 200
  assert len(decisions) == 1
  snapshot, booking, _, checks = decisions[0]
  assert (str(snapshot["inboxItemId"]), str(snapshot["documentId"])) == (INBOX_UUID, document_id)
  assert str(booking["supplier_invoice_id"]) == res.json()["data"]["id"]
  # A privately paid underlag posts its verifikat now, so the period was checked.
  assert list(checks) == [{"id": check, "result": "pass", "detail": None} for check in ("already_booked", "document_reuse", "period_lock", "payee_alert")]


@AWAITS_CREATE
async def test_records_the_representation_vat_cap_on_an_inbox_registration_as_a_warning_among_its_checks(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, decisions: list[tuple[Any, ...]]
) -> None:
  await stub_registration(session, company, user, arrival=16)
  await set_entity(session, company, "aktiebolag")
  await received_item(session, company, user)
  items = [{"description": "Kundlunch", "quantity": 1, "unit_price": 800, "account_number": "6072", "vat_rate": 0.12}]
  res = await client.post(BASE, json=privately_paid_body(inbox_item_id=INBOX_UUID, items=items))
  assert res.status_code == 200
  assert {"id": "representation_vat_cap", "result": "warn", "detail": "REPRESENTATION_VAT_CAP"} in decisions[0][3]


async def test_refuses_an_utlagg_of_an_inbox_item_whose_document_a_live_verifikat_holds_stamp_or_not(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  await stub_registration(session, company, user)
  document_id = await received_item(session, company, user)
  entry_id = await posted_entry(session, company, user)
  async with replica(session):
    await session.execute(text("UPDATE document_attachments SET journal_entry_id = :e WHERE id = CAST(:d AS uuid)"), {"e": entry_id, "d": document_id})
    await session.execute(text("UPDATE invoice_inbox_items SET created_journal_entry_id = NULL WHERE id = :id"), {"id": INBOX_UUID})
  res = await client.post(BASE, json=privately_paid_body(inbox_item_id=INBOX_UUID))
  assert res.status_code == 400
  assert res.json()["error"]["details"]["reason"] == "inbox_item_already_booked"
  assert seams.claim_calls == []


async def test_refuses_an_utlagg_of_an_inbox_item_whose_other_half_is_booked_already_before_anything_is_written(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, monkeypatch: pytest.MonkeyPatch
) -> None:
  """The pair guard is agent.api.20's (lib/operations/inbox-pair-guard.ts); here only that the door asks and obeys."""
  from api.agent import service as agent

  await stub_registration(session, company, user)
  await received_item(session, company, user)
  message = "Kvittot från samma köp är redan bokfört på verifikat A66. Lägg till det här underlaget där i stället, så bokförs köpet inte två gånger."
  details = {"inbox_item_id": INBOX_UUID, "sibling_item_id": "receipt", "sibling_kind": "receipt", "journal_entry_id": "je-66", "voucher": "A66"}

  async def refuse(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return {"ok": False, "code": "INBOX_ITEM_PAIR_ALREADY_BOOKED", "details": details, "message_sv": message, "message_en": "x"}

  monkeypatch.setattr(agent, "refuse_when_pair_booked", refuse, raising=False)
  res = await client.post(BASE, json=privately_paid_body(inbox_item_id=INBOX_UUID))
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "INBOX_ITEM_PAIR_ALREADY_BOOKED"
  assert seams.claim_calls == []


async def test_refuses_inbox_item_id_unless_a_person_paid(client: httpx.AsyncClient, company: UUID, seams: Seams) -> None:
  res = await client.post(BASE, json=privately_paid_body(paid_with_private_funds=False, inbox_item_id=INBOX_UUID))
  assert_refused(res, "inbox_item_requires_private_payment", "utlägg")
  assert seams.claim_calls == []


async def test_refuses_an_inbox_item_that_is_already_booked(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams) -> None:
  from api.tests.banking.conftest import replica

  async with replica(session):
    await session.execute(
      text(
        "INSERT INTO invoice_inbox_items (id, user_id, company_id, status, created_supplier_invoice_id) VALUES (:id, :u, :c, 'received', gen_random_uuid())"
      ),
      {"id": INBOX_UUID, "u": user.id, "c": company},
    )
  res = await client.post(BASE, json=privately_paid_body(inbox_item_id=INBOX_UUID))
  assert_refused(res, "inbox_item_already_booked", "redan bokfört")
  assert seams.claim_calls == []


async def test_a_claims_writer_refusal_rolls_the_invoice_back_and_maps_the_code(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  await stub_registration(session, company, user, arrival=16)
  await set_entity(session, company, "aktiebolag")
  seams.claim_answer = Failure("FISCAL_PERIOD_NOT_FOUND")
  res = await client.post(BASE, json=privately_paid_body())
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "SI_CREATE_NO_FISCAL_PERIOD"
  assert await count(session, company) == 0


async def test_a_posted_but_unlinked_claim_is_never_rolled_back(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  await stub_registration(session, company, user, arrival=17)
  await set_entity(session, company, "aktiebolag")
  seams.claim_answer = Failure("LINK_WRITE_FAILED", "claim x posted as entry y")
  res = await client.post(BASE, json=privately_paid_body())
  assert res.status_code == 500
  assert res.json()["error"]["code"] == "SI_CREATE_FAILED"
  assert await count(session, company) == 1


async def test_persists_manual_vat_amount_override_on_items_and_forwards_it_to_the_engine(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  await stub_registration(session, company, user, arrival=7)
  res = await client.post(
    BASE,
    json=body(
      supplier_invoice_number="LEAS-001",
      items=[{"description": "Leasing personbil", "amount": 10000, "account_number": "5615", "vat_rate": 0.25, "vat_amount": 1250}],
    ),
  )
  assert res.status_code == 200
  items = seams.entry_items()
  assert len(items) == 1
  assert items[0]["vat_amount"] == 1250
  assert items[0]["vat_rate"] == 0.25
  assert items[0]["line_total"] == 10000
  invoice = await inserted_invoice(session, company)
  assert invoice is not None
  assert (await inserted_items(session, invoice["id"]))[0]["vat_amount"] == 1250


SF_CE_ITEMS = [
  {"description": "Flexintäkt", "amount": 17564.15, "account_number": "4010", "vat_rate": 0.25},
  {"description": "Handelsavgift", "amount": -2107.7, "account_number": "4010", "vat_rate": 0.25},
]


async def test_books_the_vat_on_the_summed_base_per_rate_and_stores_it_on_the_items(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  """crm#1367: SF-CE-202608 per line came to 3 864,12; the document says 3 864,11."""
  await stub_registration(session, company, user, arrival=9)
  res = await client.post(BASE, json=body(supplier_invoice_number="SF-CE-202608", items=SF_CE_ITEMS))
  assert res.status_code == 200
  assert [float(i["vat_amount"]) for i in seams.entry_items()] == [4391.04, -526.93]
  invoice = await inserted_invoice(session, company)
  assert invoice is not None
  assert invoice["vat_amount"] == Decimal("3864.11")
  assert [i["vat_amount"] for i in await inserted_items(session, invoice["id"])] == [Decimal("4391.04"), Decimal("-526.93")]


async def test_returns_400_vat_breakdown_mismatch_for_a_stated_vat_the_lines_cannot_carry(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  await stub_registration(session, company, user, arrival=10)
  breakdown = [{"vat_rate": 0.25, "vat_amount": 3900}]
  res = await client.post(BASE, json=body(supplier_invoice_number="SF-CE-202608", vat_breakdown=breakdown, items=SF_CE_ITEMS))
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "VAT_BREAKDOWN_MISMATCH"
  assert await count(session, company) == 0


async def test_falls_back_to_line_total_times_rate_when_vat_amount_is_omitted(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  await stub_registration(session, company, user, arrival=8)
  res = await client.post(BASE, json=body(items=[{"description": "Material", "amount": 10000, "account_number": "4010", "vat_rate": 0.25}]))
  assert res.status_code == 200
  assert seams.entry_items()[0]["vat_amount"] == 2500


async def test_rejects_periodisering_combined_with_reverse_charge(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  await stub_registration(session, company, user)
  res = await client.post(
    BASE,
    json=body(
      supplier_invoice_number="LF-RC-ACC",
      invoice_date="2026-01-01",
      due_date="2026-02-01",
      reverse_charge=True,
      items=[
        {
          "description": "Licens 12 mån",
          "amount": 12000,
          "account_number": "6540",
          "vat_rate": 0,
          "accrual_period_start": "2026-01-01",
          "accrual_period_end": "2026-12-31",
        }
      ],
    ),
  )
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "SI_CREATE_ACCRUAL_REVERSE_CHARGE"
  assert await count(session, company) == 0
  assert seams.entry_calls == []
  assert seams.claim_calls == []


async def test_rejects_a_periodisering_period_lying_only_in_the_invoice_month_before_writing(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  await stub_registration(session, company, user)
  rent = {"description": "Lokalhyra", "amount": 5000, "account_number": "5010", "vat_rate": 0.25}
  res = await client.post(
    BASE,
    json=body(
      supplier_invoice_number="LF-OKT",
      invoice_date="2026-10-15",
      due_date="2026-10-31",
      items=[{**rent, "accrual_period_start": "2026-10-01", "accrual_period_end": "2026-10-31"}],
    ),
  )
  assert res.status_code == 400
  assert "items.0.accrual_period_end: Perioden måste omfatta en annan månad än fakturamånaden" in res.json()["error"]
  assert await count(session, company) == 0
  assert seams.entry_calls == []


def reverse_charge_utlagg_body(**overrides: Any) -> dict[str, Any]:
  """crm#1377: an EU SaaS invoice paid on the owner's own card, reverse charge with "Jag, privat" as payer. Who paid does
  not change who reports the moms."""
  return privately_paid_body(
    **{
      "supplier_invoice_number": "RC-UTLAGG-1",
      "currency": "EUR",
      "exchange_rate": 11.123,
      "vat_treatment": "reverse_charge",
      "reverse_charge": True,
      "reverse_charge_kind": "eu_services",
      "items": [{"description": "Saas", "amount": 180, "account_number": "4535", "vat_rate": 0, "reverse_charge_rate": 0.25}],
      **overrides,
    }
  )


async def test_a_reverse_charge_invoice_paid_privately_books_the_utlagg_with_fiktiv_moms_instead_of_refusing(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  await stub_registration(session, company, user, supplier={"supplier_type": "eu_business"}, arrival=21)
  await set_entity(session, company, "aktiebolag")
  res = await client.post(BASE, json=reverse_charge_utlagg_body())
  assert res.status_code == 200
  # The seller charged no moms: the person is owed the net, and the invoice stays reverse charge.
  invoice = await inserted_invoice(session, company)
  assert invoice is not None
  stored = {key: invoice[key] for key in ("status", "paid_with_private_funds", "reverse_charge", "vat_treatment", "total", "vat_amount")}
  assert stored == {
    "status": "paid",
    "paid_with_private_funds": True,
    "reverse_charge": True,
    "vat_treatment": "reverse_charge",
    "total": 180,
    "vat_amount": 0,
  }
  claim = seams.claim_input()
  assert (claim["amount"], claim["vat_amount"], claim["currency"]) == (180, 0, "EUR")
  by_account = seams.lines_by_account()
  assert by_account["4535"]["debit_amount"] == 180
  # Fiktiv moms: ruta 30 (2614) and ruta 48 (2645), the same 25 % of the base.
  assert by_account["2645"]["debit_amount"] == 45
  assert by_account["2614"]["credit_amount"] == 45
  # 4535 reports ruta 21 itself: no 4598 basis pair beside it, and no 2641.
  assert "4598" not in by_account
  assert "2641" not in by_account
  assert by_account["2893"]["credit_amount"] == 180
  assert seams.entry_calls == []


async def test_a_non_eu_service_paid_privately_on_an_ordinary_cost_account_takes_the_ruta_22_basis_pair(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  await stub_registration(session, company, user, supplier={"supplier_type": "non_eu_business"}, arrival=22)
  await set_entity(session, company, "aktiebolag")
  payload = reverse_charge_utlagg_body(
    currency="SEK", items=[{"description": "Licens", "amount": 1000, "account_number": "5420", "vat_rate": 0, "reverse_charge_rate": 0.25}]
  )
  del payload["exchange_rate"], payload["reverse_charge_kind"]
  res = await client.post(BASE, json=payload)
  assert res.status_code == 200
  by_account = seams.lines_by_account()
  assert by_account["5420"]["debit_amount"] == 1000
  assert by_account["2645"]["debit_amount"] == 250
  assert by_account["2614"]["credit_amount"] == 250
  assert by_account["4531"]["debit_amount"] == 1000
  assert by_account["4598"]["credit_amount"] == 1000
  # The pairs net to zero: the person is owed what they paid.
  assert by_account["2893"]["credit_amount"] == 1000


async def test_a_reverse_charge_utlagg_line_still_carrying_a_vat_rate_is_refused_as_before(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  await stub_registration(session, company, user, supplier={"supplier_type": "eu_business"})
  await set_entity(session, company, "aktiebolag")
  items = [{"description": "Saas", "amount": 180, "account_number": "4535", "vat_rate": 0.25}]
  res = await client.post(BASE, json=reverse_charge_utlagg_body(items=items))
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "VALIDATION_ERROR"
  assert seams.claim_calls == []


# ── Guards the dashboard gained from the shared service ─────────────────────────────────────────────────────────────


def guard_body(**overrides: Any) -> dict[str, Any]:
  return body(supplier_invoice_number="LF-GUARD", items=[{"description": "Konsulttjänst", "amount": 10000, "account_number": "6540"}], **overrides)


async def test_an_eu_supplier_with_reverse_charge_omitted_registers_as_reverse_charge(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  await stub_registration(session, company, user, supplier={"supplier_type": "eu_business"}, settings={"accounting_method": "cash"})
  res = await client.post(BASE, json=guard_body())
  assert res.status_code == 200
  invoice = await inserted_invoice(session, company)
  assert invoice is not None
  assert invoice["reverse_charge"] is True
  assert invoice["vat_treatment"] == "reverse_charge"
  assert invoice["total"] == 10000
  assert (await inserted_items(session, invoice["id"]))[0]["vat_rate"] == 0


async def test_stores_an_eu_suppliers_goods_purchase_as_eu_goods(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  """crm#1323"""
  await stub_registration(session, company, user, supplier={"supplier_type": "eu_business"}, settings={"accounting_method": "cash"})
  goods = [{"description": "Varor", "amount": 10000, "account_number": "4010"}]
  res = await client.post(BASE, json={**guard_body(reverse_charge_kind="eu_goods"), "items": goods})
  assert res.status_code == 200
  invoice = await inserted_invoice(session, company)
  assert invoice is not None
  assert (invoice["reverse_charge"], invoice["reverse_charge_kind"]) == (True, "eu_goods")


async def test_stores_no_kind_when_the_caller_says_nothing_services_as_before(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  await stub_registration(session, company, user, supplier={"supplier_type": "eu_business"}, settings={"accounting_method": "cash"})
  assert (await client.post(BASE, json=guard_body())).status_code == 200
  invoice = await inserted_invoice(session, company)
  assert invoice is not None
  assert invoice["reverse_charge_kind"] is None


@pytest.mark.parametrize(
  ("supplier_type", "extra", "reason"),
  [
    pytest.param("swedish_business", {}, "reverse_charge_kind_without_reverse_charge", id="a Swedish supplier"),
    pytest.param("non_eu_business", {}, "reverse_charge_kind_not_eu_supplier", id="a non-EU supplier"),
    pytest.param(
      "eu_business",
      {"reverse_charge": False, "vat_treatment": "exempt"},
      "reverse_charge_kind_without_reverse_charge",
      id="an EU supplier without reverse charge",
    ),
  ],
)
async def test_refuses_reverse_charge_kind_before_anything_is_written(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, supplier_type: str, extra: dict[str, Any], reason: str
) -> None:
  await stub_registration(session, company, user, supplier={"supplier_type": supplier_type})
  res = await client.post(BASE, json=guard_body(reverse_charge_kind="eu_goods", **extra))
  # The form shows which rule refused it, not the one sentence for all (#96).
  assert_refused(res, reason, "Köpet avser")
  assert seams.arrival_calls == 0
  assert await count(session, company) == 0


async def test_refuses_a_kind_outside_eu_goods_and_eu_services_as_a_validation_error(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  await stub_registration(session, company, user, supplier={"supplier_type": "eu_business"})
  res = await client.post(BASE, json=guard_body(reverse_charge_kind="non_eu_services"))
  assert res.status_code == 400
  assert res.json()["type"] == "validation_error"
  assert "reverse_charge_kind" in [e["field"] for e in res.json()["errors"]]


async def test_a_reverse_charge_line_carrying_a_vat_rate_is_a_validation_error(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  await stub_registration(session, company, user, supplier={"supplier_type": "eu_business"})
  res = await client.post(
    BASE, json=body(supplier_invoice_number="LF-GUARD", items=[{"description": "X", "amount": 1000, "account_number": "6540", "vat_rate": 0.25}])
  )
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "VALIDATION_ERROR"
  assert seams.arrival_calls == 0


async def test_returns_period_locked_under_faktureringsmetoden_when_the_lock_date_covers(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  await stub_registration(session, company, user, settings={"accounting_method": "accrual", "bookkeeping_locked_through": "2024-12-31"})
  res = await client.post(BASE, json=guard_body())
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "PERIOD_LOCKED"
  assert seams.arrival_calls == 0
  assert await count(session, company) == 0
  assert seams.entry_calls == []


async def test_does_not_check_the_lock_under_kontantmetoden(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, monkeypatch: pytest.MonkeyPatch
) -> None:
  from api.public_v1 import service as public_v1

  await stub_registration(session, company, user, settings={"accounting_method": "cash", "bookkeeping_locked_through": "2024-12-31"})
  lock_checks: list[Any] = []

  async def check(*args: Any) -> dict[str, Any]:
    lock_checks.append(args)
    return {"locked": True, "reason": "company_lock_date_covers"}

  monkeypatch.setattr(public_v1, "check_period_lock", check)
  res = await client.post(BASE, json=guard_body())
  assert res.status_code == 200
  assert await count(session, company) == 1
  assert lock_checks == []


async def test_a_failed_registration_with_no_posted_verifikat_hard_deletes_the_invoice(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  await stub_registration(session, company, user)
  seams.entry_answer = RuntimeError("engine boom")
  res = await client.post(BASE, json=guard_body())
  assert res.status_code == 500
  assert res.json()["error"]["code"] == "SI_CREATE_FAILED"
  assert await count(session, company) == 0
  assert int((await session.execute(text("SELECT count(*) FROM supplier_invoice_items"))).scalar_one()) == 0
  assert seams.reverse_calls == []


async def test_a_failed_registration_whose_verifikat_was_posted_is_stornoed_and_marked_reversed(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  await stub_registration(session, company, user)
  seams.entry_answer = RuntimeError("engine boom after commit")
  seams.entry_posts_before_raise = True
  res = await client.post(BASE, json=guard_body())
  assert res.status_code == 500
  assert res.json()["error"]["code"] == "SI_CREATE_FAILED"
  assert len(seams.reverse_calls) == 1
  _, company_arg, user_arg, entry_arg, date_arg = seams.reverse_calls[0]
  assert (company_arg, str(user_arg), entry_arg, date_arg) == (str(company), str(user.id), seams.entry_ids[0], "2024-06-01")
  invoice = await inserted_invoice(session, company)
  assert invoice is not None
  assert invoice["status"] == "reversed"


# ── Exchange rate + SEK amounts ──────────────────────────────────────────────────────────────────────────────────────


def fx_body(**overrides: Any) -> dict[str, Any]:
  return body(supplier_invoice_number="LF-FX", items=[{"description": "Molntjänst", "amount": 10000, "account_number": "6540", "vat_rate": 0.25}], **overrides)


async def happy_fx(session: AsyncSession, company: UUID, user: User) -> None:
  await stub_registration(session, company, user, settings={"accounting_method": "cash"}, arrival=7)


async def test_populates_total_sek_for_an_ordinary_sek_invoice_and_never_asks_for_a_rate(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  await happy_fx(session, company, user)
  res = await client.post(BASE, json=fx_body())
  assert res.status_code == 200
  invoice = await inserted_invoice(session, company)
  assert invoice is not None
  assert invoice["subtotal_sek"] == 10000
  assert invoice["vat_amount_sek"] == 2500
  assert invoice["total_sek"] == 12500
  assert invoice["total_sek"] == invoice["total"]
  assert invoice["exchange_rate"] is None
  assert invoice["exchange_rate_date"] is None
  assert seams.fx_calls == []


async def test_uses_a_caller_supplied_rate_for_a_foreign_invoice_without_fetching(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  await happy_fx(session, company, user)
  res = await client.post(BASE, json=fx_body(currency="EUR", exchange_rate=11.5))
  assert res.status_code == 200
  invoice = await inserted_invoice(session, company)
  assert invoice is not None
  assert invoice["currency"] == "EUR"
  assert invoice["exchange_rate"] == 11.5
  assert invoice["subtotal_sek"] == 115000
  assert invoice["vat_amount_sek"] == 28750
  assert invoice["total_sek"] == 143750
  assert seams.fx_calls == []


async def test_fetches_the_invoice_date_rate_server_side_when_the_caller_omits_one(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  await happy_fx(session, company, user)
  seams.fx_answer = {"currency": "EUR", "rate": 11.2, "date": "2024-05-31"}
  res = await client.post(BASE, json=fx_body(currency="EUR"))
  assert res.status_code == 200
  assert len(seams.fx_calls) == 1
  currency_arg, date_arg, session_arg = seams.fx_calls[0]
  assert currency_arg == "EUR"
  assert str(date_arg)[:10] == "2024-06-01"
  # The session is passed through: that is what makes exchange_rates a read-through cache.
  assert session_arg is not None
  invoice = await inserted_invoice(session, company)
  assert invoice is not None
  assert str(invoice["exchange_rate"]) == "11.2"
  assert str(invoice["exchange_rate_date"]) == "2024-05-31"
  assert invoice["total_sek"] == 140000


async def test_refuses_the_create_with_si_fx_rate_missing_when_no_rate_can_be_resolved(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  await happy_fx(session, company, user)
  seams.fx_answer = None
  res = await client.post(BASE, json=fx_body(currency="USD"))
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "SI_FX_RATE_MISSING"
  assert res.json()["error"]["details"]["currency"] == "USD"
  assert await count(session, company) == 0
  assert seams.arrival_calls == 0
  assert seams.entry_calls == []


async def test_rejects_an_out_of_range_exchange_rate_as_a_400(client: httpx.AsyncClient, session: AsyncSession, company: UUID, seams: Seams) -> None:
  res = await client.post(BASE, json=fx_body(currency="EUR", exchange_rate=250000))
  assert res.status_code == 400
  payload = res.json()
  assert payload["type"] == "validation_error"
  issue = next(e for e in payload["errors"] if e["field"] == "exchange_rate")
  assert "100 000" in issue["message"]
  assert "Valideringsfel" in payload["error"]
  assert await count(session, company) == 0
  assert seams.entry_calls == []


async def test_rejects_exactly_100000_the_check_bound_is_exclusive(client: httpx.AsyncClient, session: AsyncSession, company: UUID, seams: Seams) -> None:
  res = await client.post(BASE, json=fx_body(currency="EUR", exchange_rate=100000))
  assert res.status_code == 400
  assert await count(session, company) == 0


async def test_accepts_99999_99_the_largest_rate_the_check_allows(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  await happy_fx(session, company, user)
  res = await client.post(BASE, json=fx_body(currency="EUR", exchange_rate=99999.99))
  assert res.status_code == 200
  invoice = await inserted_invoice(session, company)
  assert invoice is not None
  assert str(invoice["exchange_rate"]) == "99999.99"


# ── Särskild löneskatt (SLP, apply_slp) ─────────────────────────────────────────────────────────────────────────────


def slp_body(items: list[dict[str, Any]]) -> dict[str, Any]:
  return body(supplier_invoice_number="LF-SLP", items=items)


async def test_rejects_apply_slp_on_a_non_741x_account(client: httpx.AsyncClient, company: UUID, seams: Seams) -> None:
  res = await client.post(BASE, json=slp_body([{"description": "Konsult", "amount": 10000, "account_number": "6200", "vat_rate": 0.25, "apply_slp": True}]))
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "SI_CREATE_SLP_INVALID_ACCOUNT"
  assert seams.entry_calls == []


async def test_rejects_apply_slp_combined_with_periodisering_on_the_same_item(client: httpx.AsyncClient, company: UUID, seams: Seams) -> None:
  res = await client.post(
    BASE,
    json=slp_body(
      [
        {
          "description": "Tjänstepension",
          "amount": 10000,
          "account_number": "7412",
          "vat_rate": 0,
          "apply_slp": True,
          "accrual_period_start": "2024-06-01",
          "accrual_period_end": "2024-12-31",
        }
      ]
    ),
  )
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "SI_CREATE_SLP_ACCRUAL"
  assert seams.entry_calls == []


async def test_apply_slp_on_a_7412_line_is_stored_on_the_item_and_reaches_the_generator(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  await stub_registration(session, company, user, arrival=9)
  res = await client.post(
    BASE, json=slp_body([{"description": "Avanza tjänstepension", "amount": 10000, "account_number": "7412", "vat_rate": 0, "apply_slp": True}])
  )
  assert res.status_code == 200
  invoice = await inserted_invoice(session, company)
  assert invoice is not None
  items = await inserted_items(session, invoice["id"])
  assert items[0]["apply_slp"] is True
  assert items[0]["account_number"] == "7412"
  assert seams.entry_items()[0]["apply_slp"] is True


async def test_defaults_apply_slp_to_false_when_omitted(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams) -> None:
  await stub_registration(session, company, user, settings={"accounting_method": "cash"}, arrival=10)
  res = await client.post(BASE, json=slp_body([{"description": "Pensionspremie utan SLP-flagga", "amount": 5000, "account_number": "7412", "vat_rate": 0}]))
  assert res.status_code == 200
  invoice = await inserted_invoice(session, company)
  assert invoice is not None
  assert (await inserted_items(session, invoice["id"]))[0]["apply_slp"] is False


# ── Icke momsregistrerad (vat_registered=false) ──────────────────────────────────────────────────────────────────────


def vr_body(items: list[dict[str, Any]], **overrides: Any) -> dict[str, Any]:
  return body(supplier_invoice_number="LF-VR", items=items, **overrides)


async def test_not_vat_registered_rejects_a_line_carrying_moms(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  await stub_registration(session, company, user, settings={"vat_registered": False})
  res = await client.post(BASE, json=vr_body([{"description": "Material", "amount": 1000, "account_number": "4010", "vat_rate": 0.25}]))
  assert_refused(res, "vat_on_non_vat_registered", "inte momsregistrerat")
  assert seams.arrival_calls == 0
  assert seams.entry_calls == []


async def test_not_vat_registered_lets_reverse_charge_pass_the_guard(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  await stub_registration(session, company, user, settings={"vat_registered": False, "accounting_method": "cash"})
  res = await client.post(BASE, json=vr_body([{"description": "EU-tjänst", "amount": 1000, "account_number": "4531", "vat_rate": 0}], reverse_charge=True))
  assert res.status_code == 200
  invoice = await inserted_invoice(session, company)
  assert invoice is not None
  assert invoice["reverse_charge"] is True


async def test_not_vat_registered_defaults_an_omitted_vat_rate_to_0(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
) -> None:
  await stub_registration(session, company, user, settings={"vat_registered": False, "accounting_method": "accrual"})
  res = await client.post(BASE, json=vr_body([{"description": "Material", "amount": 1000, "account_number": "4010"}]))
  assert res.status_code == 200
  invoice = await inserted_invoice(session, company)
  assert invoice is not None
  items = await inserted_items(session, invoice["id"])
  assert items[0]["vat_rate"] == 0
  assert items[0]["vat_amount"] == 0
