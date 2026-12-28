"""Port of tests/pg/posting-parity-invoices.pg.test.ts: the posting port, step 2f. Booking output does not change when the
customer invoice issue, booking and crediting move onto the port.

Each producer is driven through its real door on a freshly seeded aktiebolag: the issue step of Markera som skickad
(issue_and_book_invoice: a domestic invoice, one with the send dialog's user-edited lines, an EU business customer's EUR
invoice under reverse charge, a RUT invoice that splits the receivable over 1510 and 1513) and its staged approval
(mark_invoice_sent), the deferred Bokför step (book_invoice), the received självfaktura (create_self_billed_sale_invoice),
Kreditera (credit_invoice) and its staged approval, a credit of a deferred original that books the original first, and a
kontantmetoden invoice that is paid and then credited. Two flows storno a verifikat the moved producers do not post, on an
invoice they booked, so the engine's reversal hooks run: a payment reversed (the payment sync puts the invoice back to
unpaid) and a refused RUT share reclaimed and the reclaim reversed (the hook hands the share back to Skatteverket's side).
Every verifikat a flow writes is dumped normalised together with the invoices, their payments and the payout requests, and
compared with the committed fixture (tests/fixtures/posting-parity-invoices.fixture.json), taken before these producers
went through the port. With POSTING_EVENTS=shadow the dump is the same and every verifikat a moved door wrote has exactly
one event (sale.invoiced, or sale.credited with the credit note as subject). A failed event or link write still posts under
shadow; under strict each door stops before a voucher number is drawn, and no gap is left.

The stand-ins (the staged approvals while agent's commit is a stub, the PDF's rendering and storage, the refusing triggers)
are those of test_pg_posting_parity_invoice_payments.py. As in the TS, the clock of the credit door is fixed at 2026-09-30.
The TS's PostgREST shim and its grammar assertion have no counterpart. Amounts are compared through trim_scale, the
fixture's too.
"""

import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, fields, replace
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from api.bookkeeping.actor_context import run_with_actor
from api.bookkeeping.engine import reverse_entry
from api.bookkeeping.journal_rpc import detect_voucher_gaps
from api.invoices import credit_invoice as credit_module
from api.invoices.book_service import Outcome as BookOutcome
from api.invoices.book_service import book_invoice
from api.invoices.credit_invoice import CreditInvoiceResult, credit_invoice
from api.invoices.rot_rut_reclaim import reclaim_rot_rut_refusal
from api.invoices.self_billed_sale import SelfBilledResult, create_self_billed_sale_invoice
from api.models.user import User
from api.salary.personnummer import encrypt_personnummer
from api.settings import settings
from api.tests.bookkeeping.test_pg_posting_parity_accruals import event_links, last_voucher_number, link_counts, rows
from api.tests.fixtures.payroll import insert_row
from api.tests.fixtures.pg import scalar
from api.tests.invoicing import test_pg_posting_parity_invoice_payments as payments_parity
from api.tests.invoicing.test_pg_posting_parity_invoice_payments import approve, issue_invoice, reverse_payment, staged_draft
from api.tests.purchasing.test_pg_posting_parity_supplier_payments import EVENT_TABLES, LIVE, USER, dump_entries, line, refusing, set_method, source_types
from api.tests.purchasing.test_pg_posting_parity_supplier_payments import Seed as BaseSeed
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent.parent / "fixtures" / "posting-parity-invoices.fixture.json"
# The day the credit door dates a kreditfaktura.
TODAY = "2026-09-30"
STAGED = "agent_proposed_user_approved"


@dataclass(frozen=True)
class Seed(BaseSeed):
  """An aktiebolag under faktureringsmetoden, VAT-registered, with four customers: a Swedish business (`domestic`), a
  German one under reverse charge (`eu`), a private person (RUT) and the Swedish business that issues självfakturor on our
  behalf."""

  private: str
  self_billing: str


type CustomerKey = Literal["domestic", "eu", "private", "self_billing"]
type EntryRole = Literal["invoice_created", "credit_note"]
# The verifikat of the producers this step does not move. The payments and the RUT reclaim moved in step 2f-2 and carry one
# event each (proven by their own parity tests); the stornos made directly through the engine carry none.
type UnmovedRole = Literal["invoice_paid", "invoice_cash_payment", "rot_rut_reclaim", "storno"]


