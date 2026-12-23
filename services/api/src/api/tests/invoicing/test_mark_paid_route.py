"""Port of src/app/api/invoices/[id]/mark-paid/__tests__/route.test.ts (51): POST /invoices/{id}/mark-paid.

The TS mocked createInvoicePaymentJournalEntry, createInvoiceCashEntry, createJournalEntry and findFiscalPeriod and
queued every Supabase read. Here the route, settle_invoice_payment and the duplicate guard run against the database:
the journal helpers are spied (their arguments asserted) and run for real through the engine unless a case replaces
their result, a queued transactions row is a bank row the test inserts, and a queued invoice is an invoices row.
"""

from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.bookkeeping import engine, invoice_entries
from api.common import dates
from api.events.bus import event_bus
from api.invoices import payment_endpoints
from api.invoices import service as invoices_service
from api.models.user import User
from api.public_v1 import service as public_v1
from api.settings import settings as app_settings
from api.tests.bookkeeping import invoice_fakes
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs, insert_accounts
from api.tests.fixtures.pg import Line, Seeded, insert_fiscal_period, insert_posted_journal_entry
from api.tests.invoicing.conftest import insert_customer, insert_invoice, invoice_row, upsert_settings
from api.tests.invoicing.owner_fakes import PUBLIC_V1_FAKES
from api.tests.ledger.conftest import anonymous
from api.tests.parties.owner_fakes import fake_if_stubbed
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TODAY = datetime.now(UTC).date()


@dataclass
class World:
  company: UUID
  user_id: UUID
  payment_calls: list[tuple[Any, ...]] = field(default_factory=list)
  cash_calls: list[tuple[Any, ...]] = field(default_factory=list)
  created: list[dict[str, Any]] = field(default_factory=list)
  created_ids: list[str] = field(default_factory=list)
  guard_calls: list[dict[str, Any]] = field(default_factory=list)
  events: list[Any] = field(default_factory=list)
  # Replaces the helper's result: None (returned without a voucher), an Exception (raised), or "posted" (a voucher
  # posted outside the helper, for invoices the real helper would refuse).
  payment_result: Any = "real"
  cash_result: Any = "real"

  def paid_events(self) -> list[Any]:
    return [e for e in self.events if e.type == "invoice.paid"]


@pytest_asyncio.fixture
async def company(session: AsyncSession, user: User) -> UUID:
  """The test user's active company (an enskild firma, as the TS settings mock said), with the accounts the cases
  book on and open 2025 and 2026 fiscal periods."""
  company_id = await make_company(session, user, entity_type="enskild_firma")
  await insert_accounts(session, company_id, user.id, "1510", "1513", "1920", "1930", "1931", "1935", "2611", "3001", "3740", "3960", "7960")
  await insert_fiscal_period(session, user.id, company_id)
  await insert_fiscal_period(session, user.id, company_id, period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), name="2025")
  return company_id


async def settings(session: AsyncSession, w: World, method: str = "accrual") -> None:
  await upsert_settings(session, w.company, w.user_id, accounting_method=method, entity_type="enskild_firma")


async def posted_voucher(session: AsyncSession, w: World, amount: Decimal = Decimal(12500)) -> str:
  return await posted_entry(session, w, Line("1930", debit_amount=amount), Line("1510", credit_amount=amount))


async def posted_entry(session: AsyncSession, w: World, *entry_lines: Line) -> str:
  period = (
    await session.execute(text("SELECT id FROM fiscal_periods WHERE company_id = :c AND :d BETWEEN period_start AND period_end"), {"c": w.company, "d": TODAY})
  ).scalar_one()
  number = (
    await session.execute(text("SELECT coalesce(max(voucher_number), 0) + 1 FROM journal_entries WHERE company_id = :c"), {"c": w.company})
  ).scalar_one()
  entry = await insert_posted_journal_entry(
    session,
    Seeded(w.user_id, w.company, period),
    voucher_number=number,
    entry_date=TODAY,
    lines=entry_lines,
  )
  return str(entry)


@pytest_asyncio.fixture
async def w(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, company: UUID, user: User) -> World:
  world = World(company, user.id)
  fake_engine_owner_stubs(monkeypatch)
  for name, fake in (
    ("get_vat_treatment_for_rate", invoice_fakes.get_vat_treatment_for_rate),
    ("compute_deduction", invoice_fakes.compute_deduction),
    ("get_display_total", invoice_fakes.get_display_total),
  ):
    fake_if_stubbed(monkeypatch, invoices_service, name, fake)

  fake_if_stubbed(monkeypatch, public_v1, "check_period_lock", PUBLIC_V1_FAKES["check_period_lock"])

  real_payment = invoice_entries.create_invoice_payment_journal_entry
  real_cash = invoice_entries.create_invoice_cash_entry
  real_create = engine.create_journal_entry
  real_guard = payment_endpoints.find_duplicate_payment_candidates_for_invoice

  async def replaced(result: Any, real: Any, *args: Any) -> Any:
    if isinstance(result, Exception):
      raise result
    if result is None:
      return None
    if result == "posted":
      return {"id": await posted_voucher(session, world)}
    return await real(*args)

  async def payment(*args: Any) -> Any:
    world.payment_calls.append(args)
    return await replaced(world.payment_result, real_payment, *args)

  async def cash(*args: Any) -> Any:
    world.cash_calls.append(args)
    return await replaced(world.cash_result, real_cash, *args)

  async def create(s: Any, company_id: Any, user_id: Any, input_: dict[str, Any], *rest: Any, **kw: Any) -> Any:
    world.created.append({"company_id": company_id, "user_id": user_id, **input_})
    entry = await real_create(s, company_id, user_id, input_, *rest, **kw)
    world.created_ids.append(str(entry["id"]))
    return entry

  async def guard(s: Any, **kwargs: Any) -> Any:
    world.guard_calls.append(kwargs)
    return await real_guard(s, **kwargs)

  async def emit(evt: Any, *args: Any, **kwargs: Any) -> None:
    world.events.append(evt)

  monkeypatch.setattr(invoice_entries, "create_invoice_payment_journal_entry", payment)
  monkeypatch.setattr(invoice_entries, "create_invoice_cash_entry", cash)
  monkeypatch.setattr(engine, "create_journal_entry", create)
  monkeypatch.setattr(payment_endpoints, "find_duplicate_payment_candidates_for_invoice", guard)
  monkeypatch.setattr(event_bus, "emit", emit)
  return world


