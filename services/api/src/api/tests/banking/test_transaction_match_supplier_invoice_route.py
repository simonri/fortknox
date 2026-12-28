"""Port of src/app/api/transactions/[id]/match-supplier-invoice/__tests__/route.test.ts (its it.each rows each a
case here): POST /transactions/{id}/match-supplier-invoice.

The TS mocked the engine (createJournalEntry, findFiscalPeriod), createSupplierInvoiceCashEntry, logMatchEvent,
clearSettledInvoiceSuggestions and the event bus, and wrapped the REAL createSupplierInvoicePaymentEntry in a
recorder; the seams are replaced the same way here (`SI`, `recorder`). A mocked engine call answers a real posted
verifikat built from the lines it was given (the route links it, and the foreign keys hold). The transaction, the
supplier invoice, settings, cash accounts and payment rows are database rows; invoicing's planSupplierBankMatch runs
as its TS body while it is a stub. The TS rebuilt the reskontra and the reversal from the payment row it captured;
here reports' fetchPaymentsAsOf/outstandingAsOf (their TS fakes) and bookkeeping's sync_invoice_status_from_payment_entry
run over the rows the match wrote.

The route is thin over bookSupplierBankMatch. Its other seams (the payment-day rate, the duplicate detector, the underlag
step, reverseEntry and the registration-first planner) are recorded by `SI` too.
"""

import importlib
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.accounts import account_validation
from api.bookkeeping import engine
from api.bookkeeping import supplier_invoice_entries as entries
from api.bookkeeping.payment_sync import PaymentEntryLinks, sync_invoice_status_from_payment_entry
from api.bookkeeping.service import AccountsNotInChartError
from api.currency import riksbanken
from api.invoices import book_supplier_bank_match
from api.invoices import service as invoices
from api.models.user import User
from api.reports import service as reports_service
from api.tests.banking.categorize_fakes import posted_entry, set_settings
from api.tests.banking.conftest import fetch_row, insert_cash_account, insert_document, insert_transaction, refuse, replica
from api.tests.banking.match_fakes import Recorder, insert_supplier_invoice, payment_day_rate, recorder
from api.tests.ledger import owner_fakes
from api.tests.ledger.conftest import anonymous
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.port_manifest import behind_pin
from api.transactions import inbox_underlag
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio
__all__ = ["payment_day_rate", "recorder"]

DAY = date(2026, 5, 12)
BAG = {"6": "P1", "1": "KS1"}

UNPAID_WAITS_FOR_ATTEST = behind_pin("files", "src/lib/bookkeeping/payment-sync.ts", "a never attested invoice goes back to registered (crm#2165)")


@dataclass
class SI:
  session: AsyncSession
  company: UUID
  user: User
  fiscal_period: Any = "fp-1"
  # createJournalEntry's answer: a real verifikat ("real"), an exception it rejects with, or None (no id).
  entry_answer: Any = "real"
  created: list[dict[str, Any]] = field(default_factory=list)
  payment_entries: list[tuple[Any, ...]] = field(default_factory=list)
  cash_entries: list[tuple[Any, ...]] = field(default_factory=list)
  entry_ids: list[str] = field(default_factory=list)
  rate: Any = None
  # detectDuplicatePaymentVoucher's answer: a candidate, None, or an exception it rejects with.
  duplicate: Any = None
  rate_calls: list[tuple[Any, Any]] = field(default_factory=list)
  duplicate_calls: list[tuple[dict[str, Any], Any]] = field(default_factory=list)
  underlag_calls: list[tuple[str, str, str]] = field(default_factory=list)
  reversed: list[tuple[str, str, str]] = field(default_factory=list)
  order: list[str] = field(default_factory=list)

  async def real_entry(self, lines: list[tuple[str, Any, Any]]) -> dict[str, Any]:
    entry_id = str(await posted_entry(self.session, self.company, self.user, lines))
    self.entry_ids.append(entry_id)
    return {"id": entry_id}

  def lines(self) -> list[dict[str, Any]]:
    return self.created[0]["lines"]

  def line(self, account: str) -> dict[str, Any] | None:
    return next((row for row in self.lines() if row["account_number"] == account), None)