@dataclass(frozen=True)
class ExpectedEvent:
  """One business event shadow mode records for a flow, and the source type of the verifikat it is linked to. `subject`
  indexes the flow's invoices; `vat` is the moms the invoice states, in SEK, at 25 %; `mapping_source` is None for
  user-edited lines. The defaults: a domestic invoice at 25 %, 1 200 net and 300 moms."""

  occurred_on: str
  subject: int = 0
  kind: Literal["sale.invoiced", "sale.credited"] = "sale.invoiced"
  entry: EntryRole = "invoice_created"
  party: CustomerKey = "domestic"
  currency: str = "SEK"
  amount: int = 1500
  amount_sek: int = 1500
  vat: int | None = 300
  link_basis: str = "user_created"
  mapping_source: str | None = "se.customer-invoice-lines"


CREDITED = ExpectedEvent(TODAY, 1, "sale.credited", "credit_note")


def rut(occurred_on: str) -> ExpectedEvent:
  """The RUT invoice: 4 000 work and 800 material at 25 %, half the work incl. moms (2 500) from Skatteverket."""
  return ExpectedEvent(occurred_on, party="private", amount=6000, amount_sek=6000, vat=1200)


@dataclass(frozen=True)
class Flow:
  """One scripted booking through a real door, answering the invoices (and credit notes) it is about, in the order they
  were made. `unmoved`: the verifikat the flow writes through producers this step does not move."""

  name: str
  run: Callable[[Seed], Awaitable[list[str]]]
  events: tuple[ExpectedEvent, ...]
  unmoved: tuple[UnmovedRole, ...] = ()


# ── the doors ────────────────────────────────────────────────────────────────────────────────────────────────────────

CONSULTING = {"description": "Konsulttimmar", "quantity": 12, "unit": "tim", "unit_price": 100, "vat_rate": 25}
RUT_ITEMS = (
  {
    "description": "Städning",
    "quantity": 10,
    "unit": "tim",
    "unit_price": 400,
    "vat_rate": 25,
    "deduction_type": "rut",
    "labor_hours": 10,
    "work_type": "STAD",
  },
  {"description": "Material", "quantity": 1, "unit": "st", "unit_price": 800, "vat_rate": 25},
)


async def draft(seed: Seed, day: str) -> str:
  return await staged_draft(seed, seed.domestic, day, "SEK", CONSULTING)


async def issue(seed: Seed, invoice_id: str, custom_lines: list[dict[str, Any]] | None = None) -> None:
  """Markera som skickad: the issue step, which books the verifikat under faktureringsmetoden."""
  result = await issue_invoice(seed.session, seed.company_id, seed.user_id, invoice_id, custom_lines=custom_lines)
  assert result.ok, result


async def issued(seed: Seed, day: str) -> str:
  invoice_id = await draft(seed, day)
  await issue(seed, invoice_id)
  return invoice_id


async def set_deferred(seed: Seed, deferred: bool) -> None:
  await seed.session.execute(text("UPDATE company_settings SET defer_invoice_booking = :d WHERE company_id = :c"), {"d": deferred, "c": seed.company_id})


async def issued_deferred(seed: Seed, day: str) -> str:
  """Issued under deferred booking: sent, without a verifikat."""
  invoice_id = await draft(seed, day)
  await set_deferred(seed, True)
  await issue(seed, invoice_id)
  await set_deferred(seed, False)
  return invoice_id


async def book(seed: Seed, invoice_id: str) -> BookOutcome:
  return await book_invoice(seed.session, company_id=seed.company_id, user_id=seed.user_id, log=payments_parity.log, invoice_id=invoice_id)


async def try_credit(seed: Seed, invoice_id: str, reason: str) -> CreditInvoiceResult:
  return await credit_invoice(seed.session, company_id=seed.company_id, user_id=seed.user_id, log=payments_parity.log, invoice_id=invoice_id, reason=reason)


async def credit(seed: Seed, invoice_id: str) -> str:
  result = await try_credit(seed, invoice_id, "Felaktigt antal timmar")
  assert result.ok, result
  assert result.credit_note_id is not None
  return result.credit_note_id


async def credit_note_of(seed: Seed, invoice_id: str) -> str:
  return await scalar(seed.session, "SELECT id::text FROM invoices WHERE credited_invoice_id = CAST(:i AS uuid)", i=invoice_id)


