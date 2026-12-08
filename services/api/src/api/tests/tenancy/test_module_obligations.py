"""Port of src/lib/modules/__tests__/obligations.test.ts at the f55bc8614 pin (14 cases, 14 ported).

The TS answered each table from a Supabase mock and asserted the filters the probes put on the chain; here the rows
live in the test database, so a filter is pinned by the row it keeps or drops (a payout a day before the 92-day window,
a deadline for the earned month instead of the payout month, an unposted depreciation row). The mock's table record is
a spy on session.execute that keeps the SQL and parameters each read ran, and a table's `{error}` is that read raising.

countInboxDocuments (the unhandled_documents probe) is the agent's, still a PortStub (stubs/tenancy.csv): while it is,
the cases replace it with the count an empty inbox gives, as the TS's empty mock answered.
"""

import re
from collections.abc import AsyncIterator, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.agent import service as agent_service
from api.common.port_stub import PortStub
from api.companies.modules import obligations
from api.companies.modules.obligations import (
  OBLIGATION_CODES,
  OBLIGATION_LABELS,
  PACKAGE_OBLIGATIONS,
  load_open_obligations,
  obligations_phrase_en,
  obligations_phrase_sv,
  probe_package_obligations,
)
from api.companies.modules.packages import PACKAGES
from api.tests.fixtures.pg import DEFAULT_LINES, Line, Seeded, insert_fiscal_period, insert_posted_journal_entry, insert_transaction, seed_company
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

TODAY = "2026-10-16"


@dataclass
class Reads:
  calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

  def tables(self) -> list[str]:
    return [t for sql, _ in self.calls for t in re.findall(r"\bFROM\s+([a-z_]+)", sql)]