@pytest.fixture
def si(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, company: UUID, user: User) -> SI:
  m = SI(session, company, user)
  real_payment_entry = entries.create_supplier_invoice_payment_entry

  async def find_fiscal_period(_session: Any, company_id: Any, day: str) -> Any:
    return m.fiscal_period

  async def create_journal_entry(_session: Any, company_id: Any, user_id: Any, input_: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
    m.created.append(input_)
    m.order.append("create")
    if isinstance(m.entry_answer, Exception):
      raise m.entry_answer
    if m.entry_answer is None:
      return None
    return await m.real_entry([(row["account_number"], row["debit_amount"], row["credit_amount"]) for row in input_["lines"]])

  async def payment_entry(*args: Any) -> Any:
    m.payment_entries.append(args)
    return await real_payment_entry(*args)

  async def cash_entry(*args: Any) -> Any:
    m.cash_entries.append(args)
    account, bank_row = args[8], args[10]
    amount = abs(float(bank_row["amount"]))
    return await m.real_entry([("6110", amount, 0), (account, 0, amount)])

  async def fetch_exchange_rate(currency: str, day: Any = None, _session: Any = None) -> Any:
    m.rate_calls.append((currency, day))
    return m.rate

  async def detect(_session: Any, args: Any, opts: Any = None) -> Any:
    m.duplicate_calls.append((dict(args), opts))
    if isinstance(m.duplicate, Exception):
      raise m.duplicate
    return m.duplicate

  async def unresolvable(_session: Any, company_id: Any, numbers: Any) -> list[str]:
    return []

  async def reverse_entry(_session: Any, company_id: Any, user_id: Any, entry_id: Any, *args: Any, **kwargs: Any) -> Any:
    m.reversed.append((str(company_id), str(user_id), str(entry_id)))
    m.order.append("reverse")
    return {"id": str(await posted_entry(session, company, user))}

  async def propagate(_session: Any, company_id: Any, tx_id: Any, journal_entry_id: Any) -> None:
    m.underlag_calls.append((str(company_id), str(tx_id), str(journal_entry_id)))

  monkeypatch.setattr(riksbanken, "fetch_exchange_rate", fetch_exchange_rate)
  monkeypatch.setattr(invoices, "detect_duplicate_payment_voucher", detect)
  monkeypatch.setattr(account_validation, "find_unresolvable_accounts", unresolvable)
  monkeypatch.setattr(engine, "reverse_entry", reverse_entry)
  monkeypatch.setattr(inbox_underlag, "propagate_underlag_for_booked_transaction", propagate)
  monkeypatch.setattr(engine, "find_fiscal_period", find_fiscal_period)
  monkeypatch.setattr(engine, "create_journal_entry", create_journal_entry)
  monkeypatch.setattr(entries, "create_supplier_invoice_payment_entry", payment_entry)
  monkeypatch.setattr(entries, "create_supplier_invoice_cash_entry", cash_entry)
  fake_if_stubbed(monkeypatch, reports_service, "fetch_payments_as_of", owner_fakes.fetch_payments_as_of)
  fake_if_stubbed(monkeypatch, reports_service, "outstanding_as_of", owner_fakes.outstanding_as_of)
  return m


async def tx(
  session: AsyncSession,
  company: UUID,
  user: User,
  amount: Any,
  *,
  currency: str = "SEK",
  amount_sek: Any = None,
  cash_account_id: UUID | None = None,
  document_id: UUID | None = None,
  day: date = DAY,
) -> UUID:
  async with replica(session):
    tx_id = await insert_transaction(
      session, company, user.id, amount=Decimal(str(amount)), tx_date=day, currency=currency, cash_account_id=cash_account_id, document_id=document_id
    )
    if amount_sek is not None:
      await session.execute(text("UPDATE transactions SET amount_sek = :s WHERE id = :id"), {"s": Decimal(str(amount_sek)), "id": tx_id})
  return tx_id


async def invoice(
  session: AsyncSession,
  company: UUID,
  user: User,
  *,
  currency: str = "SEK",
  exchange_rate: Any = None,
  remaining: Any = 225,
  paid: Any = 0,
  status: str = "registered",
  supplier_type: str = "eu_business",
  **columns: Any,
) -> UUID:
  """enqueueHappyPath's supplier invoice: never booked at receipt (no registration verifikat), at an accrual company."""
  await set_settings(session, company, accounting_method="accrual")
  return await insert_supplier_invoice(
    session,
    company,
    user.id,
    currency=currency,
    exchange_rate=None if exchange_rate is None else Decimal(str(exchange_rate)),
    total=Decimal(str(remaining)) + Decimal(str(paid)),
    remaining_amount=remaining,
    paid_amount=paid,
    status=status,
    supplier_type=supplier_type,
    due_date=date(2099, 1, 1),
    **columns,
  )


async def happy(
  m: SI,
  *,
  amount: Any,
  currency: str = "SEK",
  amount_sek: Any = None,
  cash_ledger: str | None = None,
  document_id: UUID | None = None,
  accounting_method: str = "accrual",
  currency_of_invoice: str = "SEK",
  **invoice_columns: Any,
) -> tuple[UUID, UUID]:
  cash_account_id = await insert_cash_account(m.session, m.company, ledger_account=cash_ledger) if cash_ledger else None
  t = await tx(m.session, m.company, m.user, amount, currency=currency, amount_sek=amount_sek, cash_account_id=cash_account_id, document_id=document_id)
  inv = await invoice(m.session, m.company, m.user, currency=currency_of_invoice, **invoice_columns)
  await set_settings(m.session, m.company, accounting_method=accounting_method)
  return t, inv


def post(client: httpx.AsyncClient, tx_id: Any, supplier_invoice_id: Any, lines: Any = None, **extra: Any) -> Any:
  body: dict[str, Any] = {"supplier_invoice_id": str(supplier_invoice_id), **extra}
  if lines is not None:
    body["lines"] = lines
  return client.post(f"/transactions/{tx_id}/match-supplier-invoice", json=body)


async def payment_rows(session: AsyncSession, supplier_invoice_id: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("SELECT id, amount, payment_date, transaction_id FROM supplier_invoice_payments WHERE supplier_invoice_id = :si ORDER BY created_at, id"),
    {"si": supplier_invoice_id},
  )
  return [dict(r) for r in rows.mappings().all()]


async def earlier_payment(session: AsyncSession, company: UUID, user: User, supplier_invoice_id: UUID, amount: Any) -> UUID:
  payment_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO supplier_invoice_payments (id, user_id, company_id, supplier_invoice_id, payment_date, amount, currency)
      VALUES (:id, :u, :c, :si, '2026-05-01', :amount, 'SEK')
    """),
    {"id": payment_id, "u": user.id, "c": company, "si": supplier_invoice_id, "amount": Decimal(str(amount))},
  )
  return payment_id


def num(value: Any) -> float:
  return float(value) if value is not None else 0.0


class TestFxResidual:
  async def test_requires_authentication_before_matching(self, app: FastAPI, si: SI) -> None:
    res = await anonymous(app, "POST", f"/transactions/{uuid4()}/match-supplier-invoice", json={"supplier_invoice_id": str(uuid4())})
    assert res.status_code == 401
    assert si.created == []

  async def test_rejects_an_invalid_invoice_id(self, client: httpx.AsyncClient, company: UUID, si: SI) -> None:
    assert (await post(client, uuid4(), "invalid")).status_code == 400
    assert si.created == []

  async def test_returns_404_when_the_transaction_does_not_exist(self, client: httpx.AsyncClient, company: UUID, si: SI) -> None:
    assert (await post(client, uuid4(), uuid4())).status_code == 404
    assert si.created == []

  @pytest.mark.parametrize(
    ("remaining", "cash", "earlier_paid"),
    [
      pytest.param(11231.25, 11231, 0, marks=UNPAID_WAITS_FOR_ATTEST),
      pytest.param(11231.75, 11232, 0, marks=UNPAID_WAITS_FOR_ATTEST),
      (11231.25, 11231, 500),
      (11231.75, 11232, 500),
      (11231, 11231, 500),
      (11231.25, 10000, 500),
    ],
  )
  async def test_records_the_settled_debt_for_reports_and_reversal(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, si: SI, remaining: float, cash: int, earlier_paid: int
  ) -> None:
    t, inv = await happy(si, amount=-cash, remaining=remaining, paid=earlier_paid)
    if earlier_paid:
      await earlier_payment(session, company, user, inv, earlier_paid)
    res = await post(client, t, inv)
    assert res.status_code == 200, res.text
    body = res.json()
    payment = next(p for p in await payment_rows(session, inv) if p["transaction_id"] == t)
    applied = num(si.line("2440")["debit_amount"])  # type: ignore[index]
    assert num(si.line("1930")["credit_amount"]) == cash  # type: ignore[index]
    rounding = si.line("3740")
    if applied != cash:
      assert rounding is not None
      assert (num(rounding["debit_amount"]), num(rounding["credit_amount"])) == (max(0, round(cash - applied, 2)), max(0, round(applied - cash, 2)))
    else:
      assert rounding is None

    # Reconstruct both sides of the new final payment from the dated rows.
    total = Decimal(str(remaining)) + earlier_paid
    for as_of, expected in (("2026-05-11", remaining), ("2026-05-12", body["remaining_amount"])):
      payments = await reports_service.fetch_payments_as_of(session, "supplier_invoice_payments", "supplier_invoice_id", company, as_of)
      outstanding = reports_service.outstanding_as_of({"id": str(inv), "paid_at": None}, total, Decimal(str(body["remaining_amount"])), payments, as_of)
      assert outstanding == Decimal(str(expected))
    assert float(payment["amount"]) == applied

    # The saved row through the real reversal helper: earlier payments survive, also when this one rounded UP. The
    # happy path's invoice was never attested: unpaid again, it waits for attest (crm#2165).
    await sync_invoice_status_from_payment_entry(
      session,
      company,
      {"id": si.entry_ids[0], "source_id": str(inv), "source_type": "supplier_invoice_paid"},
      PaymentEntryLinks(payment_rows=[{"id": str(payment["id"]), "amount": payment["amount"], "transaction_id": str(t)}], transaction_ids=[str(t)]),
    )
    row = await fetch_row(session, "supplier_invoices", inv)
    assert (row["paid_amount"], row["remaining_amount"], row["status"]) == (
      Decimal(earlier_paid),
      Decimal(str(remaining)),
      "partially_paid" if earlier_paid > 0 else "registered",
    )

  @pytest.mark.parametrize(("remaining", "cash"), [(11231.25, 11231), (11231.75, 11232)])
  async def test_can_reverse_an_older_partial_payment_after_a_new_rounded_settlement(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, si: SI, remaining: float, cash: int
  ) -> None:
    earlier_paid = 500.25
    t, inv = await happy(si, amount=-cash, remaining=remaining, paid=earlier_paid)
    legacy = await earlier_payment(session, company, user, inv, earlier_paid)
    res = await post(client, t, inv)
    assert res.status_code == 200, res.text
    payment = next(p for p in await payment_rows(session, inv) if p["transaction_id"] == t)
    legacy_entry = await posted_entry(session, company, user)
    await sync_invoice_status_from_payment_entry(
      session,
      company,
      {"id": str(legacy_entry), "source_id": str(inv), "source_type": "supplier_invoice_paid"},
      PaymentEntryLinks(payment_rows=[{"id": str(legacy), "amount": Decimal(str(earlier_paid)), "transaction_id": None}], transaction_ids=[]),
    )
    row = await fetch_row(session, "supplier_invoices", inv)
    assert (row["paid_amount"], row["remaining_amount"], row["status"]) == (payment["amount"], Decimal(str(earlier_paid)), "partially_paid")
    assert [p["id"] for p in await payment_rows(session, inv)] == [payment["id"]]

  async def test_books_a_clean_sek_clearing_entry_no_fx_for_a_sek_tx_paying_a_sek_invoice(self, client: httpx.AsyncClient, si: SI) -> None:
    t, inv = await happy(si, amount=-2390, remaining=2390)
    await post(client, t, inv)
    [args] = si.payment_entries
    assert args[4] == 2390  # the SEK that left the bank
    assert args[6] is None  # no kursdifferens on a pure-SEK match
    assert args[11] == 2390  # the debt cleared off 2440
    assert len(si.created) == 1
    assert len(si.lines()) == 2
    assert num(si.line("2440")["debit_amount"]) == 2390  # type: ignore[index]
    assert num(si.line("1930")["credit_amount"]) == 2390  # type: ignore[index]
    assert not any(row["account_number"] in ("3960", "7960", "3740") for row in si.lines())

  async def test_computes_a_loss_when_the_sek_paid_exceeds_the_ap_booked_sek_eur_invoice(self, client: httpx.AsyncClient, si: SI) -> None:
    # 225 EUR @ 10.6254 -> 2390.72 SEK on 2440; the bank paid 2400 SEK -> loss 9.28 (7960).
    t = await tx(si.session, si.company, si.user, -2400)
    inv = await invoice(si.session, si.company, si.user, currency="EUR", exchange_rate=10.6254, remaining=225)
    await post(client, t, inv)
    args = si.payment_entries[0]
    assert float(args[4]) == pytest.approx(2390.72, abs=0.005)
    assert float(args[6]) == pytest.approx(-9.28, abs=0.005)

  async def test_computes_a_gain_when_the_sek_paid_is_less_than_the_ap_booked_sek(self, client: httpx.AsyncClient, si: SI) -> None:
    t = await tx(si.session, si.company, si.user, -1080)
    inv = await invoice(si.session, si.company, si.user, currency="EUR", exchange_rate=11, remaining=100)
    await post(client, t, inv)
    args = si.payment_entries[0]
    assert args[4] == pytest.approx(1100, abs=0.005)
    assert args[6] == pytest.approx(20, abs=0.005)

  async def test_uses_transaction_amount_sek_for_a_foreign_currency_bank_transaction(self, client: httpx.AsyncClient, si: SI) -> None:
    t = await tx(si.session, si.company, si.user, -100, currency="EUR", amount_sek=-1063)
    inv = await invoice(si.session, si.company, si.user, remaining=1000)
    await post(client, t, inv)
    args = si.payment_entries[0]
    assert args[4] == 1000
    assert args[6] == pytest.approx(-63, abs=0.005)

  async def test_falls_back_to_bank_sek_when_the_invoice_has_no_exchange_rate_on_file(self, client: httpx.AsyncClient, si: SI) -> None:
    # The payment day's rate says 239 kr is the 25 USD.
    si.rate = {"currency": "USD", "rate": 9.56, "date": "2026-05-12"}
    t = await tx(si.session, si.company, si.user, -239)
    inv = await invoice(si.session, si.company, si.user, currency="USD", remaining=25)
    # The payment day's rate says 239 kr is the 25 USD.
    payment_day_rate.value = Decimal("9.56")
    await post(client, t, inv)
    args = si.payment_entries[0]
    assert args[4] == 239
    assert args[6] is None


class TestSettlementAccountResolution:
  async def test_credits_the_account_this_transaction_is_linked_to_even_with_a_stale_last_supplier_payment_account_on_file(
    self, client: httpx.AsyncClient, si: SI
  ) -> None:
    ca = await insert_cash_account(si.session, si.company, ledger_account="1930")
    t = await tx(si.session, si.company, si.user, -1001, cash_account_id=ca, day=date(2026, 2, 1))
    inv = await invoice(si.session, si.company, si.user, remaining=1001, supplier_type="swedish_business")
    await set_settings(si.session, si.company, accounting_method="accrual", last_supplier_payment_account="2893")
    await post(client, t, inv)
    assert len(si.created) == 1
    assert num(si.line("1930")["credit_amount"]) == 1001  # type: ignore[index]
    assert si.line("2893") is None

  async def test_credits_the_transactions_own_linked_cash_account_when_it_is_not_the_primary_1930(self, client: httpx.AsyncClient, si: SI) -> None:
    ca = await insert_cash_account(si.session, si.company, ledger_account="1940")
    t = await tx(si.session, si.company, si.user, -500, cash_account_id=ca, day=date(2026, 2, 1))
    inv = await invoice(si.session, si.company, si.user, remaining=500, supplier_type="swedish_business")
    await post(client, t, inv)
    assert num(si.line("1940")["credit_amount"]) == 500  # type: ignore[index]

  async def test_defaults_to_1930_when_the_transaction_has_no_linked_cash_account(self, client: httpx.AsyncClient, si: SI) -> None:
    t, inv = await happy(si, amount=-750, remaining=750)
    await post(client, t, inv)
    assert num(si.line("1930")["credit_amount"]) == 750  # type: ignore[index]

  async def test_aborts_with_500_bookkeeping_database_error_mutates_nothing_when_the_cash_accounts_lookup_errors(
    self, client: httpx.AsyncClient, session: AsyncSession, si: SI
  ) -> None:
    ca = await insert_cash_account(si.session, si.company, ledger_account="1940")
    t = await tx(si.session, si.company, si.user, -600, cash_account_id=ca, day=date(2026, 2, 1))
    inv = await invoice(si.session, si.company, si.user, remaining=600, supplier_type="swedish_business")
    # The TS queued `{ error: { message: 'connection reset' } }` for the cash_accounts lookup.
    await session.execute(text("ALTER TABLE cash_accounts RENAME COLUMN ledger_account TO ledger_account_gone"))
    res = await post(client, t, inv)
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "BOOKKEEPING_DATABASE_ERROR"
    assert si.created == []


class TestSettlementAccountOnFxAndCashBranches:
  async def test_fx_branch_passes_the_linked_non_1930_account_to_create_supplier_invoice_payment_entry(self, client: httpx.AsyncClient, si: SI) -> None:
    ca = await insert_cash_account(si.session, si.company, ledger_account="1940")
    t = await tx(si.session, si.company, si.user, -2400, cash_account_id=ca)
    inv = await invoice(si.session, si.company, si.user, currency="EUR", exchange_rate=10.6254, remaining=225)
    res = await post(client, t, inv)
    assert res.status_code == 200, res.text
    [args] = si.payment_entries
    assert float(args[6]) == pytest.approx(-9.28, abs=0.005)
    assert args[8] == "1940"

  async def test_fx_branch_falls_back_to_1930_when_the_transaction_has_no_linked_cash_account(self, client: httpx.AsyncClient, si: SI) -> None:
    t = await tx(si.session, si.company, si.user, -2400)
    inv = await invoice(si.session, si.company, si.user, currency="EUR", exchange_rate=10.6254, remaining=225)
    res = await post(client, t, inv)
    assert res.status_code == 200, res.text
    assert si.payment_entries[0][8] == "1930"

  async def test_cash_method_branch_passes_the_linked_non_1930_account_to_create_supplier_invoice_cash_entry(self, client: httpx.AsyncClient, si: SI) -> None:
    t, inv = await happy(si, amount=-500, cash_ledger="1940", remaining=500, accounting_method="cash")
    res = await post(client, t, inv)
    assert res.status_code == 200, res.text
    assert len(si.cash_entries) == 1
    assert si.payment_entries == []
    args = si.cash_entries[0]
    assert args[8] == "1940"
    # Pure SEK settlement: the bank amount is handed over so a sub-krona difference can land on 3740 (#2852).
    assert args[9] == 500

  async def test_cash_method_branch_falls_back_to_1930_when_the_transaction_has_no_linked_cash_account(self, client: httpx.AsyncClient, si: SI) -> None:
    t, inv = await happy(si, amount=-500, remaining=500, accounting_method="cash")
    res = await post(client, t, inv)
    assert res.status_code == 200, res.text
    assert si.cash_entries[0][8] == "1930"


class TestNonFxPaths:
  async def test_returns_200_with_the_expected_body_shape_on_the_happy_path(
    self, client: httpx.AsyncClient, session: AsyncSession, si: SI, recorder: Recorder
  ) -> None:
    t, inv = await happy(si, amount=-1000, remaining=1000)
    res = await post(client, t, inv)
    assert res.status_code == 200, res.text
    body = res.json()
    assert (body["success"], body["paid_amount"], body["remaining_amount"]) == (True, 1000, 0)
    assert (await fetch_row(session, "supplier_invoices", inv))["paid_at"] == datetime(2026, 5, 12, 12, tzinfo=UTC)
    confirmed = next(e for e in recorder.events if e.type == "supplier_invoice.match_confirmed").payload
    assert (confirmed.supplier_invoice["status"], confirmed.supplier_invoice["paid_at"], confirmed.supplier_invoice["paid_amount"]) == (
      "paid",
      "2026-05-12T12:00:00Z",
      1000,
    )
    assert confirmed.supplier_invoice["remaining_amount"] == 0
    assert (confirmed.transaction["supplier_invoice_id"], confirmed.transaction["journal_entry_id"]) == (str(inv), si.entry_ids[0])
    # Settled in full: supplier_invoice.paid fires exactly once, with the debt settled.
    paid = [e for e in recorder.events if e.type == "supplier_invoice.paid"]
    assert len(paid) == 1
    payload = paid[0].payload
    assert (str(payload.supplier_invoice["id"]), payload.supplier_invoice["status"], payload.supplier_invoice["remaining_amount"]) == (str(inv), "paid", 0)
    assert (payload.payment_amount, payload.user_id, payload.company_id) == (1000, str(si.user.id), str(si.company))

  async def test_clears_potential_supplier_invoice_id_when_it_links_the_matched_transaction(
    self, client: httpx.AsyncClient, session: AsyncSession, si: SI, recorder: Recorder
  ) -> None:
    t, inv = await happy(si, amount=-1000, remaining=1000)
    async with replica(session):
      await session.execute(text("UPDATE transactions SET potential_supplier_invoice_id = :si WHERE id = :id"), {"si": inv, "id": t})
    await post(client, t, inv)
    row = await fetch_row(session, "transactions", t)
    assert (row["supplier_invoice_id"], row["potential_supplier_invoice_id"], row["is_business"]) == (inv, None, True)

  async def test_retires_the_settled_invoice_suggestion_on_the_other_transactions(self, client: httpx.AsyncClient, si: SI, recorder: Recorder) -> None:
    t, inv = await happy(si, amount=-1000, remaining=1000)
    await post(client, t, inv)
    assert recorder.cleared == [(str(si.company), "supplier_invoice", str(inv), {"exceptTransactionId": str(t)})]

  async def test_leaves_the_suggestions_alone_on_a_partial_payment_the_invoice_is_still_matchable(
    self, client: httpx.AsyncClient, si: SI, recorder: Recorder
  ) -> None:
    t, inv = await happy(si, amount=-400, remaining=1000)
    res = await post(client, t, inv)
    assert res.json()["invoice_status"] == "partially_paid"
    assert recorder.cleared == []
    assert "supplier_invoice.match_confirmed" in recorder.event_types()
    assert "supplier_invoice.paid" not in recorder.event_types()

  async def test_oresavrundning_a_whole_krona_bankgiro_payment_settles_an_ore_bearing_invoice_in_full_via_3740(
    self, client: httpx.AsyncClient, si: SI, recorder: Recorder
  ) -> None:
    t, inv = await happy(si, amount=-11231, remaining=11231.25)
    res = await post(client, t, inv)
    assert res.status_code == 200, res.text
    body = res.json()
    assert (body["invoice_status"], body["remaining_amount"], body["paid_amount"]) == ("paid", 0, 11231.25)
    assert si.payment_entries[0][11] == 11231.25
    assert num(si.line("2440")["debit_amount"]) == 11231.25  # type: ignore[index]
    assert num(si.line("1930")["credit_amount"]) == 11231  # type: ignore[index]
    assert num(si.line("3740")["credit_amount"]) == 0.25  # type: ignore[index]

  async def test_returns_400_match_si_amount_exceeds_remaining_when_tx_exceeds_invoice_remaining_past_the_bank_fee_cap(
    self, client: httpx.AsyncClient, si: SI
  ) -> None:
    t = await tx(si.session, si.company, si.user, -12000)
    inv = await invoice(si.session, si.company, si.user, remaining=5000, supplier_type="swedish_business")
    res = await post(client, t, inv)
    assert res.status_code == 400
    error = res.json()["error"]
    assert error["code"] == "MATCH_SI_AMOUNT_EXCEEDS_REMAINING"
    assert (error["details"]["transaction_amount"], error["details"]["remaining_amount"], error["details"]["excess"]) == (12000, 5000, 7000)

  async def test_succeeds_for_an_overdue_invoice_status_is_a_valid_cas_target(self, client: httpx.AsyncClient, si: SI, recorder: Recorder) -> None:
    t, inv = await happy(si, amount=-1000, remaining=1000, status="overdue")
    assert (await post(client, t, inv)).status_code == 200

  async def test_does_not_trigger_the_overshoot_guard_on_a_cross_currency_row_inside_the_limit(
    self, client: httpx.AsyncClient, si: SI, recorder: Recorder
  ) -> None:
    # 4 % over the rate: a card rate. The band reads it as the whole remainder.
    t, inv = await happy(si, amount=-2400, currency_of_invoice="EUR", remaining=200, exchange_rate=11.5)
    assert (await post(client, t, inv)).status_code == 200

  async def test_refuses_a_sek_row_past_the_limit_of_a_foreign_remainder_never_a_kursforlust_of_7_700_kr(
    self, client: httpx.AsyncClient, si: SI, recorder: Recorder
  ) -> None:
    t, inv = await happy(si, amount=-10000, currency_of_invoice="EUR", remaining=200, exchange_rate=11.5)
    res = await post(client, t, inv)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "MATCH_SI_AMOUNT_EXCEEDS_REMAINING"
    assert si.payment_entries == []

  async def test_asks_for_the_payment_day_rate_of_the_invoice_currency_on_a_cross_currency_row_and_only_then(
    self, client: httpx.AsyncClient, si: SI, recorder: Recorder
  ) -> None:
    t, inv = await happy(si, amount=-2400, currency_of_invoice="EUR", remaining=200, exchange_rate=11.5)
    await post(client, t, inv)
    assert [(currency, str(day)) for currency, day in si.rate_calls] == [("EUR", "2026-05-12")]

    si.rate_calls.clear()
    t, inv = await happy(si, amount=-500, remaining=500)
    await post(client, t, inv)
    assert si.rate_calls == []

  async def test_reads_a_part_of_the_remainder_at_the_payment_day_rate_half_a_payment_is_a_partial_not_a_gain(
    self, client: httpx.AsyncClient, session: AsyncSession, si: SI, recorder: Recorder
  ) -> None:
    si.rate = {"currency": "EUR", "rate": 11.4, "date": "2026-05-12"}
    t, inv = await happy(si, amount=-5700, currency_of_invoice="EUR", remaining=1000, exchange_rate=11.3)
    res = await post(client, t, inv)
    assert res.status_code == 200, res.text
    args = si.payment_entries[0]
    # 500 EUR at the booking rate off 2440, 5 700 kr off the bank, 50 kr the loss.
    assert args[4] == 5650
    assert float(args[6]) == pytest.approx(-50, abs=0.005)
    row = await fetch_row(session, "supplier_invoices", inv)
    assert (row["status"], float(row["remaining_amount"])) == ("partially_paid", 500)

  async def test_clears_what_2440_carries_on_a_full_settlement_not_the_rate(self, client: httpx.AsyncClient, si: SI, recorder: Recorder) -> None:
    registration = await posted_entry(si.session, si.company, si.user, [("6110", 1965.44, 0), ("2440", 0, 1965.44)])
    t, inv = await happy(si, amount=-1965.43, currency_of_invoice="EUR", remaining=176.7, exchange_rate=11.123, registration_journal_entry_id=registration)
    res = await post(client, t, inv)
    assert res.status_code == 200, res.text
    args = si.payment_entries[0]
    assert float(args[4]) == 1965.44
    assert float(args[6]) == pytest.approx(0.01, abs=0.005)


class TestCashMethodAndFx:
  async def test_full_cross_currency_settlement_books_at_the_payment_rate_no_fx_unsupported_error(
    self, client: httpx.AsyncClient, si: SI, recorder: Recorder
  ) -> None:
    t = await tx(si.session, si.company, si.user, -239)
    inv = await invoice(si.session, si.company, si.user, currency="USD", exchange_rate=9.20, remaining=25)
    await set_settings(si.session, si.company, accounting_method="cash")
    res = await post(client, t, inv)
    assert res.status_code == 200, res.text
    assert len(si.cash_entries) == 1
    assert si.payment_entries == []
    assert si.cash_entries[0][9] == 239

  async def test_full_same_currency_foreign_settlement_passes_the_actual_bank_sek_to_the_cash_builder(
    self, client: httpx.AsyncClient, si: SI, recorder: Recorder
  ) -> None:
    t = await tx(si.session, si.company, si.user, -19, currency="USD", amount_sek=-175.28)
    inv = await invoice(si.session, si.company, si.user, currency="USD", exchange_rate=9.20, remaining=19)
    await set_settings(si.session, si.company, accounting_method="cash")
    res = await post(client, t, inv)
    assert res.status_code == 200, res.text
    assert si.cash_entries[0][9] == Decimal("175.28")

  async def test_foreign_tx_with_no_amount_sek_books_at_the_invoice_rate_not_the_raw_foreign_amount(
    self, client: httpx.AsyncClient, si: SI, recorder: Recorder
  ) -> None:
    t = await tx(si.session, si.company, si.user, -19, currency="USD")
    inv = await invoice(si.session, si.company, si.user, currency="USD", exchange_rate=9.225, remaining=19)
    await set_settings(si.session, si.company, accounting_method="cash")
    res = await post(client, t, inv)
    assert res.status_code == 200, res.text
    assert len(si.cash_entries) == 1
    # No bogus settledBankSek=19 override: the builder uses the invoice rate.
    assert si.cash_entries[0][9] is None

  async def test_partial_foreign_payment_under_the_cash_method_is_still_rejected(self, client: httpx.AsyncClient, si: SI) -> None:
    t = await tx(si.session, si.company, si.user, -10, currency="USD", amount_sek=-92.25)
    inv = await invoice(si.session, si.company, si.user, currency="USD", exchange_rate=9.20, remaining=19)
    await set_settings(si.session, si.company, accounting_method="cash")
    res = await post(client, t, inv)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "MATCH_SI_CASH_FX_UNSUPPORTED"
    assert si.cash_entries == []

  async def test_absorbs_ore_under_the_cash_method_a_rounded_down_whole_krona_row_settles_in_full(
    self, client: httpx.AsyncClient, si: SI, recorder: Recorder
  ) -> None:
    t, inv = await happy(si, amount=-11231, remaining=11231.25, accounting_method="cash")
    res = await post(client, t, inv)
    assert res.status_code == 200, res.text
    body = res.json()
    assert len(si.cash_entries) == 1
    assert si.cash_entries[0][9] == 11231
    # The debt settled, not the cash moved: the 0,25 lives on 3740.
    assert (body["invoice_status"], body["remaining_amount"], body["paid_amount"]) == ("paid", 0, 11231.25)

  async def test_absorbs_ore_under_the_cash_method_a_rounded_up_whole_krona_row_is_not_an_overshoot(
    self, client: httpx.AsyncClient, si: SI, recorder: Recorder
  ) -> None:
    t, inv = await happy(si, amount=-1235, remaining=1234.56, accounting_method="cash")
    res = await post(client, t, inv)
    assert res.status_code == 200, res.text
    assert si.cash_entries[0][9] == 1235

  async def test_a_shortfall_of_a_krona_or_more_under_the_cash_method_is_still_a_partial_and_still_rejected(self, client: httpx.AsyncClient, si: SI) -> None:
    t, inv = await happy(si, amount=-11230, remaining=11231.25, accounting_method="cash")
    res = await post(client, t, inv)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "SI_CASH_PARTIAL_UNSUPPORTED"
    assert (si.cash_entries, si.created) == ([], [])

  async def test_an_overshoot_of_a_krona_or_more_under_the_cash_method_settles_in_full_with_the_excess_as_a_bank_fee(
    self, client: httpx.AsyncClient, si: SI, recorder: Recorder
  ) -> None:
    t, inv = await happy(si, amount=-1236, remaining=1234.56, accounting_method="cash")
    res = await post(client, t, inv)
    assert res.status_code == 200, res.text
    args = si.cash_entries[0]
    assert args[9] == Decimal("1234.56")  # settledBankSek: the invoice part
    assert args[11] == Decimal("1.44")  # bankFeeSek

  async def test_a_previously_part_paid_kontantmetoden_invoice_stays_blocked_even_when_the_row_is_within_the_ore_band(
    self, client: httpx.AsyncClient, si: SI
  ) -> None:
    t, inv = await happy(si, amount=-500, remaining=500.4, paid=500, accounting_method="cash")
    res = await post(client, t, inv)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "SI_CASH_PARTIAL_UNSUPPORTED"
    assert si.cash_entries == []


class TestTheRowsUnderlag:
  async def test_runs_the_one_underlag_step_on_the_payment_verifikat(
    self, client: httpx.AsyncClient, session: AsyncSession, si: SI, recorder: Recorder
  ) -> None:
    doc = await insert_document(session, si.company, si.user.id)
    t, inv = await happy(si, amount=-1000, remaining=1000, document_id=doc)
    res = await post(client, t, inv)
    assert res.status_code == 200, res.text
    assert si.underlag_calls == [(str(si.company), str(t), res.json()["journal_entry_id"])]


class TestPaymentJeFailureAborts:
  async def test_returns_500_match_si_je_failed_and_mutates_nothing_when_the_engine_throws_pure_sek_path(
    self, client: httpx.AsyncClient, session: AsyncSession, si: SI
  ) -> None:
    t, inv = await happy(si, amount=-29890, remaining=29890)
    si.entry_answer = RuntimeError("boom")
    res = await post(client, t, inv)
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "MATCH_SI_JE_FAILED"
    assert (await fetch_row(session, "supplier_invoices", inv))["status"] == "registered"

  async def test_maps_a_bookkeeping_error_missing_account_to_its_structured_code_and_aborts(self, client: httpx.AsyncClient, si: SI) -> None:
    t, inv = await happy(si, amount=-11231, remaining=11231.25)
    si.entry_answer = AccountsNotInChartError(["3740"])
    res = await post(client, t, inv)
    assert res.status_code >= 400
    assert res.json()["error"]["code"] == AccountsNotInChartError(["3740"]).code
    assert res.json()["error"]["details"]["account_numbers"] == ["3740"]

  async def test_returns_match_si_je_failed_when_the_engine_resolves_without_an_entry(self, client: httpx.AsyncClient, si: SI) -> None:
    t, inv = await happy(si, amount=-100, remaining=100)
    si.entry_answer = None
    res = await post(client, t, inv)
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "MATCH_SI_JE_FAILED"


class TestBankFeeOnTop:
  async def test_settles_a_eur_invoice_in_full_and_passes_the_card_fee_to_the_payment_entry(
    self, client: httpx.AsyncClient, session: AsyncSession, si: SI, recorder: Recorder
  ) -> None:
    # 1 739,43 EUR booked at 11,055 (19 229,40 kr on 2440); the card drew 1 749,70 EUR = 19 382,30 kr.
    t = await tx(si.session, si.company, si.user, -1749.7, currency="EUR", amount_sek=-19382.3)
    inv = await invoice(si.session, si.company, si.user, currency="EUR", exchange_rate=11.055, remaining=1739.43)
    res = await post(client, t, inv)
    assert res.status_code == 200, res.text
    body = res.json()
    assert (body["invoice_status"], body["paid_amount"], body["remaining_amount"]) == ("paid", 1739.43, 0)
    args = si.payment_entries[0]
    assert (args[4], args[6], args[10]) == (Decimal("19229.4"), Decimal("-39.13"), Decimal("113.77"))
    assert [p["amount"] for p in await payment_rows(session, inv)] == [Decimal("1739.43")]

  async def test_books_a_sek_overpayment_as_2440_in_full_the_whole_bank_row_on_1930_and_the_excess_on_6570(
    self, client: httpx.AsyncClient, si: SI, recorder: Recorder
  ) -> None:
    t, inv = await happy(si, amount=-1050, remaining=1000)
    assert (await post(client, t, inv)).status_code == 200
    assert [(r["account_number"], num(r["debit_amount"]), num(r["credit_amount"])) for r in si.lines()] == [
      ("2440", 1000, 0),
      ("1930", 0, 1050),
      ("6570", 50, 0),
    ]


class TestTheSettledInvoiceDimensions:
  @pytest.mark.parametrize(
    ("remaining", "cash", "accounts"),
    [
      pytest.param(11231.25, 11231, ["2440", "1930", "3740"], id="öresavrundning"),
      pytest.param(1000, 1050, ["2440", "1930", "6570"], id="a bank fee on top of the invoice"),
      pytest.param(1000, 1000, ["2440", "1930"], id="an exact payment"),
      pytest.param(1000, 400, ["2440", "1930"], id="a partial payment"),
    ],
  )
  async def test_tags_every_leg_of_a_pure_sek_settlement(
    self, client: httpx.AsyncClient, si: SI, recorder: Recorder, remaining: float, cash: int, accounts: list[str]
  ) -> None:
    t, inv = await happy(si, amount=-cash, remaining=remaining, default_dimensions=BAG)
    assert (await post(client, t, inv)).status_code == 200
    assert [r["account_number"] for r in si.lines()] == accounts
    for row in si.lines():
      assert row["dimensions"] == BAG

  async def test_tags_the_kursvinst_leg_of_a_foreign_invoice_paid_from_a_sek_account(self, client: httpx.AsyncClient, si: SI, recorder: Recorder) -> None:
    t = await tx(si.session, si.company, si.user, -1080)
    inv = await invoice(si.session, si.company, si.user, currency="EUR", exchange_rate=11, remaining=100, default_dimensions=BAG)
    assert (await post(client, t, inv)).status_code == 200
    assert [[r["account_number"], num(r["debit_amount"]), num(r["credit_amount"]), r.get("dimensions")] for r in si.lines()] == [
      ["2440", 1100, 0, BAG],
      ["1930", 0, 1080, BAG],
      ["3960", 0, 20, BAG],
    ]

  async def test_books_an_untagged_invoice_with_untagged_lines_as_before(self, client: httpx.AsyncClient, si: SI, recorder: Recorder) -> None:
    t, inv = await happy(si, amount=-11231, remaining=11231.25)
    assert (await post(client, t, inv)).status_code == 200
    assert len(si.lines()) == 3
    for row in si.lines():
      assert row.get("dimensions") is None

  @pytest.mark.parametrize(("currency", "rate"), [pytest.param("SEK", None, id="a pure-SEK settlement"), pytest.param("EUR", 11, id="a foreign settlement")])
  async def test_answers_400_invoice_paid_no_fiscal_period_outside_an_open_period_booking_nothing(
    self, client: httpx.AsyncClient, session: AsyncSession, si: SI, currency: str, rate: Any
  ) -> None:
    t = await tx(si.session, si.company, si.user, -1000)
    inv = await invoice(si.session, si.company, si.user, currency=currency, exchange_rate=rate, remaining=1000 if currency == "SEK" else 91)
    si.fiscal_period = None
    res = await post(client, t, inv)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "INVOICE_PAID_NO_FISCAL_PERIOD"
    assert (si.payment_entries, si.created) == ([], [])
    assert (await fetch_row(session, "supplier_invoices", inv))["status"] == "registered"


class TestUserEditedLines:
  async def test_books_each_edited_line_with_its_own_dimensions(self, client: httpx.AsyncClient, si: SI, recorder: Recorder) -> None:
    t, inv = await happy(si, amount=-1000, remaining=1000)
    res = await post(
      client,
      t,
      inv,
      [
        {"account_number": "2440", "debit_amount": 1000, "credit_amount": 0, "dimensions": {"6": "P1"}},
        {"account_number": "1930", "debit_amount": 0, "credit_amount": 1000, "dimensions": {"1": "KS1"}},
      ],
    )
    assert res.status_code == 200, res.text
    [created] = si.created
    assert created["source_type"] == "supplier_invoice_paid"
    assert [(r["account_number"], r.get("dimensions")) for r in created["lines"]] == [("2440", {"6": "P1"}), ("1930", {"1": "KS1"})]

  async def test_refuses_an_edited_line_whose_dimension_bag_is_invalid_with_400_booking_nothing(self, client: httpx.AsyncClient, si: SI) -> None:
    res = await post(
      client,
      uuid4(),
      uuid4(),
      [
        {"account_number": "2440", "debit_amount": 1000, "credit_amount": 0, "dimensions": {"projekt": "P1"}},
        {"account_number": "1930", "debit_amount": 0, "credit_amount": 1000},
      ],
    )
    assert res.status_code == 400
    assert si.created == []


REGISTRATION_ENTRY = {
  "entry_date": "2026-05-02",
  "description": "Leverantörsfaktura",
  "lines": [
    {"account_number": "6110", "debit_amount": 1912, "credit_amount": 0, "line_description": None},
    {"account_number": "2641", "debit_amount": 478, "credit_amount": 0, "line_description": None},
    {"account_number": "2440", "debit_amount": 0, "credit_amount": 2390, "line_description": None},
  ],
  "total_debit": 2390,
  "total_credit": 2390,
  "balanced": True,
  "note": "",
}


@dataclass
class Registration:
  """lib/supplier-invoices/registration-first.ts, mocked per case: the plan and the booking it answers."""

  plan: dict[str, Any]
  booking: dict[str, Any] = field(default_factory=lambda: {"ok": True, "journalEntryId": "je-registration", "bookedHere": True, "warnings": []})
  plan_calls: list[tuple[dict[str, Any], Any]] = field(default_factory=list)
  book_calls: int = 0


def registration_first(monkeypatch: pytest.MonkeyPatch, si: SI, plan: dict[str, Any], booking: dict[str, Any] | None = None) -> Registration:
  """purchasing.api.10's module."""
  module = importlib.import_module("api.supplier_invoices.registration_first")
  r = Registration(plan, **({"booking": booking} if booking else {}))

  async def plan_registration(_ctx: Any, invoice: dict[str, Any], *, settlement_date: Any) -> Any:
    r.plan_calls.append((invoice, settlement_date))
    return {"supplierInvoiceId": str(invoice["id"]), **r.plan} if r.plan["ok"] else r.plan

  async def book_registration(_ctx: Any, _plan: Any) -> Any:
    r.book_calls += 1
    si.order.append("registration")
    return r.booking

  monkeypatch.setattr(module, "plan_registration_before_settlement", plan_registration)
  monkeypatch.setattr(module, "book_registration_before_settlement", book_registration)
  return r


REQUIRED_PLAN = {"ok": True, "required": True, "entry": REGISTRATION_ENTRY, "payableSek": 2390, "createsAccrualSchedules": False}


async def unmatched(session: AsyncSession, supplier_invoice_id: UUID, tx_id: UUID) -> bool:
  """Neither the invoice's ledger, the bank row's link nor a payment row was written."""
  si_row = await fetch_row(session, "supplier_invoices", supplier_invoice_id)
  tx_row = await fetch_row(session, "transactions", tx_id)
  return si_row["status"] == "registered" and tx_row["supplier_invoice_id"] is None and await payment_rows(session, supplier_invoice_id) == []


class TestADeferredInvoicePaidBeforeBokfor:
  async def test_books_the_registration_first_then_the_2440_clearing_and_names_the_registration(
    self, client: httpx.AsyncClient, si: SI, recorder: Recorder, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    t, inv = await happy(si, amount=-2390, remaining=2390)
    r = registration_first(monkeypatch, si, REQUIRED_PLAN)
    res = await post(client, t, inv)
    assert res.status_code == 200, res.text
    assert res.json()["registration_journal_entry_id"] == "je-registration"
    [(planned, opts)] = r.plan_calls
    assert (str(planned["id"]), opts) == (str(inv), "2026-05-12")
    assert si.order == ["registration", "create"]
    assert num(si.line("2440")["debit_amount"]) == 2390  # type: ignore[index]

  async def test_clears_what_the_registration_will_leave_on_2440_off_its_dry_run_no_voucher_holds_it_yet(
    self, client: httpx.AsyncClient, si: SI, recorder: Recorder, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # 141.36 + 35.34 EUR at 11.123: the registration credits 1965.44, the rate says 1965.43.
    si.rate = {"currency": "EUR", "rate": 11.123, "date": "2026-05-12"}
    t, inv = await happy(si, amount=-1965.43, currency_of_invoice="EUR", remaining=176.7, exchange_rate=11.123)
    registration_first(monkeypatch, si, {**REQUIRED_PLAN, "payableSek": 1965.44})
    res = await post(client, t, inv)
    assert res.status_code == 200, res.text
    args = si.payment_entries[0]
    assert float(args[4]) == 1965.44
    assert float(args[6]) == pytest.approx(0.01, abs=0.005)

  async def test_a_refused_registration_refuses_the_match_no_payment_verifikat_no_ledger_update_no_link(
    self, client: httpx.AsyncClient, session: AsyncSession, si: SI, recorder: Recorder, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    t, inv = await happy(si, amount=-2390, remaining=2390)
    details = {"registration_first": True, "supplier_invoice_id": str(inv)}
    r = registration_first(monkeypatch, si, {"ok": False, "code": "SI_ACCRUED_COST_PERIOD_LOCKED", "details": details})
    res = await post(client, t, inv)
    assert res.status_code == 400
    error = res.json()["error"]
    assert (error["code"], error["details"]["registration_first"]) == ("SI_ACCRUED_COST_PERIOD_LOCKED", True)
    assert (r.book_calls, si.payment_entries, si.created) == (0, [], [])
    assert await unmatched(session, inv, t)

  async def test_a_refusal_at_booking_time_a_concurrent_change_books_no_payment(
    self, client: httpx.AsyncClient, si: SI, recorder: Recorder, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    t, inv = await happy(si, amount=-2390, remaining=2390)
    details = {"registration_first": True, "supplier_invoice_id": str(inv)}
    registration_first(monkeypatch, si, REQUIRED_PLAN, {"ok": False, "code": "SI_BOOK_CONFLICT", "details": details})
    assert (await post(client, t, inv)).status_code == 409
    assert si.created == []

  async def test_a_booked_or_kontantmetoden_invoice_matches_as_before_with_no_registration_id(
    self, client: httpx.AsyncClient, si: SI, recorder: Recorder
  ) -> None:
    t, inv = await happy(si, amount=-2390, remaining=2390)
    res = await post(client, t, inv)
    assert res.status_code == 200, res.text
    assert "registration_journal_entry_id" not in res.json()
    assert len(si.created) == 1


class TestABankRowThatIsAlreadyBooked:
  """accounted#58: matching a booked row posted a second payment verifikat. The refusal names the verifikat; the dialog's
  "Återför och matcha" resends with storno_existing, which reverses the row's own categorization first."""

  async def booked(self, si: SI) -> tuple[UUID, UUID, UUID, str]:
    """The row booked by its own categorization: a posted bank_transaction verifikat the row points at."""
    t, inv = await happy(si, amount=-225, remaining=225, supplier_type="swedish_business")
    own = await posted_entry(si.session, si.company, si.user, [("6200", 225, 0), ("1930", 0, 225)])
    async with replica(si.session):
      await si.session.execute(text("UPDATE journal_entries SET source_type = 'bank_transaction', source_id = :t WHERE id = :id"), {"t": t, "id": own})
      await si.session.execute(text("UPDATE transactions SET journal_entry_id = :je WHERE id = :id"), {"je": own, "id": t})
    entry = await fetch_row(si.session, "journal_entries", own)
    return t, inv, own, f"{entry['voucher_series']}{entry['voucher_number']}"

  async def test_answers_409_match_si_tx_already_booked_naming_the_verifikat_and_books_nothing(
    self, client: httpx.AsyncClient, session: AsyncSession, si: SI, recorder: Recorder
  ) -> None:
    t, inv, own, voucher = await self.booked(si)
    res = await post(client, t, inv)
    assert res.status_code == 409, res.text
    error = res.json()["error"]
    assert error["code"] == "MATCH_SI_TX_ALREADY_BOOKED"
    assert error["details"] == {"journal_entry_id": str(own), "voucher": voucher, "via": "pointer", "storno_allowed": True}
    assert f"verifikat {voucher}" in error["message"]
    assert (si.created, si.reversed) == ([], [])
    assert await unmatched(session, inv, t)

  async def test_with_storno_existing_reverses_the_rows_own_categorization_then_books_the_payment_on_the_row(
    self, client: httpx.AsyncClient, session: AsyncSession, si: SI, recorder: Recorder
  ) -> None:
    t, inv, own, _ = await self.booked(si)
    res = await post(client, t, inv, storno_existing=True)
    assert res.status_code == 200, res.text
    assert res.json()["journal_entry_id"] == si.entry_ids[0]
    assert si.reversed == [(str(si.company), str(si.user.id), str(own))]
    assert si.order == ["reverse", "create"]
    assert "storno_conflict_resolved" in [log[2] for log in recorder.match_log]
    # The claim accepts the pointer it read, or the null the storno released.
    row = await fetch_row(session, "transactions", t)
    assert (row["supplier_invoice_id"], str(row["journal_entry_id"])) == (inv, si.entry_ids[0])

  async def test_rejects_a_storno_existing_that_is_not_a_boolean_with_400(self, client: httpx.AsyncClient, company: UUID, si: SI) -> None:
    assert (await post(client, uuid4(), uuid4(), storno_existing="yes")).status_code == 400
    assert si.created == []


CANDIDATE_ID = "33333333-3333-4333-8333-333333333333"
OTHER_ID = "44444444-4444-4444-8444-444444444444"
CANDIDATE = {
  "journal_entry_id": CANDIDATE_ID,
  "voucher_label": "A7",
  "entry_date": "2026-05-11",
  "description": "Betalning leverantör",
  "amount": 225,
  "bank_account_number": "1930",
  "reason": "exact_amount_within_window",
  "amount_verified": True,
  "unverified_reason": None,
}


class TestAVerifikatAlreadyBooksThePayment:
  async def open_row(self, si: SI) -> tuple[UUID, UUID]:
    return await happy(si, amount=-225, cash_ledger="1930", remaining=225, supplier_type="swedish_business")

  async def test_answers_409_match_si_possible_duplicate_naming_the_verifikat_and_books_nothing(
    self, client: httpx.AsyncClient, session: AsyncSession, si: SI, recorder: Recorder
  ) -> None:
    t, inv = await self.open_row(si)
    si.duplicate = CANDIDATE
    res = await post(client, t, inv)
    assert res.status_code == 409, res.text
    error = res.json()["error"]
    assert (error["code"], error["details"]["candidate"]) == ("MATCH_SI_POSSIBLE_DUPLICATE", CANDIDATE)
    # The row as the door read it: its own currency and settlement account.
    [(args, opts)] = si.duplicate_calls
    row = await fetch_row(session, "transactions", t)
    assert (str(args["companyId"]), str(args["transactionId"]), args["transactionDate"]) == (str(si.company), str(t), "2026-05-12")
    assert (float(args["transactionAmount"]), args["transactionCurrency"], str(args["cashAccountId"])) == (-225, "SEK", str(row["cash_account_id"]))
    assert opts == {"skipClaimed": True}  # the supplier reading: another invoice's payment is never named
    assert (si.created, si.reversed) == ([], [])
    assert await unmatched(session, inv, t)

  async def test_books_with_force_bound_to_the_verifikat_it_named_and_logs_the_dismissed_verifikat(
    self, client: httpx.AsyncClient, si: SI, recorder: Recorder
  ) -> None:
    t, inv = await happy(si, amount=-225, remaining=225)
    si.duplicate = CANDIDATE
    res = await post(client, t, inv, force=True, expected_journal_entry_id=CANDIDATE_ID)
    assert res.status_code == 200, res.text
    assert len(si.created) == 1
    [details] = [log[3] for log in recorder.match_log if log[2] == "matched"]
    assert details["newState"]["dismissed_duplicate_journal_entry_id"] == CANDIDATE_ID

  async def test_refuses_force_naming_another_verifikat_with_409_match_si_force_candidate_mismatch_booking_nothing(
    self, client: httpx.AsyncClient, session: AsyncSession, si: SI, recorder: Recorder
  ) -> None:
    t, inv = await self.open_row(si)
    si.duplicate = CANDIDATE
    res = await post(client, t, inv, force=True, expected_journal_entry_id=OTHER_ID)
    assert res.status_code == 409, res.text
    error = res.json()["error"]
    assert error["code"] == "MATCH_SI_FORCE_CANDIDATE_MISMATCH"
    assert error["details"] == {"expected_journal_entry_id": OTHER_ID, "detected_journal_entry_id": CANDIDATE_ID}
    assert (si.created, si.reversed) == ([], [])
    assert await unmatched(session, inv, t)

  async def test_refuses_force_when_nothing_is_detected_any_more_the_caller_retries_without_force(
    self, client: httpx.AsyncClient, session: AsyncSession, si: SI, recorder: Recorder
  ) -> None:
    t, inv = await self.open_row(si)
    res = await post(client, t, inv, force=True, expected_journal_entry_id=CANDIDATE_ID)
    assert res.status_code == 409, res.text
    assert res.json()["error"]["code"] == "MATCH_SI_FORCE_CANDIDATE_MISMATCH"
    assert (si.created, si.reversed) == ([], [])
    assert await unmatched(session, inv, t)

  async def test_rejects_force_without_expected_journal_entry_id_400_before_reading_anything(self, client: httpx.AsyncClient, company: UUID, si: SI) -> None:
    assert (await post(client, uuid4(), uuid4(), force=True)).status_code == 400
    assert (si.duplicate_calls, si.created) == ([], [])

  async def test_a_failed_detection_lets_the_match_through_without_force_as_on_the_customer_match(
    self, client: httpx.AsyncClient, si: SI, recorder: Recorder
  ) -> None:
    t, inv = await happy(si, amount=-225, remaining=225)
    si.duplicate = RuntimeError("read failed")
    res = await post(client, t, inv)
    assert res.status_code == 200, res.text
    assert len(si.created) == 1

  async def test_a_failed_detection_refuses_force_it_needs_the_verifikat_it_names(
    self, client: httpx.AsyncClient, session: AsyncSession, si: SI, recorder: Recorder
  ) -> None:
    t, inv = await self.open_row(si)
    si.duplicate = RuntimeError("read failed")
    res = await post(client, t, inv, force=True, expected_journal_entry_id=CANDIDATE_ID)
    assert res.status_code == 500
    assert (si.created, si.reversed) == ([], [])
    assert await unmatched(session, inv, t)


class TestAMatchThatStopsAfterThePaymentVerifikatPosted:
  """Fortknox's own (book-supplier-bank-match.booked-row.test.ts is tests/invoicing/test_book_supplier_bank_match_booked_row.py): nothing the match wrote may
  stay, and its verifikat is cancelled."""

  @pytest.fixture
  def cancelled(self, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    ids: list[str] = []

    async def cancel(_session: Any, _company_id: Any, _user_id: Any, entry_id: str, _explanation: str) -> bool:
      ids.append(entry_id)
      return True

    monkeypatch.setattr(book_supplier_bank_match, "cancel_orphaned_payment_entry", cancel)
    return ids

  async def expect_undone(self, si: SI, inv: UUID, t: UUID, cancelled: list[str]) -> None:
    assert await unmatched(si.session, inv, t)
    si_row = await fetch_row(si.session, "supplier_invoices", inv)
    assert (si_row["paid_amount"], si_row["remaining_amount"], si_row["paid_at"], si_row["payment_journal_entry_id"]) == (0, 1000, None, None)
    tx_row = await fetch_row(si.session, "transactions", t)
    assert (tx_row["journal_entry_id"], tx_row["is_business"], tx_row["potential_supplier_invoice_id"]) == (None, None, inv)
    assert cancelled == si.entry_ids

  @pytest.mark.parametrize(
    ("table", "operation", "errcode", "status", "code"),
    [
      ("supplier_invoice_payments", "INSERT", "23505", 409, "MATCH_SI_DUPLICATE_PAYMENT"),
      ("supplier_invoice_payments", "INSERT", "42P01", 500, "MATCH_SI_RECORD_PAYMENT_FAILED"),
    ],
  )
  async def test_a_payment_that_cannot_be_recorded_undoes_the_match(
    self, client: httpx.AsyncClient, si: SI, recorder: Recorder, cancelled: list[str], table: str, operation: str, errcode: str, status: int, code: str
  ) -> None:
    t, inv = await happy(si, amount=-1000, remaining=1000)
    async with replica(si.session):
      await si.session.execute(text("UPDATE transactions SET potential_supplier_invoice_id = :i WHERE id = :t"), {"i": inv, "t": t})
    async with refuse(si.session, table, operation, errcode=errcode):
      res = await post(client, t, inv)
    assert (res.status_code, res.json()["error"]["code"]) == (status, code)
    await self.expect_undone(si, inv, t, cancelled)

  async def test_a_row_claimed_meanwhile_cancels_the_verifikat_and_answers_409(
    self, client: httpx.AsyncClient, si: SI, recorder: Recorder, cancelled: list[str], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    t, inv = await happy(si, amount=-1000, remaining=1000)
    create = engine.create_journal_entry

    async def raced(*args: Any, **kwargs: Any) -> Any:
      other = await posted_entry(si.session, si.company, si.user)
      await si.session.execute(text("UPDATE transactions SET journal_entry_id = :je WHERE id = :t"), {"je": other, "t": t})
      return await create(*args, **kwargs)

    monkeypatch.setattr(engine, "create_journal_entry", raced)
    res = await post(client, t, inv)
    assert (res.status_code, res.json()["error"]["code"]) == (409, "MATCH_SI_TX_ALREADY_BOOKED")
    assert res.json()["error"]["details"] == {"journal_entry_id": None, "voucher": None, "via": "concurrent", "storno_allowed": False}
    assert await unmatched(si.session, inv, t)
    assert cancelled == si.entry_ids