async def self_billed(seed: Seed, number: str, day: str, received: str, due: str, description: str, **fields: Any) -> SelfBilledResult:
  """A received självfaktura of 2 000 kr at 25 %."""
  item = {"description": description, "quantity": 1, "unit": "st", "unit_price": 2000, "vat_rate": 25}
  body = {
    "customer_id": seed.self_billing,
    "external_invoice_number": number,
    "invoice_date": day,
    "received_date": received,
    "due_date": due,
    "currency": "SEK",
    "items": [item],
    **fields,
  }
  return await create_self_billed_sale_invoice(seed.session, seed.company_id, seed.user_id, body)


async def mark_paid(seed: Seed, invoice_id: str, day: str) -> None:
  outcome = await approve(seed, "mark_invoice_paid", {"invoice_id": invoice_id, "payment_date": day})
  assert outcome.status == 200, outcome


# ── the flows ────────────────────────────────────────────────────────────────────────────────────────────────────────


async def _issue(seed: Seed) -> list[str]:
  return [await issued(seed, "2026-02-02")]


async def _issue_own_lines(seed: Seed) -> list[str]:
  invoice_id = await draft(seed, "2026-02-09")
  lines = [
    line("1510", 1500, 0, line_description="Kundfordran"),
    line("3001", 0, 1000, line_description="Konsulttjänster februari"),
    line("3001", 0, 200, line_description="Resetid februari"),
    line("2611", 0, 300, line_description="Utgående moms 25 %"),
  ]
  await issue(seed, invoice_id, lines)
  return [invoice_id]


async def _issue_eur(seed: Seed) -> list[str]:
  item = {"description": "Hosting", "quantity": 1, "unit": "st", "unit_price": 200, "vat_rate": 0}
  invoice_id = await staged_draft(seed, seed.eu, "2026-03-10", "EUR", item)
  await issue(seed, invoice_id)
  return [invoice_id]


async def _issue_staged(seed: Seed) -> list[str]:
  invoice_id = await draft(seed, "2026-03-16")
  outcome = await approve(seed, "mark_invoice_sent", {"invoice_id": invoice_id})
  assert outcome.status == 200, outcome
  return [invoice_id]


async def _issued_rut(seed: Seed, day: str) -> str:
  invoice_id = await staged_draft(seed, seed.private, day, "SEK", *RUT_ITEMS)
  await issue(seed, invoice_id)
  return invoice_id


async def _issue_rut(seed: Seed) -> list[str]:
  return [await _issued_rut(seed, "2026-04-07")]


async def _book_deferred(seed: Seed) -> list[str]:
  invoice_id = await issued_deferred(seed, "2026-04-20")
  booked = await book(seed, invoice_id)
  assert booked.ok, booked
  return [invoice_id]


async def _self_billed(seed: Seed) -> list[str]:
  sale = await self_billed(seed, "SF-2026-31", "2026-05-05", "2026-05-06", "2026-06-04", "Provision april", self_billing_agreement_ref="Avtal 2026-01")
  assert sale.ok, sale
  assert sale.invoice is not None
  return [str(sale.invoice["id"])]


async def _credit(seed: Seed) -> list[str]:
  invoice_id = await issued(seed, "2026-05-11")
  return [invoice_id, await credit(seed, invoice_id)]


async def _credit_staged(seed: Seed) -> list[str]:
  invoice_id = await issued(seed, "2026-05-18")
  outcome = await approve(seed, "credit_invoice", {"invoice_id": invoice_id, "reason": "Dubbelfakturerad"})
  assert outcome.status == 200, outcome
  return [invoice_id, await credit_note_of(seed, invoice_id)]


async def _credit_deferred(seed: Seed) -> list[str]:
  invoice_id = await issued_deferred(seed, "2026-06-01")
  await set_deferred(seed, True)
  credit_note_id = await credit(seed, invoice_id)
  await set_deferred(seed, False)
  return [invoice_id, credit_note_id]


async def _cash_paid_then_credited(seed: Seed) -> list[str]:
  await set_method(seed, "cash")
  invoice_id = await issued(seed, "2026-06-15")
  await mark_paid(seed, invoice_id, "2026-06-25")
  credit_note_id = await credit(seed, invoice_id)
  await set_method(seed, "accrual")
  return [invoice_id, credit_note_id]


async def _payment_reversed(seed: Seed) -> list[str]:
  invoice_id = await issued(seed, "2026-07-01")
  await mark_paid(seed, invoice_id, "2026-07-10")
  await reverse_payment(seed, invoice_id)
  return [invoice_id]


