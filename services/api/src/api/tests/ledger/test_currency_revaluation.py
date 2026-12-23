"""Port of src/lib/bookkeeping/__tests__/currency-revaluation.test.ts (45 cases) against api.currency.revaluation.

Accounted's test mocked the Supabase client with in-memory tables, the Riksbanken rate and the engine. Here the
invoice, supplier-invoice, payment and settings rows are real rows in the migrated database; the closing rate is
still a fake (`rates`), so nothing reaches Riksbanken, and so is createJournalEntry (`posted`), the engine echo
the TS mocked. The reports reskontra helpers are owner fakes while they are stubs (owner_fakes), and the bookkeeping
error class the idempotency case raises is given its TS constructor while it is a stub class.
"""

from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from itertools import count
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping import engine
from api.bookkeeping import service as bookkeeping_service
from api.common.error_messages import get_error_message
from api.common.port_stub import PortStub
from api.companies.accounting_method import AccountingMethodUnavailableError
from api.currency import revaluation, riksbanken
from api.currency.revaluation import (
  ClosingRateUnavailableError,
  execute_currency_revaluation,
  get_open_foreign_currency_payables,
  get_open_foreign_currency_receivables,
  preview_currency_revaluation,
)
from api.models.user import User
from api.tests.ledger.conftest import insert_entry, insert_period
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CLOSING = "2024-12-31"
_arrival = count(1)
# makeInvoice's default number is one constant; idx_invoices_company_invoice_number makes each row's unique.
_invoice_numbers = count(2024001)


# ── Fakes for the mocked collaborators ─────────────────────────────────────────────────────────────────────


class RateFake:
  """`mockRates`: price the given currencies; anything not listed resolves to None, which is exactly what
  fetch_exchange_rate does when Riksbanken is unreachable and the cache is empty."""

  def __init__(self) -> None:
    self.rates: dict[str, str] = {}
    self.calls: list[tuple[Any, ...]] = []

  def set(self, **rates: str) -> None:
    self.rates = rates

  async def __call__(self, currency: str, day: str | None = None, session: AsyncSession | None = None) -> Any:
    self.calls.append((currency, day, session))
    rate = self.rates.get(currency)
    return None if rate is None else {"currency": currency, "rate": Decimal(rate), "date": "2024-12-31"}


class EngineFake:
  """The TS's `vi.mock('../engine')`: createJournalEntry echoes its input as a posted entry."""

  def __init__(self) -> None:
    self.calls: list[tuple[Any, ...]] = []

  async def __call__(self, session: AsyncSession, company_id: Any, user_id: Any, input_: dict[str, Any], *_: Any) -> dict[str, Any]:
    self.calls.append((session, company_id, user_id, input_))
    return {
      "id": "entry-1",
      **input_,
      "lines": input_["lines"],
      "status": "posted",
      "voucher_number": 1,
      "voucher_series": "A",
      "user_id": user_id,
      "committed_at": "2024-12-31T00:00:00Z",
      "reversed_by_id": None,
      "reverses_id": None,
      "correction_of_id": None,
      "attachment_urls": None,
      "created_at": "2024-12-31T00:00:00Z",
      "updated_at": "2024-12-31T00:00:00Z",
    }


class _CurrencyRevaluationAlreadyExistsError(bookkeeping_service.CurrencyRevaluationAlreadyExistsError):
  """lib/bookkeeping/errors.ts CurrencyRevaluationAlreadyExistsError's constructor, while the class is a stub."""

  def __init__(self) -> None:
    Exception.__init__(self, "Currency revaluation already exists for this period")
    self.name = "CurrencyRevaluationAlreadyExistsError"


@pytest.fixture
def rates(monkeypatch: pytest.MonkeyPatch) -> RateFake:
  fake = RateFake()
  monkeypatch.setattr(riksbanken, "fetch_exchange_rate", fake)
  return fake


@pytest.fixture
def posted(monkeypatch: pytest.MonkeyPatch) -> EngineFake:
  fake = EngineFake()
  monkeypatch.setattr(engine, "create_journal_entry", fake)
  try:
    bookkeeping_service.CurrencyRevaluationAlreadyExistsError()
  except PortStub:
    monkeypatch.setattr(bookkeeping_service, "CurrencyRevaluationAlreadyExistsError", _CurrencyRevaluationAlreadyExistsError)
  except Exception:
    pass  # the ported class constructs fine
  return fake


# ── Rows (tests/helpers makeInvoice / makeSupplierInvoice defaults) ──────────────────────────────────────────


async def insert_invoice(session: AsyncSession, company: UUID, user: User, **overrides: Any) -> str:
  row: dict[str, Any] = {
    "id": uuid4(),
    "invoice_number": f"F-{next(_invoice_numbers)}",
    "invoice_date": "2024-06-15",
    "due_date": "2024-07-15",
    "status": "draft",
    "currency": "SEK",
    "exchange_rate": None,
    "total": 12500,
    "paid_at": None,
    "paid_amount": None,
    "remaining_amount": 12500,
    "document_type": "invoice",
    "journal_entry_id": None,
    "quote_status": None,
    "valid_until": None,
    **overrides,
  }
  if row["document_type"] == "quote":
    row["quote_status"] = "open"
    row["valid_until"] = row["due_date"]
  for key in ("invoice_date", "due_date", "valid_until"):
    if isinstance(row[key], str):
      row[key] = date.fromisoformat(row[key])
  if isinstance(row["paid_at"], str):
    row["paid_at"] = datetime.fromisoformat(row["paid_at"]).replace(tzinfo=UTC)
  for key in ("exchange_rate", "total", "paid_amount", "remaining_amount"):
    if row[key] is not None:
      row[key] = Decimal(str(row[key]))
  columns = ", ".join(row)
  await session.execute(
    text(f"INSERT INTO invoices (user_id, company_id, {columns}) VALUES (:user_id, :company_id, {', '.join(':' + k for k in row)})"),
    {"user_id": user.id, "company_id": company, **row},
  )
  return str(row["id"])