async def invoice(session: AsyncSession, w: World, *, customer: bool = True, **columns: Any) -> UUID:
  """makeInvoice (12 500 incl. moms, F-2024001), with makeCustomer's Test AB unless customer=False."""
  customer_id = await insert_customer(session, w.company, w.user_id, "Test AB") if customer else None
  values: dict[str, Any] = {"invoice_number": "F-2024001", "status": "sent", "remaining_amount": Decimal(12500), **columns}
  return await insert_invoice(session, w.company, w.user_id, customer_id=customer_id, **values)


async def bank_row(session: AsyncSession, w: World, *, amount: Any, description: str, merchant_name: str, reference: str | None = None, **columns: Any) -> UUID:
  """An unlinked inbound business bank row two days before the (default) payment date."""
  tx_id = uuid4()
  values: dict[str, Any] = {
    "id": tx_id,
    "user_id": w.user_id,
    "company_id": w.company,
    "date": columns.pop("tx_date", TODAY - timedelta(days=2)),
    "amount": Decimal(str(amount)),
    "currency": "SEK",
    "description": description,
    "merchant_name": merchant_name,
    "reference": reference,
    "is_business": True,
    **columns,
  }
  await session.execute(text(f"INSERT INTO transactions ({', '.join(values)}) VALUES ({', '.join(f':{k}' for k in values)})"), values)
  return tx_id


async def cash_account(session: AsyncSession, w: World, ledger: str, **columns: Any) -> None:
  """One of the company's own enabled SEK cash accounts."""
  values: dict[str, Any] = {
    "company_id": w.company,
    "name": f"Konto {ledger}",
    "bank_name": "Testbanken",
    "currency": "SEK",
    "ledger_account": ledger,
    "enabled": True,
    "is_primary": False,
    "source": "manual",
    **columns,
  }
  await session.execute(text(f"INSERT INTO cash_accounts ({', '.join(values)}) VALUES ({', '.join(f':{k}' for k in values)})"), values)


def lines(*specs: tuple[str, Any, Any]) -> list[dict[str, Any]]:
  return [{"account_number": a, "debit_amount": d, "credit_amount": c} for a, d, c in specs]


async def mark_paid(client: httpx.AsyncClient, invoice_id: Any, body: Any = None) -> httpx.Response:
  if body is None:
    return await client.post(f"/invoices/{invoice_id}/mark-paid")
  return await client.post(f"/invoices/{invoice_id}/mark-paid", json=body)


async def entry_status(session: AsyncSession, entry_id: str) -> str:
  return (await session.execute(text("SELECT status FROM journal_entries WHERE id = :id"), {"id": entry_id})).scalar_one()


# ── guards ──


async def test_returns_401_when_not_authenticated(app: FastAPI) -> None:
  res = await anonymous(app, "POST", f"/invoices/{uuid4()}/mark-paid")
  assert res.status_code == 401
  assert res.json() == {"error": "Unauthorized"}


async def test_returns_404_when_invoice_not_found(client: httpx.AsyncClient, w: World) -> None:
  res = await mark_paid(client, uuid4())
  assert res.status_code == 404
  assert res.json()["error"]["code"] == "INVOICE_PAID_NOT_FOUND"


async def test_returns_400_when_invoice_is_in_draft_status(client: httpx.AsyncClient, session: AsyncSession, w: World) -> None:
  inv = await invoice(session, w, status="draft")
  res = await mark_paid(client, inv)
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "INVOICE_PAID_NOT_PAYABLE"


async def test_returns_400_when_invoice_is_already_paid(client: httpx.AsyncClient, session: AsyncSession, w: World) -> None:
  inv = await invoice(session, w, status="paid")
  res = await mark_paid(client, inv)
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "INVOICE_PAID_NOT_PAYABLE"


async def test_returns_400_when_invoice_is_credited(client: httpx.AsyncClient, session: AsyncSession, w: World) -> None:
  inv = await invoice(session, w, status="credited")
  assert (await mark_paid(client, inv)).status_code == 400


async def credited_pair(session: AsyncSession, w: World, *, paid: int = 10500) -> tuple[UUID, UUID]:
  """An original of 10 500 kr with `paid` received, and the issued credit note of all of it, whose verifikat credited 1510."""
  original = await invoice(session, w, invoice_number="F-2024000", status="credited", total=Decimal(10500), paid_amount=paid, remaining_amount=10500 - paid)
  note = await invoice(session, w, invoice_number="F-2024002", total=Decimal(-10500), remaining_amount=Decimal(0), credited_invoice_id=original)
  verifikat = await posted_voucher(session, w, Decimal(10500))
  await session.execute(text("UPDATE invoices SET journal_entry_id = :je WHERE id = :id"), {"je": verifikat, "id": note})
  return original, note


async def test_records_the_refund_of_a_credit_note_paid_back_from_the_primary_bank_account(client: httpx.AsyncClient, session: AsyncSession, w: World) -> None:
  await settings(session, w)
  await cash_account(session, w, "1931", is_primary=True)
  _, note = await credited_pair(session, w)
  res = await mark_paid(client, note, {"payment_date": "2026-10-20"})
  assert res.status_code == 200, res.text
  body = res.json()
  assert {k: body[k] for k in ("success", "refund", "status", "refunded_amount", "paid_amount", "owed_after", "paid_at", "journal_entry_id")} == {
    "success": True,
    "refund": True,
    "status": "sent",
    "refunded_amount": 10500,
    "paid_amount": -10500,
    "owed_after": 0,
    "paid_at": "2026-10-20T12:00:00Z",
    "journal_entry_id": w.created_ids[0],
  }
  [created] = w.created
  assert (created["entry_date"], created["source_type"], created["source_id"]) == ("2026-10-20", "invoice_paid", str(note))
  assert [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in created["lines"]] == [("1510", 10500, 0), ("1931", 0, 10500)]
  [row] = (await session.execute(text("SELECT * FROM invoice_payments WHERE invoice_id = :i"), {"i": note})).mappings().all()
  assert (row["amount"], str(row["journal_entry_id"]), row["source"], row["link_basis"]) == (Decimal(-10500), w.created_ids[0], "manual", "user_created")
  stored = await invoice_row(session, note)
  assert (stored["status"], stored["paid_amount"]) == ("sent", Decimal(-10500))
  # Refunded once: the credit is gone.
  again = await mark_paid(client, note, {"payment_date": "2026-10-20"})
  assert (again.status_code, again.json()["error"]["code"]) == (409, "CREDIT_NOTE_REFUND_NOTHING_OWED")
  assert w.paid_events() == []