async def _reclaim_reversed(seed: Seed) -> list[str]:
  invoice_id = await _issued_rut(seed, "2026-07-14")
  request_id = str(uuid4())
  await seed.session.execute(
    text("""
      INSERT INTO rot_rut_payout_requests
        (id, company_id, user_id, deduction_type, name, status, requested_total, decided_total, decided_at, file_name)
      VALUES (CAST(:r AS uuid), :c, :u, 'rut', 'RUT 2026-07', 'rejected', 2500, 0, '2026-08-04T10:00:00Z', 'rut-2026-07.xml')
    """),
    {"r": request_id, "c": seed.company_id, "u": seed.user_id},
  )
  await seed.session.execute(
    text("""
      INSERT INTO rot_rut_payout_request_items (request_id, invoice_id, requested_amount, decided_amount)
      VALUES (CAST(:r AS uuid), CAST(:i AS uuid), 2500, 0)
    """),
    {"r": request_id, "i": invoice_id},
  )
  reclaimed = await reclaim_rot_rut_refusal(seed.session, seed.user_id, seed.company_id, request_id=request_id, booking_date="2026-08-05")
  assert reclaimed["ok"], reclaimed
  entry_id = await scalar(seed.session, "SELECT reclaim_journal_entry_id::text FROM rot_rut_payout_requests WHERE id = CAST(:r AS uuid)", r=request_id)
  await reverse_entry(seed.session, seed.company_id, seed.user_id, entry_id)
  return [invoice_id]


PAYMENT_REVERSED = Flow(
  "reversal hook: a payment on an issued invoice reversed puts the invoice back to unpaid",
  _payment_reversed,
  (ExpectedEvent("2026-07-01"),),
  unmoved=("invoice_paid", "storno"),
)
RECLAIM_REVERSED = Flow(
  "reversal hook: a refused RUT share reclaimed onto the customer, and the reclaim reversed",
  _reclaim_reversed,
  (rut("2026-07-14"),),
  unmoved=("rot_rut_reclaim", "storno"),
)
FLOWS = [
  Flow("issue: a domestic invoice at 25 % issued by Markera som skickad", _issue, (ExpectedEvent("2026-02-02"),)),
  # No rule produced user-edited lines: no mapping version.
  Flow("issue: the send dialog's user-edited lines are booked as reviewed", _issue_own_lines, (ExpectedEvent("2026-02-09", mapping_source=None),)),
  # Omvänd betalningsskyldighet: the invoice states no moms.
  Flow(
    "issue: an EU business customer's EUR invoice under reverse charge",
    _issue_eur,
    (ExpectedEvent("2026-03-10", party="eu", currency="EUR", amount=200, amount_sek=2300, vat=None),),
  ),
  Flow("issue: a staged mark_invoice_sent approved", _issue_staged, (ExpectedEvent("2026-03-16", link_basis=STAGED),)),
  Flow("issue: a RUT invoice to a private customer splits the receivable over 1510 and 1513", _issue_rut, (rut("2026-04-07"),)),
  Flow("booking: an invoice issued under deferred booking is booked by the Bokför step", _book_deferred, (ExpectedEvent("2026-04-20"),)),
  Flow(
    "self-billing: a received självfaktura is booked on registration",
    _self_billed,
    (ExpectedEvent("2026-05-05", party="self_billing", amount=2500, amount_sek=2500, vat=500),),
  ),
  Flow("credit: an issued invoice credited with a kreditfaktura (Kreditera)", _credit, (ExpectedEvent("2026-05-11"), CREDITED)),
  Flow("credit: a staged credit_invoice approved", _credit_staged, (ExpectedEvent("2026-05-18"), replace(CREDITED, link_basis=STAGED))),
  Flow("credit: a deferred original never booked is booked first, then credited", _credit_deferred, (ExpectedEvent("2026-06-01"), CREDITED)),
  # The sale reached the ledger with its cash payment; the credit reverses it.
  Flow(
    "kontantmetoden: an invoice issued without a verifikat, paid, then credited",
    _cash_paid_then_credited,
    (CREDITED,),
    unmoved=("invoice_cash_payment",),
  ),
  PAYMENT_REVERSED,
  RECLAIM_REVERSED,
]


# ── the dump ─────────────────────────────────────────────────────────────────────────────────────────────────────────

