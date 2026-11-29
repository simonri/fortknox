"""Seams and rows for the supplier-invoice route tests.

The TS tests mocked createSupplierInvoiceRegistrationEntry, registerExpenseClaim, linkToJournalEntry, reverseEntry
and Riksbanken's fetchExchangeRate; `Seams` replaces the same functions and records their calls. A mocked engine call
that answered `{ id: 'je-1' }` answers a real posted verifikat here (posted_entry), so the foreign keys the service
writes hold. Suppliers, invoices, settings and documents are database rows.
"""

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import document_service, engine
from api.bookkeeping import supplier_invoice_entries as entries
from api.currency import riksbanken
from api.events.bus import event_bus
from api.expenses import claims_service
from api.models.user import User
from api.supplier_invoices import service as purchasing
from api.supplier_invoices.rows import insert_rows
from api.tests.banking.categorize_fakes import posted_entry, set_settings
from api.tests.banking.conftest import replica
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

VALID_UUID = "550e8400-e29b-41d4-a716-446655440000"
VALID_UUID_2 = "550e8400-e29b-41d4-a716-446655440001"
DOCUMENT_UUID = "550e8400-e29b-41d4-a716-446655440002"
EMPLOYEE_UUID = "550e8400-e29b-41d4-a716-446655440003"
INBOX_UUID = "550e8400-e29b-41d4-a716-446655440004"


@dataclass
class Seams:
  session: AsyncSession
  company: UUID
  user: User
  # createSupplierInvoiceRegistrationEntry's answer: "real" (a posted verifikat), None, or an exception to raise.
  entry_answer: Any = "real"
  # Post a supplier_invoice_registered verifikat for the invoice before raising (the "posted, then failed" case).
  entry_posts_before_raise: bool = False
  entry_calls: list[tuple[Any, ...]] = field(default_factory=list)
  entry_ids: list[str] = field(default_factory=list)
  # registerExpenseClaim's answer: claim overrides (a dict) or a claims_service.Failure.
  claim_answer: Any = field(default_factory=dict)
  claim_calls: list[tuple[Any, ...]] = field(default_factory=list)
  link_calls: list[tuple[Any, ...]] = field(default_factory=list)
  reverse_calls: list[tuple[Any, ...]] = field(default_factory=list)
  fx_answer: Any = None
  fx_calls: list[tuple[Any, ...]] = field(default_factory=list)
  arrival_calls: int = 0
  events: list[Any] = field(default_factory=list)

  def claim_input(self) -> dict[str, Any]:
    assert len(self.claim_calls) == 1
    return self.claim_calls[0][3]

  def lines_by_account(self) -> dict[str, dict[str, Any]]:
    return {line["account_number"]: line for line in self.claim_input()["lines"]}

  def entry_items(self) -> list[dict[str, Any]]:
    return self.entry_calls[0][4]


@pytest.fixture
def seams(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, company: UUID, user: User) -> Seams:
  s = Seams(session, company, user)
  real_arrival = purchasing.get_next_arrival_number

  async def registration_entry(*args: Any) -> Any:
    s.entry_calls.append(args)
    if isinstance(s.entry_answer, BaseException):
      if s.entry_posts_before_raise:
        entry_id = await posted_entry(session, company, user, [("4010", 100, 0), ("2440", 0, 100)])
        async with replica(session):
          await session.execute(
            text("UPDATE journal_entries SET source_type = 'supplier_invoice_registered', source_id = CAST(:s AS uuid) WHERE id = :id"),
            {"s": str(args[3]["id"]), "id": entry_id},
          )
        s.entry_ids.append(str(entry_id))
      raise s.entry_answer
    if s.entry_answer is None:
      return None
    entry_id = str(await posted_entry(session, company, user))
    s.entry_ids.append(entry_id)
    return {"id": entry_id}

  async def register_claim(*args: Any) -> Any:
    s.claim_calls.append(args)
    if isinstance(s.claim_answer, claims_service.Failure):
      return s.claim_answer
    entry_id = str(await posted_entry(session, company, user))
    s.entry_ids.append(entry_id)
    return {"id": str(uuid4()), "journal_entry_id": entry_id, "claimant_name": "Ägare", "liability_account": "2893", **s.claim_answer}

  async def link(*args: Any, **kwargs: Any) -> Any:
    s.link_calls.append(args)
    return {"id": args[2]}

  async def reverse(*args: Any, **kwargs: Any) -> Any:
    s.reverse_calls.append(args)
    return {"id": "je-storno"}

  async def fetch_rate(*args: Any, **kwargs: Any) -> Any:
    s.fx_calls.append(args)
    return s.fx_answer

  async def arrival(*args: Any, **kwargs: Any) -> Any:
    s.arrival_calls += 1
    return await real_arrival(*args, **kwargs)

  async def emit(evt: Any, *args: Any, **kwargs: Any) -> None:
    s.events.append(evt)

  monkeypatch.setattr(entries, "create_supplier_invoice_registration_entry", registration_entry)
  monkeypatch.setattr(claims_service, "register_expense_claim", register_claim)
  monkeypatch.setattr(document_service, "link_to_journal_entry", link)
  monkeypatch.setattr(engine, "reverse_entry", reverse)
  monkeypatch.setattr(riksbanken, "fetch_exchange_rate", fetch_rate)
  monkeypatch.setattr(purchasing, "get_next_arrival_number", arrival)
  monkeypatch.setattr(event_bus, "emit", emit)
  return s