async def test_answers_a_refused_refund_with_its_registered_code(client: httpx.AsyncClient, session: AsyncSession, w: World) -> None:
  _, note = await credited_pair(session, w, paid=0)
  res = await mark_paid(client, note)
  assert res.status_code == 409
  error = res.json()["error"]
  assert (error["code"], error["details"]) == ("CREDIT_NOTE_REFUND_NOTHING_OWED", {"refunded": 0, "credit_used": 0})
  assert w.created == []


async def test_refuses_an_exchange_difference_on_a_credit_note_refund(client: httpx.AsyncClient, session: AsyncSession, w: World) -> None:
  _, note = await credited_pair(session, w)
  res = await mark_paid(client, note, {"exchange_rate_difference": 12})
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "CREDIT_NOTE_REFUND_UNSUPPORTED"
  assert w.created == []


async def test_rejects_an_original_invoice_while_an_active_credit_note_draft_exists(client: httpx.AsyncClient, session: AsyncSession, w: World) -> None:
  inv = await invoice(session, w)
  await invoice(session, w, status="draft", invoice_number=None, credited_invoice_id=inv, creation_complete=True)
  res = await mark_paid(client, inv)
  assert res.status_code == 400
  error = res.json()["error"]
  assert (error["code"], error["details"]) == ("INVOICE_PAID_NOT_PAYABLE", {"reason": "active_credit_note"})
  assert w.payment_calls == []


async def test_refuses_a_foljesedel_it_has_no_payment_lifecycle(client: httpx.AsyncClient, session: AsyncSession, w: World) -> None:
  await settings(session, w)
  inv = await invoice(session, w, document_type="delivery_note", invoice_number="FS-1")
  res = await mark_paid(client, inv)
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "INVOICE_PAID_NOT_PAYABLE"
  assert (await invoice_row(session, inv))["status"] == "sent"


async def test_refuses_a_payment_date_ahead_of_today(client: httpx.AsyncClient, session: AsyncSession, w: World) -> None:
  await settings(session, w)
  inv = await invoice(session, w)
  res = await mark_paid(client, inv, {"payment_date": "2099-01-01"})
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "PAYMENT_DATE_IN_FUTURE"
  assert w.payment_calls == []


# ── generated entries ──


async def test_marks_sent_invoice_as_paid_with_accrual_method(client: httpx.AsyncClient, session: AsyncSession, w: World) -> None:
  await settings(session, w)
  await cash_account(session, w, "1931", is_primary=True)
  inv = await invoice(session, w)
  res = await mark_paid(client, inv, {"payment_date": "2026-05-12"})
  assert res.status_code == 200, res.text
  body = res.json()
  assert body["success"] is True
  assert body["status"] == "paid"
  assert body["paid_amount"] == 12500
  assert body["remaining_amount"] == 0
  assert body["paid_at"] == "2026-05-12T12:00:00Z"
  # The journal entry the payment helper posted.
  entry_id = (await session.execute(text("SELECT journal_entry_id FROM invoice_payments WHERE invoice_id = :i"), {"i": inv})).scalar_one()
  assert body["journal_entry_id"] == str(entry_id)
  # invoice.paid fires so registered webhooks fan out (issue #825).
  paid = w.paid_events()
  assert len(paid) == 1
  payload = paid[0].payload
  assert (payload.company_id, payload.user_id, payload.payment_amount) == (str(w.company), str(w.user_id), 12500)
  assert (
    payload.invoice["id"],
    payload.invoice["status"],
    payload.invoice["paid_amount"],
    payload.invoice["remaining_amount"],
    payload.invoice["paid_at"],
  ) == (
    str(inv),
    "paid",
    12500,
    0,
    "2026-05-12T12:00:00Z",
  )
  [call] = w.payment_calls
  _, company_arg, user_arg, inv_arg, date_arg, fx_diff, customer_name, payment_amount, settlement, bank_transaction, posting = call
  assert (str(company_arg), str(user_arg), inv_arg["id"], date_arg) == (str(w.company), str(w.user_id), str(inv), "2026-05-12")
  assert (fx_diff, customer_name, payment_amount) == (None, "Test AB", None)  # full settle
  assert settlement == "1931"  # no chosen payee account, so the primary
  assert bank_transaction is None
  assert callable(posting)  # the posting port's context, read only while POSTING_EVENTS is on


async def test_refuses_to_mark_paid_invoice_paid_book_failed_when_no_payment_journal_entry_is_produced(
  client: httpx.AsyncClient, session: AsyncSession, w: World
) -> None:
  await settings(session, w)
  inv = await invoice(session, w)
  w.payment_result = None  # the helper returned no voucher (e.g. a closed/locked period) without raising
  res = await mark_paid(client, inv)
  assert w.payment_calls
  # No silent "paid with no journal entry": the GL must not diverge from the AR ledger.
  assert res.json()["error"]["code"] == "INVOICE_PAID_BOOK_FAILED"
  assert (await invoice_row(session, inv))["status"] == "sent"