# What the doors and the hooks write beside the verifikat. The invoices are listed in the order they were made, which the TS
# read off created_at: here every row of a test has one now().
REGISTER = {
  "invoices": """
    SELECT i.invoice_number, i.external_invoice_number, i.is_self_billed, i.status, i.document_type, o.invoice_number AS credits,
           i.invoice_date::text AS invoice_date, i.currency, trim_scale(i.exchange_rate)::text AS exchange_rate, i.vat_treatment,
           trim_scale(i.subtotal)::text AS subtotal, trim_scale(i.vat_amount)::text AS vat_amount, trim_scale(i.total)::text AS total,
           trim_scale(i.total_sek)::text AS total_sek, trim_scale(i.vat_amount_sek)::text AS vat_amount_sek,
           trim_scale(i.remaining_amount)::text AS remaining_amount, trim_scale(i.paid_amount)::text AS paid_amount,
           trim_scale(i.deduction_total)::text AS deduction_total, trim_scale(i.deduction_reclaimed_total)::text AS deduction_reclaimed_total,
           je.voucher_series, je.voucher_number, je.status AS voucher_status
      FROM invoices i
      LEFT JOIN invoices o ON o.id = i.credited_invoice_id
      LEFT JOIN journal_entries je ON je.id = i.journal_entry_id
     WHERE i.company_id = :c
     ORDER BY array_position(CAST(:made AS uuid[]), i.id)
  """,
  "payments": """
    SELECT i.invoice_number, p.payment_date::text AS payment_date, trim_scale(p.amount)::text AS amount, p.currency, p.source,
           je.voucher_series, je.voucher_number, je.status AS voucher_status
      FROM invoice_payments p
      JOIN invoices i ON i.id = p.invoice_id
      LEFT JOIN journal_entries je ON je.id = p.journal_entry_id
     WHERE p.company_id = :c AND CAST(:made AS uuid[]) IS NOT NULL
     ORDER BY p.payment_date, i.invoice_number
  """,
  "payoutRequests": """
    SELECT r.name, r.status, trim_scale(r.requested_total)::text AS requested_total, trim_scale(r.decided_total)::text AS decided_total,
           je.voucher_series AS reclaim_series, je.voucher_number AS reclaim_voucher, je.status AS reclaim_status,
           (SELECT jsonb_agg(jsonb_build_object('invoice_number', i.invoice_number, 'requested', trim_scale(it.requested_amount)::text,
                                                'decided', trim_scale(it.decided_amount)::text, 'reclaimed', trim_scale(it.reclaimed_amount)::text))
              FROM rot_rut_payout_request_items it JOIN invoices i ON i.id = it.invoice_id
             WHERE it.request_id = r.id) AS items
      FROM rot_rut_payout_requests r
      LEFT JOIN journal_entries je ON je.id = r.reclaim_journal_entry_id
     WHERE r.company_id = :c AND CAST(:made AS uuid[]) IS NOT NULL
     ORDER BY r.name
  """,
}


def fixture(path: Path = FIXTURE) -> dict[str, Any]:
  """The fixture with its amounts through trim_scale and without the lines' sort_order, which it holds as null."""

  def trimmed(found: dict[str, Any]) -> dict[str, Any]:
    return {
      key: re.sub(r"\.?0+$", "", value) if isinstance(value, str) and re.fullmatch(r"-?\d+\.\d+", value) else value
      for key, value in found.items()
      if key != "sort_order"
    }

  return json.loads(path.read_text(encoding="utf-8"), object_hook=trimmed)


@dataclass(frozen=True)
class FlowRun:
  # {dumps, register}, as the fixture holds them.
  recorded: dict[str, Any]
  # Per flow: its invoices, and the verifikat it wrote as (id, source type).
  posted: list[tuple[Flow, list[str], list[tuple[str, str]]]]


async def seed_all(session: AsyncSession, client: httpx.AsyncClient, user: User) -> Seed:
  base = await payments_parity.seed_all(session, client, user)
  private, self_billing = uuid4(), uuid4()
  common = {
    "user_id": base.user_id,
    "company_id": base.company_id,
    "country": "SE",
    "address_line1": "Storgatan 1",
    "postal_code": "111 22",
    "city": "Stockholm",
  }
  person = {"name": "Privatkund", "customer_type": "individual", "personal_number": encrypt_personnummer("198001011231")}
  principal = {"name": "Uppdragsgivaren AB", "customer_type": "swedish_business", "org_number": "559800-4321", "vat_number": "SE559800432101"}
  await insert_row(session, "customers", {"id": private, **common, **person})
  await insert_row(session, "customers", {"id": self_billing, **common, **principal})
  return Seed(**{f.name: getattr(base, f.name) for f in fields(base)}, private=str(private), self_billing=str(self_billing))