@pytest.fixture(autouse=True)
def failed_open(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
  """Every probe fails open, so an open answer could be a crash: each case asserts which probes failed (none, unless
  it fails one on purpose)."""
  failed: list[str] = []
  real = obligations._failed_open

  def record(code: Any, company_id: str, message: str | None) -> bool:
    failed.append(code)
    return real(code, company_id, message)

  monkeypatch.setattr(obligations, "_failed_open", record)
  yield failed
  assert failed == [], f"probes failed open: {failed}"


@pytest_asyncio.fixture(autouse=True)
async def empty_inbox_while_stubbed(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  try:
    await agent_service.count_inbox_documents(session, uuid4())
  except PortStub:

    async def count_inbox_documents(session: AsyncSession, company_id: UUID | str) -> int:
      return 0

    monkeypatch.setattr(agent_service, "count_inbox_documents", count_inbox_documents)


@pytest.fixture
def reads(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Reads:
  recorded = Reads()
  real_execute = session.execute

  async def execute(statement: Any, params: Any = None, *args: Any, **kwargs: Any) -> Any:
    recorded.calls.append((str(statement), dict(params or {})))
    return await real_execute(statement, params, *args, **kwargs)

  monkeypatch.setattr(session, "execute", execute)
  return recorded


@pytest_asyncio.fixture
async def s(session: AsyncSession) -> AsyncIterator[Seeded]:
  yield await seed_company(session)


class Books:
  """Rows for one company, inserted the way the probes read them."""

  def __init__(self, session: AsyncSession, seeded: Seeded) -> None:
    self.session = session
    self.s = seeded
    self.voucher = 0

  async def _insert(self, sql: str, **params: Any) -> UUID:
    row_id = uuid4()
    await self.session.execute(text(sql), {"id": row_id, "c": self.s.company_id, "u": self.s.user_id, **params})
    return row_id

  async def entry(self, lines: Sequence[Line] = DEFAULT_LINES) -> UUID:
    self.voucher += 1
    return await insert_posted_journal_entry(self.session, self.s, voucher_number=self.voucher, lines=lines)

  async def salary_entry(self) -> UUID:
    """A salary voucher paying out through 1930, so a bank line may link to it."""
    return await self.entry((Line("7210", debit_amount=1000), Line("1930", credit_amount=1000)))

  async def salary_run(
    self,
    status: str,
    *,
    period: tuple[int, int] = (2026, 9),
    payment_date: str = "2026-09-25",
    salary_entry_id: UUID | None = None,
    agi_filed: bool = False,
  ) -> UUID:
    return await self._insert(
      """
        INSERT INTO salary_runs (id, company_id, user_id, period_year, period_month, payment_date, status, salary_entry_id, agi_submitted_at)
        VALUES (:id, :c, :u, :year, :month, :paid, :status, :entry, CASE WHEN :filed THEN now() END)
      """,
      year=period[0],
      month=period[1],
      paid=date.fromisoformat(payment_date),
      status=status,
      entry=salary_entry_id,
      filed=agi_filed,
    )

  async def agi_declaration(self, salary_run_id: UUID, status: str = "submitted") -> None:
    await self._insert(
      """
        INSERT INTO agi_declarations (id, company_id, user_id, period_year, period_month, xml_content, individuppgifter, salary_run_id, status)
        VALUES (:id, :c, :u, 2026, 9, '<xml/>', '[]'::jsonb, :run, :status)
      """,
      run=salary_run_id,
      status=status,
    )

  async def agi_deadline(self, tax_period: str) -> None:
    await self._insert(
      """
        INSERT INTO deadlines (id, company_id, user_id, title, due_date, tax_deadline_type, tax_period, is_completed)
        VALUES (:id, :c, :u, 'Arbetsgivardeklaration', '2026-10-12', 'arbetsgivardeklaration', :period, true)
      """,
      period=tax_period,
    )

  async def bank_line(self, on: str, journal_entry_id: UUID | None = None) -> None:
    await insert_transaction(self.session, self.s.company_id, self.s.user_id, transaction_date=date.fromisoformat(on), journal_entry_id=journal_entry_id)

  async def asset(self, *, cost: int, salvage: int = 0, opening_accumulated: int = 0) -> UUID:
    return await self._insert(
      """
        INSERT INTO assets (id, company_id, user_id, name, category, acquisition_date, acquisition_cost, salvage_value,
          opening_accumulated_depreciation, opening_depreciation_date, useful_life_months, bas_asset_account, bas_accumulated_account,
          bas_expense_account)
        VALUES (:id, :c, :u, 'Maskin', 'machinery', '2025-01-01', :cost, :salvage, :opening,
          CAST(:opening_date AS date), 60, '1220', '1229', '7832')
      """,
      cost=Decimal(cost),
      salvage=Decimal(salvage),
      opening=Decimal(opening_accumulated),
      opening_date=date(2025, 12, 31) if opening_accumulated > 0 else None,
    )

  async def depreciation(self, asset_id: UUID, planned: int, *, posted: bool = True, fiscal_period_id: UUID | None = None) -> None:
    await self._insert(
      """
        INSERT INTO depreciation_schedules (id, company_id, user_id, asset_id, fiscal_period_id, planned_depreciation, journal_entry_id)
        VALUES (:id, :c, :u, :asset, :period, :planned, :entry)
      """,
      asset=asset_id,
      period=fiscal_period_id or self.s.fiscal_period_id,
      planned=Decimal(planned),
      entry=await self.entry() if posted else None,
    )

  async def customer(self) -> UUID:
    return await self._insert("INSERT INTO customers (id, company_id, user_id, name) VALUES (:id, :c, :u, 'Kund AB')")

  async def invoice(self, status: str, *, remaining: int, total: int = 1000, credited_invoice_id: UUID | None = None) -> UUID:
    return await self._insert(
      """
        INSERT INTO invoices (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date, status, currency,
          subtotal, vat_amount, total, paid_amount, remaining_amount, vat_treatment, document_type, credited_invoice_id)
        VALUES (:id, :u, :c, :customer, :number, '2026-09-01', '2026-10-01', :status, 'SEK', :total, 0, :total, :paid, :remaining,
          'standard_25', 'invoice', :credited)
      """,
      customer=await self.customer(),
      number=f"F-{uuid4().hex[:10]}",
      status=status,
      total=Decimal(total),
      paid=Decimal(total - remaining),
      remaining=Decimal(remaining),
      credited=credited_invoice_id,
    )

  async def pos_day(self) -> None:
    connection = await self._insert(
      """
        INSERT INTO pos_connections (id, company_id, provider, provider_name, venue_ref, venue_name, sync_from, status, ended_at)
        VALUES (:id, :c, 'onslip', 'Onslip', 'venue-1', 'Butiken', '2026-01-01', 'disconnected', now())
      """
    )
    await self._insert(
      """
        INSERT INTO pos_sales_days (id, company_id, connection_id, business_date, status, gross, net, vat, day, raw_body,
          raw_content_type, raw_sha256, fetched_at)
        VALUES (:id, :c, :k, '2026-10-01', 'ready', 112, 100, 12, '{}'::jsonb, '{"receipts":[]}', 'application/json',
          repeat('a', 64), now())
      """,
      k=connection,
    )

  async def shopify_connection(self) -> None:
    await self._insert("INSERT INTO shopify_connections (id, company_id, user_id, shop_domain) VALUES (:id, :c, :u, 'butik.myshopify.com')")

  async def rot_rut_request(self, status: str, *, settled: bool = False) -> None:
    await self._insert(
      """
        INSERT INTO rot_rut_payout_requests (id, company_id, user_id, deduction_type, name, status, requested_total, file_name,
          settlement_journal_entry_id)
        VALUES (:id, :c, :u, 'rot', 'ROT 2026-09', :status, 3000, 'rot.xml', :settlement)
      """,
      status=status,
      settlement=await self.entry() if settled else None,
    )

  async def expense_claim(self) -> None:
    await self._insert(
      """
        INSERT INTO expense_claims (id, company_id, user_id, claimant_name, description, expense_date, amount_sek, expense_account)
        VALUES (:id, :c, :u, 'Anna', 'Taxi', '2026-10-01', 250, '5800')
      """
    )


async def probe(session: AsyncSession, seeded: Seeded, package_id: str) -> list[str]:
  return list(await probe_package_obligations(session, seeded.company_id, package_id, today=TODAY))  # type: ignore[arg-type]


def switchable_ids() -> list[str]:
  return [p.id for p in PACKAGES if p.switchable]


class TestObligationCatalogue:
  def test_gives_every_switchable_package_its_obligations_and_every_obligation_one_package_and_a_label(self) -> None:
    assert sorted(PACKAGE_OBLIGATIONS) == sorted(switchable_ids())
    listed = [code for codes in PACKAGE_OBLIGATIONS.values() for code in codes]
    assert sorted(listed) == sorted(OBLIGATION_CODES)
    assert len(set(listed)) == len(listed)
    for code in OBLIGATION_CODES:
      assert len(OBLIGATION_LABELS[code]["sv"]) > 0, code
      assert len(OBLIGATION_LABELS[code]["en"]) > 0, code

  def test_joins_the_obligations_into_one_phrase_per_language_and_ignores_codes_it_does_not_know(self) -> None:
    assert (
      obligations_phrase_sv(["unpaid_customer_invoices", "active_recurring_invoices", "open_collection_cases"])
      == "obetalda kundfakturor, aktiva återkommande fakturor och öppna inkassoärenden"
    )
    assert obligations_phrase_en(["open_salary_runs", "unfiled_agi"]) == ("salary runs not yet paid and booked and employer declarations (AGI) not yet filed")
    assert obligations_phrase_sv(["something_new"]) == ""


@pytest.mark.asyncio
class TestProbePackageObligations:
  async def test_finds_nothing_open_when_every_table_is_empty(self, session: AsyncSession, s: Seeded) -> None:
    for package_id in switchable_ids():
      assert await probe(session, s, package_id) == [], package_id

  async def test_scopes_every_read_to_the_company(self, session: AsyncSession, s: Seeded, reads: Reads) -> None:
    other = await seed_company(session)
    other_books = Books(session, other)
    await other_books.expense_claim()
    await other_books.salary_run("draft")
    await other_books.shopify_connection()
    reads.calls.clear()

    assert await load_open_obligations(session, s.company_id, [p.id for p in PACKAGES], today=TODAY) == {p: [] for p in switchable_ids()}
    probes = [(sql, params) for sql, params in reads.calls if re.search(r"\bFROM\s+[a-z_]+", sql)]
    assert len(set(reads.tables())) > 10
    for sql, params in probes:
      assert "company_id = CAST(:c AS uuid)" in sql, sql
      assert params["c"] == str(s.company_id), sql

  async def test_names_an_open_salary_run_an_unfiled_agi_and_an_unmatched_payout_for_lon(self, session: AsyncSession, s: Seeded) -> None:
    books = Books(session, s)
    await books.salary_run("draft", period=(2026, 10))
    await books.salary_run("booked", period=(2026, 9), payment_date="2026-09-25", salary_entry_id=await books.entry())
    await books.bank_line("2026-09-30")
    assert await probe(session, s, "payroll") == ["open_salary_runs", "unfiled_agi", "unmatched_salary_payments"]

  async def test_counts_an_agi_as_filed_by_its_declaration_or_by_the_completed_deadline_of_the_payout_month(self, session: AsyncSession) -> None:
    async def books_with_run(payment_date: str = "2026-09-25") -> tuple[Seeded, Books, UUID]:
      seeded = await seed_company(session)
      books = Books(session, seeded)
      return seeded, books, await books.salary_run("booked", period=(2026, 8), payment_date=payment_date)

    by_declaration, books, run = await books_with_run()
    await books.agi_declaration(run)
    assert await probe(session, by_declaration, "payroll") == []

    by_deadline, books, _ = await books_with_run()
    await books.agi_deadline("2026-09")
    assert await probe(session, by_deadline, "payroll") == []

    # The deadline is looked up by the payout month (the redovisningsperiod), not the earned month.
    by_earned_month, books, _ = await books_with_run()
    await books.agi_deadline("2026-08")
    assert await probe(session, by_earned_month, "payroll") == ["unfiled_agi"]

    # Only recent payouts (from 2026-07-16 on): older periods are the deadline calendar's.
    older, _, _ = await books_with_run("2026-07-15")
    assert await probe(session, older, "payroll") == []
    oldest_counted, _, _ = await books_with_run("2026-07-16")
    assert await probe(session, oldest_counted, "payroll") == ["unfiled_agi"]

  async def test_leaves_a_booked_payout_unmatched_only_once_the_bank_lines_for_its_date_have_arrived(self, session: AsyncSession) -> None:
    async def booked_run() -> tuple[Seeded, Books, UUID]:
      seeded = await seed_company(session)
      books = Books(session, seeded)
      entry = await books.salary_entry()
      await books.salary_run("booked", period=(2026, 10), payment_date="2026-10-15", salary_entry_id=entry, agi_filed=True)
      return seeded, books, entry

    no_lines_yet, books, _ = await booked_run()
    await books.bank_line("2026-10-14")
    assert await probe(session, no_lines_yet, "payroll") == []

    matched, books, entry = await booked_run()
    await books.bank_line("2026-10-15", journal_entry_id=entry)
    await books.bank_line("2026-10-16")
    assert await probe(session, matched, "payroll") == []

  async def test_keeps_inventarier_open_while_an_asset_has_depreciation_left_to_post_not_once_it_is_fully_depreciated(self, session: AsyncSession) -> None:
    left = await seed_company(session)
    books = Books(session, left)
    asset = await books.asset(cost=30000, opening_accumulated=6000)
    await books.depreciation(asset, 6000)
    assert await probe(session, left, "assets") == ["active_assets"]

    done = await seed_company(session)
    books = Books(session, done)
    asset = await books.asset(cost=30000, opening_accumulated=6000)
    await books.depreciation(asset, 12000)
    year_2027 = await insert_fiscal_period(session, done.user_id, done.company_id, period_start=date(2027, 1, 1), period_end=date(2027, 12, 31), name="2027")
    await books.depreciation(asset, 12000, fiscal_period_id=year_2027)
    assert await probe(session, done, "assets") == []

    # Only posted depreciation counts.
    unposted = await seed_company(session)
    books = Books(session, unposted)
    asset = await books.asset(cost=30000, opening_accumulated=6000)
    await books.depreciation(asset, 24000, posted=False)
    assert await probe(session, unposted, "assets") == ["active_assets"]

  async def test_finds_open_invoices_connections_and_unbooked_days(self, session: AsyncSession, s: Seeded) -> None:
    books = Books(session, s)
    await books.invoice("sent", remaining=1000)
    await books.pos_day()
    await books.shopify_connection()
    assert await probe(session, s, "customer-invoices") == ["unpaid_customer_invoices"]
    assert await probe(session, s, "pos-and-webshop") == ["unbooked_pos_days", "active_webshop_connection"]

  async def test_keeps_kundfakturor_open_while_a_rot_rut_begaran_awaits_its_payout_not_once_it_is_settled_rejected_or_cancelled(
    self, session: AsyncSession
  ) -> None:
    async def probe_request(status: str, *, settled: bool = False) -> list[str]:
      seeded = await seed_company(session)
      await Books(session, seeded).rot_rut_request(status, settled=settled)
      return await probe(session, seeded, "customer-invoices")

    # Generated, submitted, and a beslut recorded (paid or partially paid) whose money is not booked yet: open.
    for status in ("generated", "submitted", "paid", "partially_paid"):
      assert await probe_request(status) == ["open_rot_rut_payout_requests"], status
    # Settled (the payout booked), rejected (avslag) or cancelled: nothing left to arrive.
    assert await probe_request("paid", settled=True) == []
    assert await probe_request("partially_paid", settled=True) == []
    assert await probe_request("rejected") == []
    assert await probe_request("cancelled") == []

  async def test_keeps_kundfakturor_open_for_an_owed_invoice_never_for_a_sent_credit_note_with_nothing_remaining(
    self, session: AsyncSession, s: Seeded
  ) -> None:
    # crm#1435
    books = Books(session, s)
    credited = await books.invoice("credited", remaining=0)
    await books.invoice("sent", remaining=0, credited_invoice_id=credited)
    assert await probe(session, s, "customer-invoices") == []
    await books.invoice("partially_paid", remaining=400)
    assert await probe(session, s, "customer-invoices") == ["unpaid_customer_invoices"]

  async def test_counts_an_obligation_whose_read_fails_as_open(
    self, session: AsyncSession, s: Seeded, monkeypatch: pytest.MonkeyPatch, failed_open: list[str]
  ) -> None:
    real_execute = session.execute

    async def execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
      if re.search(r"\bFROM expense_claims\b", str(statement)):
        raise OperationalError("SELECT", {}, Exception("down"))
      return await real_execute(statement, *args, **kwargs)

    monkeypatch.setattr(session, "execute", execute)
    assert await probe(session, s, "expenses") == ["unpaid_expense_claims"]
    assert failed_open == ["unpaid_expense_claims"]
    failed_open.clear()


@pytest.mark.asyncio
class TestLoadOpenObligations:
  async def test_answers_every_requested_switchable_package_and_skips_bokforing(self, session: AsyncSession, s: Seeded, reads: Reads) -> None:
    await Books(session, s).expense_claim()
    reads.calls.clear()
    result = await load_open_obligations(session, s.company_id, ["bookkeeping", "expenses", "bank"], today=TODAY)
    assert result == {"expenses": ["unpaid_expense_claims"], "bank": []}
    assert "salary_runs" not in reads.tables()

  async def test_reads_nothing_when_no_package_is_asked_about(self, session: AsyncSession, s: Seeded, reads: Reads) -> None:
    reads.calls.clear()
    assert await load_open_obligations(session, s.company_id, []) == {}
    assert reads.tables() == []
