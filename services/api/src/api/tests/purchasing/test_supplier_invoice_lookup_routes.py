"""Ports of src/app/api/supplier-invoices/exists/__tests__/route.test.ts (17) and
lifecycle/__tests__/route.test.ts (9): GET /supplier-invoices/exists and GET /supplier-invoices/lifecycle.

The TS answered the queries from mock rows; these are real rows. Its assertions on the filters a query named become the rows
those filters leave out (another company's invoice cannot name this company's supplier: the composite FK), and a read that
errors is a column gone inside the test's transaction."""

from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.models.user import User
from api.supplier_invoices import lifecycle_stages
from api.tests.banking.categorize_fakes import posted_entry, set_settings
from api.tests.banking.conftest import replica
from api.tests.banking.match_fakes import insert_supplier, insert_supplier_invoice
from api.tests.banking.test_payments_batch_service import insert_active_batch
from api.tests.ledger.conftest import anonymous
from api.tests.purchasing.si_fakes import add_attest_policy, insert_payment_order
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

VALID_UUID = "550e8400-e29b-41d4-a716-446655440000"
EXISTS = "/supplier-invoices/exists"


# ── GET /supplier-invoices/exists ──────────────────────────────────────────────────────────────────────────────────


async def test_exists_returns_401_when_not_authenticated(app: FastAPI) -> None:
  res = await anonymous(app, "GET", "/supplier-invoices/exists", params={"supplier_id": VALID_UUID, "number": "F-2026-881"})
  assert res.status_code == 401
  assert res.json() == {"error": "Unauthorized"}


async def test_exists_returns_400_when_supplier_id_is_not_a_uuid(client: httpx.AsyncClient, company: UUID) -> None:
  res = await client.get("/supplier-invoices/exists", params={"supplier_id": "not-a-uuid", "number": "F-2026-881"})
  assert res.status_code == 400
  assert res.json()["type"] == "validation_error"


async def test_exists_returns_400_with_neither_a_number_nor_a_reference(client: httpx.AsyncClient, company: UUID) -> None:
  res = await client.get(EXISTS, params={"supplier_id": VALID_UUID})
  assert res.status_code == 400
  assert res.json()["type"] == "validation_error"


async def test_exists_returns_400_for_an_empty_number_or_reference(client: httpx.AsyncClient, company: UUID) -> None:
  assert (await client.get(EXISTS, params={"supplier_id": VALID_UUID, "number": ""})).status_code == 400
  assert (await client.get(EXISTS, params={"supplier_id": VALID_UUID, "number": "F-1", "reference": ""})).status_code == 400


async def test_exists_returns_400_for_an_invalid_date_amount_or_currency(client: httpx.AsyncClient, company: UUID) -> None:
  asked = {"supplier_id": VALID_UUID, "reference": "5550001"}
  for bad in (
    {"invoice_date": "05/11/2026", "total": "2185"},
    {"invoice_date": "2026-11-05", "total": "tvåtusen"},
    {"invoice_date": "2026-11-05", "total": "2185", "currency": "kronor"},
  ):
    assert (await client.get(EXISTS, params={**asked, **bad})).status_code == 400


@dataclass
class Register:
  """One supplier's invoices and what the editor is told about a new one."""

  client: httpx.AsyncClient
  session: AsyncSession
  company: UUID
  user: User
  supplier_id: UUID

  async def add(self, number: str | None = None, reference: str | None = None, invoice_date: str = "2026-10-01", total: float = 1250, **columns: Any) -> str:
    values = {"status": "registered", "supplier_id": self.supplier_id, "due_date": date(2099, 1, 1), **columns}
    return str(
      await insert_supplier_invoice(
        self.session,
        self.company,
        self.user.id,
        supplier_invoice_number=number,
        payment_reference=reference,
        invoice_date=date.fromisoformat(invoice_date),
        total=total,
        **values,
      )
    )

  async def ask(self, **params: Any) -> dict[str, Any]:
    res = await self.client.get(EXISTS, params={"supplier_id": str(self.supplier_id), **params})
    assert res.status_code == 200
    data: dict[str, Any] = res.json()["data"]
    return data

  async def booked(self) -> tuple[UUID, str]:
    """A posted verifikat and its label."""
    entry_id = await posted_entry(self.session, self.company, self.user)
    row = (await self.session.execute(text("SELECT voucher_series, voucher_number FROM journal_entries WHERE id = :id"), {"id": entry_id})).one()
    return entry_id, f"{row.voucher_series}{row.voucher_number}"


