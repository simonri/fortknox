"""Port of tests/pg/vat-invoice-deferral.pg.test.ts: a förutbetald intäkt on a customer invoice (crm#1919) in the
momsdeklaration, through the real booking doors.

A periodiserad invoice line credits 2970 instead of its revenue account on the invoice date, with its whole moms on 2611
the same day; the schedule then moves it to the revenue account month by month, Dr 2970 / Cr 3001, with no moms. The
beskattningsunderlag is the ersättning (ML 2023:200 8 kap. 2 §) and ruta 05 is the underlag of the moms in rutor 10-12, so
the declaration that carries the moms carries the sale: the invoice's own period. Read as an account projection, the
declaration left the deferred sale out of the invoice's period and counted it, without moms, in each release month.

The judge here is the invoice's own arithmetic, outside the declaration: every line is 25 %, so in every period ruta 10 is
exactly a quarter of ruta 05, and over the invoice's life ruta 05 adds up to the invoice's net.

The mirror case is an upplupen intäkt (the last class): a line for months before the invoice month credits 1790 on the
invoice with its whole moms, and each of its months is booked Dr 1790 / Cr revenue on its last day, with no moms. Read the
same way: the sale in the invoice's period, every month nothing.

Every period read also compares vat_invoice_deferral_shares with Accounted's own SQL (tests/vat/twins.py). While reports'
loadVatDeclarationLedger, rutorFromTotals and fetchDynamicVatAccounts are stubs, `declaration` answers for them with the
fold api.reports.vat_declaration already has; the real ones run once ported.
"""

from calendar import monthrange
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.accruals_from_invoices import ScheduleCreationResult, create_schedules_for_customer_invoice
from api.bookkeeping.accruals_manual import create_manual_accrual_schedule
from api.bookkeeping.accruals_service import CancelSchedulesResult, cancel_schedules_for_source, dissolve_schedule_now
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.engine import correct_entry_lines_inline
from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.invoice_entries import create_credit_note_journal_entry, create_invoice_journal_entry
from api.invoices.rows import select_invoice_with_customer_and_items
from api.invoices.service import vat_invoice_deferral_shares
from api.money import js_round2, round_ore
from api.reports import service as reports
from api.reports import vat_declaration, vat_revenue_accounts
from api.tests.fixtures.kontantmetod_carry import CashCompany, mark_reversed, next_seq, post_storno, storno_entry
from api.tests.fixtures.pg import as_user, insert_fiscal_period, insert_user, post, scalar, seed_company
from api.tests.invoicing.conftest import insert_customer, insert_invoice, insert_items, upsert_settings
from api.tests.parties.owner_fakes import fake_if_stubbed
from api.tests.vat import twins
from api.vat.service import get_vat_ruta_source_lines
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

pytestmark = pytest.mark.asyncio

USER = CommitActor(type="user")

type Period = tuple[str, str]
Q1: Period = ("2026-01-01", "2026-03-31")
Q2: Period = ("2026-04-01", "2026-06-30")
Q3: Period = ("2026-07-01", "2026-09-30")
Q4: Period = ("2026-10-01", "2026-12-31")
YEAR: Period = ("2026-01-01", "2026-12-31")

# The accounts the ruta 05 drill-down reads (its route inverts ACCOUNT_RUTA the same way).
RUTA_05_ACCOUNTS = [account for account, mapping in reports.ACCOUNT_RUTA.items() if mapping["box"] == "ruta05"]


def month(year_month: str) -> Period:
  """A calendar month as a period."""
  year, number = map(int, year_month.split("-"))
  return f"{year_month}-01", f"{year_month}-{monthrange(year, number)[1]:02d}"


async def _dynamic_vat_accounts(session: AsyncSession, company_id: UUID | str) -> dict[str, Any]:
  """The company's own class 3 accounts classified standard_25: ruta 05."""
  rows = await session.execute(
    text("SELECT account_number FROM chart_of_accounts WHERE company_id = :c AND account_class = 3 AND default_vat_treatment = 'standard_25'"),
    {"c": company_id},
  )
  own = list(rows.scalars())
  return {"accounts": own, "explicitAccounts": set(own), "mappingByAccount": {account: {"box": "ruta05", "side": "credit"} for account in own}}


def _rutor_from_totals(totals: Mapping[str, Mapping[str, Any]], dynamic_vat_accounts: Mapping[str, Any] | None = None) -> dict[str, Any]:
  rutor: dict[str, Any] = defaultdict(Decimal)
  for contribution in vat_declaration.vat_ruta_contributions(totals, dynamic_vat_accounts):
    rutor[contribution["box"]] = round_ore(rutor[contribution["box"]] + contribution["amount"])
  return rutor


async def _vat_declaration_ledger(session: AsyncSession, company_id: UUID | str, start: str, end: str) -> dict[str, Any]:
  own = await vat_revenue_accounts.fetch_dynamic_vat_accounts(session, company_id)
  ledger = await vat_declaration.fetch_vat_account_totals(session, company_id, start, end, own["accounts"])
  return {**ledger, "rutor": reports.rutor_from_totals(ledger["totals"], own)}