async def run_flows(seed: Seed) -> FlowRun:
  dumps: list[dict[str, Any]] = []
  posted: list[tuple[Flow, list[str], list[tuple[str, str]]]] = []
  for flow in FLOWS:
    before = await source_types(seed)
    invoice_ids = await run_with_actor(USER, lambda flow=flow: flow.run(seed))
    written = [(entry_id, source) for entry_id, source in (await source_types(seed)).items() if entry_id not in before]
    assert written, f"{flow.name}: the flow wrote a verifikat"
    posted.append((flow, invoice_ids, written))
    dumps.append({"flow": flow.name, "entries": await dump_entries(seed.session, seed.company_id, [entry_id for entry_id, _ in written])})
  made = [invoice_id for _, invoice_ids, _ in posted for invoice_id in invoice_ids]
  register = {table: await rows(seed.session, sql, c=seed.company_id, made=made) for table, sql in REGISTER.items()}
  return FlowRun({"dumps": dumps, "register": register}, posted)


async def invoice_row(seed: Seed, invoice_id: str) -> dict[str, Any]:
  """The invoice row as the doors left it."""
  [found] = await rows(
    seed.session,
    """
    SELECT status, journal_entry_id::text AS journal_entry_id, paid_amount, deduction_reclaimed_total
      FROM invoices WHERE id = CAST(:i AS uuid)
    """,
    i=invoice_id,
  )
  return found


async def entry_status(seed: Seed, entries: list[tuple[str, str]], source_type: str) -> str:
  [entry_id] = [entry_id for entry_id, source in entries if source == source_type]
  return await scalar(seed.session, "SELECT status FROM journal_entries WHERE id = CAST(:i AS uuid)", i=entry_id)