async def test_marks_overdue_invoice_as_paid_with_cash_method(client: httpx.AsyncClient, session: AsyncSession, w: World) -> None:
  await settings(session, w, "cash")
  await cash_account(session, w, "1931", is_primary=True)
  inv = await invoice(session, w, status="overdue")
  res = await mark_paid(client, inv)
  assert res.status_code == 200, res.text
  body = res.json()
  assert body["success"] is True
  [call] = w.cash_calls
  _, company_arg, user_arg, inv_arg, _date, entity_type, customer_name, settlement, bank_transaction, overpayment, posting, options = call
  assert (str(company_arg), str(user_arg), inv_arg["id"], entity_type, customer_name, settlement) == (
    str(w.company),
    str(w.user_id),
    str(inv),
    "enskild_firma",
    "Test AB",
    "1931",
  )
  assert (bank_transaction, overpayment) == (None, None)
  assert callable(posting)
  assert options == {"deferDeductionShare": True}  # kontantmetoden: a ROT/RUT invoice's two steps
  # The kontantmetoden verifikat the cash helper posted (revenue + moms recognised at payment).
  entry_id = (await session.execute(text("SELECT journal_entry_id FROM invoice_payments WHERE invoice_id = :i"), {"i": inv})).scalar_one()
  assert body["journal_entry_id"] == str(entry_id)
  assert await entry_status(session, body["journal_entry_id"]) == "posted"
  source_type = (await session.execute(text("SELECT source_type FROM journal_entries WHERE id = :id"), {"id": entry_id})).scalar_one()
  assert source_type == "invoice_cash_payment"


async def test_returns_500_when_journal_entry_creation_fails_invoice_not_marked_paid(client: httpx.AsyncClient, session: AsyncSession, w: World) -> None:
  # No customer attached: the duplicate guard skips with missing_customer_name.
  await settings(session, w)
  inv = await invoice(session, w, customer=False)
  w.payment_result = RuntimeError("Period locked")
  res = await mark_paid(client, inv)
  assert res.status_code == 500
  assert (await invoice_row(session, inv))["status"] == "sent"


# ── payment_account (crm#1823): a company that receives customer payments on another account than the primary ──


async def three_cash_accounts(session: AsyncSession, w: World) -> None:
  await settings(session, w)
  await cash_account(session, w, "1930", is_primary=True)
  await cash_account(session, w, "1931")
  await cash_account(session, w, "1935")


async def test_debits_the_named_cash_account_instead_of_the_primary(client: httpx.AsyncClient, session: AsyncSession, w: World) -> None:
  await three_cash_accounts(session, w)
  inv = await invoice(session, w)
  res = await mark_paid(client, inv, {"payment_date": "2026-05-12", "payment_account": "1935"})
  assert res.status_code == 200, res.text
  assert w.payment_calls[0][8] == "1935"
  assert [line["account_number"] for line in w.created[0]["lines"] if line["debit_amount"]] == ["1935"]


async def test_refuses_an_account_that_is_not_one_of_the_companys_cash_accounts_and_books_nothing(
  client: httpx.AsyncClient, session: AsyncSession, w: World
) -> None:
  await three_cash_accounts(session, w)
  inv = await invoice(session, w)
  res = await mark_paid(client, inv, {"payment_date": "2026-05-12", "payment_account": "1940"})
  assert res.status_code == 400
  error = res.json()["error"]
  assert error["code"] == "INVOICE_PAID_PAYMENT_ACCOUNT_INVALID"
  assert error["details"] == {"payment_account": "1940", "reason": "not_found", "available_payment_accounts": ["1930", "1931", "1935"]}
  assert w.payment_calls == []
  assert (await invoice_row(session, inv))["status"] == "sent"


async def test_returns_400_for_an_account_outside_19xx(client: httpx.AsyncClient, session: AsyncSession, w: World) -> None:
  inv = await invoice(session, w)
  res = await mark_paid(client, inv, {"payment_account": "1686"})
  assert res.status_code == 400
  assert w.payment_calls == []


# ── kontantmetoden: the rest of a part-paid never-booked invoice ──


async def part_paid(session: AsyncSession, w: World) -> UUID:
  """1 000 + 250 moms, 500 already paid: "Markera som betald" pays the 750 left."""
  await settings(session, w, "cash")
  await cash_account(session, w, "1931", is_primary=True)
  inv = await invoice(
    session,
    w,
    status="partially_paid",
    subtotal=Decimal(1000),
    vat_amount=Decimal(250),
    total=Decimal(1250),
    paid_amount=Decimal(500),
    remaining_amount=Decimal(750),
  )
  await session.execute(
    text("""
      INSERT INTO invoice_items (invoice_id, sort_order, description, quantity, unit, unit_price, line_total, vat_rate, vat_amount)
      VALUES (:i, 0, 'Konsult', 1, 'st', 1000, 1000, 25, 250)
    """),
    {"i": inv},
  )
  return inv


