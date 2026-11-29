"""Port of src/app/api/invoices/[id]/mark-paid/__tests__/route.test.ts (34): POST /invoices/{id}/mark-paid.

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
from api.events.bus import event_bus
from api.invoices import payment_endpoints
from api.invoices import service as invoices_service
from api.models.user import User
from api.tests.bookkeeping import invoice_fakes
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs, insert_accounts
from api.tests.fixtures.pg import Line, Seeded, insert_fiscal_period, insert_posted_journal_entry
from api.tests.invoicing.conftest import insert_customer, insert_invoice, invoice_row, upsert_settings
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
  await insert_accounts(session, company_id, user.id, "1510", "1513", "1920", "1930", "2611", "3001", "3740", "3960", "7960")
  await insert_fiscal_period(session, user.id, company_id)
  await insert_fiscal_period(session, user.id, company_id, period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), name="2025")
  return company_id


async def settings(session: AsyncSession, w: World, method: str = "accrual") -> None:
  await upsert_settings(session, w.company, w.user_id, accounting_method=method, entity_type="enskild_firma")


async def posted_voucher(session: AsyncSession, w: World, amount: Decimal = Decimal(12500)) -> str:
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
    lines=(Line("1930", debit_amount=amount), Line("1510", credit_amount=amount)),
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


async def test_rejects_a_sent_credit_note_before_booking_a_payment(client: httpx.AsyncClient, session: AsyncSession, w: World) -> None:
  original = await invoice(session, w, invoice_number="F-2024000")
  inv = await invoice(session, w, credited_invoice_id=original, invoice_number="F-2024002")
  res = await mark_paid(client, inv)
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "INVOICE_PAID_NOT_PAYABLE"
  assert w.payment_calls == [] and w.cash_calls == [] and w.created == []


async def test_rejects_an_original_invoice_while_an_active_credit_note_draft_exists(client: httpx.AsyncClient, session: AsyncSession, w: World) -> None:
  inv = await invoice(session, w)
  await invoice(session, w, status="draft", invoice_number=None, credited_invoice_id=inv, creation_complete=True)
  res = await mark_paid(client, inv)
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "INVOICE_PAID_NOT_PAYABLE"
  assert w.payment_calls == []


# ── generated entries ──


async def test_marks_sent_invoice_as_paid_with_accrual_method(client: httpx.AsyncClient, session: AsyncSession, w: World) -> None:
  await settings(session, w)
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
  _, company_arg, user_arg, inv_arg, date_arg, fx_diff, customer_name, payment_amount, settlement = call
  assert (str(company_arg), str(user_arg), inv_arg["id"], date_arg) == (str(w.company), str(w.user_id), str(inv), "2026-05-12")
  assert (fx_diff, customer_name, payment_amount) == (None, "Test AB", None)  # full settle
  assert settlement == "1930"  # no chosen payee account, so the default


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
  inv = await invoice(session, w, status="overdue")
  res = await mark_paid(client, inv)
  assert res.status_code == 200, res.text
  body = res.json()
  assert body["success"] is True
  [call] = w.cash_calls
  _, company_arg, user_arg, inv_arg, _date, entity_type, customer_name, settlement = call
  assert (str(company_arg), str(user_arg), inv_arg["id"], entity_type, customer_name, settlement) == (
    str(w.company),
    str(w.user_id),
    str(inv),
    "enskild_firma",
    "Test AB",
    "1930",
  )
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