@pytest_asyncio.fixture
async def register(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> Register:
  return Register(client, session, company, user, await insert_supplier(session, company, user.id))


async def test_exists_returns_exists_false_when_no_invoice_has_the_number_or_the_reference(register: Register) -> None:
  await register.add("F-1", "111222")
  assert await register.ask(number="F-2026-881", reference="5550001") == {"exists": False}


async def test_exists_number_hit_the_existing_invoice_with_the_verifikat_it_is_booked_on(register: Register) -> None:
  entry_id, label = await register.booked()
  holder = await register.add("F-2026-881", status="approved", registration_journal_entry_id=entry_id, arrival_number=77)
  assert await register.ask(number="F-2026-881") == {
    "exists": True,
    "existing": {
      "id": holder,
      "supplier_invoice_number": "F-2026-881",
      "arrival_number": 77,
      "invoice_date": "2026-10-01",
      "total": 1250,
      "currency": "SEK",
      "ore_rounding": None,
      "status": "approved",
      "voucher": {"journal_entry_id": str(entry_id), "label": label},
      "payment": {"state": "unpaid"},
    },
  }


async def test_exists_number_hit_on_a_paid_invoice_says_it_is_paid_and_when(register: Register) -> None:
  entry_id, label = await register.booked()
  await register.add(
    "EX-1042",
    status="paid",
    paid_at=datetime(2026, 10, 28, 9, 12, tzinfo=UTC),
    paid_amount=1250,
    remaining_amount=0,
    registration_journal_entry_id=entry_id,
  )
  existing = (await register.ask(number="EX-1042"))["existing"]
  assert existing["voucher"]["label"] == label
  assert existing["payment"] == {"state": "paid", "paid_at": "2026-10-28T09:12:00+00:00"}


async def test_exists_the_same_document_again_on_a_routine_reference_names_the_twin_and_asks(register: Register) -> None:
  await register.add(None, "5550001", "2026-09-05", 2185)
  twin = await register.add(None, "5550001", "2026-10-05", 2185, status="paid", paid_at=datetime(2026, 11, 5, 8, tzinfo=UTC), remaining_amount=0)
  await register.add(None, "5550001", "2026-11-05", 2185)

  again = (await register.ask(reference="5550001", invoice_date="2026-10-05", total="2185", currency="SEK"))["reference"]
  assert (again["count"], again["needs_acknowledgement"], again["twin"]["id"], again["twin"]["payment"]["state"]) == (3, True, twin, "paid")

  # The next period's invoice: another date, nothing is asked.
  following = (await register.ask(reference="5550001", invoice_date="2026-12-05", total="2185", currency="SEK"))["reference"]
  assert (following["count"], following["needs_acknowledgement"], following["twin"]) == (3, False, None)


async def test_exists_reference_hit_the_other_invoice_its_verifikat_and_an_acknowledgement_asked_for(register: Register) -> None:
  entry_id, label = await register.booked()
  other = await register.add("F-700", "7300 5512 348", registration_journal_entry_id=entry_id)
  data = await register.ask(number="F-701", reference="73005512348")
  assert data["exists"] is False
  assert "existing" not in data
  reference = data["reference"]
  assert (reference["count"], reference["needs_acknowledgement"]) == (1, True)
  assert (reference["invoice"]["id"], reference["invoice"]["supplier_invoice_number"], reference["invoice"]["voucher"]["label"]) == (other, "F-700", label)


async def test_exists_reference_alone_before_a_number_is_typed(register: Register) -> None:
  other = await register.add("F-700", "5550001")
  data = await register.ask(reference="5550001")
  assert data["exists"] is False
  assert (data["reference"]["count"], data["reference"]["invoice"]["id"], data["reference"]["invoice"]["voucher"]) == (1, other, None)


async def test_exists_both_the_number_on_one_invoice_and_the_reference_on_another(register: Register) -> None:
  holder = await register.add("F-2026-881")
  sharing = await register.add("F-500", "5550001")
  data = await register.ask(number="F-2026-881", reference="5550001")
  assert (data["exists"], data["existing"]["id"]) == (True, holder)
  assert (data["reference"]["count"], data["reference"]["needs_acknowledgement"], data["reference"]["invoice"]["id"]) == (1, True, sharing)


async def test_exists_a_reference_shared_by_two_or_more_invoices_asks_for_no_acknowledgement(register: Register) -> None:
  await register.add("F-1", "5550001", "2026-08-01")
  newest = await register.add("F-2", "5550001", "2026-09-01")
  reference = (await register.ask(number="F-NEW", reference="5550001"))["reference"]
  assert (reference["count"], reference["needs_acknowledgement"], reference["invoice"]["id"]) == (2, False, newest)


async def test_exists_an_open_bank_payment_reads_as_in_payment(register: Register) -> None:
  """Not a TS case: the payment orders and files of the invoices named are read as rows here."""
  covered = await register.add("F-2026-881", status="approved")
  await insert_payment_order(register.session, register.company, register.user, covered, status="draft")
  assert (await register.ask(number="F-2026-881"))["existing"]["payment"] == {"state": "in_payment"}


async def test_exists_mirrors_the_partial_unique_index_predicate_excluding_credited_and_reversed(register: Register) -> None:
  await register.add("F-2026-881", "5550001", status="credited")
  await register.add("F-2026-881", "5550001", status="reversed")
  assert await register.ask(number="F-2026-881", reference="5550001") == {"exists": False}


async def test_exists_never_leaks_another_company_or_another_supplier(register: Register) -> None:
  other = await make_company(register.session, register.user, name="Other AB", active=False)
  await insert_supplier_invoice(register.session, other, register.user.id, supplier_invoice_number="F-2026-881", payment_reference="5550001")
  await insert_supplier_invoice(register.session, register.company, register.user.id, supplier_invoice_number="F-2026-881", payment_reference="5550001")
  # The other company's own supplier card, asked about from this company.
  foreign = (await register.session.execute(text("SELECT id FROM suppliers WHERE company_id = :c"), {"c": other})).scalar_one()
  assert await register.ask(number="F-2026-881", reference="5550001") == {"exists": False}
  assert await register.ask(supplier_id=str(foreign), number="F-2026-881", reference="5550001") == {"exists": False}


async def test_exists_names_no_verifikat_of_another_company_even_when_an_invoice_points_at_one(register: Register) -> None:
  other = await make_company(register.session, register.user, name="Other AB", active=False)
  entry_id = await posted_entry(register.session, other, register.user)
  async with replica(register.session):
    await register.add("F-2026-881", registration_journal_entry_id=entry_id)
  data = await register.ask(number="F-2026-881")
  assert data["exists"] is True
  assert data["existing"]["voucher"] is None


async def test_exists_returns_500_on_database_error(client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
  await session.execute(text("ALTER TABLE supplier_invoices RENAME COLUMN supplier_invoice_number TO supplier_invoice_number_hidden"))
  res = await client.get(EXISTS, params={"supplier_id": VALID_UUID, "number": "F-2026-881"})
  assert res.status_code == 500


# ── GET /supplier-invoices/lifecycle ───────────────────────────────────────────────────────────────────────────────


async def test_lifecycle_returns_401_when_not_authenticated(app: FastAPI) -> None:
  assert (await anonymous(app, "GET", "/supplier-invoices/lifecycle")).status_code == 401


async def test_lifecycle_rejects_malformed_ids(client: httpx.AsyncClient, company: UUID) -> None:
  res = await client.get("/supplier-invoices/lifecycle", params={"ids": "nope"})
  assert res.status_code == 400
  assert res.json() == {"error": "Ogiltiga id"}


async def _paid_by(session: AsyncSession, company: UUID, user: User, invoice_id: UUID, tx_date: str, *, signed_through: str | None) -> None:
  """A bank row on its own cash account paying the invoice, and (when given) an account sign-off through a date."""
  account = uuid4()
  await session.execute(
    text("INSERT INTO cash_accounts (id, company_id, ledger_account, currency, source, enabled) VALUES (:id, :c, '1940', 'SEK', 'manual', true)"),
    {"id": account, "c": company},
  )
  await session.execute(
    text("""
      INSERT INTO transactions (id, user_id, company_id, cash_account_id, date, description, amount, currency, supplier_invoice_id)
      VALUES (:id, :u, :c, :a, CAST(CAST(:d AS text) AS date), 'Betalning', -1000, 'SEK', :si)
    """),
    {"id": uuid4(), "u": user.id, "c": company, "a": account, "d": tx_date, "si": invoice_id},
  )
  if signed_through is not None:
    await session.execute(
      text("""
        INSERT INTO account_reconciliations (company_id, account_key, through_date, signed_by)
        VALUES (:c, :k, CAST(CAST(:t AS text) AS date), :u)
      """),
      {"c": company, "k": f"bank:{account}", "t": signed_through, "u": user.id},
    )


async def test_lifecycle_derives_the_stage_from_status_approval_open_batches_and_signoffs(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  a = await insert_supplier_invoice(session, company, user.id, status="registered")
  b = await insert_supplier_invoice(session, company, user.id, status="approved")
  c = await insert_supplier_invoice(session, company, user.id, status="paid", remaining_amount=0, paid_amount=1000)
  await session.execute(text("UPDATE supplier_invoices SET approved_at = '2026-09-05T08:00:00Z' WHERE id = :id"), {"id": b})
  batch_id = await insert_active_batch(session, company, user.id, str(b))
  # created_at is part of the immutable snapshot: set it with the immutability trigger off.
  await session.execute(text("SET LOCAL session_replication_role = replica"))
  await session.execute(text("UPDATE supplier_payment_batches SET created_at = '2026-09-06T09:00:00Z' WHERE id = :id"), {"id": batch_id})
  await session.execute(text("SET LOCAL session_replication_role = origin"))
  await _set_batch_status(session, await insert_active_batch(session, company, user.id, str(c)), "cancelled")
  await _paid_by(session, company, user, c, "2026-08-28", signed_through="2026-08-31")

  res = await client.get("/supplier-invoices/lifecycle")
  assert res.status_code == 200
  stages = res.json()["data"]["stages"]
  assert stages[str(a)]["stage"] == "registered"
  assert stages[str(b)]["stage"] == "in_file"
  assert stages[str(b)]["batch"]["id"] == batch_id
  assert stages[str(b)]["batch"]["created_at"].startswith("2026-09-06T09:00:00")
  assert stages[str(c)]["stage"] == "reconciled"
  assert stages[str(c)]["paid"]["date"] == "2026-08-28"
  assert stages[str(c)]["reconciled_through"] == "2026-08-31"
  assert stages[str(c)]["batch"] is None
  counts = res.json()["data"]["counts"]
  assert (counts["registered"], counts["in_file"], counts["reconciled"], counts["paid"]) == (1, 1, 1, 0)


async def _set_batch_status(session: AsyncSession, batch_id: str, status: str) -> None:
  async with replica(session):
    await session.execute(text("UPDATE supplier_payment_batches SET status = :s WHERE id = :id"), {"id": batch_id, "s": status})


async def _attest(session: AsyncSession, *invoice_ids: UUID) -> None:
  for invoice_id in invoice_ids:
    await session.execute(text("UPDATE supplier_invoices SET approved_at = '2026-09-05T08:00:00Z' WHERE id = :id"), {"id": invoice_id})


async def test_lifecycle_an_open_bank_payment_order_puts_the_invoice_in_payment_the_same_step_as_a_file(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  a = await insert_supplier_invoice(session, company, user.id, status="approved")
  await _attest(session, a)
  order = await insert_payment_order(
    session,
    company,
    user,
    str(a),
    status="awaiting_signature",
    provider="open_payments",
    provider_status="RCVD",
    created_at=datetime(2026, 9, 30, 8, tzinfo=UTC),
  )
  stage = (await client.get("/supplier-invoices/lifecycle")).json()["data"]["stages"][str(a)]
  assert stage["stage"] == "in_file"
  assert stage["batch"] is None
  assert stage["payment_order"] == {
    "id": order,
    "status": "awaiting_signature",
    "created_at": "2026-09-30T08:00:00+00:00",
    "provider_status": "RCVD",
    "provider_error_code": None,
  }


async def test_lifecycle_a_failed_rejected_or_matched_order_leaves_the_invoice_an_executed_one_counts_until_its_debit_is_matched(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  a = await insert_supplier_invoice(session, company, user.id, status="approved")
  b = await insert_supplier_invoice(session, company, user.id, status="registered")
  c = await insert_supplier_invoice(session, company, user.id, status="registered")
  await _attest(session, a)
  await set_settings(session, company, accounting_method="accrual")
  await add_attest_policy(session, company, [user])
  async with replica(session):
    await insert_payment_order(session, company, user, str(a), status="executed", provider="open_payments", supplier_invoice_payment_id=uuid4())
  order_b = await insert_payment_order(session, company, user, str(b), status="executed", provider="open_payments")
  await insert_payment_order(session, company, user, str(c), status="failed", provider="open_payments")
  await insert_payment_order(session, company, user, str(c), status="rejected", provider="open_payments")

  stages = (await client.get("/supplier-invoices/lifecycle")).json()["data"]["stages"]
  assert (stages[str(a)]["stage"], stages[str(a)]["payment_order"]) == ("approved", None)
  assert (stages[str(b)]["stage"], stages[str(b)]["payment_order"]["id"]) == ("in_file", order_b)
  assert (stages[str(c)]["stage"], stages[str(c)]["payment_order"]) == ("registered", None)


async def test_lifecycle_an_attested_invoice_of_a_kontantmetod_company_stays_registered(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  a = await insert_supplier_invoice(session, company, user.id, status="approved")
  b = await insert_supplier_invoice(session, company, user.id, status="overdue")
  await _attest(session, a, b)
  await set_settings(session, company, accounting_method="cash")
  await add_attest_policy(session, company, [user])
  data = (await client.get("/supplier-invoices/lifecycle")).json()["data"]
  assert [data["stages"][str(i)]["stage"] for i in (a, b)] == ["registered", "registered"]
  # The attest itself is still reported.
  assert data["stages"][str(a)]["approved_at"].startswith("2026-09-05T08:00:00")
  assert (data["counts"]["registered"], data["counts"]["approved"]) == (2, 0)


async def test_lifecycle_an_attested_invoice_of_a_company_without_an_attest_policy_on_stays_registered(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  a = await insert_supplier_invoice(session, company, user.id, status="approved")
  await _attest(session, a)
  await set_settings(session, company, accounting_method="accrual")
  # Another company's policy is not this one's.
  await add_attest_policy(session, await make_company(session, user, name="Other AB", active=False), [user])
  stage = (await client.get("/supplier-invoices/lifecycle")).json()["data"]["stages"][str(a)]
  assert stage["stage"] == "registered"
  assert stage["approved_at"].startswith("2026-09-05T08:00:00")


async def test_lifecycle_reads_no_settings_when_no_invoice_carries_an_attest(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  async def unexpected(*args: Any) -> Any:
    raise AssertionError("the company's method and policy were read")

  monkeypatch.setattr(lifecycle_stages, "load_accounting_method", unexpected)
  monkeypatch.setattr(lifecycle_stages, "load_attest_policy_on", unexpected)
  await insert_supplier_invoice(session, company, user.id, status="registered")
  assert (await client.get("/supplier-invoices/lifecycle")).status_code == 200


async def test_lifecycle_a_paid_invoice_whose_bank_row_is_after_the_signoff_is_paid_not_reconciled(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  c = await insert_supplier_invoice(session, company, user.id, status="paid", remaining_amount=0, paid_amount=1000)
  await _paid_by(session, company, user, c, "2026-09-02", signed_through="2026-08-31")
  res = await client.get("/supplier-invoices/lifecycle", params={"ids": str(c)})
  assert res.json()["data"]["stages"][str(c)]["stage"] == "paid"