async def insert_supplier(
  session: AsyncSession, company: UUID, user_id: UUID, *, supplier_id: str = VALID_UUID, name: str = "Leverantör AB", **columns: Any
) -> str:
  """makeSupplier: a Swedish business supplier."""
  values = {"id": supplier_id, "user_id": user_id, "company_id": company, "name": name, "supplier_type": "swedish_business", "country": "SE", **columns}
  await put(session, "suppliers", values)
  return supplier_id


async def put(session: AsyncSession, table: str, values: dict[str, Any]) -> dict[str, Any]:
  """One row, each value through its column's type (supplier_invoices.rows)."""
  result = await insert_rows(session, table, values)
  if result.error is not None:
    raise result.error
  return dict(result.rows[0])


async def stub_registration(
  session: AsyncSession,
  company: UUID,
  user: User,
  *,
  settings: dict[str, Any] | None = None,
  supplier: dict[str, Any] | None = None,
  arrival: int | None = None,
) -> str:
  """stubRegistration: the company's settings (VAT-registered, faktureringsmetoden) and the supplier; `arrival` sets
  the next ankomstnummer floor."""
  values: dict[str, Any] = {"vat_registered": True, "accounting_method": "accrual", **(settings or {})}
  if arrival is not None:
    values["next_arrival_number"] = arrival
  if isinstance(values.get("bookkeeping_locked_through"), str):
    values["bookkeeping_locked_through"] = date.fromisoformat(values["bookkeeping_locked_through"])
  await set_settings(session, company, **values)
  return await insert_supplier(session, company, user.id, **(supplier or {}))


async def insert_si(session: AsyncSession, company: UUID, user_id: UUID, *, supplier_id: str | None = None, **columns: Any) -> str:
  """makeSupplierInvoice: a registered SEK invoice of 12 500 (10 000 + 2 500 moms) due 2024-07-01."""
  supplier_id = supplier_id or await insert_supplier(session, company, user_id, supplier_id=str(uuid4()))
  values: dict[str, Any] = {
    "id": str(uuid4()),
    "user_id": user_id,
    "company_id": company,
    "supplier_id": supplier_id,
    "arrival_number": columns.pop("arrival_number", None) or int(uuid4().int % 1_000_000),
    "supplier_invoice_number": "LF-001",
    "invoice_date": date(2024, 6, 1),
    "due_date": date(2024, 7, 1),
    "status": "registered",
    "currency": "SEK",
    "subtotal": Decimal(10000),
    "vat_amount": Decimal(2500),
    "total": Decimal(12500),
    "paid_amount": Decimal(0),
    "remaining_amount": Decimal(12500),
    **columns,
  }
  await put(session, "supplier_invoices", values)
  return str(values["id"])


async def rows(session: AsyncSession, sql: str, **params: Any) -> list[dict[str, Any]]:
  return [dict(r) for r in (await session.execute(text(sql), params)).mappings()]
