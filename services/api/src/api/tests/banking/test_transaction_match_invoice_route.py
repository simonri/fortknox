"""Port of src/app/api/transactions/[id]/match-invoice/__tests__/route.test.ts (65): POST /transactions/{id}/match-invoice.

The TS mocked the engine (reverseEntry, findFiscalPeriod, createJournalEntry), createInvoiceCashEntry,
findUnresolvableAccounts, fetchExchangeRate, detectDuplicatePaymentVoucher, logMatchEvent,
clearSettledInvoiceSuggestions and the event bus; those seams are replaced the same way here (`MI`, `recorder`). A
mocked engine call answers a real posted verifikat (the route links it, and the foreign keys hold), recorded under
the TS's label (`mi.ids['je-1']`). The transaction, invoice (makeInvoice's defaults), settings and cash accounts are
database rows; planInvoicePayment and the payment-row writer run their TS behavior while they are invoicing stubs.
cancelOrphanedEntry is recorded (`mi.cancelled`); the booked-row gate (decideBankRowRebooking) reads real rows.

The cases marked AT_PIN hold the route to bookCustomerBankMatch at f55bc8614, which match-invoice/route.ts brings.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.accounts import account_validation
from api.bookkeeping import engine, invoice_entries
from api.currency import riksbanken
from api.invoices import service as invoices
from api.models.user import User
from api.tests.banking.categorize_fakes import posted_entry, set_settings
from api.tests.banking.conftest import fetch_row, insert_cash_account, insert_transaction, refuse, replica
from api.tests.banking.match_fakes import Recorder, insert_invoice, recorder
from api.tests.ledger.conftest import anonymous, insert_entry, insert_period
from api.tests.port_manifest import behind_pin
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio
__all__ = ["recorder"]

AT_PIN = behind_pin("files", "src/app/api/transactions/[id]/match-invoice/route.ts", "the match books through bookCustomerBankMatch (banking.delta.02)")


@dataclass
class MI:
  session: AsyncSession
  company: UUID
  user: User
  duplicate: Any = None
  unresolvable: list[str] = field(default_factory=list)
  fiscal_period: Any = "fp-1"
  rate: Any = None
  entry_label: str = "je-1"
  cash_entry_label: str = "je-cash"
  reverse_error: Exception | None = None
  # createJournalEntry's answer: a real verifikat ("real"), an exception it rejects with, or None (no id).
  entry_answer: Any = "real"
  order: list[str] = field(default_factory=list)
  ids: dict[str, str] = field(default_factory=dict)
  created: list[Any] = field(default_factory=list)
  cash_created: list[Any] = field(default_factory=list)
  cash_options: list[Any] = field(default_factory=list)
  reversed: list[Any] = field(default_factory=list)
  cancelled: list[tuple[str, str, str]] = field(default_factory=list)
  unresolvable_calls: list[Any] = field(default_factory=list)
  rate_calls: list[Any] = field(default_factory=list)

  async def real_entry(self, label: str, lines: list[tuple[str, Any, Any]] | None = None) -> dict[str, Any]:
    """A posted verifikat for the mocked engine to answer; with `lines`, those (so the bank-anchor trigger finds the
    settlement account's leg when the payment row and the transaction link to it)."""
    entry_id = str(await posted_entry(self.session, self.company, self.user, lines))
    self.ids[label] = entry_id
    return {"id": entry_id}


@pytest.fixture
def mi(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, company: UUID, user: User) -> MI:
  m = MI(session, company, user)

  async def detect(_session: Any, args: Any) -> Any:
    if isinstance(m.duplicate, Exception):
      raise m.duplicate
    return m.duplicate

  async def unresolvable(_session: Any, company_id: Any, numbers: Any) -> list[str]:
    m.unresolvable_calls.append(list(numbers))
    return m.unresolvable

  async def find_fiscal_period(_session: Any, company_id: Any, day: str) -> Any:
    return m.fiscal_period

  async def create_journal_entry(_session: Any, company_id: Any, user_id: Any, input_: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
    m.created.append((str(company_id), str(user_id), input_))
    m.order.append("create")
    if isinstance(m.entry_answer, Exception):
      raise m.entry_answer
    if m.entry_answer is None:
      return None
    lines = [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in input_["lines"]]
    return await m.real_entry(m.entry_label, lines)

  async def create_invoice_cash_entry(_session: Any, company_id: Any, user_id: Any, invoice: Any, *args: Any, **kwargs: Any) -> Any:
    # The posting context and the options come after the eight arguments the cases read.
    m.cash_created.append((str(company_id), str(user_id), invoice, *args[:5]))
    m.cash_options.append(kwargs["options"] if "options" in kwargs else next(iter(args[7:]), None))
    settlement, bank_row = args[3], args[4]
    amount = abs(float(bank_row["amount"]))
    return await m.real_entry(m.cash_entry_label, [(settlement, amount, 0), ("3001", 0, amount)])

  async def reverse_entry(_session: Any, company_id: Any, user_id: Any, entry_id: Any, *args: Any, **kwargs: Any) -> Any:
    m.reversed.append((str(company_id), str(user_id), str(entry_id)))
    m.order.append("reverse")
    if m.reverse_error:
      raise m.reverse_error
    return await m.real_entry("je-storno")

  async def cancel_orphaned_entry(_session: Any, company_id: Any, user_id: Any, entry_id: Any, **_kwargs: Any) -> None:
    m.cancelled.append((str(company_id), str(user_id), str(entry_id)))

  async def fetch_exchange_rate(currency: str, day: str | None = None, session: Any = None) -> Any:
    m.rate_calls.append((currency, day))
    return m.rate

  monkeypatch.setattr(invoices, "detect_duplicate_payment_voucher", detect)
  monkeypatch.setattr(account_validation, "find_unresolvable_accounts", unresolvable)
  monkeypatch.setattr(engine, "find_fiscal_period", find_fiscal_period)
  monkeypatch.setattr(engine, "create_journal_entry", create_journal_entry)
  monkeypatch.setattr(engine, "reverse_entry", reverse_entry)
  monkeypatch.setattr(engine, "cancel_orphaned_entry", cancel_orphaned_entry)
  monkeypatch.setattr(invoice_entries, "create_invoice_cash_entry", create_invoice_cash_entry)
  monkeypatch.setattr(riksbanken, "fetch_exchange_rate", fetch_exchange_rate)
  return m


async def tx(session: AsyncSession, company: UUID, user: User, amount: Any = 12500, *, tx_date: date = date(2024, 6, 15), **columns: Any) -> UUID:
  async with replica(session):
    return await insert_transaction(session, company, user.id, amount=amount, tx_date=tx_date, **columns)


async def accrual(session: AsyncSession, company: UUID, method: str = "accrual") -> None:
  await set_settings(session, company, accounting_method=method, entity_type="enskild_firma")


def match(client: httpx.AsyncClient, tx_id: Any, invoice_id: Any, **body: Any) -> Any:
  return client.post(f"/transactions/{tx_id}/match-invoice", json={"invoice_id": str(invoice_id), **body})


def lines_of(mi: MI) -> list[dict[str, Any]]:
  return mi.created[0][2]["lines"]


def amounts(mi: MI) -> list[tuple[str, float, float]]:
  return [(line["account_number"], float(line["debit_amount"]), float(line["credit_amount"])) for line in lines_of(mi)]


async def issued(session: AsyncSession, company: UUID, user: User, receivable: Any, credited: list[tuple[str, Any]]) -> UUID:
  """The invoice's own verifikat (2024): `receivable` SEK on 1510 against `credited`."""
  period = await insert_period(session, company, user.id, start=date(2024, 1, 1), end=date(2024, 12, 31))
  entry, _ = await insert_entry(
    session, company, user.id, period, [("1510", receivable, 0), *((account, 0, amount) for account, amount in credited)], entry_date=date(2024, 6, 1)
  )
  return entry


def has_line(lines: list[dict[str, Any]], account: str, **amounts: float) -> bool:
  return any(line["account_number"] == account and all(float(line[k]) == v for k, v in amounts.items()) for line in lines)


async def payments(session: AsyncSession, invoice_id: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(text("SELECT * FROM invoice_payments WHERE invoice_id = :i ORDER BY created_at"), {"i": invoice_id})
  return [dict(r) for r in rows.mappings().all()]


class TestGuards:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    res = await anonymous(app, "POST", "/transactions/tx-1/match-invoice", json={"invoice_id": str(uuid4())})
    assert res.status_code == 401
    assert res.json() == {"error": "Unauthorized"}

  async def test_returns_400_when_invoice_id_is_missing(self, client: httpx.AsyncClient, company: UUID, mi: MI) -> None:
    res = await client.post(f"/transactions/{uuid4()}/match-invoice", json={})
    assert res.status_code == 400
    assert res.json()["error"].startswith("Valideringsfel: ")
    assert "invoice_id" in res.json()["error"]

  async def test_returns_404_when_transaction_not_found(self, client: httpx.AsyncClient, company: UUID, mi: MI) -> None:
    res = await match(client, uuid4(), uuid4())
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "TX_CATEGORIZE_TX_NOT_FOUND"

  async def test_returns_400_when_transaction_is_an_expense(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI) -> None:
    t = await tx(session, company, user, -500)
    res = await match(client, t, uuid4())
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "MATCH_INVOICE_NOT_INCOME"

  async def test_returns_400_when_transaction_is_already_linked_to_an_invoice(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI
  ) -> None:
    t = await tx(session, company, user, invoice_id=uuid4())
    res = await match(client, t, uuid4())
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "MATCH_INVOICE_TX_ALREADY_LINKED"

  async def test_returns_404_when_invoice_not_found(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI) -> None:
    t = await tx(session, company, user)
    res = await match(client, t, uuid4())
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "MATCH_INVOICE_NOT_FOUND"

  async def test_returns_400_when_matching_against_a_proforma(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI
  ) -> None:
    t = await tx(session, company, user)
    inv = await insert_invoice(session, company, user.id, status="sent", document_type="proforma")
    res = await match(client, t, inv)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "MATCH_INVOICE_NOT_INVOICE_TYPE"

  async def test_rejects_matching_an_original_invoice_with_an_active_credit_note_draft(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI
  ) -> None:
    t = await tx(session, company, user)
    inv = await insert_invoice(session, company, user.id, status="sent", total=12500)
    await insert_invoice(
      session, company, user.id, status="draft", total=-100, remaining_amount=-100, credited_invoice_id=inv, invoice_number=None, creation_complete=True
    )
    res = await match(client, t, inv)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "MATCH_INVOICE_CREDIT_NOTE"
    assert mi.created == []

  async def test_returns_400_before_booking_when_matching_against_a_credit_note(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI
  ) -> None:
    t = await tx(session, company, user)
    original = await insert_invoice(session, company, user.id, status="sent", invoice_number="F-0")
    credit = await insert_invoice(session, company, user.id, status="sent", total=-1000, remaining_amount=-1000, credited_invoice_id=original)
    res = await match(client, t, credit)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "MATCH_INVOICE_CREDIT_NOTE"
    assert mi.created == []
    assert mi.cash_created == []

  async def test_returns_400_when_invoice_is_not_in_unpaid_state(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI
  ) -> None:
    t = await tx(session, company, user)
    inv = await insert_invoice(session, company, user.id, status="paid")
    res = await match(client, t, inv)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "MATCH_INVOICE_NOT_OPEN"


class TestCrossCurrency:
  @AT_PIN
  async def test_a_full_settlement_clears_what_1510_carries_the_rate_would_strand_an_ore_on_the_paid_invoice(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    # 176.70 EUR at 11.123 is 1965.43; the registration left 1965.44 on 1510.
    t = await tx(session, company, user, 1965.43, tx_date=date(2026, 5, 30))
    registration = await issued(session, company, user, 1965.44, [("3001", 1965.44)])
    inv = await insert_invoice(
      session,
      company,
      user.id,
      status="sent",
      currency="EUR",
      exchange_rate=11.123,
      total=176.7,
      remaining_amount=176.7,
      paid_amount=0,
      journal_entry_id=registration,
    )
    await accrual(session, company)
    mi.rate = {"currency": "EUR", "rate": 11.123, "date": "2026-05-30"}
    res = await match(client, t, inv)
    assert res.status_code == 200, res.text
    assert {("1930", 1965.43, 0), ("1510", 0, 1965.44), ("7960", 0.01, 0)} <= set(amounts(mi))

  async def test_converts_sek_tx_via_riksbanken_rate_posts_fx_diff_verifikat(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    t = await tx(session, company, user, 1000, tx_date=date(2026, 5, 30))
    inv = await insert_invoice(session, company, user.id, status="sent", currency="USD", exchange_rate=9.3, total=140, remaining_amount=140, paid_amount=0)
    await accrual(session, company)
    mi.rate = {"currency": "USD", "rate": 10.45, "date": "2026-05-30"}
    mi.entry_label = "je-fx"
    res = await match(client, t, inv)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["success"] is True
    assert body["invoice_status"] == "partially_paid"
    assert body["paid_amount"] == pytest.approx(95.69, abs=0.05)
    assert body["remaining_amount"] == pytest.approx(44.31, abs=0.05)
    assert mi.created[0][2]["source_type"] == "invoice_paid"
    lines = lines_of(mi)
    assert has_line(lines, "1930", debit_amount=1000)
    assert has_line(lines, "1510")
    assert has_line(lines, "3960")
    matched = [e for e in recorder.match_log if e[2] == "matched"]
    assert (matched[0][0], matched[0][1]) == (str(user.id), str(t))
    assert matched[0][3]["newState"]["rate_source"] == "riksbanken"
    assert matched[0][3]["newState"]["exchange_rate"] == 10.45

  async def test_returns_400_fx_rate_unavailable_when_riksbanken_fails_and_no_manual_rate(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI
  ) -> None:
    t = await tx(session, company, user, 1000, tx_date=date(2026, 5, 30))
    inv = await insert_invoice(session, company, user.id, status="sent", currency="USD", exchange_rate=9.3, total=140, remaining_amount=140)
    mi.rate = None
    res = await match(client, t, inv)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "MATCH_INVOICE_FX_RATE_UNAVAILABLE"

  async def test_manual_exchange_rate_succeeds_when_riksbanken_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    t = await tx(session, company, user, 1000, tx_date=date(2026, 5, 30))
    inv = await insert_invoice(session, company, user.id, status="sent", currency="USD", exchange_rate=9.3, total=140, remaining_amount=140, paid_amount=0)
    await accrual(session, company)
    mi.rate = None
    res = await match(client, t, inv, manual_exchange_rate=10.5)
    assert res.status_code == 200, res.text
    assert mi.rate_calls == []
    assert mi.created
    matched = [e for e in recorder.match_log if e[2] == "matched"]
    assert (matched[0][3]["newState"]["rate_source"], matched[0][3]["newState"]["exchange_rate"]) == ("manual", 10.5)


class TestSettlement:
  async def test_matches_transaction_to_invoice_with_accrual_method_full_payment(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    t = await tx(session, company, user)
    inv = await insert_invoice(session, company, user.id, status="sent", total=12500, remaining_amount=12500, subtotal=10000, vat_amount=2500)
    await accrual(session, company)
    res = await match(client, t, inv)
    assert res.status_code == 200, res.text
    body = res.json()
    assert (body["success"], body["invoice_status"], body["paid_amount"], body["remaining_amount"]) == (True, "paid", 12500, 0)
    assert body["journal_entry_id"] == mi.ids["je-1"]
    assert body["paid_at"] == "2024-06-15T12:00:00Z"
    invoice_row = await fetch_row(session, "invoices", inv)
    assert invoice_row["paid_at"].isoformat() == "2024-06-15T12:00:00+00:00"
    [payment] = await payments(session, inv)
    assert (str(payment["transaction_id"]), payment["payment_date"], float(payment["amount"]), payment["currency"], str(payment["journal_entry_id"])) == (
      str(t),
      date(2024, 6, 15),
      12500.0,
      "SEK",
      mi.ids["je-1"],
    )
    confirmed = [e for e in recorder.events if e.type == "invoice.match_confirmed"][0].payload
    assert (confirmed.invoice["status"], confirmed.invoice["paid_at"], confirmed.invoice["paid_amount"], confirmed.invoice["remaining_amount"]) == (
      "paid",
      "2024-06-15T12:00:00Z",
      12500,
      0,
    )
    assert (confirmed.transaction["invoice_id"], confirmed.transaction["journal_entry_id"]) == (str(inv), mi.ids["je-1"])
    paid = [e for e in recorder.events if e.type == "invoice.paid"]
    assert len(paid) == 1
    assert (paid[0].payload.invoice["id"], paid[0].payload.invoice["status"], paid[0].payload.invoice["remaining_amount"]) == (str(inv), "paid", 0)
    assert (paid[0].payload.payment_amount, paid[0].payload.payment_date, paid[0].payload.user_id, paid[0].payload.company_id) == (
      12500,
      "2024-06-15",
      str(user.id),
      str(company),
    )
    company_arg, user_arg, entry = mi.created[0]
    assert (company_arg, user_arg) == (str(company), str(user.id))
    assert (entry["fiscal_period_id"], entry["entry_date"], entry["source_type"], entry["source_id"]) == ("fp-1", "2024-06-15", "invoice_paid", str(inv))
    assert has_line(entry["lines"], "1930", debit_amount=12500)
    assert has_line(entry["lines"], "1510", credit_amount=12500)

  @AT_PIN
  async def test_the_issue_verifikat_booked_the_oresavrundning_the_whole_krona_payment_clears_what_1510_carries_no_second_3740(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    # crm#1553: the issue verifikat put 1510 at the rounded 1 000 and Cr 3740 0.40. The customer pays 1 000: 1510 goes to
    # zero and the invoice is paid, with nothing more on 3740.
    t = await tx(session, company, user, 1000)
    issue = await issued(session, company, user, 1000, [("3001", 799.68), ("2611", 199.92), ("3740", 0.4)])
    inv = await insert_invoice(
      session,
      company,
      user.id,
      status="sent",
      total=999.6,
      remaining_amount=999.6,
      paid_amount=0,
      subtotal=799.68,
      vat_amount=199.92,
      invoice_number="F-2024003",
      journal_entry_id=issue,
    )
    await accrual(session, company)
    res = await match(client, t, inv)
    assert res.status_code == 200, res.text
    assert (res.json()["invoice_status"], res.json()["remaining_amount"]) == ("paid", 0)
    assert amounts(mi) == [("1930", 1000, 0), ("1510", 0, 1000)]

  async def test_3740_residual_the_invoice_payments_row_carries_the_applied_amount_not_the_cash_received(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    t = await tx(session, company, user, 1000)
    inv = await insert_invoice(
      session,
      company,
      user.id,
      status="sent",
      total=999.6,
      remaining_amount=999.6,
      paid_amount=0,
      subtotal=799.68,
      vat_amount=199.92,
      invoice_number="F-2024002",
    )
    await accrual(session, company)
    res = await match(client, t, inv)
    assert res.status_code == 200, res.text
    body = res.json()
    assert (body["invoice_status"], body["paid_amount"], body["remaining_amount"]) == ("paid", 999.6, 0)
    lines = lines_of(mi)
    assert has_line(lines, "1930", debit_amount=1000)
    assert has_line(lines, "1510", credit_amount=999.6)
    assert has_line(lines, "3740", credit_amount=0.4)
    invoice_row = await fetch_row(session, "invoices", inv)
    assert (invoice_row["status"], float(invoice_row["paid_amount"]), float(invoice_row["remaining_amount"])) == ("paid", 999.6, 0)
    [payment] = await payments(session, inv)
    assert (str(payment["transaction_id"]), float(payment["amount"]), payment["currency"], str(payment["journal_entry_id"])) == (
      str(t),
      999.6,
      "SEK",
      mi.ids["je-1"],
    )

  async def test_supports_partial_payment(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    t = await tx(session, company, user, 5000)
    inv = await insert_invoice(session, company, user.id, status="sent", total=12500, remaining_amount=12500, paid_amount=0)
    await accrual(session, company)
    mi.entry_label = "je-partial"
    res = await match(client, t, inv)
    assert res.status_code == 200, res.text
    body = res.json()
    assert (body["invoice_status"], body["paid_amount"], body["remaining_amount"]) == ("partially_paid", 5000, 7500)
    assert recorder.cleared == []
    assert "invoice.match_confirmed" in recorder.event_types()
    assert "invoice.paid" not in recorder.event_types()

  async def test_retires_the_settled_invoice_suggestion_on_the_other_transactions(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    t = await tx(session, company, user)
    inv = await insert_invoice(session, company, user.id, status="sent", total=12500, remaining_amount=12500, paid_amount=0)
    await accrual(session, company)
    res = await match(client, t, inv)
    assert res.status_code == 200, res.text
    assert recorder.cleared == [(str(company), "invoice", str(inv), {"exceptTransactionId": str(t)})]


class TestKontantmetoden:
  async def test_rejects_a_cash_method_partial_match_on_a_never_booked_invoice(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI
  ) -> None:
    t = await tx(session, company, user, 5000)
    inv = await insert_invoice(session, company, user.id, status="sent", total=12500, remaining_amount=12500, paid_amount=0)
    await accrual(session, company, "cash")
    res = await match(client, t, inv)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "INVOICE_PAID_CASH_PARTIAL_UNSUPPORTED"
    assert mi.created == []
    assert mi.cash_created == []

  async def test_rejects_completing_a_previously_part_paid_never_booked_cash_invoice(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI
  ) -> None:
    t = await tx(session, company, user, 7500)
    inv = await insert_invoice(session, company, user.id, status="partially_paid", total=12500, remaining_amount=7500, paid_amount=5000)
    await accrual(session, company, "cash")
    res = await match(client, t, inv)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "INVOICE_PAID_CASH_PARTIAL_UNSUPPORTED"
    assert mi.cash_created == []

  async def test_kontantmetod_whole_krona_match_books_the_bank_row_and_3740_the_invoice_settles(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    t = await tx(session, company, user, 1235)
    inv = await insert_invoice(
      session, company, user.id, status="sent", total=1234.56, subtotal=987.65, vat_amount=246.91, remaining_amount=1234.56, paid_amount=0
    )
    await accrual(session, company, "cash")
    res = await match(client, t, inv)
    assert res.status_code == 200, res.text
    assert res.json()["invoice_status"] == "paid"
    assert res.json()["journal_entry_id"] == mi.ids["je-cash"]
    assert "3740" in mi.unresolvable_calls[0]
    company_arg, user_arg, _invoice, payment_date, entity_type, customer_name, settlement, bank_row = mi.cash_created[0]
    assert (company_arg, user_arg, payment_date, entity_type, customer_name, settlement) == (
      str(company),
      str(user.id),
      "2024-06-15",
      "enskild_firma",
      "Test AB",
      "1930",
    )
    assert bank_row["id"] == str(t)
    invoice_row = await fetch_row(session, "invoices", inv)
    assert (invoice_row["status"], float(invoice_row["paid_amount"]), float(invoice_row["remaining_amount"])) == ("paid", 1234.56, 0)

  @AT_PIN
  async def test_the_cash_entry_defers_the_deduction_share_of_a_kontantmetod_company(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    # The options argument of createInvoiceCashEntry in the two cash-entry cases (route.test.ts, crm#1301).
    t = await tx(session, company, user)
    inv = await insert_invoice(session, company, user.id, status="sent", total=12500, remaining_amount=12500, paid_amount=0)
    await accrual(session, company, "cash")
    res = await match(client, t, inv)
    assert res.status_code == 200, res.text
    assert mi.cash_options[0]["deferDeductionShare"] is True
    assert mi.cash_options[0].get("feeAccount") is None

  async def test_cash_method_ignores_cash_entry_when_invoice_was_already_booked(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    t = await tx(session, company, user)
    send = await posted_entry(session, company, user)
    inv = await insert_invoice(session, company, user.id, status="sent", total=12500, remaining_amount=12500, paid_amount=0, journal_entry_id=send)
    await accrual(session, company, "cash")
    mi.entry_label = "je-clearing"
    res = await match(client, t, inv)
    assert res.status_code == 200, res.text
    assert res.json()["invoice_status"] == "paid"
    assert mi.created
    assert mi.cash_created == []


class TestSettlementAccount:
  async def test_clearing_entry_credits_the_transactions_own_linked_cash_account_not_1930(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    ca = await insert_cash_account(session, company, ledger_account="1940")
    t = await tx(session, company, user, cash_account_id=ca)
    inv = await insert_invoice(session, company, user.id, status="sent", total=12500, remaining_amount=12500, subtotal=10000, vat_amount=2500)
    await accrual(session, company)
    mi.entry_label = "je-1940"
    res = await match(client, t, inv)
    assert res.status_code == 200, res.text
    assert res.json()["journal_entry_id"] == mi.ids["je-1940"]
    lines = lines_of(mi)
    assert has_line(lines, "1940", debit_amount=12500)
    assert has_line(lines, "1510", credit_amount=12500)
    assert not any(line["account_number"] == "1930" for line in lines)

  async def test_cash_entry_passes_the_transactions_own_linked_cash_account_through_to_create_invoice_cash_entry(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    ca = await insert_cash_account(session, company, ledger_account="1940")
    t = await tx(session, company, user, cash_account_id=ca)
    inv = await insert_invoice(session, company, user.id, status="sent", total=12500, remaining_amount=12500, paid_amount=0)
    await accrual(session, company, "cash")
    mi.cash_entry_label = "je-cash-1940"
    res = await match(client, t, inv)
    assert res.status_code == 200, res.text
    assert res.json()["journal_entry_id"] == mi.ids["je-cash-1940"]
    _c, _u, _invoice, payment_date, entity_type, _name, settlement, bank_row = mi.cash_created[0]
    assert (payment_date, entity_type, settlement, bank_row["id"]) == ("2024-06-15", "enskild_firma", "1940", str(t))

  async def test_falls_back_to_1930_when_the_transaction_has_no_linked_cash_account(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    t = await tx(session, company, user)
    inv = await insert_invoice(session, company, user.id, status="sent", total=12500, remaining_amount=12500)
    await accrual(session, company)
    mi.entry_label = "je-default"
    res = await match(client, t, inv)
    assert res.status_code == 200, res.text
    assert has_line(lines_of(mi), "1930", debit_amount=12500)

  async def test_aborts_with_500_bookkeeping_database_error_mutates_nothing_when_the_cash_accounts_lookup_errors(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    ca = await insert_cash_account(session, company, ledger_account="1940")
    t = await tx(session, company, user, cash_account_id=ca)
    inv = await insert_invoice(session, company, user.id, status="sent", total=12500, remaining_amount=12500)
    await accrual(session, company)
    # The TS queued `{ error: { message: 'connection reset' } }` for the cash_accounts lookup.
    await session.execute(text("ALTER TABLE cash_accounts RENAME COLUMN ledger_account TO ledger_account_gone"))
    res = await match(client, t, inv)
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "BOOKKEEPING_DATABASE_ERROR"
    assert mi.created == []


class TestAmounts:
  async def test_returns_400_match_amount_exceeds_remaining_when_tx_amount_exceeds_invoice_remaining(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI
  ) -> None:
    t = await tx(session, company, user, 12000)
    inv = await insert_invoice(session, company, user.id, status="partially_paid", total=10000, remaining_amount=5000, paid_amount=5000)
    await accrual(session, company)
    res = await match(client, t, inv)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "MATCH_AMOUNT_EXCEEDS_REMAINING"
    details = res.json()["error"]["details"]
    assert (details["transaction_amount"], details["remaining_amount"], details["excess"]) == (12000, 5000, 7000)


@asynccontextmanager
async def update_matches_nothing(session: AsyncSession, table: str) -> AsyncIterator[None]:
  """A concurrent request wins: the guarded UPDATE of `table` matches no row."""
  await session.execute(text("CREATE FUNCTION skip_update() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NULL; END $$"))
  await session.execute(text(f"CREATE TRIGGER skip_update BEFORE UPDATE ON {table} FOR EACH ROW EXECUTE FUNCTION skip_update()"))
  try:
    yield
  finally:
    await session.execute(text(f"DROP TRIGGER skip_update ON {table}"))
    await session.execute(text("DROP FUNCTION skip_update()"))


CANDIDATE_UUID = "550e8400-e29b-41d4-a716-446655440003"
STALE_UUID = "550e8400-e29b-41d4-a716-446655440004"
OTHER_CANDIDATE_UUID = "550e8400-e29b-41d4-a716-446655440005"


def candidate(journal_entry_id: str, **overrides: Any) -> dict[str, Any]:
  return {
    "journal_entry_id": journal_entry_id,
    "voucher_label": "A12",
    "entry_date": "2026-05-15",
    "description": "Inbetalning faktura",
    "amount": 1000,
    "bank_account_number": "1930",
    "reason": "exact_amount_same_date",
    **overrides,
  }


async def untouched(session: AsyncSession, t: UUID, inv: UUID) -> None:
  """Nothing linked, nothing settled: the reads ran, no write did."""
  row = await fetch_row(session, "transactions", t)
  assert (row["invoice_id"], row["is_business"]) == (None, None)
  invoice_row = await fetch_row(session, "invoices", inv)
  assert invoice_row["status"] == "sent"
  assert await payments(session, inv) == []


class TestFailuresAndDuplicates:
  async def test_cash_setting_still_allows_a_partial_on_an_accrual_booked_invoice(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    t = await tx(session, company, user, 5000)
    send = await posted_entry(session, company, user)
    inv = await insert_invoice(session, company, user.id, status="sent", total=12500, remaining_amount=12500, paid_amount=0, journal_entry_id=send)
    await accrual(session, company, "cash")
    mi.entry_label = "je-clearing"
    res = await match(client, t, inv)
    assert res.status_code == 200, res.text
    assert res.json()["invoice_status"] == "partially_paid"
    assert mi.created
    assert mi.cash_created == []

  async def test_returns_409_when_invoice_is_fully_paid_optimistic_lock(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    t = await tx(session, company, user)
    inv = await insert_invoice(session, company, user.id, status="sent", total=12500, remaining_amount=12500)
    await accrual(session, company)
    async with update_matches_nothing(session, "invoices"):
      res = await match(client, t, inv)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "MATCH_INVOICE_ALREADY_PAID"

  async def test_returns_409_on_duplicate_invoice_payment_unique_constraint(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    t = await tx(session, company, user)
    inv = await insert_invoice(session, company, user.id, status="sent", total=12500, remaining_amount=12500)
    await accrual(session, company)
    async with refuse(session, "invoice_payments", "INSERT", message="duplicate", errcode="23505"):
      res = await match(client, t, inv)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "MATCH_INVOICE_DUPLICATE_PAYMENT"

  @AT_PIN
  async def test_aborts_the_match_with_500_when_the_payment_journal_entry_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    t = await tx(session, company, user)
    inv = await insert_invoice(session, company, user.id, status="sent", total=12500, remaining_amount=12500)
    await accrual(session, company)
    mi.entry_answer = Exception("deadlock detected")
    res = await match(client, t, inv)
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "INVOICE_PAID_BOOK_FAILED"
    assert res.json()["error"]["details"]["reason"] == "Kunde inte hantera fakturan. Försök igen."
    await untouched(session, t, inv)

  @AT_PIN
  async def test_aborts_the_match_when_create_journal_entry_resolves_without_an_id(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    t = await tx(session, company, user)
    inv = await insert_invoice(session, company, user.id, status="sent", total=12500, remaining_amount=12500)
    await accrual(session, company)
    mi.entry_answer = None
    res = await match(client, t, inv)
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "INVOICE_PAID_BOOK_FAILED"
    await untouched(session, t, inv)

  async def test_returns_409_already_has_payment_voucher_when_a_payment_row_already_links_a_je_for_a_sent_invoice(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI
  ) -> None:
    t = await tx(session, company, user)
    inv = await insert_invoice(session, company, user.id, status="sent", total=12500, remaining_amount=12500)
    existing = await posted_entry(session, company, user)
    async with replica(session):
      await session.execute(
        text(
          "INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, journal_entry_id) VALUES (:u, :c, :i, '2024-06-01', 1, :je)"
        ),
        {"u": user.id, "c": company, "i": inv, "je": existing},
      )
    res = await match(client, t, inv)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "MATCH_INVOICE_ALREADY_HAS_PAYMENT_VOUCHER"
    assert res.json()["error"]["details"]["existing_journal_entry_id"] == str(existing)
    assert mi.created == []

  async def test_does_not_run_hard_duplicate_guard_for_partially_paid_invoices(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    t = await tx(session, company, user, 2500)
    inv = await insert_invoice(session, company, user.id, status="partially_paid", total=12500, remaining_amount=2500, paid_amount=10000)
    earlier = await posted_entry(session, company, user)
    async with replica(session):
      await session.execute(
        text(
          "INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, journal_entry_id) VALUES (:u, :c, :i, '2024-06-01', 10000, :je)"
        ),
        {"u": user.id, "c": company, "i": inv, "je": earlier},
      )
    await accrual(session, company)
    mi.entry_label = "je-partial-extra"
    res = await match(client, t, inv)
    assert res.status_code == 200, res.text
    assert (res.json()["success"], res.json()["invoice_status"]) == (True, "paid")

  async def test_returns_409_possible_duplicate_when_the_soft_duplicate_detector_finds_a_manual_voucher(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI
  ) -> None:
    t = await tx(session, company, user, 1000, tx_date=date(2026, 5, 15))
    inv = await insert_invoice(session, company, user.id, status="sent", total=1000, remaining_amount=1000)
    mi.duplicate = candidate("je-manual")
    res = await match(client, t, inv)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "MATCH_INVOICE_POSSIBLE_DUPLICATE"
    assert (res.json()["error"]["details"]["candidate"]["journal_entry_id"], res.json()["error"]["details"]["candidate"]["voucher_label"]) == (
      "je-manual",
      "A12",
    )
    assert mi.created == []

  async def test_force_true_bypasses_the_soft_duplicate_guard_when_the_candidate_echo_matches(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    t = await tx(session, company, user, 1000, tx_date=date(2026, 5, 15))
    inv = await insert_invoice(session, company, user.id, status="sent", total=1000, remaining_amount=1000, invoice_number="F-2024099")
    await accrual(session, company)
    mi.duplicate = candidate(CANDIDATE_UUID)
    mi.entry_label = "je-forced"
    res = await match(client, t, inv, force=True, expected_journal_entry_id=CANDIDATE_UUID)
    assert res.status_code == 200, res.text
    assert (res.json()["success"], res.json()["journal_entry_id"]) == (True, mi.ids["je-forced"])

  async def test_returns_400_when_force_true_is_sent_without_expected_journal_entry_id(self, client: httpx.AsyncClient, company: UUID, mi: MI) -> None:
    assert (await client.post(f"/transactions/{uuid4()}/match-invoice", json={"invoice_id": str(uuid4()), "force": True})).status_code == 400

  async def test_returns_409_force_candidate_mismatch_when_the_echoed_candidate_no_longer_matches(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI
  ) -> None:
    t = await tx(session, company, user, 1000, tx_date=date(2026, 5, 15))
    inv = await insert_invoice(session, company, user.id, status="sent", total=1000, remaining_amount=1000)
    mi.duplicate = candidate(OTHER_CANDIDATE_UUID, voucher_label="A99", description="Annan verifikation")
    res = await match(client, t, inv, force=True, expected_journal_entry_id=STALE_UUID)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "MATCH_INVOICE_FORCE_CANDIDATE_MISMATCH"
    details = res.json()["error"]["details"]
    assert (details["expected_journal_entry_id"], details["detected_journal_entry_id"]) == (STALE_UUID, OTHER_CANDIDATE_UUID)
    assert mi.created == []

  async def test_returns_409_force_candidate_mismatch_when_no_current_duplicate_exists_for_the_force_call(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI
  ) -> None:
    t = await tx(session, company, user, 1000, tx_date=date(2026, 5, 15))
    inv = await insert_invoice(session, company, user.id, status="sent", total=1000, remaining_amount=1000)
    mi.duplicate = None
    res = await match(client, t, inv, force=True, expected_journal_entry_id=STALE_UUID)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "MATCH_INVOICE_FORCE_CANDIDATE_MISMATCH"
    assert mi.created == []


class TestUserEditedLines:
  async def test_books_each_edited_line_with_its_own_dimensions(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    t = await tx(session, company, user)
    inv = await insert_invoice(session, company, user.id, status="sent", total=12500, remaining_amount=12500, subtotal=10000, vat_amount=2500)
    await accrual(session, company)
    res = await match(
      client,
      t,
      inv,
      lines=[
        {"account_number": "1930", "debit_amount": 12500, "credit_amount": 0, "dimensions": {"1": "KS1"}},
        {"account_number": "1510", "debit_amount": 0, "credit_amount": 12500, "dimensions": {"6": "P1"}},
      ],
    )
    assert res.status_code == 200, res.text
    entry = mi.created[0][2]
    assert entry["source_type"] == "invoice_paid"
    assert [(line["account_number"], line.get("dimensions")) for line in entry["lines"]] == [("1930", {"1": "KS1"}), ("1510", {"6": "P1"})]


class TestRefusalsBeforeAnythingIsWritten:
  """Every refusal decided up front leaves nothing posted, on an open bank row."""

  async def setup(
    self,
    session: AsyncSession,
    company: UUID,
    user: User,
    *,
    amount: Any = 12500,
    method: str = "accrual",
    tx_cols: dict[str, Any] | None = None,
    **invoice: Any,
  ) -> tuple[UUID, UUID]:
    t = await tx(session, company, user, amount, **(tx_cols or {}))
    values = {"status": "sent", "total": 12500, "remaining_amount": 12500, "subtotal": 10000, "vat_amount": 2500, **invoice}
    inv = await insert_invoice(session, company, user.id, **values)
    await accrual(session, company, method)
    return t, inv

  async def nothing_written(self, session: AsyncSession, mi: MI, t: UUID, inv: UUID) -> None:
    assert mi.reversed == []
    assert mi.created == []
    assert mi.cash_created == []
    assert (await fetch_row(session, "transactions", t))["journal_entry_id"] is None
    assert float((await fetch_row(session, "invoices", inv))["paid_amount"] or 0) == 0

  async def test_an_overshoot_refuses_before_anything_is_written(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI
  ) -> None:
    t, inv = await self.setup(session, company, user, amount=20000)
    res = await match(client, t, inv)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "MATCH_AMOUNT_EXCEEDS_REMAINING"
    await self.nothing_written(session, mi, t, inv)

  async def test_a_kontantmetod_partial_refuses_before_anything_is_written(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI
  ) -> None:
    t, inv = await self.setup(session, company, user, amount=5000, method="cash")
    res = await match(client, t, inv)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "INVOICE_PAID_CASH_PARTIAL_UNSUPPORTED"
    await self.nothing_written(session, mi, t, inv)

  async def test_unbalanced_edited_rows_refuse_before_anything_is_written(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI
  ) -> None:
    t, inv = await self.setup(session, company, user)
    res = await match(
      client,
      t,
      inv,
      lines=[{"account_number": "1930", "debit_amount": 12500, "credit_amount": 0}, {"account_number": "1510", "debit_amount": 0, "credit_amount": 12000}],
    )
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "INVOICE_PAID_LINES_UNBALANCED"
    await self.nothing_written(session, mi, t, inv)

  @AT_PIN
  async def test_edited_rows_that_balance_only_before_each_line_is_rounded_refuse_before_anything_is_written(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    t, inv = await self.setup(session, company, user)
    res = await match(
      client,
      t,
      inv,
      lines=[
        {"account_number": "1930", "debit_amount": 100.004, "credit_amount": 0},
        {"account_number": "6570", "debit_amount": 100.004, "credit_amount": 0},
        {"account_number": "1510", "debit_amount": 0, "credit_amount": 200.01},
      ],
    )
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "INVOICE_PAID_LINES_UNBALANCED"
    await self.nothing_written(session, mi, t, inv)

  async def test_a_payment_date_outside_an_open_period_refuses_before_anything_is_written(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI
  ) -> None:
    t, inv = await self.setup(session, company, user)
    mi.fiscal_period = None
    res = await match(client, t, inv)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "INVOICE_PAID_NO_FISCAL_PERIOD"
    await self.nothing_written(session, mi, t, inv)

  async def test_an_account_the_engine_cannot_resolve_refuses_before_anything_is_written(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI
  ) -> None:
    t, inv = await self.setup(session, company, user)
    mi.unresolvable = ["1930"]
    res = await match(client, t, inv)
    assert res.status_code >= 400
    assert res.json()["error"]["code"] == "ACCOUNTS_NOT_IN_CHART"
    assert res.json()["error"]["details"]["account_numbers"] == ["1930"]
    await self.nothing_written(session, mi, t, inv)

  async def test_a_foreign_invoice_with_no_booking_rate_refuses_before_anything_is_written(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI
  ) -> None:
    t, inv = await self.setup(
      session,
      company,
      user,
      amount=1000,
      tx_cols={"currency": "EUR", "amount_sek": 11500},
      currency="EUR",
      exchange_rate=None,
      total=1000,
      remaining_amount=1000,
    )
    res = await match(client, t, inv)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "MATCH_INVOICE_BOOKING_RATE_MISSING"
    await self.nothing_written(session, mi, t, inv)

  @AT_PIN
  async def test_a_failed_payment_verifikat_writes_nothing_else(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    t, inv = await self.setup(session, company, user)
    mi.entry_answer = Exception("boom")
    res = await match(client, t, inv)
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "INVOICE_PAID_BOOK_FAILED"
    await untouched(session, t, inv)

  @AT_PIN
  async def test_a_concurrent_booking_of_the_row_loses_the_verifikat_not_the_row_it_is_cancelled(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    t, inv = await self.setup(session, company, user)
    async with update_matches_nothing(session, "transactions"):
      res = await match(client, t, inv)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "MATCH_INVOICE_TX_ALREADY_BOOKED"
    assert res.json()["error"]["details"]["via"] == "concurrent"
    assert mi.cancelled == [(str(company), str(user.id), mi.ids["je-1"])]
    await untouched(session, t, inv)

  @AT_PIN
  async def test_a_concurrent_settle_of_the_invoice_releases_the_row_and_cancels_the_verifikat(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    t, inv = await self.setup(session, company, user)
    async with update_matches_nothing(session, "invoices"):
      res = await match(client, t, inv)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "MATCH_INVOICE_ALREADY_PAID"
    assert (await fetch_row(session, "transactions", t))["journal_entry_id"] is None
    await untouched(session, t, inv)
    assert mi.cancelled == [(str(company), str(user.id), mi.ids["je-1"])]

  @AT_PIN
  async def test_a_payment_row_that_cannot_be_recorded_undoes_the_invoice_the_row_and_the_verifikat(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    t, inv = await self.setup(session, company, user)
    async with refuse(session, "invoice_payments", "INSERT"):
      res = await match(client, t, inv)
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "MATCH_INVOICE_RECORD_PAYMENT_FAILED"
    assert (await fetch_row(session, "invoices", inv))["paid_at"] is None
    assert (await fetch_row(session, "transactions", t))["journal_entry_id"] is None
    await untouched(session, t, inv)
    assert mi.cancelled == [(str(company), str(user.id), mi.ids["je-1"])]


class TestCustomerOverpayment:
  """crm#1045: a booked invoice with 812,40 left, settled by a 1 312,40 bank row: 500 over."""

  async def setup(self, session: AsyncSession, company: UUID, user: User, amount: Any = 1312.4) -> tuple[UUID, UUID]:
    t = await tx(session, company, user, amount)
    send = await issued(session, company, user, 812.4, [("3001", 812.4)])
    inv = await insert_invoice(session, company, user.id, status="sent", total=812.4, remaining_amount=812.4, paid_amount=0, journal_entry_id=send)
    await set_settings(session, company, accounting_method="accrual", entity_type="aktiebolag")
    return t, inv

  async def nothing_written(self, session: AsyncSession, mi: MI, t: UUID, inv: UUID) -> None:
    assert mi.created == []
    assert mi.cash_created == []
    await untouched(session, t, inv)

  @AT_PIN
  async def test_returns_400_when_the_account_comes_without_the_excess_the_dialog_showed(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    t, inv = await self.setup(session, company, user)
    res = await match(client, t, inv, overpayment_account="2420")
    assert res.status_code == 400
    assert res.json()["error"].startswith("Valideringsfel: ")
    await self.nothing_written(session, mi, t, inv)

  @AT_PIN
  async def test_returns_400_for_an_account_that_may_not_take_an_overpayment(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    t, inv = await self.setup(session, company, user)
    res = await match(client, t, inv, overpayment_account="1510", overpayment_amount=500)
    assert res.status_code == 400
    assert res.json()["error"].startswith("Valideringsfel: ")
    await self.nothing_written(session, mi, t, inv)

  @AT_PIN
  async def test_faktureringsmetod_1510_settles_at_the_remaining_amount_and_2420_takes_the_excess(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    t, inv = await self.setup(session, company, user)
    res = await match(client, t, inv, overpayment_account="2420", overpayment_amount=500)
    assert res.status_code == 200, res.text
    assert amounts(mi) == [("1930", 1312.4, 0), ("1510", 0, 812.4), ("2420", 0, 500)]
    row = await fetch_row(session, "invoices", inv)
    assert (row["status"], float(row["paid_amount"]), float(row["remaining_amount"])) == ("paid", 812.4, 0)
    assert [float(payment["amount"]) for payment in await payments(session, inv)] == [812.4]

  @AT_PIN
  async def test_refuses_3740_for_an_excess_at_its_cap_before_anything_is_written(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    t, inv = await self.setup(session, company, user)
    res = await match(client, t, inv, overpayment_account="3740", overpayment_amount=500)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "MATCH_OVERPAYMENT_ROUNDING_CAP"
    await self.nothing_written(session, mi, t, inv)

  @AT_PIN
  async def test_refuses_match_overpayment_changed_when_the_excess_is_not_the_one_the_dialog_showed(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    t, inv = await self.setup(session, company, user)
    res = await match(client, t, inv, overpayment_account="2420", overpayment_amount=499)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "MATCH_OVERPAYMENT_CHANGED"
    assert (res.json()["error"]["details"]["shown_excess"], res.json()["error"]["details"]["current_excess"]) == (499, 500)
    await self.nothing_written(session, mi, t, inv)

  @AT_PIN
  async def test_refuses_match_overpayment_changed_when_the_payment_no_longer_overshoots(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    t, inv = await self.setup(session, company, user, 812.4)
    res = await match(client, t, inv, overpayment_account="2420", overpayment_amount=500)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "MATCH_OVERPAYMENT_CHANGED"
    await self.nothing_written(session, mi, t, inv)


class TestPaymentProviderFee:
  """crm#1364: a booked invoice of 12 500, paid out net of a 237,50 fee."""

  async def setup(self, session: AsyncSession, company: UUID, user: User, amount: Any = 12262.5, method: str = "accrual") -> tuple[UUID, UUID]:
    t = await tx(session, company, user, amount)
    send = await issued(session, company, user, 12500, [("3001", 10000), ("2611", 2500)]) if method == "accrual" else None
    inv = await insert_invoice(session, company, user.id, status="sent", total=12500, remaining_amount=12500, paid_amount=0, journal_entry_id=send)
    await set_settings(session, company, accounting_method=method, entity_type="aktiebolag" if method == "accrual" else "enskild_firma")
    return t, inv

  async def nothing_written(self, session: AsyncSession, mi: MI, t: UUID, inv: UUID) -> None:
    assert mi.created == []
    assert mi.cash_created == []
    await untouched(session, t, inv)

  @AT_PIN
  async def test_returns_400_when_the_fee_account_comes_without_the_fee_the_dialog_showed_or_names_another_account(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    t, inv = await self.setup(session, company, user)
    for body in ({"fee_account": "6570"}, {"fee_account": "6064", "fee_amount": 237.5}):
      res = await match(client, t, inv, **body)
      assert res.status_code == 400
      assert res.json()["error"].startswith("Valideringsfel: ")
      await self.nothing_written(session, mi, t, inv)

  @AT_PIN
  async def test_faktureringsmetod_1510_settles_in_full_1930_takes_the_payout_and_6570_the_fee(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    t, inv = await self.setup(session, company, user)
    res = await match(client, t, inv, fee_account="6570", fee_amount=237.5)
    assert res.status_code == 200, res.text
    assert amounts(mi) == [("1930", 12262.5, 0), ("1510", 0, 12500), ("6570", 237.5, 0)]
    row = await fetch_row(session, "invoices", inv)
    assert (row["status"], float(row["paid_amount"]), float(row["remaining_amount"])) == ("paid", 12500, 0)
    assert [float(payment["amount"]) for payment in await payments(session, inv)] == [12500]

  @AT_PIN
  async def test_kontantmetod_the_cash_entry_gets_the_fee_account_and_the_invoice_settles_in_full(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    t, inv = await self.setup(session, company, user, method="cash")
    res = await match(client, t, inv, fee_account="6570", fee_amount=237.5)
    assert res.status_code == 200, res.text
    assert mi.cash_created[0][3:7] == ("2024-06-15", "enskild_firma", "Test AB", "1930")
    assert mi.cash_options[0] == {"deferDeductionShare": True, "feeAccount": "6570"}
    row = await fetch_row(session, "invoices", inv)
    assert (row["status"], float(row["paid_amount"]), float(row["remaining_amount"])) == ("paid", 12500, 0)

  @AT_PIN
  async def test_refuses_match_payment_fee_changed_when_the_fee_is_not_the_one_the_dialog_showed(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    t, inv = await self.setup(session, company, user)
    res = await match(client, t, inv, fee_account="6570", fee_amount=200)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "MATCH_PAYMENT_FEE_CHANGED"
    assert (res.json()["error"]["details"]["shown_fee"], res.json()["error"]["details"]["current_fee"]) == (200, 237.5)
    await self.nothing_written(session, mi, t, inv)

  @AT_PIN
  async def test_refuses_a_shortfall_of_a_tenth_or_more_as_a_fee_before_anything_is_written(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    t, inv = await self.setup(session, company, user, 10000)
    res = await match(client, t, inv, fee_account="6570", fee_amount=2500)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "MATCH_PAYMENT_FEE_NOT_ALLOWED"
    await self.nothing_written(session, mi, t, inv)


class TestBankRowAlreadyBooked:
  """One 1500 kr row booked twice moved 1930 by 3000 kr: this door refuses through the gate every door asks."""

  @AT_PIN
  async def test_answers_409_naming_the_verifikat_and_how_to_undo_it_and_reverses_and_books_nothing(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    period = await insert_period(session, company, user.id, start=date(2024, 1, 1), end=date(2024, 12, 31))
    own, _ = await insert_entry(session, company, user.id, period, [("1930", 12500, 0), ("3001", 0, 12500)], entry_date=date(2024, 6, 15), voucher_number=12)
    t = await tx(session, company, user, journal_entry_id=own)
    inv = await insert_invoice(session, company, user.id, status="sent", total=12500, remaining_amount=12500)
    await accrual(session, company)
    res = await match(client, t, inv)
    assert res.status_code == 409
    error = res.json()["error"]
    assert error["code"] == "MATCH_INVOICE_TX_ALREADY_BOOKED"
    assert error["details"] == {"journal_entry_id": str(own), "voucher": "A12", "via": "pointer", "undo": "uncategorize"}
    assert "återför A12" in error["message"]
    assert mi.reversed == []
    assert mi.created == []
    assert (await fetch_row(session, "transactions", t))["journal_entry_id"] == own
    assert (await fetch_row(session, "invoices", inv))["status"] == "sent"

  @AT_PIN
  async def test_answers_409_bank_row_ignored_for_an_ignored_row_with_nothing_posted(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    t = await tx(session, company, user, is_ignored=True)
    inv = await insert_invoice(session, company, user.id, status="sent", total=12500, remaining_amount=12500)
    await accrual(session, company)
    res = await match(client, t, inv)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "BANK_ROW_IGNORED"
    assert mi.created == []