@pytest_asyncio.fixture(autouse=True)
async def declaration(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  await twins.create_twins(session)
  fake_if_stubbed(monkeypatch, vat_revenue_accounts, "fetch_dynamic_vat_accounts", _dynamic_vat_accounts)
  fake_if_stubbed(monkeypatch, reports, "rutor_from_totals", _rutor_from_totals)
  fake_if_stubbed(monkeypatch, reports, "load_vat_declaration_ledger", _vat_declaration_ledger)


@dataclass(frozen=True, slots=True)
class Row:
  """An invoice line; `accrual` is its periodisering: its first and last day and its interim account."""

  description: str
  amount: Decimal | int
  vat_rate: int = 25
  revenue_account: str | None = None
  accrual: tuple[str, str, str] | None = None

  @property
  def vat(self) -> Decimal:
    return js_round2(Decimal(self.amount) * self.vat_rate / 100)


# A 12 000 kr support agreement for March to August periodiserad on 2970, and 4 000 kr of setup that is not.
SUPPORT_AND_SETUP = [Row("Supportavtal mars-augusti", 12000, accrual=("2026-03-01", "2026-08-31", "2970")), Row("Uppsättning", 4000)]


@dataclass(frozen=True, slots=True)
class Books:
  """An aktiebolag on faktureringsmetoden with 2026 open and one customer."""

  session: AsyncSession
  company: CashCompany
  customer_id: UUID

  @property
  def company_id(self) -> UUID:
    return self.company.company_id

  @property
  def user_id(self) -> UUID:
    return self.company.user_id

  async def open_2025(self) -> None:
    await insert_fiscal_period(self.session, self.user_id, self.company_id, name="2025", period_start=date(2025, 1, 1), period_end=date(2025, 12, 31))

  # ── Invoices ──

  async def invoice(self, day: str, rows: Sequence[Row], *, credited: str | None = None) -> dict[str, Any]:
    """A sent invoice of `rows`, as the issue doors fetch it. `credited` makes it the kreditfaktura of that invoice, its rows
    copied with the sign turned as buildCreditNoteItem copies them (the periodisering fields ride along)."""
    sign = -1 if credited else 1
    net = sum((Decimal(row.amount) for row in rows), Decimal(0))
    vat = sum((row.vat for row in rows), Decimal(0))
    invoice_id = await insert_invoice(
      self.session,
      self.company_id,
      self.user_id,
      status="sent",
      invoice_number=f"F-{uuid4().hex[:8]}",
      customer_id=self.customer_id,
      invoice_date=date.fromisoformat(day),
      due_date=date.fromisoformat(day),
      subtotal=sign * net,
      vat_amount=sign * vat,
      total=sign * (net + vat),
      document_type="invoice",
      credited_invoice_id=UUID(credited) if credited else None,
      paid_amount=Decimal(0),
      remaining_amount=sign * (net + vat),
    )
    items = []
    for row in rows:
      start, end, account = row.accrual or (None, None, None)
      items.append(
        {
          "description": row.description,
          "quantity": sign,
          "unit": "st",
          "unit_price": row.amount,
          "line_total": sign * row.amount,
          "vat_rate": row.vat_rate,
          "vat_amount": sign * row.vat,
          "revenue_account": row.revenue_account,
          "accrual_period_start": date.fromisoformat(start) if start else None,
          "accrual_period_end": date.fromisoformat(end) if end else None,
          "accrual_balance_account": account,
        }
      )
    await insert_items(self.session, invoice_id, items)
    invoice = await select_invoice_with_customer_and_items(self.session, str(invoice_id))
    assert invoice is not None
    return invoice

  async def book(self, invoice: dict[str, Any], scheduled: Sequence[str] | None = None) -> tuple[str, ScheduleCreationResult]:
    """The invoice booked and its periodiseringar scheduled, as the issue and Bokför doors run them; `scheduled` names the
    lines the schedule door gets when it could not schedule them all."""
    items = [item for item in invoice["items"] if scheduled is None or item["description"] in scheduled]

    async def run() -> tuple[str, ScheduleCreationResult]:
      entry = await create_invoice_journal_entry(self.session, self.company_id, self.user_id, invoice, "aktiebolag", "Kund AB")
      assert entry is not None
      result = await create_schedules_for_customer_invoice(self.session, self.company_id, self.user_id, invoice, items, entry["id"], "aktiebolag")
      assert (result.failed, result.releases_failed) == (0, 0)
      return entry["id"], result

    return await run_with_actor(USER, run)

  async def book_deferred_invoice(self) -> tuple[dict[str, Any], str]:
    invoice = await self.invoice("2026-03-15", SUPPORT_AND_SETUP)
    # Every month from March to August has begun, so the catch-up posts them all.
    entry_id, schedules = await self.book(invoice)
    assert schedules == ScheduleCreationResult(created=1, failed=0, releases_failed=0)
    return invoice, entry_id

  async def book_rows(self, day: str, *rows: Row) -> str:
    entry_id, _ = await self.book(await self.invoice(day, rows))
    return entry_id

  async def credit(self, original: dict[str, Any], day: str, rows: Sequence[Row]) -> CancelSchedulesResult:
    """The kreditfaktura booked and the credit flow's cancel of the schedule."""
    credit_note = await self.invoice(day, rows, credited=original["id"])

    async def run() -> CancelSchedulesResult:
      entry = await create_credit_note_journal_entry(self.session, self.company_id, self.user_id, credit_note, "aktiebolag", "Kund AB")
      assert entry is not None
      return await cancel_schedules_for_source(self.session, self.company_id, self.user_id, invoice_id=original["id"], reversal_date=day)

    return await run_with_actor(USER, run)

  async def manual_schedule(self, amount: int, account: str, start: str, end: str, origin: str) -> None:
    ctx = OperationContext(self.session, self.company_id, self.user_id, get_logger())
    outcome = await run_with_actor(
      USER,
      lambda: create_manual_accrual_schedule(
        ctx,
        {
          "direction": "revenue",
          "amount_sek": amount,
          "balance_account": account,
          "target_account": "3001",
          "period_start": start,
          "period_end": end,
          "description": "Uppsättning",
          "origin_journal_entry_id": origin,
        },
        dry_run=False,
      ),
    )
    assert outcome.ok, outcome

  # ── Rättelser ──

  async def release_of(self, day: str) -> UUID:
    """The release verifikat the schedule posted on `day`."""
    return await scalar(
      self.session,
      "SELECT id FROM journal_entries WHERE company_id = :c AND source_type = 'accrual' AND entry_date = :d",
      c=self.company_id,
      d=date.fromisoformat(day),
    )

  async def replace(self, entry_id: UUID, day: str, *lines: tuple[str, int, int]) -> UUID:
    """correctEntry's writes: the storno, then the rättelse (source_type correction, correction_of_id), then the original
    marked reversed."""
    on = date.fromisoformat(day)
    storno_id = await post_storno(self.session, self.company, entry_id, on=on)
    correction_id = uuid4()
    await self.session.execute(
      text("""
        INSERT INTO journal_entries (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series,
                                     entry_date, description, source_type, correction_of_id, status)
        VALUES (:id, :u, :c, :fp, :number, 'A', :d, 'Rättelse', 'correction', :original, 'draft')
      """),
      {
        "id": correction_id,
        "u": self.user_id,
        "c": self.company_id,
        "fp": self.company.fiscal_period_id,
        "number": next_seq() % 1_000_000_000,
        "d": on,
        "original": entry_id,
      },
    )
    for index, (account, debit, credit) in enumerate(lines):
      await self.session.execute(
        text("""
          INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount, currency, sort_order)
          VALUES (:id, :account, :debit, :credit, 'SEK', :sort)
        """),
        {"id": correction_id, "account": account, "debit": debit, "credit": credit, "sort": index},
      )
    await post(self.session, correction_id)
    await mark_reversed(self.session, entry_id, storno_id)
    return correction_id

  async def correct_inline(self, entry_id: UUID | str, strike: Sequence[str], **added: dict[str, int]) -> None:
    """The other rättelse path: the lines on the `strike` accounts struck and `added` (k<account>) written, inside the
    verifikat."""
    struck = await self.session.execute(
      text("SELECT id FROM journal_entry_lines WHERE journal_entry_id = :id AND account_number = ANY(:accounts)"),
      {"id": UUID(str(entry_id)), "accounts": list(strike)},
    )
    struck_ids = [str(line_id) for line_id in struck.scalars()]
    assert len(struck_ids) == len(strike)
    lines = [{"account_number": key.removeprefix("k"), **amounts} for key, amounts in added.items()]
    await correct_entry_lines_inline(self.session, self.company_id, str(entry_id), struck_ids, lines, self.user_id)

  # ── The chart ──

  async def account(self, number: str, name: str, account_class: int = 2, account_type: str = "liability", balance: str = "credit") -> None:
    await self.session.execute(
      text("""
        INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance)
        SELECT :u, :c, CAST(:number AS text), :name, :class, :type, :balance
         WHERE NOT EXISTS (SELECT 1 FROM chart_of_accounts WHERE company_id = :c AND account_number = CAST(:number AS text))
      """),
      {"u": self.user_id, "c": self.company_id, "number": number, "name": name, "class": account_class, "type": account_type, "balance": balance},
    )

  async def own_revenue_account(self, number: str, name: str) -> None:
    """The company's own revenue account with a 25 % moms-sats: it joins ruta 05 by that (#1261)."""
    await self.session.execute(
      text("""
        INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type,
                                       normal_balance, default_vat_rate, default_vat_treatment)
        VALUES (:u, :c, :number, :name, 3, 'revenue', 'credit', 0.25, 'standard_25')
      """),
      {"u": self.user_id, "c": self.company_id, "number": number, "name": name},
    )

  # ── The declaration ──

  async def rutor(self, period: Period, *boxes: str) -> tuple[Decimal, ...]:
    """The rutor of the period, 05 and 10 unless `boxes` names others."""
    shares, twin = await vat_invoice_deferral_shares(self.session, self.company_id), await twins.vat_invoice_deferral_shares(self.session, self.company_id)

    def key(row: dict[str, Any]) -> tuple[str, str]:
      return str(row["journal_entry_id"]), row["target_account"]

    assert sorted(shares, key=key) == sorted(twin, key=key)
    rutor = (await reports.load_vat_declaration_ledger(self.session, self.company_id, *period))["rutor"]
    return tuple(rutor[f"ruta{box}"] for box in boxes or ("05", "10"))

  async def drill_down(self, period: Period, *own_accounts: str) -> Decimal:
    """What the ruta 05 drill-down lists for the period, summed as the ruta reads it. `own_accounts`: the company's own
    ruta 05 accounts, which its route adds."""
    rows = await get_vat_ruta_source_lines(
      self.session,
      self.company_id,
      date.fromisoformat(period[0]),
      date.fromisoformat(period[1]),
      [*RUTA_05_ACCOUNTS, *own_accounts],
      reports.VAT_ACCOUNTS,
      reports.VAT_SETTLEMENT_NET_ACCOUNTS,
      limit=501,
    )
    return sum((row["credit_amount"] - row["debit_amount"] for row in rows), Decimal(0))

  async def ledger_days(self, *, built: bool) -> None:
    """The company's ledger days built, as production companies' are and a new company's from the start, or not built."""
    statement = (
      "INSERT INTO ledger_account_days_companies (company_id) VALUES (:c)" if built else "DELETE FROM ledger_account_days_companies WHERE company_id = :c"
    )
    await self.session.execute(text(statement), {"c": self.company_id})

  async def ledger_days_ready(self) -> bool:
    return await scalar(self.session, "SELECT EXISTS (SELECT 1 FROM ledger_account_days_companies WHERE company_id = :c)", c=self.company_id)

  async def entries(self) -> list[tuple[str, str, str]]:
    """Each verifikat's date, source type and lines per account, as posted."""
    rows = await self.session.execute(
      text("""
        SELECT je.entry_date::text, je.source_type,
               string_agg(l.account_number || '=' || CAST(l.debit_amount AS float8) || '/' || CAST(l.credit_amount AS float8), ' '
                          ORDER BY l.account_number, l.debit_amount)
          FROM journal_entries je JOIN journal_entry_lines l ON l.journal_entry_id = je.id
         WHERE je.company_id = :c AND je.status IN ('posted', 'reversed')
         GROUP BY je.id, je.entry_date, je.source_type, je.voucher_number
         ORDER BY je.entry_date, je.voucher_number
      """),
      {"c": self.company_id},
    )
    return [(day, source_type, lines) for day, source_type, lines in rows]

  async def entry_lines(self) -> list[tuple[str, str]]:
    return [(day, lines) for day, _, lines in await self.entries()]

  async def folded_ruta_05(self) -> list[tuple[str, str, Decimal]]:
    """Each verifikat's ruta 05 as the changes to a filed period fold it: its own lines read through the shares the reader
    fetches (read_deferred_sale_lines), with the company's own ruta 05 accounts."""
    shares = await vat_declaration.fetch_invoice_deferral_shares(self.session, self.company_id)
    own = await vat_revenue_accounts.fetch_dynamic_vat_accounts(self.session, self.company_id)
    rows = await self.session.execute(
      text("""
        SELECT je.id, je.entry_date::text AS entry_date, je.source_type, l.account_number, l.debit_amount, l.credit_amount
          FROM journal_entries je JOIN journal_entry_lines l ON l.journal_entry_id = je.id
         WHERE je.company_id = :c AND je.status IN ('posted', 'reversed')
         ORDER BY je.entry_date, je.voucher_number, l.id
      """),
      {"c": self.company_id},
    )
    entries: dict[tuple[str, str, str], list[Any]] = {}
    for entry_id, day, source_type, account, debit, credit in rows:
      line = {"account_number": account, "debit_amount": debit, "credit_amount": credit}
      entries.setdefault((str(entry_id), day, source_type), []).append(line)
    folded = []
    for (entry_id, day, source_type), lines in entries.items():
      totals: dict[str, dict[str, Decimal]] = {}
      for line in vat_declaration.read_deferred_sale_lines(entry_id, lines, shares):
        total = totals.setdefault(line["account_number"], {"debit": Decimal(0), "credit": Decimal(0)})
        total["debit"] += line["debit_amount"]
        total["credit"] += line["credit_amount"]
      folded.append((day, source_type, reports.rutor_from_totals(totals, own)["ruta05"]))
    return folded


@pytest_asyncio.fixture
async def books(session: AsyncSession) -> Books:
  s = await seed_company(session)
  await upsert_settings(session, s.company_id, s.user_id, entity_type="aktiebolag", accounting_method="accrual", vat_registered=True, moms_period="quarterly")
  customer = await insert_customer(session, s.company_id, s.user_id, "Kund AB", customer_type="swedish_business")
  return Books(session, CashCompany(s.user_id, s.company_id, s.fiscal_period_id, s.fiscal_period_id), customer)


class TestAPeriodiseradInvoiceLineInTheMomsdeklaration:
  async def test_books_the_way_the_report_assumes_2970_on_the_invoice_the_moms_whole_a_release_a_month_with_none(self, books: Books) -> None:
    await books.book_deferred_invoice()
    entries = await books.entries()
    assert [lines for _, source_type, lines in entries if source_type == "invoice_created"] == ["1510=20000/0 2611=0/4000 2970=0/12000 3001=0/4000"]
    assert [(day, lines) for day, source_type, lines in entries if source_type == "accrual"] == [
      (day, "2970=2000/0 3001=0/2000") for day in ("2026-03-15", "2026-04-01", "2026-05-01", "2026-06-01", "2026-07-01", "2026-08-01")
    ]
    assert len(entries) == 7

  async def test_reports_the_whole_sale_with_its_moms_in_the_invoice_period_and_nothing_for_the_releases(self, books: Books) -> None:
    await books.book_deferred_invoice()

    # The invoice: 12 000 periodiserad + 4 000 not, 25 % moms on all of it.
    assert await books.rutor(Q1) == (16000, 4000)
    # April to August hold only releases: no sale, no moms.
    assert await books.rutor(Q2) == (0, 0)
    assert await books.rutor(Q3) == (0, 0)

    # The drill-down lists what the figure sums.
    assert await books.drill_down(Q1) == 16000
    assert await books.drill_down(Q2) == 0
    assert await books.drill_down(Q3) == 0

  async def test_takes_the_whole_sale_back_in_the_kreditfaktura_period_and_reads_the_stornoed_releases_as_nothing(self, books: Books) -> None:
    invoice, _ = await books.book_deferred_invoice()
    cancelled = await books.credit(invoice, "2026-09-10", SUPPORT_AND_SETUP)
    assert cancelled == CancelSchedulesResult(cancelled_schedules=1, reversed_entries=6, failed_reversals=0)

    assert await books.rutor(Q1) == (16000, 4000)
    assert await books.rutor(Q2) == (0, 0)
    # The kreditfaktura: the whole sale and its moms back, the six release stornos read as nothing.
    assert await books.rutor(Q3) == (-16000, -4000)
    assert await books.drill_down(Q3) == -16000

  async def test_reads_a_corrected_release_as_nothing_too_its_storno_its_rattelse_and_the_storno_of_that(self, books: Books) -> None:
    await books.book_deferred_invoice()
    correction = await books.replace(await books.release_of("2026-04-01"), "2026-05-10", ("2970", 2000, 0), ("3001", 0, 2000))
    assert await books.rutor(Q2) == (0, 0)
    assert await books.drill_down(Q2) == 0

    # The rättelse annulled in the next quarter: that quarter reads nothing either.
    await storno_entry(books.session, books.company, correction, on=date(2026, 7, 10))
    assert await books.rutor(Q1) == (16000, 4000)
    assert await books.rutor(Q2) == (0, 0)
    assert await books.rutor(Q3) == (0, 0)

  async def test_reads_the_same_once_the_companys_ledger_days_are_built_as_production_companies_are(self, books: Books) -> None:
    invoice, _ = await books.book_deferred_invoice()

    async def before_the_credit() -> None:
      assert await books.rutor(Q1) == (16000, 4000)
      assert await books.rutor(Q2) == (0, 0)
      assert await books.drill_down(Q1) == 16000
      assert await books.drill_down(Q2) == 0

    async def after_the_credit() -> None:
      assert await books.rutor(Q3) == (-16000, -4000)
      assert await books.drill_down(Q3) == -16000

    assert await books.ledger_days_ready()
    await before_the_credit()
    await books.ledger_days(built=False)
    await before_the_credit()
    await books.ledger_days(built=True)

    await books.credit(invoice, "2026-09-10", SUPPORT_AND_SETUP)
    await after_the_credit()
    await books.ledger_days(built=False)
    await after_the_credit()

  async def test_keeps_the_new_sale_of_a_rattelse_of_a_release_and_its_moms_while_the_release_itself_still_reads_as_nothing(self, books: Books) -> None:
    await books.book_deferred_invoice()

    # The April release stornoed and booked again by a rättelse that releases 1 500 kr instead of 2 000 and also books a
    # sale of 1 000 kr + 25 % moms the release verifikat never had. Read through the release's chain, the storno and the
    # new release each net to nothing; read off the accounts alone, the quarter would hold the 500 kr the release changed by.
    await books.replace(
      await books.release_of("2026-04-01"),
      "2026-05-10",
      *(("2970", 1500, 0), ("3001", 0, 1500), ("1510", 1250, 0), ("3001", 0, 1000), ("2611", 0, 250)),
    )

    assert await books.rutor(Q2) == (1000, 250)
    assert await books.drill_down(Q2) == 1000
    assert await books.rutor(Q1) == (16000, 4000)

  async def test_keeps_the_new_sale_an_inline_rattelse_adds_to_a_release_verifikat_and_its_moms(self, books: Books) -> None:
    await books.book_deferred_invoice()

    # The release verifikat itself gains a sale of 1 000 kr + 25 % moms, its release lines untouched.
    await books.correct_inline(
      await books.release_of("2026-04-01"), [], k1510={"debit_amount": 1250}, k3001={"credit_amount": 1000}, k2611={"credit_amount": 250}
    )

    assert await books.rutor(Q2) == (1000, 250)
    assert await books.drill_down(Q2) == 1000
    assert await books.rutor(Q1) == (16000, 4000)

  async def test_reads_a_los_upp_nu_verifikat_that_releases_several_months_at_once_as_nothing_once(self, books: Books) -> None:
    # 6 000 kr + 25 % moms periodiserad over six months far ahead, so no month has begun whenever this runs, then the rest
    # released in one verifikat that every month links to (commit_accrual_dissolution).
    await books.book_rows("2026-11-15", Row("Förskott på abonnemang", 6000, accrual=("2031-01-01", "2031-06-30", "2970")))
    schedule = await scalar(books.session, "SELECT id FROM accrual_schedules WHERE company_id = :c", c=books.company_id)
    dissolution = await run_with_actor(USER, lambda: dissolve_schedule_now(books.session, books.company_id, books.user_id, str(schedule), today="2026-12-10"))
    linked = await scalar(
      books.session, "SELECT count(*) FROM accrual_schedule_installments WHERE journal_entry_id = :id", id=UUID(str(dissolution.journal_entry_id))
    )
    assert linked == 6

    assert await books.rutor(Q4) == (6000, 1500)
    assert await books.drill_down(Q4) == 6000

  async def test_reads_the_deferral_of_a_rattelse_of_the_invoice_on_the_29xx_account_the_rattelse_moved_it_to(self, books: Books) -> None:
    _, entry_id = await books.book_deferred_invoice()
    await books.account("2971", "Förutbetalda hyresintäkter")

    # The invoice verifikat stornoed and booked again with the deferral on 2971 instead of 2970, and 10 000 kr of it instead
    # of 12 000 (its moms 2 500): a lawful rättelse, the schedule unchanged. The storno takes the whole sale back and the
    # rättelse books the new one, on 2971.
    await books.replace(UUID(entry_id), "2026-03-20", ("1510", 17500, 0), ("2971", 0, 10000), ("3001", 0, 4000), ("2611", 0, 3500))

    assert await books.rutor(Q1) == (14000, 3500)
    assert await books.drill_down(Q1) == 14000
    assert await books.rutor(Q2) == (0, 0)

  async def test_reads_the_deferral_an_inline_rattelse_moved_to_another_29xx_account_on_the_invoice_verifikat_itself(self, books: Books) -> None:
    _, entry_id = await books.book_deferred_invoice()
    await books.account("2971", "Förutbetalda hyresintäkter")
    await books.correct_inline(entry_id, ["2970"], k2971={"credit_amount": 12000})

    assert await books.rutor(Q1) == (16000, 4000)
    assert await books.drill_down(Q1) == 16000

  async def test_reads_the_deferral_an_inline_rattelse_lowered_at_what_the_verifikat_holds_now_its_part_taken_of_what_it_booked(self, books: Books) -> None:
    # The sale corrected inside the invoice verifikat: 10 000 kr periodiserad instead of 12 000, its moms 2 500 instead of
    # 3 000. The part stays the schedule's 12 000 over the 12 000 the verifikat booked (the rättelse log gives the booked
    # amount back), so the lowered line reads whole.
    _, entry_id = await books.book_deferred_invoice()
    await books.correct_inline(entry_id, ["1510", "2970", "2611"], k1510={"debit_amount": 17500}, k2970={"credit_amount": 10000}, k2611={"credit_amount": 3500})

    assert await books.rutor(Q1) == (14000, 3500)
    assert await books.drill_down(Q1) == 14000
    assert await books.rutor(Q2) == (0, 0)

  async def test_counts_a_sale_once_when_a_rattelse_moves_it_onto_2970_and_a_manual_periodisering_spreads_it_from_the_invoice_verifikat(
    self, books: Books
  ) -> None:
    # The 4 000 kr of setup moved by a rättelse from 3001 onto 2970, then periodiserad by hand over April to July from the
    # invoice verifikat. The invoice's period reads all of 2970 as the sale, so the manual months net to nothing like the
    # invoice's own; read the old way, they would count the 4 000 kr a second time.
    _, entry_id = await books.book_deferred_invoice()
    await books.correct_inline(entry_id, ["3001"], k2970={"credit_amount": 4000})
    await books.manual_schedule(4000, "2970", "2026-04-01", "2026-07-31", entry_id)
    months = await scalar(
      books.session,
      """
      SELECT count(*) FROM accrual_schedule_installments i JOIN accrual_schedules s ON s.id = i.schedule_id
       WHERE s.company_id = :c AND s.source_kind = 'manual' AND i.journal_entry_id IS NOT NULL
      """,
      c=books.company_id,
    )
    assert months == 4

    assert await books.rutor(Q1) == (16000, 4000)
    assert await books.rutor(Q2) == (0, 0)
    assert await books.rutor(Q3) == (0, 0)
    assert await books.drill_down(Q2) == 0

  async def test_reads_only_the_part_with_moms_when_a_row_of_the_deferral_could_not_be_scheduled(self, books: Books) -> None:
    # 1 000 kr at 25 % and 2 000 kr momsfri, both periodiserad on 2970 for April to June; the schedule door goes on past a
    # row it cannot schedule, and here the momsfri row's schedule is missing.
    invoice = await books.invoice(
      "2026-03-15",
      [
        Row("Abonnemang", 1000, accrual=("2026-04-01", "2026-06-30", "2970")),
        Row("Momsfri avgift", 2000, vat_rate=0, accrual=("2026-04-01", "2026-06-30", "2970")),
      ],
    )
    entry_id, _ = await books.book(invoice, scheduled=["Abonnemang"])
    deferred = await scalar(
      books.session, "SELECT sum(credit_amount) FROM journal_entry_lines WHERE journal_entry_id = :id AND account_number = '2970'", id=UUID(entry_id)
    )
    assert deferred == 3000

    assert await books.rutor(Q1) == (1000, 250)
    assert await books.drill_down(Q1) == 1000
    assert await books.rutor(Q2) == (0, 0)

  async def test_reads_no_row_as_a_sale_with_moms_that_no_schedule_says_carries_it_also_when_the_row_has_moms(self, books: Books) -> None:
    # Two 25 % rows on 2970, and the 2 000 kr row's schedule missing: only the 1 000 kr a schedule names is read. The missing
    # row is not read in any period, as on main, until a schedule for it exists.
    invoice = await books.invoice(
      "2026-03-15",
      [Row("Abonnemang", 1000, accrual=("2026-04-01", "2026-06-30", "2970")), Row("Support", 2000, accrual=("2026-04-01", "2026-06-30", "2970"))],
    )
    await books.book(invoice, scheduled=["Abonnemang"])

    assert await books.rutor(Q1) == (1000, 750)
    assert await books.rutor(Q2) == (0, 0)

  async def test_reads_a_verifikat_in_the_filed_period_fold_to_the_ore_as_the_figure_reads_it_at_a_part_that_is_no_round_number(self, books: Books) -> None:
    # 1 500,15 kr at 25 % and 300,03 kr momsfri, both periodiserade on 2970 for April to June: the 25 % part is 5/6, and
    # 1 500,15 x 5/6 is 1 250,125 exactly. Both readers round each line at the same 12-decimal part, so the fold over the
    # verifikat's lines gives the figure's ruta 05.
    await books.book_rows(
      "2026-03-15",
      Row("Abonnemang", Decimal("1500.15"), accrual=("2026-04-01", "2026-06-30", "2970")),
      Row("Momsfri avgift", Decimal("300.03"), vat_rate=0, accrual=("2026-04-01", "2026-06-30", "2970")),
    )

    (ruta_05, _) = await books.rutor(Q1)
    assert ruta_05 == Decimal("1500.14")
    assert [folded for _, source_type, folded in await books.folded_ruta_05() if source_type == "invoice_created"] == [ruta_05]

  async def test_keeps_ruta_10_a_quarter_of_ruta_05_in_every_period_and_the_year_whole(self, books: Books) -> None:
    await books.book_deferred_invoice()
    for period in (Q1, Q2, Q3):
      ruta_05, ruta_10 = await books.rutor(period)
      assert (period, ruta_10) == (period, ruta_05 / 4)
    assert await books.rutor(YEAR) == (16000, 4000)

  async def test_reads_the_production_case_the_companys_own_25_percent_accounts_one_month_periodiserad(self, books: Books) -> None:
    # The shape of the verifikat behind crm#1919, anonymised and moved to May so the release month has begun whenever this
    # runs: 2 995 kr of setup on 3040 and a 995 kr licence for June periodiserad on 2970 towards 3020, both accounts the
    # company's own with 25 % moms, 997,50 kr moms in all.
    await books.own_revenue_account("3040", "Engångsintäkter")
    await books.own_revenue_account("3020", "Återkommande intäkter")
    await books.book_rows(
      "2026-05-04",
      Row("Implementation", 2995, revenue_account="3040"),
      Row("Licens juni", 995, revenue_account="3020", accrual=("2026-06-01", "2026-06-30", "2970")),
    )

    assert await books.rutor(month("2026-05")) == (3990, Decimal("997.5"))
    assert await books.rutor(month("2026-06")) == (0, 0)
    # The ruta 05 drill-down reads the company's ruta 05 accounts too.
    assert await books.drill_down(month("2026-05"), "3020", "3040") == 3990


OCTOBER = ("2026-10-01", "2026-10-31", "1790")
OCTOBER_WORK = Row("Konsultation oktober", 8000, accrual=OCTOBER)


async def book_mixed_invoice(books: Books) -> None:
  """An invoice of 2026-03-16 that accrues, defers and sells outright, all 25 %: 10 000 kr of January-February consulting on
  1790 towards the company's own 3041, 6 000 kr of April-June support on 2970 towards 3001, and 2 000 kr of setup on 3001.
  18 000 kr net, 4 500 kr moms."""
  await books.own_revenue_account("3041", "Försäljning tjänster 25 %")
  await books.book_rows(
    "2026-03-16",
    Row("Konsultation januari-februari", 10000, revenue_account="3041", accrual=("2026-01-01", "2026-02-28", "1790")),
    Row("Support april-juni", 6000, accrual=("2026-04-01", "2026-06-30", "2970")),
    Row("Uppsättning", 2000),
  )


class TestAnUpplupenIntaktOnAnInvoiceLineInTheMomsdeklaration:
  """crm#1919, the mirror case: 17xx."""

  async def test_reports_the_sale_with_its_moms_in_the_invoice_month_and_nothing_in_the_month_it_accrues_the_production_shape(self, books: Books) -> None:
    # The shape of the production verifikat, its amounts and date changed: an invoice of early November for October work,
    # 200 000 kr at 25 % on the company's own 3041, accrued on 1790.
    await books.own_revenue_account("3041", "Försäljning tjänster 25 %")
    await books.book_rows("2026-11-03", Row("Konsultation oktober", 200000, revenue_account="3041", accrual=OCTOBER))

    # Booked the way the reading assumes: 1790 and the whole moms on the invoice, the month Dr 1790 / Cr 3041 on its last day
    # with none.
    assert await books.entries() == [
      ("2026-10-31", "accrual", "1790=200000/0 3041=0/200000"),
      ("2026-11-03", "invoice_created", "1510=250000/0 1790=0/200000 2611=0/50000"),
    ]

    # The same whether the company's ledger days are built, as production companies' are, or not.
    assert await books.ledger_days_ready()
    for built in (True, False):
      if not built:
        await books.ledger_days(built=False)
      assert await books.rutor(month("2026-10")) == (0, 0)
      assert await books.rutor(month("2026-11")) == (200000, 50000)
      assert await books.drill_down(month("2026-10"), "3041") == 0
      assert await books.drill_down(month("2026-11"), "3041") == 200000

  async def test_keeps_the_sale_out_of_the_old_year_when_the_invoice_comes_after_the_year_end(self, books: Books) -> None:
    # November-December 2025 work, invoiced on 2026-01-15: its months book on 2025-11-30 and 2025-12-31, in the old
    # räkenskapsår. Under faktureringsmetoden the moms is the invoice's (ML 2023:200 7 kap. 14 §; no year-end rule), and its
    # underlag goes with it.
    await books.open_2025()
    await books.book_rows("2026-01-15", Row("Konsultation november-december", 20000, accrual=("2025-11-01", "2025-12-31", "1790")))
    assert await books.entry_lines() == [
      ("2025-11-30", "1790=10000/0 3001=0/10000"),
      ("2025-12-31", "1790=10000/0 3001=0/10000"),
      ("2026-01-15", "1510=25000/0 1790=0/20000 2611=0/5000"),
    ]

    assert await books.rutor(month("2025-11")) == (0, 0)
    assert await books.rutor(month("2025-12")) == (0, 0)
    assert await books.rutor(("2025-01-01", "2025-12-31")) == (0, 0)
    assert await books.rutor(month("2026-01")) == (20000, 5000)
    assert await books.drill_down(month("2025-12")) == 0
    assert await books.drill_down(month("2026-01")) == 20000

  async def test_takes_the_sale_back_in_the_kreditfaktura_month_and_reads_the_month_stornoed_in_the_old_year_as_nothing(self, books: Books) -> None:
    # December 2025 work invoiced on 2026-01-15 and credited on 2026-02-10. The credit flow stornoes the December month on its
    # own date, since the credit date lies outside its räkenskapsår, so February holds only the kreditfaktura: Dr 1790 and
    # Dr 2611.
    await books.open_2025()
    rows = [Row("Konsultation december", 12000, accrual=("2025-12-01", "2025-12-31", "1790"))]
    invoice = await books.invoice("2026-01-15", rows)
    await books.book(invoice)
    cancelled = await books.credit(invoice, "2026-02-10", rows)
    assert cancelled == CancelSchedulesResult(cancelled_schedules=1, reversed_entries=1, failed_reversals=0)
    assert sorted(await books.entry_lines()) == [
      ("2025-12-31", "1790=0/12000 3001=12000/0"),
      ("2025-12-31", "1790=12000/0 3001=0/12000"),
      ("2026-01-15", "1510=15000/0 1790=0/12000 2611=0/3000"),
      ("2026-02-10", "1510=0/15000 1790=12000/0 2611=3000/0"),
    ]

    assert await books.rutor(month("2025-12")) == (0, 0)
    assert await books.rutor(month("2026-01")) == (12000, 3000)
    assert await books.rutor(month("2026-02")) == (-12000, -3000)
    assert await books.drill_down(month("2026-02")) == -12000

  async def test_reads_an_invoice_that_accrues_and_defers_every_row_in_the_invoice_month_every_month_of_either_schedule_as_nothing(self, books: Books) -> None:
    await book_mixed_invoice(books)
    for number in range(1, 7):
      year_month = f"2026-{number:02d}"
      ruta_05, ruta_10 = await books.rutor(month(year_month))
      assert (year_month, ruta_05, ruta_10) == (year_month, *((18000, 4500) if number == 3 else (0, 0)))
      # The invoice's own arithmetic: every row is 25 %.
      assert (year_month, ruta_10) == (year_month, ruta_05 / 4)
      assert (year_month, await books.drill_down(month(year_month), "3041")) == (year_month, ruta_05)
    assert await books.rutor(YEAR) == (18000, 4500)

  async def test_moves_only_the_row_an_inline_rattelse_changes_on_an_invoice_that_accrues_and_defers_each_part_of_its_own_class(self, books: Books) -> None:
    # 10 000 kr of January-February rent accrued on 1790 towards 3913 (ruta 08), 6 000 kr of April-June support deferred on
    # 2970 towards 3001 and 2 000 kr of setup on 3001, all 25 %. A rättelse then lowers the deferral to 5 000 kr and its moms
    # with it. Parts taken of all interim kronor together would read 0,375 and 0,625 of the 15 000 left: ruta 05 7 625 and
    # ruta 08 9 375.
    entry_id = await books.book_rows(
      "2026-03-16",
      Row("Hyra januari-februari", 10000, revenue_account="3913", accrual=("2026-01-01", "2026-02-28", "1790")),
      Row("Support april-juni", 6000, accrual=("2026-04-01", "2026-06-30", "2970")),
      Row("Uppsättning", 2000),
    )
    boxes = ("05", "08", "10")
    assert await books.rutor(month("2026-03"), *boxes) == (8000, 10000, 4500)

    await books.correct_inline(entry_id, ["1510", "2970", "2611"], k1510={"debit_amount": 21250}, k2970={"credit_amount": 5000}, k2611={"credit_amount": 4250})

    assert await books.rutor(month("2026-01"), *boxes) == (0, 0, 0)
    assert await books.rutor(month("2026-02"), *boxes) == (0, 0, 0)
    assert await books.rutor(month("2026-03"), *boxes) == (7000, 10000, 4250)
    assert await books.rutor(month("2026-04"), *boxes) == (0, 0, 0)
    assert await books.drill_down(month("2026-03")) == 7000

  async def test_folds_each_verifikat_as_the_figure_reads_it_the_invoice_holds_the_sale_every_month_nothing(self, books: Books) -> None:
    await book_mixed_invoice(books)
    assert await books.folded_ruta_05() == [
      ("2026-01-31", "accrual", 0),
      ("2026-02-28", "accrual", 0),
      ("2026-03-16", "invoice_created", 18000),
      ("2026-04-01", "accrual", 0),
      ("2026-05-01", "accrual", 0),
      ("2026-06-01", "accrual", 0),
    ]

  async def test_reads_the_accrual_an_inline_rattelse_moved_to_another_17xx_account_on_the_invoice_verifikat(self, books: Books) -> None:
    entry_id = await books.book_rows("2026-11-03", OCTOBER_WORK)
    await books.account("1780", "Upplupna avtalsintäkter", 1, "asset", "debit")
    await books.correct_inline(entry_id, ["1790"], k1780={"credit_amount": 8000})

    assert await books.rutor(month("2026-10")) == (0, 0)
    assert await books.rutor(month("2026-11")) == (8000, 2000)
    assert await books.drill_down(month("2026-11")) == 8000

  async def test_nets_a_month_an_inline_rattelse_moved_to_the_other_interim_class_a_month_is_its_periodisering_whole(self, books: Books) -> None:
    # The October month corrected from Dr 1790 to Dr 2970. Its part reads every interim line of it, so it still nets to
    # nothing; read off 17xx only, the month would count the 8 000 kr a second time.
    await books.book_rows("2026-11-03", OCTOBER_WORK)
    await books.account("2970", "Förutbetalda intäkter")
    await books.correct_inline(await books.release_of("2026-10-31"), ["1790"], k2970={"debit_amount": 8000})

    assert await books.rutor(month("2026-10")) == (0, 0)
    assert await books.rutor(month("2026-11")) == (8000, 2000)
    assert await books.drill_down(month("2026-10")) == 0

  async def test_reads_a_storno_and_rattelse_of_the_invoice_that_move_the_accrual_to_another_17xx_account_and_change_it(self, books: Books) -> None:
    # The invoice verifikat stornoed and booked again with 6 000 kr on 1780 instead of 8 000 on 1790 (its moms 1 500): the
    # storno takes the whole sale back and the rättelse books the new one.
    entry_id = await books.book_rows("2026-11-03", OCTOBER_WORK)
    await books.account("1780", "Upplupna avtalsintäkter", 1, "asset", "debit")
    await books.replace(UUID(entry_id), "2026-11-10", ("1510", 7500, 0), ("1780", 0, 6000), ("2611", 0, 1500))

    assert await books.rutor(month("2026-10")) == (0, 0)
    assert await books.rutor(month("2026-11")) == (6000, 1500)
    assert await books.drill_down(month("2026-11")) == 6000

  async def test_counts_a_sale_once_when_a_rattelse_moves_it_onto_1790_and_a_manual_upplupen_intakt_spreads_it_from_the_invoice_verifikat(
    self, books: Books
  ) -> None:
    # 4 000 kr of setup moved by a rättelse from 3001 onto 1790, then accrued by hand over September from the invoice
    # verifikat. The invoice's period reads all of 1790 as the sale, so the manual month nets to nothing; read the old way, it
    # would count the 4 000 kr again.
    entry_id = await books.book_rows("2026-11-03", OCTOBER_WORK, Row("Uppsättning", 4000))
    await books.correct_inline(entry_id, ["3001"], k1790={"credit_amount": 4000})
    await books.manual_schedule(4000, "1790", "2026-09-01", "2026-09-30", entry_id)
    assert [lines for day, lines in await books.entry_lines() if day == "2026-09-30"] == ["1790=4000/0 3001=0/4000"]

    assert await books.rutor(month("2026-09")) == (0, 0)
    assert await books.rutor(month("2026-10")) == (0, 0)
    assert await books.rutor(month("2026-11")) == (12000, 3000)

  async def test_reads_only_the_row_with_moms_when_a_momsfri_row_is_accrued_beside_it_and_leaves_the_momsfri_row_where_it_was(self, books: Books) -> None:
    # 8 000 kr at 25 % and 2 000 kr momsfri (3004, ruta 42), both October work accrued on 1790 and invoiced on 2026-11-03. The
    # momsfri row keeps the reading it had: its month, in ruta 42.
    await books.book_rows("2026-11-03", OCTOBER_WORK, Row("Momsfri avgift oktober", 2000, vat_rate=0, accrual=OCTOBER))

    boxes = ("05", "10", "42")
    assert await books.rutor(month("2026-10"), *boxes) == (0, 0, 2000)
    assert await books.rutor(month("2026-11"), *boxes) == (8000, 2000, 0)


class TestAsTheSignedInUser:
  async def test_the_shares_are_read_by_a_member_and_by_no_one_else(self, books: Books) -> None:
    # Fortknox's own: the SQL function was SECURITY INVOKER, so RLS left another company's user no row.
    await books.book_deferred_invoice()
    async with as_user(books.session, books.user_id):
      assert len(await vat_invoice_deferral_shares(books.session, books.company_id)) == 7
    async with as_user(books.session, await insert_user(books.session)):
      assert await vat_invoice_deferral_shares(books.session, books.company_id) == []