async def test_the_rest_is_refused_in_the_words_it_always_had_while_cash_partial_payments_enabled_is_unset(
  client: httpx.AsyncClient, session: AsyncSession, w: World, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.setattr(app_settings, "CASH_PARTIAL_PAYMENTS_ENABLED", "")
  inv = await part_paid(session, w)
  res = await mark_paid(client, inv)
  assert res.status_code == 400
  error = res.json()["error"]
  assert error["code"] == "INVOICE_PAID_CASH_PARTIAL_UNSUPPORTED"
  assert error["message"] == (
    "Kontantmetoden kan inte bokföra delbetalningar av en obokförd faktura automatiskt: hela fakturan bokförs vid betalning. "
    + "Ta emot hela beloppet i en betalning, byt till faktureringsmetoden eller bokför betalningen manuellt som verifikation."
  )
  assert error["details"] == {"reason": "previously_partially_paid", "payment_amount": 750, "paid_amount": 500, "invoice_total": 1250}
  assert w.cash_calls == [] and w.created == []
  assert (await invoice_row(session, inv))["status"] == "partially_paid"


async def test_books_the_rest_pro_rata_once_cash_partial_payments_enabled_is_set(
  client: httpx.AsyncClient, session: AsyncSession, w: World, monkeypatch: pytest.MonkeyPatch
) -> None:
  # The earlier installment is on the ledger, booked by the pro-rata rule: the rest is checked against it.
  monkeypatch.setattr(app_settings, "CASH_PARTIAL_PAYMENTS_ENABLED", "1")
  inv = await part_paid(session, w)
  first = await engine.create_journal_entry(
    session,
    w.company,
    w.user_id,
    {
      "fiscal_period_id": await engine.find_fiscal_period(session, w.company, "2026-05-12"),
      "entry_date": "2026-05-12",
      "description": "Kontant delbetalning",
      "source_type": "invoice_cash_payment",
      "source_id": str(inv),
      "lines": lines(("1931", 500, 0), ("3001", 0, 400), ("2611", 0, 100)),
    },
  )
  await session.execute(
    text("""
      INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, currency, journal_entry_id)
      VALUES (:u, :c, :i, '2026-05-12', 500, 'SEK', :je)
    """),
    {"u": w.user_id, "c": w.company, "i": inv, "je": first["id"]},
  )
  res = await mark_paid(client, inv)
  assert res.status_code == 200, res.text
  body = res.json()
  assert (body["status"], body["journal_entry_id"]) == ("paid", w.created_ids[-1])
  assert [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in w.created[-1]["lines"]] == [
    ("1931", 750, 0),
    ("3001", 0, 600),
    ("2611", 0, 150),
  ]
  assert w.cash_calls == []


# ── the accounting method cannot be read (accounted#58): never guessed ──


async def test_refuses_with_503_settings_accounting_method_unreadable_and_books_nothing_on_a_failed_read(
  client: httpx.AsyncClient, session: AsyncSession, w: World, monkeypatch: pytest.MonkeyPatch
) -> None:
  inv = await invoice(session, w)
  real = payment_endpoints.select_one

  async def select_one(s: Any, sql: str, params: Any) -> Any:
    return await real(s, sql.replace("FROM company_settings", "FROM company_settings_gone"), params)

  monkeypatch.setattr(payment_endpoints, "select_one", select_one)
  res = await mark_paid(client, inv)
  assert res.status_code == 503, res.text
  assert res.json()["error"]["code"] == "SETTINGS_ACCOUNTING_METHOD_UNREADABLE"
  assert w.payment_calls == [] and w.cash_calls == []
  assert (await session.execute(text("SELECT count(*) FROM invoice_payments WHERE invoice_id = :i"), {"i": inv})).scalar_one() == 0
  assert (await invoice_row(session, inv))["status"] == "sent"


async def test_refuses_with_409_settings_accounting_method_missing_when_the_settings_row_is_missing(
  client: httpx.AsyncClient, session: AsyncSession, w: World
) -> None:
  inv = await invoice(session, w)
  await session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": w.company})
  res = await mark_paid(client, inv)
  assert res.status_code == 409, res.text
  assert res.json()["error"]["code"] == "SETTINGS_ACCOUNTING_METHOD_MISSING"
  assert w.payment_calls == [] and w.cash_calls == []


# ── custom lines ──


async def test_uses_custom_lines_when_provided_instead_of_auto_generating(client: httpx.AsyncClient, session: AsyncSession, w: World) -> None:
  await settings(session, w)
  inv = await invoice(session, w, customer=False)
  custom = [
    {"account_number": "1920", "debit_amount": 12500, "credit_amount": 0, "line_description": "Betalning"},
    {"account_number": "1510", "debit_amount": 0, "credit_amount": 12500, "line_description": "Betalning"},
  ]
  res = await mark_paid(client, inv, {"payment_date": "2025-03-17", "lines": custom})
  assert res.status_code == 200, res.text
  body = res.json()
  assert body["success"] is True
  assert body["journal_entry_id"] == w.created_ids[0]
  # The generated-entry helpers are not called.
  assert w.payment_calls == [] and w.cash_calls == []
  [created] = w.created
  assert (str(created["company_id"]), str(created["user_id"]), created["entry_date"], created["source_type"]) == (
    str(w.company),
    str(w.user_id),
    "2025-03-17",
    "invoice_paid",
  )
  assert [(line["account_number"], line["debit_amount"], line["credit_amount"], line.get("line_description")) for line in created["lines"]] == [
    ("1920", 12500, 0, "Betalning"),
    ("1510", 0, 12500, "Betalning"),
  ]


async def test_returns_400_when_custom_lines_are_unbalanced(client: httpx.AsyncClient, session: AsyncSession, w: World) -> None:
  await settings(session, w)
  inv = await invoice(session, w, customer=False)
  res = await mark_paid(client, inv, {"payment_date": "2025-03-17", "lines": lines(("1920", 12500, 0), ("1510", 0, 10000))})
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "INVOICE_PAID_LINES_UNBALANCED"
  assert w.created == []


async def test_returns_400_when_custom_lines_balance_only_before_each_line_is_rounded(client: httpx.AsyncClient, session: AsyncSession, w: World) -> None:
  await settings(session, w)
  inv = await invoice(session, w, customer=False)
  body = {"payment_date": "2025-03-17", "lines": lines(("1920", 100.004, 0), ("1930", 100.004, 0), ("1510", 0, 200.01))}
  res = await mark_paid(client, inv, body)
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "INVOICE_PAID_LINES_UNBALANCED"
  assert w.created == []


async def test_returns_400_when_body_has_invalid_schema_eg_bad_account_number(client: httpx.AsyncClient, session: AsyncSession, w: World) -> None:
  inv = await invoice(session, w)
  res = await mark_paid(client, inv, {"payment_date": "2025-03-17", "lines": lines(("XXXX", 12500, 0))})
  assert res.status_code == 400
  assert res.json()["error"] == "Ogiltig förfrågan"


# ── duplicate-payment guard ──


async def test_returns_409_invoice_paid_likely_duplicate_when_an_unlinked_transaction_matches(
  client: httpx.AsyncClient, session: AsyncSession, w: World
) -> None:
  inv = await invoice(session, w)
  tx = await bank_row(session, w, amount=12500, description="Inbetalning Test AB", merchant_name="Test AB")
  res = await mark_paid(client, inv)
  assert res.status_code == 409
  error = res.json()["error"]
  assert error["code"] == "INVOICE_PAID_LIKELY_DUPLICATE"
  assert len(error["details"]["candidates"]) == 1
  assert error["details"]["candidates"][0]["id"] == str(tx)
  assert error["details"]["candidates"][0]["match_reason"] == "name_amount_fuzzy"
  assert w.payment_calls == []


async def test_proceeds_when_force_true_even_with_candidates_present(client: httpx.AsyncClient, session: AsyncSession, w: World) -> None:
  await settings(session, w)
  inv = await invoice(session, w)
  await bank_row(session, w, amount=12500, description="Inbetalning Test AB", merchant_name="Test AB")
  res = await mark_paid(client, inv, {"force": True})
  assert res.status_code == 200, res.text
  assert res.json()["success"] is True
  # force=true short-circuits the guard.
  assert w.guard_calls == []
  assert w.payment_calls


async def test_skips_duplicate_guard_on_partial_payment_lines_total_lt_remaining(client: httpx.AsyncClient, session: AsyncSession, w: World) -> None:
  await settings(session, w)
  inv = await invoice(session, w)
  await bank_row(session, w, amount=5000, description="Inbetalning Test AB", merchant_name="Test AB")
  res = await mark_paid(client, inv, {"lines": lines(("1930", 5000, 0), ("1510", 0, 5000))})
  assert res.status_code == 200, res.text
  body = res.json()
  assert w.guard_calls == []
  assert body["journal_entry_id"] == w.created_ids[0]
  # A 5000 payment on a 12500 invoice: partially_paid, remaining 7500.
  assert (body["status"], body["paid_amount"], body["remaining_amount"], body["paid_at"]) == ("partially_paid", 5000, 7500, None)


async def test_accepts_an_oresavrundning_overshoot_rounded_att_betala_settles_the_invoice_in_full(
  client: httpx.AsyncClient, session: AsyncSession, w: World
) -> None:
  # Stored with öre (1234.75); the customer pays the PDF's rounded 1235.00 and 3740 carries the 0.25 residual.
  await settings(session, w)
  inv = await invoice(session, w, customer=False, total=Decimal("1234.75"), remaining_amount=Decimal("1234.75"))
  res = await mark_paid(client, inv, {"lines": lines(("1930", 1235, 0), ("1510", 0, 1234.75), ("3740", 0, 0.25))})
  assert res.status_code == 200, res.text
  body = res.json()
  assert (body["success"], body["status"], body["paid_amount"], body["remaining_amount"]) == (True, "paid", 1234.75, 0)
  assert body["journal_entry_id"] == w.created_ids[0]


async def test_accepts_a_partially_paid_invoice_and_closes_it_with_a_bank_less_ore_write_off_1717(
  client: httpx.AsyncClient, session: AsyncSession, w: World
) -> None:
  await settings(session, w)
  inv = await invoice(
    session, w, customer=False, status="partially_paid", total=Decimal("12500.4"), paid_amount=Decimal(12500), remaining_amount=Decimal("0.4")
  )
  res = await mark_paid(client, inv, {"lines": lines(("3740", 0.4, 0), ("1510", 0, 0.4))})
  assert res.status_code == 200, res.text
  body = res.json()
  assert (body["success"], body["status"], body["paid_amount"], body["remaining_amount"]) == (True, "paid", 12500.4, 0)
  assert body["journal_entry_id"] == w.created_ids[0]


async def test_returns_400_match_amount_exceeds_remaining_when_custom_lines_overpay_the_invoice(
  client: httpx.AsyncClient, session: AsyncSession, w: World
) -> None:
  # The overpayment guard rejects BEFORE any journal entry is created.
  await settings(session, w)
  inv = await invoice(session, w, customer=False)
  res = await mark_paid(client, inv, {"lines": lines(("1930", 15000, 0), ("1510", 0, 15000))})
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "MATCH_AMOUNT_EXCEEDS_REMAINING"
  assert w.created == [] and w.payment_calls == []


# ── ROT/RUT ──


ROT_CASH_LINES = lines(("1930", 86800, 0), ("1513", 37200, 0), ("3001", 0, 99200), ("2611", 0, 24800))


async def test_accepts_the_kontantmetoden_rot_payment_entry_the_1513_leg_is_not_customer_money(
  client: httpx.AsyncClient, session: AsyncSession, w: World
) -> None:
  # Total 124 000, 30 % deduction 37 200, remaining stored net (86 800): summing all debits used to trip the guard.
  await settings(session, w, "cash")
  inv = await invoice(
    session,
    w,
    customer=False,
    subtotal=Decimal(99200),
    vat_amount=Decimal(24800),
    total=Decimal(124000),
    deduction_total=Decimal(37200),
    remaining_amount=Decimal(86800),
  )
  res = await mark_paid(client, inv, {"payment_date": "2026-08-29", "lines": ROT_CASH_LINES})
  assert res.status_code == 200, res.text
  body = res.json()
  assert (body["success"], body["status"], body["paid_amount"], body["remaining_amount"]) == (True, "paid", 86800, 0)
  assert body["journal_entry_id"] == w.created_ids[0]
  # The verifikat still books the FULL entry including the 1513 leg.
  assert [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in w.created[0]["lines"]] == [
    (line["account_number"], line["debit_amount"], line["credit_amount"]) for line in ROT_CASH_LINES
  ]


async def test_rejects_the_cash_shaped_1513_lines_on_a_rot_invoice_already_booked_at_send(client: httpx.AsyncClient, session: AsyncSession, w: World) -> None:
  # 1513 was debited at registration: the exclusion is off, so the gross 124 000 trips the guard against 86 800.
  await settings(session, w)
  inv = await invoice(session, w, customer=False, total=Decimal(124000), deduction_total=Decimal(37200), remaining_amount=Decimal(86800))
  registration = await posted_voucher(session, w)
  await session.execute(text("UPDATE invoices SET journal_entry_id = :je WHERE id = :id"), {"je": registration, "id": inv})
  w.created.clear()
  res = await mark_paid(client, inv, {"lines": ROT_CASH_LINES})
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "MATCH_AMOUNT_EXCEEDS_REMAINING"
  assert w.created == []


async def test_still_rejects_when_the_bank_leg_alone_overpays_a_rot_invoice(client: httpx.AsyncClient, session: AsyncSession, w: World) -> None:
  await settings(session, w)
  inv = await invoice(session, w, customer=False, total=Decimal(124000), deduction_total=Decimal(37200), remaining_amount=Decimal(86800))
  res = await mark_paid(client, inv, {"lines": lines(("1930", 90000, 0), ("1513", 37200, 0), ("3001", 0, 127200))})
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "MATCH_AMOUNT_EXCEEDS_REMAINING"
  assert w.created == []


# ── candidate ranking ──


async def test_surfaces_ocr_exact_match_reason_when_tx_reference_normalizes_to_invoice_number(
  client: httpx.AsyncClient, session: AsyncSession, w: World
) -> None:
  inv = await invoice(session, w, invoice_number="2026-0042")
  await bank_row(session, w, amount=12500, description="Insättning", merchant_name="Test AB", reference="2026 0042")
  res = await mark_paid(client, inv)
  assert res.status_code == 409
  error = res.json()["error"]
  assert error["code"] == "INVOICE_PAID_LIKELY_DUPLICATE"
  assert error["details"]["candidates"][0]["match_reason"] == "ocr_exact"


async def test_ranks_ocr_exact_ahead_of_name_amount_fuzzy_when_multiple_candidates_match(client: httpx.AsyncClient, session: AsyncSession, w: World) -> None:
  inv = await invoice(session, w, invoice_number="2026-0042")
  by_name = await bank_row(session, w, amount=12500, description="Inbetalning Test AB", merchant_name="Test AB", tx_date=TODAY - timedelta(days=2))
  by_ocr = await bank_row(
    session, w, amount=12500, description="Inbetalning Test AB", merchant_name="Test AB", reference="2026-0042", tx_date=TODAY - timedelta(days=3)
  )
  res = await mark_paid(client, inv)
  assert res.status_code == 409
  candidates = res.json()["error"]["details"]["candidates"]
  assert (candidates[0]["id"], candidates[0]["match_reason"]) == (str(by_ocr), "ocr_exact")
  assert (candidates[1]["id"], candidates[1]["match_reason"]) == (str(by_name), "name_amount_fuzzy")


async def test_falls_back_to_auto_generation_when_lines_are_not_provided(client: httpx.AsyncClient, session: AsyncSession, w: World) -> None:
  await settings(session, w)
  inv = await invoice(session, w)
  res = await mark_paid(client, inv, {"payment_date": "2025-03-17"})
  assert res.status_code == 200, res.text
  assert res.json()["journal_entry_id"]
  assert len(w.payment_calls) == 1
  # The helper posted through the engine itself; the route never handed the engine lines of its own.
  assert w.created_ids == [res.json()["journal_entry_id"]]
  assert w.created[0]["source_type"] == "invoice_paid"


# ── foreign currency: total / paid / remaining in INVOICE currency, custom lines in SEK ──


async def eur_invoice(session: AsyncSession, w: World, *, rate: Any = Decimal("11.4967"), customer: bool = True) -> UUID:
  return await invoice(
    session,
    w,
    customer=customer,
    currency="EUR",
    exchange_rate=rate,
    subtotal=Decimal(800),
    vat_amount=Decimal(200),
    total=Decimal(1000),
    remaining_amount=Decimal(1000),
  )


async def test_converts_a_sek_custom_line_payment_to_invoice_currency_before_touching_the_ledger_eur_partial(
  client: httpx.AsyncClient, session: AsyncSession, w: World
) -> None:
  # 5 748,35 kr at 11,4967 is exactly 500 EUR: a genuine partial, so the duplicate guard never probes.
  await settings(session, w)
  inv = await eur_invoice(session, w)
  res = await mark_paid(client, inv, {"lines": lines(("1930", 5748.35, 0), ("1510", 0, 5748.35))})
  assert res.status_code == 200, res.text
  body = res.json()
  assert body["status"] == "partially_paid"
  # Both in EUR, never 5 748,35 and never a negative remainder.
  assert (body["paid_amount"], body["remaining_amount"]) == (500, 500)
  assert body["journal_entry_id"] == w.created_ids[0]
  assert w.guard_calls == []
  # 500 EUR is still owed: invoice.paid means fully paid.
  assert w.paid_events() == []


async def test_emits_invoice_paid_once_with_the_invoice_currency_amount_when_sek_lines_settle_a_eur_invoice_in_full(
  client: httpx.AsyncClient, session: AsyncSession, w: World
) -> None:
  await settings(session, w)
  inv = await eur_invoice(session, w)
  res = await mark_paid(client, inv, {"lines": lines(("1930", 11496.7, 0), ("1510", 0, 11496.7))})
  assert res.status_code == 200, res.text
  assert res.json()["status"] == "paid"
  assert len(w.guard_calls) == 1  # both currency sweeps ran and found nothing
  paid = w.paid_events()
  assert len(paid) == 1
  assert paid[0].payload.payment_amount == 1000
  assert (paid[0].payload.invoice["status"], paid[0].payload.invoice["remaining_amount"]) == ("paid", 0)


async def test_still_runs_the_duplicate_guard_when_the_converted_sek_lines_settle_a_eur_invoice_in_full(
  client: httpx.AsyncClient, session: AsyncSession, w: World
) -> None:
  # A kronor bank row of the EUR payment's SEK magnitude: kept by the SEK sweep, so the advisory fires.
  inv = await eur_invoice(session, w)
  tx = await bank_row(session, w, amount=11496.7, description="Inbetalning Test AB", merchant_name="Test AB")
  res = await mark_paid(client, inv, {"lines": lines(("1930", 11496.7, 0), ("1510", 0, 11496.7))})
  assert res.status_code == 409
  error = res.json()["error"]
  assert error["code"] == "INVOICE_PAID_LIKELY_DUPLICATE"
  assert error["details"]["candidates"][0]["id"] == str(tx)
  assert w.created == []


async def test_returns_400_match_invoice_booking_rate_missing_when_a_eur_invoice_carries_no_exchange_rate(
  client: httpx.AsyncClient, session: AsyncSession, w: World
) -> None:
  inv = await eur_invoice(session, w, rate=None, customer=False)
  res = await mark_paid(client, inv, {"lines": lines(("1930", 11496.7, 0), ("1510", 0, 11496.7))})
  assert res.status_code == 400
  # Same code the bank-match path raises for the same condition (lib/bookkeeping/invoice-payment-lines.ts).
  assert res.json()["error"]["code"] == "MATCH_INVOICE_BOOKING_RATE_MISSING"
  assert w.created == [] and w.payment_calls == []


async def test_refuses_a_sub_remaining_sek_payment_on_a_rate_less_eur_invoice_instead_of_booking_kronor_as_euro(
  client: httpx.AsyncClient, session: AsyncSession, w: World
) -> None:
  inv = await eur_invoice(session, w, rate=None, customer=False)
  res = await mark_paid(client, inv, {"lines": lines(("1930", 500, 0), ("1510", 0, 500))})
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "MATCH_INVOICE_BOOKING_RATE_MISSING"
  assert w.created == []


async def test_leaves_a_rate_less_eur_invoice_payable_when_no_custom_lines_are_supplied(client: httpx.AsyncClient, session: AsyncSession, w: World) -> None:
  # The default path pays remaining_amount, already in invoice currency: no conversion, no rate needed. The TS mocked
  # the payment helper; the real one refuses a rate-less foreign invoice, so the voucher is posted beside it.
  await settings(session, w)
  inv = await eur_invoice(session, w, rate=None, customer=False)
  w.payment_result = "posted"
  res = await mark_paid(client, inv)
  assert res.status_code == 200, res.text
  body = res.json()
  assert (body["status"], body["paid_amount"], body["remaining_amount"]) == ("paid", 1000, 0)


# ── SEK lines against what 1510 carries: a NOK invoice, where one öre is more than a cent ──


@pytest.mark.parametrize(
  ("total", "rate", "carried", "sek", "paid", "left"),
  [
    # 120.23 / 0.9512 is 126.40, over the 126.39 owed: at the rate it read as an overpayment.
    pytest.param("126.39", "0.9512", "120.23", 120.23, 126.39, 0, id="pays_the_whole_remainder_when_the_rows_clear_the_ledger_figure"),
    # 126.37 / 0.9512 is 132.85, a cent under the 132.86 owed.
    pytest.param("132.86", "0.9512", "126.37", 126.37, 132.86, 0, id="pays_the_whole_remainder_when_the_rate_reads_a_cent_short"),
    # A rättelse left 5 750 on 1510 for 500 NOK at 11: half of that is 250 NOK, not 261.36.
    pytest.param("500", "11", "5750", 2875, 250, 250, id="takes_rows_short_of_the_ledger_as_their_share_of_it"),
    pytest.param("500", "11", None, 2750, 250, 250, id="reads_the_rows_at_the_rate_when_the_ledger_cannot_say"),
  ],
)
async def test_sek_lines_against_what_1510_carries(
  client: httpx.AsyncClient, session: AsyncSession, w: World, total: str, rate: str, carried: str | None, sek: float, paid: float, left: float
) -> None:
  await settings(session, w)
  inv = await invoice(session, w, currency="NOK", exchange_rate=Decimal(rate), total=Decimal(total), remaining_amount=Decimal(total))
  if carried is not None:
    issue = await posted_entry(session, w, Line("1510", debit_amount=Decimal(carried)), Line("3001", credit_amount=Decimal(carried)))
    await session.execute(text("UPDATE invoices SET journal_entry_id = :je WHERE id = :id"), {"je": issue, "id": inv})
  res = await mark_paid(client, inv, {"lines": lines(("1930", sek, 0), ("1510", 0, sek))})
  assert res.status_code == 200, res.text
  body = res.json()
  assert (body["status"], body["paid_amount"], body["remaining_amount"]) == ("partially_paid" if left else "paid", paid, left)


async def test_refuses_to_mark_a_quote_paid_an_offert_is_not_a_claim(client: httpx.AsyncClient, session: AsyncSession, w: World) -> None:
  quote = await invoice(session, w, document_type="quote", quote_status="accepted", invoice_number="O-1")
  res = await mark_paid(client, quote)
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "INVOICE_QUOTE_NOT_PAYABLE"
  assert w.payment_calls == []


# Issue #2019: the manual flow flipped the invoice to paid without an invoice_payments row, so the kontantmetod
# cut-off saw no payment date and re-booked the paid invoice as a fordran at bokslut.
async def test_records_the_manual_payment_in_invoice_payments_with_the_voucher_and_no_bank_transaction(
  client: httpx.AsyncClient, session: AsyncSession, w: World
) -> None:
  await settings(session, w, "cash")
  inv = await invoice(session, w)
  res = await mark_paid(client, inv, {"payment_date": "2026-08-28"})
  assert res.status_code == 200, res.text
  rows = (await session.execute(text("SELECT * FROM invoice_payments WHERE invoice_id = :i"), {"i": inv})).mappings().all()
  assert len(rows) == 1
  row = rows[0]
  assert (row["user_id"], row["company_id"], row["invoice_id"], row["payment_date"], row["amount"], row["currency"]) == (
    w.user_id,
    w.company,
    inv,
    date(2026, 8, 28),
    Decimal(12500),
    "SEK",
  )
  assert str(row["journal_entry_id"]) == res.json()["journal_entry_id"]
  assert row["transaction_id"] is None


async def test_defaults_the_payment_date_to_the_swedish_calendar_day_not_the_utc_one(
  client: httpx.AsyncClient, session: AsyncSession, w: World, monkeypatch: pytest.MonkeyPatch
) -> None:
  # 00:30 in Stockholm on 15 June is still 14 June in UTC.
  real = dates.today_iso_stockholm
  monkeypatch.setattr(payment_endpoints, "today_iso_stockholm", lambda: real(datetime(2026, 6, 14, 22, 30, tzinfo=UTC)))
  await settings(session, w, "cash")
  inv = await invoice(session, w)
  res = await mark_paid(client, inv)
  assert res.status_code == 200, res.text
  payment_date = (await session.execute(text("SELECT payment_date FROM invoice_payments WHERE invoice_id = :i"), {"i": inv})).scalar_one()
  assert payment_date == date(2026, 6, 15)