@pytest_asyncio.fixture
async def db(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> AsyncSession:
  monkeypatch.setattr(credit_module, "today_iso_stockholm", lambda: TODAY)
  return await payments_parity.prepare_session(session, monkeypatch)


@pytest.fixture
def seeded(db: AsyncSession, client: httpx.AsyncClient, user: User) -> Callable[[], Awaitable[Seed]]:
  """A freshly seeded company, the test user's active one."""
  return lambda: seed_all(db, client, user)


@pytest.fixture
def posting_events(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
  """vi.stubEnv('POSTING_EVENTS', mode)."""
  return lambda mode: monkeypatch.setattr(settings, "POSTING_EVENTS", mode)


class TestPostingParityInvoices:
  async def test_books_the_flows_exactly_as_before_the_move_with_posting_events_off(
    self, seeded: Callable[[], Awaitable[Seed]], posting_events: Callable[[str], None]
  ) -> None:
    posting_events("off")
    assert (await run_flows(await seeded())).recorded == fixture()

  async def test_off_writes_no_business_event(self, db: AsyncSession, seeded: Callable[[], Awaitable[Seed]], posting_events: Callable[[str], None]) -> None:
    posting_events("off")
    seed = await seeded()
    await run_flows(seed)
    assert await event_links(db, seed.company_id) == []
    assert set((await link_counts(db, seed.company_id)).values()) == {0}

  async def test_books_the_same_verifikat_with_shadow_and_links_exactly_one_event_to_every_verifikat_a_moved_door_wrote(
    self, db: AsyncSession, seeded: Callable[[], Awaitable[Seed]], posting_events: Callable[[str], None]
  ) -> None:
    posting_events("off")
    off = await run_flows(await seeded())
    posting_events("shadow")
    seed = await seeded()
    shadow = await run_flows(seed)
    assert shadow.recorded == off.recorded
    assert shadow.recorded == fixture()

    # Every verifikat the moved producers wrote has exactly one link, as have the payments and the RUT reclaim (moved in
    # step 2f-2); the stornos made directly through the engine have none.
    written = {entry_id: source for _, _, entries in shadow.posted for entry_id, source in entries}
    assert await link_counts(db, seed.company_id) == {entry_id: 0 if source == "storno" else 1 for entry_id, source in written.items()}

    links = await event_links(db, seed.company_id)
    moved = {entry_id for entry_id, source in written.items() if source in ("invoice_created", "credit_note")}
    assert len({link["id"] for link in links if link["journal_entry_id"] in moved}) == sum(len(flow.events) for flow in FLOWS)
    keys = {
      found["id"]: found["idempotency_key"]
      for found in await rows(db, "SELECT id::text AS id, idempotency_key FROM business_events WHERE company_id = :c", c=seed.company_id)
    }
    operations: set[str] = set()
    for flow, invoice_ids, entries in shadow.posted:
      # Every verifikat the flow wrote belongs to one of its events, or to a producer this step does not move.
      assert sorted(source for _, source in entries) == sorted([*(expected.entry for expected in flow.events), *flow.unmoved]), flow.name
      for expected in flow.events:
        label = f"{flow.name}: {expected.kind}"
        [wanted] = [entry_id for entry_id, source in entries if source == expected.entry]
        [owner] = {link["id"] for link in links if link["journal_entry_id"] == wanted}
        own = [link for link in links if link["id"] == owner]
        assert {link["journal_entry_id"] for link in own if link["entry_status"] in LIVE} == {wanted}, label
        assert {link["role"] for link in own} == {"produced"}, label
        event = own[0]
        columns = {
          "kind": expected.kind,
          "category": None,
          "occurred_on": expected.occurred_on,
          "subject_type": "invoice",
          "subject_id": invoice_ids[expected.subject],
          "party_type": "customer",
          "party_id": getattr(seed, expected.party),
          "currency": expected.currency,
          "amount": expected.amount,
          "amount_sek": expected.amount_sek,
          "tax_amounts": [] if expected.vat is None else [{"tax": "vat", "treatment": "standard_25", "amount_sek": expected.vat}],
          "jurisdiction": "SE",
          "actor_type": "user",
        }
        assert {key: event[key] for key in columns} == columns, label
        assert keys[owner] == f"{expected.kind}:invoice:{invoice_ids[expected.subject]}", label
        evidence = event["evidence"]
        assert evidence.get("link_basis") == expected.link_basis, label
        # References only: no customer name or personnummer in the evidence.
        assert not re.search("Kund AB|Kunde GmbH|Privatkund|Uppdragsgivaren|19800101", json.dumps(evidence, ensure_ascii=False)), label
        if expected.mapping_source:
          assert (event["mapping_version"] or "").startswith(f"{expected.mapping_source}@"), f"{label}: {event['mapping_version']}"
        else:
          assert event["mapping_version"] is None, label
        operation_id = event["pending_operation_id"]
        if expected.link_basis == STAGED:
          assert operation_id is not None, label
          assert evidence.get("link_evidence") == {"pending_operation_id": operation_id}, label
          operations.add(operation_id)
        else:
          assert operation_id is None, label
    # The staged issue and the staged credit.
    assert len(operations) == 2

    # The reversal hooks ran on the stornos exactly as with the port off (the registers above are equal); here, that they
    # did run at all.
    [(paid_invoice, paid_entries)] = [(ids[0], entries) for flow, ids, entries in shadow.posted if flow is PAYMENT_REVERSED]
    found = await invoice_row(seed, paid_invoice)
    assert (found["status"], found["paid_amount"]) == ("sent", 0)
    assert await entry_status(seed, paid_entries, "invoice_paid") == "reversed"
    [(reclaim_invoice, reclaim_entries)] = [(ids[0], entries) for flow, ids, entries in shadow.posted if flow is RECLAIM_REVERSED]
    found = await invoice_row(seed, reclaim_invoice)
    assert (found["status"], found["deduction_reclaimed_total"]) == ("sent", Decimal("0.00"))
    assert await entry_status(seed, reclaim_entries, "rot_rut_reclaim") == "reversed"
    requests = await rows(
      db,
      """
      SELECT r.reclaim_journal_entry_id, it.reclaimed_amount
        FROM rot_rut_payout_requests r JOIN rot_rut_payout_request_items it ON it.request_id = r.id
       WHERE it.invoice_id = CAST(:i AS uuid)
      """,
      i=reclaim_invoice,
    )
    assert requests == [{"reclaim_journal_entry_id": None, "reclaimed_amount": None}]

  async def test_shadow_posts_through_a_failed_event_or_link_write_and_strict_stops_before_a_voucher_number_is_drawn(
    self, seeded: Callable[[], Awaitable[Seed]], posting_events: Callable[[str], None]
  ) -> None:
    seed = await seeded()
    await run_with_actor(USER, lambda: self._failed_event_and_link_writes(seed, posting_events))

  async def _failed_event_and_link_writes(self, seed: Seed, posting_events: Callable[[str], None]) -> None:
    db = seed.session

    async def drawn_numbers() -> int:
      return await last_voucher_number(db, seed.company_id)

    async def failing_sale(number: str, day: str) -> SelfBilledResult:
      return await self_billed(seed, number, day, day, "2026-12-31", "Provision")

    for table in EVENT_TABLES:
      # Shadow: every door posts, without the event (or its link).
      posting_events("shadow")
      before = await drawn_numbers()
      to_issue = await draft(seed, "2026-08-03")
      deferred = await issued_deferred(seed, "2026-08-04")
      to_credit = await issued(seed, "2026-08-05")
      async with refusing(db, table):
        await issue(seed, to_issue)
        booked = await book(seed, deferred)
        assert booked.ok, (table, booked)
        sale = await failing_sale(f"SF-FAIL-{table}", "2026-08-06")
        assert sale.ok, (table, sale)
        assert sale.invoice is not None
        credit_note_id = await credit(seed, to_credit)
      counts = await link_counts(db, seed.company_id)
      for invoice_id in (to_issue, deferred, str(sale.invoice["id"]), credit_note_id):
        entry_id = (await invoice_row(seed, invoice_id))["journal_entry_id"]
        assert entry_id, table
        assert counts[entry_id] == 0, table
      # The invoice issued before the refusal, then the four above.
      assert await drawn_numbers() == before + 5, table

      # Strict: each door stops before a voucher number is drawn.
      strict_issue = await draft(seed, "2026-08-10")
      strict_deferred = await issued_deferred(seed, "2026-08-11")
      strict_to_credit = await issued(seed, "2026-08-12")
      posting_events("strict")
      drawn = await drawn_numbers()
      async with refusing(db, table):
        refused_issue = await issue_invoice(db, seed.company_id, seed.user_id, strict_issue)
        assert (refused_issue.ok, refused_issue.error_code) == (False, "INVOICE_MARK_SENT_BOOK_FAILED"), table
        # Nothing reached the books, so the invoice is a draft again.
        found = await invoice_row(seed, strict_issue)
        assert (found["status"], found["journal_entry_id"]) == ("draft", None), table

        refused_book = await book(seed, strict_deferred)
        assert (refused_book.ok, refused_book.code) == (False, "INVOICE_BOOK_FAILED"), table
        found = await invoice_row(seed, strict_deferred)
        assert (found["status"], found["journal_entry_id"]) == ("sent", None), table

        # The självfaktura is removed again, never left unbooked.
        external = f"SF-FAIL-STRICT-{table}"
        with pytest.raises(Exception, match=r".+"):
          await failing_sale(external, "2026-08-13")
        kept = await rows(db, "SELECT id FROM invoices WHERE company_id = :c AND external_invoice_number = :n", c=seed.company_id, n=external)
        assert kept == [], table

        refused_credit = await try_credit(seed, strict_to_credit, "Fel pris")
        assert (refused_credit.ok, refused_credit.code) == (False, "INVOICE_CREDIT_ISSUE_INCOMPLETE"), table
        assert (await invoice_row(seed, strict_to_credit))["status"] == "sent", table
        found = await invoice_row(seed, await credit_note_of(seed, strict_to_credit))
        assert (found["status"], found["journal_entry_id"]) == ("draft", None), table

        assert await drawn_numbers() == drawn, table

    # With nothing refused, strict issues and credits with their events, the next numbers in the series: none of the
    # refusals above left a gap.
    posting_events("strict")
    before = await drawn_numbers()
    strict_invoice = await issued(seed, "2026-08-20")
    strict_credit = await credit(seed, strict_invoice)
    assert await drawn_numbers() == before + 2
    counts = await link_counts(db, seed.company_id)
    for invoice_id in (strict_invoice, strict_credit):
      entry_id = (await invoice_row(seed, invoice_id))["journal_entry_id"]
      assert entry_id
      assert counts[entry_id] == 1
    series = await rows(db, "SELECT DISTINCT voucher_series FROM journal_entries WHERE company_id = :c AND voucher_number IS NOT NULL", c=seed.company_id)
    assert series
    for found in series:
      assert await detect_voucher_gaps(db, seed.company_id, seed.fiscal_period_id, found["voucher_series"]) == [], found