async def insert_supplier_invoice(session: AsyncSession, company: UUID, user: User, **overrides: Any) -> str:
  supplier_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO suppliers (id, user_id, company_id, name, supplier_type, country, default_payment_terms, default_currency)
      VALUES (:id, :u, :c, 'Leverantör AB', 'swedish_business', 'SE', 30, 'SEK')
    """),
    {"id": supplier_id, "u": user.id, "c": company},
  )
  row: dict[str, Any] = {
    "id": uuid4(),
    "supplier_id": supplier_id,
    "arrival_number": next(_arrival),
    "supplier_invoice_number": "LF-001",
    "invoice_date": "2024-06-01",
    "due_date": "2024-07-01",
    "received_date": "2024-06-02",
    "status": "registered",
    "currency": "SEK",
    "exchange_rate": None,
    "subtotal": 8000,
    "vat_amount": 2000,
    "total": 10000,
    "paid_amount": 0,
    "remaining_amount": 10000,
    "vat_treatment": "standard_25",
    "reverse_charge": False,
    "is_credit_note": False,
    "registration_journal_entry_id": None,
    **overrides,
  }
  for key in ("invoice_date", "due_date", "received_date"):
    row[key] = date.fromisoformat(row[key])
  for key in ("exchange_rate", "subtotal", "vat_amount", "total", "paid_amount", "remaining_amount"):
    if row[key] is not None:
      row[key] = Decimal(str(row[key]))
  columns = ", ".join(row)
  await session.execute(
    text(f"INSERT INTO supplier_invoices (user_id, company_id, {columns}) VALUES (:user_id, :company_id, {', '.join(':' + k for k in row)})"),
    {"user_id": user.id, "company_id": company, **row},
  )
  return str(row["id"])


async def insert_payment(session: AsyncSession, company: UUID, user: User, table: str, column: str, invoice_id: str, amount: int, payment_date: str) -> None:
  await session.execute(
    text(f"INSERT INTO {table} (user_id, company_id, {column}, payment_date, amount) VALUES (:u, :c, :i, :d, :a)"),
    {"u": user.id, "c": company, "i": UUID(invoice_id), "d": date.fromisoformat(payment_date), "a": Decimal(amount)},
  )


async def set_settings(session: AsyncSession, company: UUID, **values: Any) -> None:
  keys = ", ".join(values)
  params = ", ".join(f":{k}" for k in values)
  sets = ", ".join(f"{k} = EXCLUDED.{k}" for k in values)
  await session.execute(
    text(f"INSERT INTO company_settings (company_id, {keys}) VALUES (:c, {params}) ON CONFLICT (company_id) DO UPDATE SET {sets}"), {"c": company, **values}
  )


@pytest_asyncio.fixture(autouse=True)
async def default_settings(session: AsyncSession, company: UUID) -> None:
  """Every company has a settings row (accounting_method is NOT NULL); the posting path refuses one it cannot read
  (accounted#58). A case's own set_settings overrides it."""
  await session.execute(
    text("INSERT INTO company_settings (company_id, accounting_method) VALUES (:c, 'accrual') ON CONFLICT (company_id) DO NOTHING"), {"c": company}
  )


async def booked_entry(session: AsyncSession, company: UUID, user: User) -> UUID:
  """A posted verifikat for a row's journal_entry_id / registration_journal_entry_id."""
  period = await insert_period(session, company, user.id, start=date(2024, 1, 1), end=date(2024, 12, 31))
  entry_id, _ = await insert_entry(session, company, user.id, period, [("1510", 100, 0), ("3001", 0, 100)], entry_date=date(2024, 11, 1))
  return entry_id


def find_line(lines: list[dict[str, Any]], account: str, side: str) -> dict[str, Any] | None:
  return next((line for line in lines if line["account_number"] == account and line[side] > 0), None)


def balanced(lines: list[dict[str, Any]], cents: Callable[[Decimal], Any] = lambda v: round(v * 100)) -> bool:
  return cents(sum((line["debit_amount"] for line in lines), Decimal(0))) == cents(sum((line["credit_amount"] for line in lines), Decimal(0)))


@pytest.fixture
def make(session: AsyncSession, company: UUID, user: User) -> Any:
  class Make:
    async def invoice(self, **o: Any) -> str:
      return await insert_invoice(session, company, user, **o)

    async def supplier_invoice(self, **o: Any) -> str:
      return await insert_supplier_invoice(session, company, user, **o)

    async def invoice_payment(self, invoice_id: str, amount: int, payment_date: str) -> None:
      await insert_payment(session, company, user, "invoice_payments", "invoice_id", invoice_id, amount, payment_date)

    async def supplier_payment(self, invoice_id: str, amount: int, payment_date: str) -> None:
      await insert_payment(session, company, user, "supplier_invoice_payments", "supplier_invoice_id", invoice_id, amount, payment_date)

  return Make()


# ── getOpenForeignCurrencyReceivables ─────────────────────────────────────────────────────────────────────────


class TestGetOpenForeignCurrencyReceivables:
  async def test_returns_non_sek_invoices_with_sent_overdue_status(self, session: AsyncSession, company: UUID, make: Any) -> None:
    await make.invoice(status="sent", currency="EUR", exchange_rate=11.5, total=1000)
    await make.invoice(status="sent", currency="SEK", total=5000)
    result = await get_open_foreign_currency_receivables(session, company)
    assert len(result) == 1
    assert result[0]["currency"] == "EUR"

  async def test_excludes_paid_invoices(self, session: AsyncSession, company: UUID, make: Any) -> None:
    await make.invoice(status="paid", currency="EUR", exchange_rate=11.5, total=1000)
    assert await get_open_foreign_currency_receivables(session, company) == []

  async def test_never_revalues_a_quote_or_proforma(self, session: AsyncSession, company: UUID, make: Any) -> None:
    invoice = await make.invoice(status="sent", currency="EUR", exchange_rate=11.5)
    await make.invoice(status="sent", currency="EUR", exchange_rate=11.5, document_type="quote")
    await make.invoice(status="sent", currency="EUR", exchange_rate=11.5, document_type="proforma")
    result = await get_open_foreign_currency_receivables(session, company)
    assert [i["id"] for i in result] == [invoice]

  async def test_includes_partially_paid_invoices(self, session: AsyncSession, company: UUID, make: Any) -> None:
    await make.invoice(status="partially_paid", currency="EUR", exchange_rate=11.0, total=1000, paid_amount=400, remaining_amount=600)
    result = await get_open_foreign_currency_receivables(session, company)
    assert len(result) == 1
    assert result[0]["status"] == "partially_paid"

  async def test_returns_invoices_without_exchange_rate_so_the_caller_can_report_them(self, session: AsyncSession, company: UUID, make: Any) -> None:
    await make.invoice(status="sent", currency="EUR", exchange_rate=None, total=1000)
    result = await get_open_foreign_currency_receivables(session, company)
    assert len(result) == 1
    assert result[0]["exchange_rate"] is None


# ── getOpenForeignCurrencyPayables ────────────────────────────────────────────────────────────────────────────


class TestGetOpenForeignCurrencyPayables:
  async def test_returns_non_sek_supplier_invoices_with_open_status(self, session: AsyncSession, company: UUID, make: Any) -> None:
    await make.supplier_invoice(status="registered", currency="EUR", exchange_rate=11.5, remaining_amount=5000)
    await make.supplier_invoice(status="registered", currency="SEK", remaining_amount=3000)
    result = await get_open_foreign_currency_payables(session, company)
    assert len(result) == 1
    assert result[0]["currency"] == "EUR"

  async def test_includes_partially_paid_supplier_invoices(self, session: AsyncSession, company: UUID, make: Any) -> None:
    await make.supplier_invoice(status="partially_paid", currency="USD", exchange_rate=10.5, remaining_amount=2000)
    result = await get_open_foreign_currency_payables(session, company)
    assert len(result) == 1
    assert result[0]["remaining_amount"] == 2000

  async def test_excludes_paid_supplier_invoices(self, session: AsyncSession, company: UUID, make: Any) -> None:
    await make.supplier_invoice(status="paid", currency="EUR", exchange_rate=11.5)
    assert await get_open_foreign_currency_payables(session, company) == []


# ── previewCurrencyRevaluation ────────────────────────────────────────────────────────────────────────────────


class TestPreviewCurrencyRevaluation:
  async def test_returns_empty_preview_when_no_foreign_currency_items(self, session: AsyncSession, company: UUID, rates: RateFake) -> None:
    preview = await preview_currency_revaluation(session, company, CLOSING)
    assert preview["items"] == []
    assert preview["lines"] == []
    assert preview["netEffect"] == 0

  async def test_computes_receivable_gain(self, session: AsyncSession, company: UUID, make: Any, rates: RateFake) -> None:
    await make.invoice(status="sent", currency="EUR", exchange_rate=11.0, total=1000, invoice_number="F-001")
    rates.set(EUR="11.5")
    preview = await preview_currency_revaluation(session, company, CLOSING)
    assert len(preview["items"]) == 1
    assert preview["items"][0]["type"] == "receivable"
    assert preview["items"][0]["difference_sek"] == 500  # 1000 * (11.5 - 11.0)
    debit_1510 = find_line(preview["lines"], "1510", "debit_amount")
    credit_3960 = find_line(preview["lines"], "3960", "credit_amount")
    assert debit_1510 is not None and debit_1510["debit_amount"] == 500
    assert credit_3960 is not None and credit_3960["credit_amount"] == 500
    assert (preview["totalGain"], preview["totalLoss"], preview["netEffect"]) == (500, 0, 500)

  async def test_computes_receivable_loss(self, session: AsyncSession, company: UUID, make: Any, rates: RateFake) -> None:
    await make.invoice(status="overdue", currency="EUR", exchange_rate=12.0, total=1000, invoice_number="F-002")
    rates.set(EUR="11.5")
    preview = await preview_currency_revaluation(session, company, CLOSING)
    assert preview["items"][0]["difference_sek"] == -500  # 1000 * (11.5 - 12.0)
    credit_1510 = find_line(preview["lines"], "1510", "credit_amount")
    debit_7960 = find_line(preview["lines"], "7960", "debit_amount")
    assert credit_1510 is not None and credit_1510["credit_amount"] == 500
    assert debit_7960 is not None and debit_7960["debit_amount"] == 500
    assert (preview["totalLoss"], preview["totalGain"], preview["netEffect"]) == (500, 0, -500)

  async def test_computes_payable_loss_when_the_liability_grew(self, session: AsyncSession, company: UUID, make: Any, rates: RateFake) -> None:
    await make.supplier_invoice(status="registered", currency="EUR", exchange_rate=11.0, remaining_amount=2000, supplier_invoice_number="LF-001")
    rates.set(EUR="11.5")
    preview = await preview_currency_revaluation(session, company, CLOSING)
    assert preview["items"][0]["type"] == "payable"
    assert preview["items"][0]["difference_sek"] == 1000  # 2000 * (11.5 - 11.0)
    debit_7960 = find_line(preview["lines"], "7960", "debit_amount")
    credit_2440 = find_line(preview["lines"], "2440", "credit_amount")
    assert debit_7960 is not None and debit_7960["debit_amount"] == 1000
    assert credit_2440 is not None and credit_2440["credit_amount"] == 1000

  async def test_computes_payable_gain_when_the_liability_shrank(self, session: AsyncSession, company: UUID, make: Any, rates: RateFake) -> None:
    await make.supplier_invoice(status="approved", currency="EUR", exchange_rate=12.0, remaining_amount=2000, supplier_invoice_number="LF-002")
    rates.set(EUR="11.5")
    preview = await preview_currency_revaluation(session, company, CLOSING)
    assert preview["items"][0]["difference_sek"] == -1000  # 2000 * (11.5 - 12.0)
    debit_2440 = find_line(preview["lines"], "2440", "debit_amount")
    credit_3960 = find_line(preview["lines"], "3960", "credit_amount")
    assert debit_2440 is not None and debit_2440["debit_amount"] == 1000
    assert credit_3960 is not None and credit_3960["credit_amount"] == 1000

  async def test_handles_mixed_currencies(self, session: AsyncSession, company: UUID, make: Any, rates: RateFake) -> None:
    await make.invoice(status="sent", currency="EUR", exchange_rate=11.0, total=1000, invoice_number="F-EUR")
    await make.invoice(status="sent", currency="USD", exchange_rate=10.0, total=500, invoice_number="F-USD")
    rates.set(EUR="11.5", USD="10.5")
    preview = await preview_currency_revaluation(session, company, CLOSING)
    assert len(preview["items"]) == 2
    # EUR: 1000 * (11.5 - 11.0) = 500; USD: 500 * (10.5 - 10.0) = 250
    assert preview["totalGain"] == 750

  async def test_aggregates_journal_lines_with_mixed_gains_and_losses(self, session: AsyncSession, company: UUID, make: Any, rates: RateFake) -> None:
    await make.invoice(status="sent", currency="EUR", exchange_rate=11.0, total=1000, invoice_number="F-GAIN")
    await make.supplier_invoice(status="registered", currency="EUR", exchange_rate=11.0, remaining_amount=2000, supplier_invoice_number="LF-LOSS")
    rates.set(EUR="11.5")
    preview = await preview_currency_revaluation(session, company, CLOSING)
    # Receivable gain 1000 * 0.5 = 500 (Dr 1510, Cr 3960); payable loss 2000 * 0.5 = 1000 (Dr 7960, Cr 2440)
    assert (preview["totalGain"], preview["totalLoss"], preview["netEffect"]) == (500, 1000, -500)
    assert balanced(preview["lines"])

  async def test_uses_remaining_amount_for_partially_paid_supplier_invoices(self, session: AsyncSession, company: UUID, make: Any, rates: RateFake) -> None:
    await make.supplier_invoice(
      status="partially_paid", currency="EUR", exchange_rate=11.0, total=10000, remaining_amount=5000, supplier_invoice_number="LF-PARTIAL"
    )
    rates.set(EUR="11.5")
    preview = await preview_currency_revaluation(session, company, CLOSING)
    # Only the remaining 5000 EUR is revalued, not the full 10000.
    assert preview["items"][0]["amount_in_currency"] == 5000
    assert preview["items"][0]["difference_sek"] == 2500

  async def test_revalues_only_the_outstanding_amount_of_a_partially_paid_receivable(
    self, session: AsyncSession, company: UUID, make: Any, rates: RateFake
  ) -> None:
    # 1 000 EUR at 11,00, 400 EUR since paid: outstanding 600 EUR. Closing 11,50: 6 600,00 -> 6 900,00, a gain of
    # 300,00 kr (NOT 500,00 from the face value).
    await make.invoice(
      status="partially_paid", currency="EUR", exchange_rate=11.0, total=1000, paid_amount=400, remaining_amount=600, invoice_number="F-PARTIAL"
    )
    rates.set(EUR="11.5")
    preview = await preview_currency_revaluation(session, company, CLOSING)
    assert len(preview["items"]) == 1
    item = preview["items"][0]
    assert (item["amount_in_currency"], item["original_sek"], item["closing_sek"], item["difference_sek"]) == (600, 6600, 6900, 300)
    debit_1510 = find_line(preview["lines"], "1510", "debit_amount")
    credit_3960 = find_line(preview["lines"], "3960", "credit_amount")
    assert debit_1510 is not None and debit_1510["debit_amount"] == 300
    assert credit_3960 is not None and credit_3960["credit_amount"] == 300
    assert balanced(preview["lines"])

  async def test_skips_a_receivable_with_nothing_outstanding(self, session: AsyncSession, company: UUID, make: Any, rates: RateFake) -> None:
    await make.invoice(status="partially_paid", currency="EUR", exchange_rate=11.0, total=1000, paid_amount=1000, remaining_amount=0)
    rates.set(EUR="11.5")
    preview = await preview_currency_revaluation(session, company, CLOSING)
    assert preview["items"] == []
    assert preview["lines"] == []
    assert preview["unconvertedFxCount"] == 0
    assert rates.calls == []

  async def test_reports_the_outstanding_amount_for_an_unrated_partially_paid_receivable(
    self, session: AsyncSession, company: UUID, make: Any, rates: RateFake
  ) -> None:
    unrated = await make.invoice(
      status="partially_paid",
      currency="USD",
      exchange_rate=None,
      total=4000,
      paid_amount=1500,
      remaining_amount=2500,
      invoice_number="F-UNRATED-PARTIAL",
    )
    preview = await preview_currency_revaluation(session, company, CLOSING)
    assert preview["unconvertedFxCount"] == 1
    entry = preview["unconvertedFx"][0]
    assert (entry["source_id"], entry["type"], entry["currency"], entry["amount_in_currency"]) == (unrated, "receivable", "USD", 2500)

  async def test_skips_items_with_zero_difference(self, session: AsyncSession, company: UUID, make: Any, rates: RateFake) -> None:
    await make.invoice(status="sent", currency="EUR", exchange_rate=11.5, total=1000, invoice_number="F-SAME")
    rates.set(EUR="11.5")
    preview = await preview_currency_revaluation(session, company, CLOSING)
    assert preview["items"] == []
    assert preview["lines"] == []

  async def test_reports_rows_with_no_exchange_rate_as_unconverted(self, session: AsyncSession, company: UUID, make: Any, rates: RateFake) -> None:
    rated = await make.invoice(status="sent", currency="EUR", exchange_rate=11.0, total=1000, invoice_number="F-RATED")
    unrated = await make.invoice(status="sent", currency="USD", exchange_rate=None, total=4000, invoice_number="F-UNRATED")
    unrated_si = await make.supplier_invoice(
      status="registered", currency="GBP", exchange_rate=None, remaining_amount=700, supplier_invoice_number="LF-UNRATED"
    )
    rates.set(EUR="11.5")
    preview = await preview_currency_revaluation(session, company, CLOSING)

    # Only the rated invoice is revalued.
    assert [i["source_id"] for i in preview["items"]] == [rated]
    # The other two are surfaced, not silently swallowed.
    assert preview["unconvertedFxCount"] == 2
    assert sorted(u["source_id"] for u in preview["unconvertedFx"]) == sorted([unrated, unrated_si])
    by_id = {u["source_id"]: u for u in preview["unconvertedFx"]}
    assert {k: by_id[unrated][k] for k in ("type", "currency", "reference", "amount_in_currency")} == {
      "type": "receivable",
      "currency": "USD",
      "reference": "F-UNRATED",
      "amount_in_currency": 4000,
    }
    assert {k: by_id[unrated_si][k] for k in ("type", "currency", "reference", "amount_in_currency")} == {
      "type": "payable",
      "currency": "GBP",
      "reference": "LF-UNRATED",
      "amount_in_currency": 700,
    }
    # No rate was requested for a currency that cannot be revalued anyway; the one lookup is for the closing date
    # (not "today") and through the shared exchange_rates cache (the session), so the rate stays reproducible.
    assert rates.calls == [("EUR", CLOSING, session)]

  async def test_treats_a_zero_exchange_rate_as_unconverted(
    self, session: AsyncSession, company: UUID, make: Any, rates: RateFake, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # The database refuses a 0 rate (invoices_exchange_rate_check), so the row reaches the preview the way the TS
    # mock served it: from the fetch.
    zero = await make.invoice(status="sent", currency="EUR", exchange_rate=11.0, total=1000, invoice_number="F-ZERO")
    real_fetch = revaluation.get_open_foreign_currency_receivables

    async def with_zero_rate(session: AsyncSession, company_id: Any, as_of_date: str | None = None) -> list[dict[str, Any]]:
      return [{**row, "exchange_rate": Decimal(0)} for row in await real_fetch(session, company_id, as_of_date)]

    monkeypatch.setattr(revaluation, "get_open_foreign_currency_receivables", with_zero_rate)
    rates.set(EUR="11.5")
    preview = await preview_currency_revaluation(session, company, CLOSING)
    # A 0 original rate would make the whole 11 500 SEK read as an orealiserad kursvinst on 3960.
    assert preview["items"] == []
    assert preview["lines"] == []
    assert preview["unconvertedFxCount"] == 1
    assert preview["unconvertedFx"][0]["source_id"] == zero
    assert rates.calls == []

  async def test_reports_a_missing_closing_rate_instead_of_a_fallback_constant(self, session: AsyncSession, company: UUID, make: Any, rates: RateFake) -> None:
    await make.invoice(status="sent", currency="EUR", exchange_rate=11.0, total=1000, invoice_number="F-NORATE")
    preview = await preview_currency_revaluation(session, company, CLOSING)
    assert preview["missingClosingRates"] == [{"currency": "EUR", "date": CLOSING}]
    assert preview["items"] == []
    assert preview["lines"] == []
    assert preview["closingRates"] == {}

  async def test_all_generated_journal_lines_balance(self, session: AsyncSession, company: UUID, make: Any, rates: RateFake) -> None:
    await make.invoice(status="sent", currency="EUR", exchange_rate=11.0, total=1234.56, invoice_number="F-BAL")
    await make.supplier_invoice(status="overdue", currency="GBP", exchange_rate=14.0, remaining_amount=789.12, supplier_invoice_number="LF-BAL")
    rates.set(EUR="11.8", GBP="13.5")
    preview = await preview_currency_revaluation(session, company, CLOSING)
    assert preview["lines"]
    assert balanced(preview["lines"])


# ── executeCurrencyRevaluation ────────────────────────────────────────────────────────────────────────────────


class TestExecuteCurrencyRevaluation:
  async def test_returns_none_when_no_foreign_currency_items_exist(self, session: AsyncSession, company: UUID, rates: RateFake, posted: EngineFake) -> None:
    assert await execute_currency_revaluation(session, company, CLOSING, uuid4()) is None
    assert posted.calls == []

  async def test_creates_journal_entry_with_correct_source_type(
    self, session: AsyncSession, company: UUID, make: Any, rates: RateFake, posted: EngineFake
  ) -> None:
    await make.invoice(status="sent", currency="EUR", exchange_rate=11.0, total=1000, invoice_number="F-001")
    rates.set(EUR="11.5")
    period = uuid4()
    result = await execute_currency_revaluation(session, company, CLOSING, period)
    assert result is not None
    assert len(posted.calls) == 1
    input_ = posted.calls[0][3]
    assert input_["source_type"] == "currency_revaluation"
    assert input_["fiscal_period_id"] == str(period)
    assert input_["entry_date"] == CLOSING
    assert "Omvärdering utländsk valuta" in input_["description"]

  async def test_throws_when_revaluation_already_exists_for_period(
    self, session: AsyncSession, company: UUID, user: User, rates: RateFake, posted: EngineFake
  ) -> None:
    period = await insert_period(session, company, user.id, start=date(2024, 1, 1), end=date(2024, 12, 31))
    await insert_entry(
      session, company, user.id, period, [("1510", 500, 0), ("3960", 0, 500)], entry_date=date(2024, 12, 31), source_type="currency_revaluation"
    )
    with pytest.raises(bookkeeping_service.CurrencyRevaluationAlreadyExistsError, match="Currency revaluation already exists for this period"):
      await execute_currency_revaluation(session, company, CLOSING, period)
    assert posted.calls == []

  async def test_books_the_receivable_gain_to_1510_3960_with_a_real_riksbanken_rate(
    self, session: AsyncSession, company: UUID, make: Any, rates: RateFake, posted: EngineFake
  ) -> None:
    await make.invoice(status="sent", currency="EUR", exchange_rate=11.0, total=1000, invoice_number="F-001")
    await make.supplier_invoice(status="registered", currency="GBP", exchange_rate=14.0, remaining_amount=500, supplier_invoice_number="LF-001")
    # EUR up (receivable gain), GBP down (payable gain).
    rates.set(EUR="11.5", GBP="13.5")
    await execute_currency_revaluation(session, company, CLOSING, uuid4())
    lines = posted.calls[0][3]["lines"]
    debit_1510 = find_line(lines, "1510", "debit_amount")
    debit_2440 = find_line(lines, "2440", "debit_amount")
    credit_3960 = find_line(lines, "3960", "credit_amount")
    assert debit_1510 is not None and debit_1510["debit_amount"] == 500  # 1000 * 0.5
    assert debit_2440 is not None and debit_2440["debit_amount"] == 250  # 500 * 0.5
    assert credit_3960 is not None and credit_3960["credit_amount"] == 750
    assert find_line(lines, "7960", "debit_amount") is None
    assert balanced(lines)
    assert sum(line["debit_amount"] for line in lines) > 0

  async def test_refuses_to_post_when_the_closing_rate_is_unavailable(
    self, session: AsyncSession, company: UUID, make: Any, rates: RateFake, posted: EngineFake
  ) -> None:
    await make.invoice(status="sent", currency="EUR", exchange_rate=11.0, total=1000, invoice_number="F-001")
    with pytest.raises(ClosingRateUnavailableError) as raised:
      await execute_currency_revaluation(session, company, CLOSING, uuid4())
    assert raised.value.code == "FX_CLOSING_RATE_UNAVAILABLE"
    assert raised.value.missingRates == [{"currency": "EUR", "date": CLOSING}]
    assert posted.calls == []

  async def test_translates_the_refusal_into_a_swedish_message_naming_currency_and_date(
    self, session: AsyncSession, company: UUID, make: Any, rates: RateFake, posted: EngineFake
  ) -> None:
    await make.invoice(status="sent", currency="EUR", exchange_rate=11.0, total=1000, invoice_number="F-001")
    with pytest.raises(ClosingRateUnavailableError) as raised:
      await execute_currency_revaluation(session, company, CLOSING, uuid4())
    message = get_error_message(raised.value)
    assert isinstance(message, str)
    assert "EUR per 2024-12-31" in message
    assert "har inte bokförts" in message
    # Never leak the raw English engine message into a Swedish UI.
    assert "Riksbanken exchange rate available" not in message

  async def test_refuses_a_partial_valuation_when_only_some_currencies_have_a_rate(
    self, session: AsyncSession, company: UUID, make: Any, rates: RateFake, posted: EngineFake
  ) -> None:
    await make.invoice(status="sent", currency="EUR", exchange_rate=11.0, total=1000, invoice_number="F-EUR")
    await make.invoice(status="sent", currency="USD", exchange_rate=10.0, total=500, invoice_number="F-USD")
    rates.set(EUR="11.5")
    with pytest.raises(ClosingRateUnavailableError) as raised:
      await execute_currency_revaluation(session, company, CLOSING, uuid4())
    assert raised.value.code == "FX_CLOSING_RATE_UNAVAILABLE"
    assert raised.value.missingRates == [{"currency": "USD", "date": CLOSING}]
    assert posted.calls == []

  async def test_surfaces_unconverted_rows_on_the_result(self, session: AsyncSession, company: UUID, make: Any, rates: RateFake, posted: EngineFake) -> None:
    await make.invoice(status="sent", currency="EUR", exchange_rate=11.0, total=1000, invoice_number="F-RATED")
    unrated = await make.invoice(status="sent", currency="EUR", exchange_rate=None, total=9000, invoice_number="F-UNRATED")
    rates.set(EUR="11.5")
    result = await execute_currency_revaluation(session, company, CLOSING, uuid4())
    assert result is not None
    assert result["preview"]["unconvertedFxCount"] == 1
    assert result["preview"]["unconvertedFx"][0]["source_id"] == unrated

  async def test_returns_entry_and_preview_in_result(self, session: AsyncSession, company: UUID, make: Any, rates: RateFake, posted: EngineFake) -> None:
    await make.invoice(status="sent", currency="EUR", exchange_rate=11.0, total=1000, invoice_number="F-001")
    rates.set(EUR="12.0")
    result = await execute_currency_revaluation(session, company, CLOSING, uuid4())
    assert result is not None
    assert result["entry"] is not None
    assert result["preview"] is not None
    assert len(result["preview"]["items"]) == 1
    assert result["preview"]["totalGain"] == 1000  # 1000 * (12 - 11)


# ── as-of balansdagen population ──────────────────────────────────────────────────────────────────────────────


class TestAsOfBalansdagenPopulation:
  """A year-end close revalued FX invoices that were NOT on the balance sheet on balansdagen (issued later, settled
  earlier, or never booked at all). The population is measured as of the closing date, gated by the booking mode."""

  async def test_excludes_an_invoice_issued_after_balansdagen(self, session: AsyncSession, company: UUID, make: Any, rates: RateFake) -> None:
    await make.invoice(status="sent", currency="EUR", exchange_rate=11.0, total=1000, invoice_date="2025-03-10", due_date="2025-04-10")
    rates.set(EUR="12.0")
    preview = await preview_currency_revaluation(session, company, CLOSING)
    assert preview["items"] == []
    assert preview["lines"] == []
    assert preview["unconvertedFxCount"] == 0

  async def test_includes_an_invoice_settled_after_balansdagen_at_its_as_of_outstanding(
    self, session: AsyncSession, company: UUID, make: Any, rates: RateFake
  ) -> None:
    # Paid in full in February 2025: on 2024-12-31 the whole amount was still an open monetary item.
    settled_later = await make.invoice(
      status="paid", currency="EUR", exchange_rate=11.0, total=1000, paid_amount=1000, remaining_amount=0, paid_at="2025-02-01", invoice_date="2024-11-15"
    )
    await make.invoice_payment(settled_later, 1000, "2025-02-01")
    rates.set(EUR="12.0")
    preview = await preview_currency_revaluation(session, company, CLOSING)
    assert len(preview["items"]) == 1
    assert preview["items"][0]["amount_in_currency"] == 1000
    assert preview["totalGain"] == 1000  # 1000 * (12 - 11)

  async def test_excludes_the_part_of_an_invoice_already_paid_on_balansdagen(self, session: AsyncSession, company: UUID, make: Any, rates: RateFake) -> None:
    partially = await make.invoice(
      status="paid", currency="EUR", exchange_rate=11.0, total=1000, paid_amount=1000, remaining_amount=0, paid_at="2025-01-20", invoice_date="2024-11-15"
    )
    # 600 paid before balansdagen, 400 after: only 400 was open.
    await make.invoice_payment(partially, 600, "2024-12-10")
    await make.invoice_payment(partially, 400, "2025-01-20")
    rates.set(EUR="12.0")
    preview = await preview_currency_revaluation(session, company, CLOSING)
    assert len(preview["items"]) == 1
    assert preview["items"][0]["amount_in_currency"] == 400
    assert preview["totalGain"] == 400

  async def test_excludes_an_unbooked_row_for_a_kontantmetoden_company(self, session: AsyncSession, company: UUID, make: Any, rates: RateFake) -> None:
    await make.invoice(status="sent", currency="EUR", exchange_rate=11.0, total=1000, invoice_date="2024-11-15", journal_entry_id=None)
    await set_settings(session, company, accounting_method="cash")
    rates.set(EUR="12.0")
    preview = await preview_currency_revaluation(session, company, CLOSING)
    assert preview["items"] == []
    assert preview["lines"] == []

  async def test_still_revalues_a_kontantmetoden_row_booked_at_balansdagen(
    self, session: AsyncSession, company: UUID, user: User, make: Any, rates: RateFake
  ) -> None:
    # BFL 5 kap 2 § 3 st: the year-end-converted rows ARE on 1510 and must be valued at balansdagskurs.
    entry = await booked_entry(session, company, user)
    await make.invoice(status="sent", currency="EUR", exchange_rate=11.0, total=1000, invoice_date="2024-11-15", journal_entry_id=entry)
    await set_settings(session, company, accounting_method="cash")
    rates.set(EUR="12.0")
    preview = await preview_currency_revaluation(session, company, CLOSING)
    assert len(preview["items"]) == 1
    assert preview["totalGain"] == 1000

  async def test_excludes_a_post_dated_invoice_even_when_balansdagen_is_not_historical(
    self, session: AsyncSession, company: UUID, make: Any, rates: RateFake
  ) -> None:
    now = datetime.now(UTC)
    future = (now + timedelta(days=90)).date().isoformat()
    post_dated = (now + timedelta(days=30)).date().isoformat()
    before_today = (now - timedelta(days=30)).date().isoformat()
    await make.invoice(status="sent", currency="EUR", exchange_rate=11.0, total=1000, invoice_date=before_today, due_date=before_today)
    await make.invoice(status="sent", currency="EUR", exchange_rate=11.0, total=500, invoice_date=future, due_date=future)
    rates.set(EUR="12.0")
    # Balansdagen between the two invoice dates, still in the future.
    preview = await preview_currency_revaluation(session, company, post_dated)
    assert len(preview["items"]) == 1
    assert preview["items"][0]["amount_in_currency"] == 1000

  async def test_values_a_still_open_invoice_at_what_it_owed_on_balansdagen(self, session: AsyncSession, company: UUID, make: Any, rates: RateFake) -> None:
    # 'partially_paid' today, but its live paid_amount reflects payments made after balansdagen.
    straddling = await make.invoice(
      status="partially_paid", currency="EUR", exchange_rate=11.0, total=1000, paid_amount=900, remaining_amount=100, invoice_date="2024-10-01"
    )
    await make.invoice_payment(straddling, 300, "2024-11-05")
    await make.invoice_payment(straddling, 600, "2025-02-11")
    rates.set(EUR="12.0")
    preview = await preview_currency_revaluation(session, company, CLOSING)
    # 700 was open on balansdagen, not the live 100.
    assert len(preview["items"]) == 1
    assert preview["items"][0]["amount_in_currency"] == 700
    assert preview["totalGain"] == 700

  async def test_applies_the_same_as_of_reconstruction_to_payables(self, session: AsyncSession, company: UUID, make: Any, rates: RateFake) -> None:
    straddling = await make.supplier_invoice(
      status="partially_paid", currency="EUR", exchange_rate=11.0, total=2000, remaining_amount=200, invoice_date="2024-10-01"
    )
    await make.supplier_payment(straddling, 500, "2024-12-01")
    await make.supplier_payment(straddling, 1300, "2025-03-04")
    rates.set(EUR="12.0")
    preview = await preview_currency_revaluation(session, company, CLOSING)
    # 1500 was owed on balansdagen; a rising rate is a LOSS on a payable.
    assert len(preview["items"]) == 1
    assert preview["items"][0]["amount_in_currency"] == 1500
    assert preview["totalLoss"] == 1500
    assert preview["totalGain"] == 0

  async def test_excludes_an_unbooked_payable_under_deferred_booking(
    self, session: AsyncSession, company: UUID, user: User, make: Any, rates: RateFake
  ) -> None:
    entry = await booked_entry(session, company, user)
    await make.supplier_invoice(
      status="registered", currency="EUR", exchange_rate=11.0, total=1000, remaining_amount=1000, invoice_date="2024-11-01", registration_journal_entry_id=entry
    )
    await make.supplier_invoice(
      status="registered", currency="EUR", exchange_rate=11.0, total=400, remaining_amount=400, invoice_date="2024-11-02", registration_journal_entry_id=None
    )
    await set_settings(session, company, accounting_method="accrual", defer_invoice_booking=True)
    rates.set(EUR="12.0")
    preview = await preview_currency_revaluation(session, company, CLOSING)
    assert len(preview["items"]) == 1
    assert preview["items"][0]["amount_in_currency"] == 1000
    assert preview["totalLoss"] == 1000

  async def test_renders_a_preview_instead_of_throwing_when_settings_cannot_be_read(
    self, session: AsyncSession, company: UUID, make: Any, rates: RateFake
  ) -> None:
    await make.invoice(status="sent", currency="EUR", exchange_rate=11.0, total=1000, invoice_date="2024-11-15")
    # A company_settings read the database refuses (the TS's `{ error: { message: 'connection reset' } }`): a temp
    # view shadowing the table fails at run time, inside the read's savepoint.
    # The stored row says kontantmetoden, so only the fallback to the historical default ('all') revalues the
    # unbooked row below.
    await set_settings(session, company, accounting_method="cash")
    await session.execute(
      text("CREATE TEMP VIEW company_settings AS SELECT company_id, (1 / 0)::text AS accounting_method, defer_invoice_booking FROM public.company_settings")
    )
    rates.set(EUR="12.0")
    preview = await preview_currency_revaluation(session, company, CLOSING)
    assert len(preview["items"]) == 1
    assert preview["totalGain"] == 1000

  async def test_execute_refuses_when_settings_cannot_be_read_and_posts_nothing(
    self, session: AsyncSession, company: UUID, make: Any, rates: RateFake, posted: EngineFake
  ) -> None:
    # accounted#58: the posting path used the preview's lenient scope, so an unreadable settings row revalued a
    # kontantmetod or deferring company's unbooked rows and posted a write-down of an account standing at zero.
    await make.invoice(status="sent", currency="EUR", exchange_rate=11.0, total=1000, invoice_date="2024-11-15")
    rates.set(EUR="12.0")
    await session.execute(
      text("CREATE TEMP VIEW company_settings AS SELECT company_id, (1 / 0)::text AS accounting_method, defer_invoice_booking FROM public.company_settings")
    )
    with pytest.raises(AccountingMethodUnavailableError) as raised:
      await execute_currency_revaluation(session, company, CLOSING, uuid4())
    assert raised.value.code == "SETTINGS_ACCOUNTING_METHOD_UNREADABLE"
    assert posted.calls == []

  async def test_under_deferred_booking_only_revalues_rows_whose_registration_is_booked(
    self, session: AsyncSession, company: UUID, user: User, make: Any, rates: RateFake
  ) -> None:
    entry = await booked_entry(session, company, user)
    await make.invoice(status="sent", currency="EUR", exchange_rate=11.0, total=1000, invoice_date="2024-11-15", journal_entry_id=entry)
    await make.invoice(status="sent", currency="EUR", exchange_rate=11.0, total=500, invoice_date="2024-11-20", journal_entry_id=None)
    await set_settings(session, company, accounting_method="accrual", defer_invoice_booking=True)
    rates.set(EUR="12.0")
    preview = await preview_currency_revaluation(session, company, CLOSING)
    assert len(preview["items"]) == 1
    assert preview["items"][0]["amount_in_currency"] == 1000
    assert preview["totalGain"] == 1000  # only the booked 1000 EUR row

  async def test_execute_posts_nothing_when_nothing_was_open_on_balansdagen(
    self, session: AsyncSession, company: UUID, make: Any, rates: RateFake, posted: EngineFake
  ) -> None:
    await make.invoice(status="sent", currency="EUR", exchange_rate=11.0, total=1000, invoice_date="2025-03-10", due_date="2025-04-10")
    rates.set(EUR="12.0")
    assert await execute_currency_revaluation(session, company, CLOSING, uuid4()) is None
    assert posted.calls == []
