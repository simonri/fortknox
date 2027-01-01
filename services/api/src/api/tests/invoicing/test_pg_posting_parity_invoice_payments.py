"""Port of tests/pg/posting-parity-invoice-payments.pg.test.ts: the posting port, step 2f-2. Booking output does not change
when the customer invoice payments and the bank matches against customer invoices move onto the port.

Each producer is driven through its real door on a freshly seeded aktiebolag: the dashboard mark-paid route, the v1
mark-paid on an API key, the staged mark_invoice_paid approval, the kontantfaktura paid at issue, the dashboard bank match
route (in full, in part, an overpayment on 2420, an EUR row with its kursdifferens, a row categorized first and undone
before the match, kontantmetoden, the person's own rows), the v1 bank match and the staged match_transaction_invoice
approval. Three flows storno a payment a moved door posted, so the engine's payment sync (the reversal hook) runs on it.
Every verifikat a door writes is dumped normalised together with the invoices, their payment rows and the bank lines, and
compared with the committed fixture (tests/fixtures/posting-parity-invoice-payments.fixture.json), taken before these
producers went through the port. A flow's setup is not part of its dump. With POSTING_EVENTS=shadow the dump is the same
and every verifikat a moved door wrote has exactly one event; a storno made directly through the engine has none. A failed
event or link write still posts under shadow; under strict each door stops before a voucher number is drawn, with no
invoice paid and no bank line moved, and no gap is left.

The TS's PostgREST shim and its grammar assertion have no counterpart: the session doors run over HTTP as the signed-in
owner, on the test's session. The v1 routes are public_api's, not ported: `v1_*` below call the function each route is thin
over, as an API key. While agent's commit scope and commit_pending_operation are stubs, a stand-in scope and a stand-in
approval (`commit_pending_operation` below) run the staged doors' own services. As in the TS, the invoice PDF's rendering
and its storage are stubbed. Amounts are dumped through trim_scale, and the refusing triggers stand from the start and are
switched on by a session setting, where the TS created and dropped them.
"""

import json
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
import structlog
from api.agent import commit_scope
from api.agent import service as agent
from api.bookkeeping import posting_port
from api.bookkeeping.actor_context import run_with_actor
from api.bookkeeping.bank_line_business_events import bank_line_storno_business_event
from api.bookkeeping.engine import reverse_entry
from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.journal_rpc import detect_voucher_gaps
from api.bookkeeping.link_stamp import link_basis_columns
from api.common.api_schemas.invoices import CreateInvoiceSchema
from api.common.dates import today_iso_stockholm
from api.common.zod import parse, zod_output
from api.invoices import issue_and_book
from api.invoices.book_customer_bank_match import book_customer_bank_match
from api.invoices.build_invoice_write import build_invoice_write_data
from api.invoices.credit_invoice import credit_invoice
from api.invoices.drafts import insert_invoice_items
from api.invoices.insert_row import insert_returning
from api.invoices.payee import resolve_invoice_payment_account
from api.invoices.rot_rut_match_transaction import match_transaction_to_rot_rut_payout
from api.invoices.rows import select_invoice_with_customer_and_items, select_one
from api.invoices.settle_invoice_payment import settle_invoice_payment
from api.models.user import User
from api.settings import settings
from api.tests.bookkeeping.test_pg_posting_parity_accruals import event_links, last_voucher_number, link_counts, rows
from api.tests.fixtures.payroll import insert_row
from api.tests.fixtures.pg import insert_fiscal_period, scalar
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.purchasing.test_pg_posting_parity_supplier_payments import (
  EVENT_TABLES,
  LIVE,
  USER,
  Outcome,
  Seed,
  bank_row,
  dump_entries,
  line,
  post,
  refusing,
  set_method,
  source_types,
  transaction_row,
  uncategorize,
  v1_uncategorize,
)
from api.tests.salary import test_pg_posting_parity_payroll as payroll_parity
from api.tests.tenancy.conftest import make_company
from api.transactions.categorize_core import categorize_transaction
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent.parent / "fixtures" / "posting-parity-invoice-payments.fixture.json"
STAGED = "agent_proposed_user_approved"
log = structlog.get_logger()


@dataclass(frozen=True)
class Prepared:
  """What a flow's setup made: the records its door acts on."""

  invoice: str
  row: str | None = None

  @property
  def bank_row(self) -> str:
    assert self.row is not None
    return self.row


type EntryRole = Literal["invoice_paid", "invoice_cash_payment", "storno"]


@dataclass(frozen=True)
class ExpectedEvent:
  """One business event shadow mode records for a flow, and the source type of the one verifikat it is linked to.
  `occurred_on`: 'today' for a storno, dated the day it is made. `vat` is the moms the payment books, in SEK, at 25 %."""

  occurred_on: str
  amount: int | None
  amount_sek: int | None
  kind: str = "sale.payment_received"
  role: Literal["produced", "reversal"] = "produced"
  entry: EntryRole = "invoice_paid"
  subject: Literal["invoice", "transaction"] = "invoice"
  party: Literal["domestic", "eu"] | None = "domestic"
  currency: str | None = "SEK"
  vat: int | None = None
  link_basis: str = "user_created"
  direction: Literal["in"] | None = None
  mapping_source: str | None = "se.customer-payment-lines"


@dataclass(frozen=True)
class Flow:
  """One scripted booking through a real door. `cash`: the company is on kontantmetoden from the invoice's issue until the
  door ran. `unmoved`: the verifikat the flow writes outside the moved doors (a storno made directly through the engine),
  which has no event."""

  name: str
  setup: Callable[[Seed], Awaitable[Prepared]]
  run: Callable[[Seed, Prepared], Awaitable[Outcome]]
  events: tuple[ExpectedEvent, ...]
  cash: bool = False
  unmoved: tuple[EntryRole, ...] = ()


def paid(occurred_on: str, amount: int, **changes: Any) -> ExpectedEvent:
  """A payment of an issued domestic invoice (faktureringsmetoden: the 1510 clearing, no moms)."""
  return replace(ExpectedEvent(occurred_on, amount, amount), **changes)


def matched(occurred_on: str, amount: int, **changes: Any) -> ExpectedEvent:
  """A bank match of an issued domestic invoice: money in on the row."""
  return replace(paid(occurred_on, amount, direction="in", link_basis="user_confirmed"), **changes)


def cash_sale(hours: int) -> dict[str, Any]:
  """Kontantmetoden: the sale and its moms (25 % of `hours` consulting hours) are booked at payment."""
  return {"entry": "invoice_cash_payment", "vat": hours * 25}


def storno(link_basis: str) -> ExpectedEvent:
  return ExpectedEvent(
    "today",
    None,
    None,
    kind="ledger.storno",
    role="reversal",
    entry="storno",
    subject="transaction",
    party=None,
    currency=None,
    link_basis=link_basis,
    mapping_source=None,
  )


# ── the approval ─────────────────────────────────────────────────────────────────────────────────────────────────────


async def approve(seed: Seed, operation_type: str, params: dict[str, Any]) -> Outcome:
  """Stage the operation and approve it as a person does: its outcome, as a door's HTTP status would be."""
  [operation] = await rows(
    seed.session,
    """
    INSERT INTO pending_operations (user_id, company_id, operation_type, title, params)
    VALUES (:u, :c, :t, :t, CAST(:params AS jsonb)) RETURNING *
    """,
    u=seed.user_id,
    c=seed.company_id,
    t=operation_type,
    params=json.dumps(params),
  )
  result = await agent.commit_pending_operation(seed.session, seed.user_id, seed.company_id, operation, commit_method="user_accept", actor={"type": "user"})
  committed = result["status"] == "committed"
  return Outcome(200 if committed else 409, result.get("data") if committed else result)


async def settle_in_full(ctx: OperationContext, invoice_id: str, payment_date: str) -> dict[str, Any]:
  """What the v1 mark-paid route and commitMarkInvoicePaid do with a customer invoice and no rows of the caller's: the
  remaining paid to the invoice's payment account. A posting failure is raised, as the approval does."""
  invoice = await select_invoice_with_customer_and_items(ctx.session, invoice_id)
  assert invoice is not None
  account = await resolve_invoice_payment_account(ctx.session, ctx.company_id, invoice, None)
  assert account.ok, account
  settled = await settle_invoice_payment(
    ctx.session,
    ctx.company_id,
    ctx.user_id,
    invoice=invoice,
    payment_amount_in_invoice_currency=invoice["remaining_amount"] if invoice["remaining_amount"] is not None else invoice["total"],
    payment_date=payment_date,
    accounting_method=await scalar(ctx.session, "SELECT accounting_method FROM company_settings WHERE company_id = :c", c=ctx.company_id),
    entity_type="aktiebolag",
    settlement_account_number=account.account,
    payment_source="manual",
  )
  if settled.get("error") is not None:
    raise settled["error"]
  return settled


async def create_draft(ctx: OperationContext, params: Mapping[str, Any]) -> dict[str, Any]:
  """commitCreateInvoice: an unnumbered draft from the staged params."""
  customer = await select_one(ctx.session, "SELECT * FROM customers WHERE id = CAST(:id AS uuid)", {"id": params["customer_id"]})
  assert customer is not None
  input_ = zod_output(parse(CreateInvoiceSchema, params))
  build = await build_invoice_write_data(ctx.session, company_id=ctx.company_id, customer=customer, document_type="invoice", input_=input_)
  assert build.ok, build
  owner = {"user_id": str(ctx.user_id), "company_id": str(ctx.company_id)}
  invoice = await insert_returning(ctx.session, "invoices", {**owner, "invoice_number": None, **build.invoice_fields, "paid_amount": 0})
  await insert_invoice_items(ctx.session, invoice["id"], build.items)
  return {"ok": True, "invoice_id": str(invoice["id"])}


async def undo_booking(ctx: OperationContext, transaction_id: str, entry_id: str) -> dict[str, Any]:
  """commitUncategorizeTransaction: the storno through the posting port, then the row reset."""
  await posting_port.reverse_journal_entry(
    ctx.session,
    ctx.company_id,
    ctx.user_id,
    entry_id=entry_id,
    event=lambda: bank_line_storno_business_event(transaction_id, today_iso_stockholm(), link_basis_columns("user_created")),
  )
  await ctx.session.execute(
    text("UPDATE transactions SET is_business = NULL, category = NULL, journal_entry_id = NULL WHERE id = CAST(:id AS uuid)"), {"id": transaction_id}
  )
  return {"ok": True}


async def commit_pending_operation(
  session: AsyncSession, user_id: UUID, company_id: UUID, operation: Mapping[str, Any], *, commit_method: str, actor: Mapping[str, Any]
) -> dict[str, Any]:
  """commit.ts commitPendingOperation in brief: the staged doors these flows, the invoice flows (test_pg_posting_parity_invoices.py)
  and the ROT/RUT flows (test_pg_posting_parity_rot_rut.py) use, each inside the operation's scope."""
  params = operation["params"]
  ctx = OperationContext(session, company_id, user_id, log)

  async def execute() -> dict[str, Any]:
    match operation["operation_type"]:
      case "create_invoice":
        return await create_draft(ctx, params)
      case "mark_invoice_paid":
        return await settle_in_full(ctx, params["invoice_id"], params["payment_date"])
      case "mark_invoice_sent":
        issued = await issue_invoice(session, company_id, user_id, params["invoice_id"])
        return {"ok": issued.ok, "result": issued}
      case "credit_invoice":
        credited = await credit_invoice(session, company_id=company_id, user_id=user_id, log=log, invoice_id=params["invoice_id"], reason=params.get("reason"))
        return {"ok": credited.ok, "result": credited}
      case "match_transaction_invoice":
        args = {"transactionId": params["transaction_id"], "invoiceId": params["invoice_id"], "overrideVia": "pending_operation_force"}
        return await book_customer_bank_match(ctx, args)
      case "uncategorize_transaction":
        return await undo_booking(ctx, params["transaction_id"], params["journal_entry_id"])
      case "settle_rot_rut_payout":
        args = {"transactionId": params["transaction_id"], "requestIds": params["request_ids"]}
        return await match_transaction_to_rot_rut_payout(session, user_id, company_id, args, log)
      case other:
        raise AssertionError(other)

  try:
    result = await commit_scope.run_in_operation_commit(str(operation["id"]), execute)
  except Exception as err:
    return {"status": "failed", "error": repr(err)}
  return {"status": "committed" if result["ok"] else "failed", "data": result}


# ── the records ──────────────────────────────────────────────────────────────────────────────────────────────────────


async def staged_draft(seed: Seed, customer_id: str, day: str, currency: str, *items: dict[str, Any]) -> str:
  params = {"customer_id": customer_id, "invoice_date": day, "due_date": "2099-12-31", "currency": currency, "items": list(items)}
  created = await approve(seed, "create_invoice", params)
  assert created.status == 200, created
  return created.detail["invoice_id"]


async def draft(seed: Seed, day: str, hours: int) -> str:
  """A draft invoice through the staged create_invoice door. Consulting hours at 100 kr and 25 %: `hours` sets the total
  (hours x 125 kr), so no two flows pay the same amount and no door reads another flow's payment as its duplicate."""
  return await staged_draft(
    seed, seed.domestic, day, "SEK", {"description": "Konsulttimmar", "quantity": hours, "unit": "tim", "unit_price": 100, "vat_rate": 25}
  )


async def issue_invoice(session: AsyncSession, company_id: UUID, user_id: UUID, invoice_id: str, **options: Any) -> issue_and_book.IssueResult:
  """issue_and_book_invoice on the invoice and the settings as the doors read them."""
  invoice = await select_invoice_with_customer_and_items(session, invoice_id)
  assert invoice is not None
  company = await select_one(session, "SELECT * FROM company_settings WHERE company_id = :c", {"c": company_id})
  assert company is not None
  return await issue_and_book.issue_and_book_invoice(session, company_id=company_id, user_id=user_id, invoice=invoice, settings=company, log=log, **options)


async def issue(seed: Seed, invoice_id: str, paid_at_issue: str | None = None) -> Outcome:
  """Markera som skickad: the issue step, which books the registration under faktureringsmetoden."""
  result = await issue_invoice(seed.session, seed.company_id, seed.user_id, invoice_id, paid_at_issue=paid_at_issue)
  return Outcome(200 if result.ok else 409, result)


async def issued(seed: Seed, day: str, hours: int) -> str:
  """A drafted and issued domestic invoice; under kontantmetoden it has no verifikat until it is paid."""
  invoice_id = await draft(seed, day, hours)
  outcome = await issue(seed, invoice_id)
  assert outcome.status == 200, outcome
  return invoice_id


async def issued_eur(seed: Seed, day: str, euros: int) -> str:
  """An EU business customer's EUR invoice under reverse charge (no moms)."""
  invoice_id = await staged_draft(seed, seed.eu, day, "EUR", {"description": "Hosting", "quantity": 1, "unit": "st", "unit_price": euros, "vat_rate": 0})
  outcome = await issue(seed, invoice_id)
  assert outcome.status == 200, outcome
  return invoice_id


def invoice(day: str, hours: int) -> Callable[[Seed], Awaitable[Prepared]]:
  async def setup(seed: Seed) -> Prepared:
    return Prepared(await issued(seed, day, hours))

  return setup


def invoice_and_row(day: str, hours: int, row_day: str, description: str, amount: int | None = None) -> Callable[[Seed], Awaitable[Prepared]]:
  """An issued invoice and a bank line paying it in full, or `amount`."""

  async def setup(seed: Seed) -> Prepared:
    return Prepared(await issued(seed, day, hours), await bank_row(seed, row_day, description, hours * 125 if amount is None else amount))

  return setup


def invoice_and_categorized_row(day: str, hours: int, row_day: str, description: str) -> Callable[[Seed], Awaitable[Prepared]]:
  """The bank line was categorized as income before the match: it carries a bank_transaction verifikat."""

  async def setup(seed: Seed) -> Prepared:
    prepared = await invoice_and_row(day, hours, row_day, description)(seed)
    choice = {"is_business": True, "category": "income_services"}
    categorized = await categorize_transaction(
      seed.session, seed.user_id, seed.company_id, prepared.bank_row, choice, on_booked="refuse", invoice_match_intercept=False
    )
    assert categorized["ok"], categorized
    return prepared

  return setup


async def _draft_to_pay_at_issue(seed: Seed) -> Prepared:
  return Prepared(await draft(seed, "2026-02-09", 15))


async def _eur_invoice(seed: Seed) -> Prepared:
  return Prepared(await issued_eur(seed, "2026-03-10", 200))


async def _eur_invoice_and_row(seed: Seed) -> Prepared:
  invoice_id = await issued_eur(seed, "2026-03-10", 300)
  return Prepared(invoice_id, await bank_row(seed, "2026-04-17", "Kunde GmbH", 300, currency="EUR", amount_sek=3510, exchange_rate=Decimal("11.7")))


# ── the doors ────────────────────────────────────────────────────────────────────────────────────────────────────────


async def mark_paid(seed: Seed, invoice_id: str, payment_date: str, **body: Any) -> Outcome:
  return await post(seed, f"/invoices/{invoice_id}/mark-paid", {"payment_date": payment_date, **body})


async def match_invoice(seed: Seed, p: Prepared, **body: Any) -> Outcome:
  return await post(seed, f"/transactions/{p.bank_row}/match-invoice", {"invoice_id": p.invoice, **body})


async def _outcome(door: Awaitable[dict[str, Any]]) -> Outcome:
  try:
    result = await door
  except Exception as err:
    return Outcome(500, repr(err))
  return Outcome(200 if result["ok"] else 409, result)


async def v1_mark_paid(seed: Seed, invoice_id: str, payment_date: str) -> Outcome:
  """v1 invoices/{id}/mark-paid: the settlement, as the API key."""
  return await run_with_actor(seed.api_key, lambda: _outcome(settle_in_full(seed.ctx, invoice_id, payment_date)))


async def v1_match(seed: Seed, p: Prepared, lines: list[dict[str, Any]] | None = None) -> Outcome:
  """v1 transactions/{id}/match-invoice: book_customer_bank_match, as the API key."""
  args = {"transactionId": p.bank_row, "invoiceId": p.invoice, "customLines": lines, "overrideVia": "v1_force"}
  return await run_with_actor(seed.api_key, lambda: _outcome(book_customer_bank_match(seed.ctx, args)))


async def staged_match(seed: Seed, p: Prepared) -> Outcome:
  return await approve(seed, "match_transaction_invoice", {"transaction_id": p.bank_row, "invoice_id": p.invoice})


async def _undone_then_matched(seed: Seed, p: Prepared) -> Outcome:
  undone = await uncategorize(seed, p.bank_row)
  return await match_invoice(seed, p) if undone.status == 200 else undone


async def _v1_undone_then_matched(seed: Seed, p: Prepared) -> Outcome:
  undone = await v1_uncategorize(seed, p.bank_row)
  return await v1_match(seed, p) if undone.status == 200 else undone


async def _staged_undone_then_matched(seed: Seed, p: Prepared) -> Outcome:
  entry_id = str((await transaction_row(seed, p.bank_row))["journal_entry_id"])
  undone = await approve(seed, "uncategorize_transaction", {"transaction_id": p.bank_row, "journal_entry_id": entry_id})
  return await staged_match(seed, p) if undone.status == 200 else undone


async def reverse_payment(seed: Seed, invoice_id: str) -> None:
  """Storno the invoice's one live payment verifikat directly through the engine."""
  [payment] = await rows(
    seed.session,
    """
    SELECT id::text AS id FROM journal_entries
     WHERE source_id = CAST(:i AS uuid) AND source_type IN ('invoice_paid', 'invoice_cash_payment') AND status = 'posted'
    """,
    i=invoice_id,
  )
  await reverse_entry(seed.session, seed.company_id, seed.user_id, payment["id"])


def then_reversed(door: Callable[[Seed, Prepared], Awaitable[Outcome]]) -> Callable[[Seed, Prepared], Awaitable[Outcome]]:
  """The door's payment, then a storno of it made directly through the engine."""

  async def run(seed: Seed, p: Prepared) -> Outcome:
    outcome = await door(seed, p)
    await reverse_payment(seed, p.invoice)
    return outcome

  return run


# ── the flows ────────────────────────────────────────────────────────────────────────────────────────────────────────

V1: dict[str, Any] = {"link_basis": "client_asserted"}
# The person's own rows: no rule made them, and the door names no payment account.
OWN_ROWS: dict[str, Any] = {"amount_sek": None, "mapping_source": None}
PARTIAL_ROWS = [line("1930", 600, 0, line_description="Delbetalning"), line("1510", 0, 600)]
MATCH_ROWS = [line("1930", 2625, 0, line_description="Inbetalning"), line("1510", 0, 2625, line_description="Kundfordran")]
V1_ROWS = [line("1930", 3125, 0), line("1510", 0, 3125)]

FLOWS = [
  Flow(
    "mark-paid (dashboard): an issued invoice paid in full to the default account",
    invoice("2026-02-02", 10),
    lambda seed, p: mark_paid(seed, p.invoice, "2026-02-20"),
    (paid("2026-02-20", 1250),),
  ),
  Flow(
    "mark-paid (dashboard): a partial payment on the person's own rows",
    invoice("2026-02-03", 11),
    lambda seed, p: mark_paid(seed, p.invoice, "2026-02-21", lines=PARTIAL_ROWS),
    (paid("2026-02-21", 600, **OWN_ROWS),),
  ),
  Flow(
    "mark-paid (dashboard): an EUR invoice paid with a kursvinst",
    _eur_invoice,
    lambda seed, p: mark_paid(seed, p.invoice, "2026-03-31", exchange_rate_difference=40),
    (paid("2026-03-31", 200, party="eu", currency="EUR", amount_sek=2340),),
  ),
  Flow(
    "mark-paid (dashboard): kontantmetoden books a never-booked invoice with its moms at payment",
    invoice("2026-02-04", 12),
    lambda seed, p: mark_paid(seed, p.invoice, "2026-02-22"),
    (paid("2026-02-22", 1500, **cash_sale(12)),),
    cash=True,
  ),
  Flow(
    "mark-paid (v1): an issued invoice paid on an API key",
    invoice("2026-02-05", 13),
    lambda seed, p: v1_mark_paid(seed, p.invoice, "2026-02-23"),
    (paid("2026-02-23", 1625, **V1),),
  ),
  Flow(
    "mark-paid (staged): a mark_invoice_paid approved",
    invoice("2026-02-06", 14),
    lambda seed, p: approve(seed, "mark_invoice_paid", {"invoice_id": p.invoice, "payment_date": "2026-02-24"}),
    (paid("2026-02-24", 1750, link_basis=STAGED),),
  ),
  Flow(
    "kontantfaktura: an invoice paid at issue books the sale and the payment as one verifikat",
    _draft_to_pay_at_issue,
    lambda seed, p: issue(seed, p.invoice, "1930"),
    (paid("2026-02-09", 1875, **cash_sale(15)),),
  ),
  Flow(
    "bank match (dashboard): a SEK row paying an issued invoice in full",
    invoice_and_row("2026-04-01", 16, "2026-04-14", "Kund AB faktura"),
    match_invoice,
    (matched("2026-04-14", 2000),),
  ),
  Flow(
    "bank match (dashboard): a SEK row paying part of an issued invoice",
    invoice_and_row("2026-04-02", 17, "2026-04-15", "Kund AB delbetalning", 1000),
    match_invoice,
    (matched("2026-04-15", 1000),),
  ),
  Flow(
    "bank match (dashboard): an overpayment, the excess booked on 2420",
    invoice_and_row("2026-04-03", 18, "2026-04-16", "Kund AB med förskott", 2450),
    lambda seed, p: match_invoice(seed, p, overpayment_account="2420", overpayment_amount=200),
    # The debt settled is the invoice; the kronor in include the advance.
    (matched("2026-04-16", 2250, amount_sek=2450),),
  ),
  Flow(
    "bank match (dashboard): an EUR row on an EUR invoice, the kursdifferens on 3960",
    _eur_invoice_and_row,
    match_invoice,
    (matched("2026-04-17", 300, party="eu", currency="EUR", amount_sek=3510),),
  ),
  Flow(
    "bank match (dashboard): a row categorized first has that verifikat reversed, then the payment is booked",
    invoice_and_categorized_row("2026-04-06", 19, "2026-04-20", "Kund AB kategoriserad"),
    _undone_then_matched,
    (storno("user_created"), matched("2026-04-20", 2375)),
  ),
  Flow(
    "bank match (dashboard): kontantmetoden settles a never-booked invoice from the row",
    invoice_and_row("2026-04-07", 20, "2026-04-21", "Kund AB kontant"),
    match_invoice,
    (matched("2026-04-21", 2500, **cash_sale(20)),),
    cash=True,
  ),
  Flow(
    "bank match (dashboard): the person's own rows",
    invoice_and_row("2026-04-08", 21, "2026-04-22", "Kund AB egna rader"),
    lambda seed, p: match_invoice(seed, p, lines=MATCH_ROWS),
    (matched("2026-04-22", 2625, **OWN_ROWS),),
  ),
  Flow(
    "bank match (v1): a SEK row paying an issued invoice in full",
    invoice_and_row("2026-05-04", 22, "2026-05-18", "Kund AB v1"),
    v1_match,
    (matched("2026-05-18", 2750, **V1),),
  ),
  Flow(
    "bank match (v1): a row categorized first has that verifikat reversed, then the payment is booked",
    invoice_and_categorized_row("2026-05-05", 23, "2026-05-19", "Kund AB v1 kategoriserad"),
    _v1_undone_then_matched,
    (storno("client_asserted"), matched("2026-05-19", 2875, **V1)),
  ),
  Flow(
    "bank match (v1): kontantmetoden settles a never-booked invoice from the row",
    invoice_and_row("2026-05-06", 24, "2026-05-20", "Kund AB v1 kontant"),
    v1_match,
    (matched("2026-05-20", 3000, **cash_sale(24), **V1),),
    cash=True,
  ),
  Flow(
    "bank match (v1): the person's own rows",
    invoice_and_row("2026-05-07", 25, "2026-05-21", "Kund AB v1 egna rader"),
    lambda seed, p: v1_match(seed, p, V1_ROWS),
    (matched("2026-05-21", 3125, **OWN_ROWS, **V1),),
  ),
  Flow(
    "bank match (staged): a match_transaction_invoice approved",
    invoice_and_row("2026-06-01", 26, "2026-06-15", "Kund AB agent"),
    staged_match,
    (matched("2026-06-15", 3250, link_basis=STAGED),),
  ),
  Flow(
    "bank match (staged): a row categorized first has that verifikat reversed, then the payment is booked",
    invoice_and_categorized_row("2026-06-02", 27, "2026-06-16", "Kund AB agent kategoriserad"),
    _staged_undone_then_matched,
    (storno(STAGED), matched("2026-06-16", 3375, link_basis=STAGED)),
  ),
  Flow(
    "bank match (staged): kontantmetoden settles a never-booked invoice from the row",
    invoice_and_row("2026-06-03", 28, "2026-06-17", "Kund AB agent kontant"),
    staged_match,
    (matched("2026-06-17", 3500, link_basis=STAGED, **cash_sale(28)),),
    cash=True,
  ),
  Flow(
    "reversal hook: a payment marked by the dashboard, reversed, puts the invoice back to unpaid",
    invoice("2026-07-01", 29),
    then_reversed(lambda seed, p: mark_paid(seed, p.invoice, "2026-07-10")),
    (paid("2026-07-10", 3625),),
    unmoved=("storno",),
  ),
  Flow(
    "reversal hook: a kontantmetoden payment, reversed, puts the invoice back to unpaid",
    invoice("2026-07-02", 30),
    then_reversed(lambda seed, p: mark_paid(seed, p.invoice, "2026-07-11")),
    (paid("2026-07-11", 3750, **cash_sale(30)),),
    cash=True,
    unmoved=("storno",),
  ),
  Flow(
    "reversal hook: a bank match, reversed, puts the invoice back to unpaid",
    invoice_and_row("2026-07-03", 31, "2026-07-14", "Kund AB återförd"),
    then_reversed(match_invoice),
    (matched("2026-07-14", 3875),),
    unmoved=("storno",),
  ),
]


# ── the dump ─────────────────────────────────────────────────────────────────────────────────────────────────────────


def _voucher(alias: str) -> str:
  return f"{alias}.voucher_series || coalesce({alias}.voucher_number::text, '-') || ':' || {alias}.status"


# What the doors and the payment sync write beside the verifikat. The invoices are numbered in the order they were made,
# which the TS read off created_at: here every row of a test has one now().
REGISTER = {
  "invoices": f"""
    SELECT i.invoice_number, i.status, i.currency, trim_scale(i.total)::text AS total, trim_scale(i.paid_amount)::text AS paid_amount,
           trim_scale(i.remaining_amount)::text AS remaining_amount, i.paid_at::text AS paid_at, {_voucher("je")} AS voucher
      FROM invoices i
      LEFT JOIN journal_entries je ON je.id = i.journal_entry_id
     WHERE i.company_id = :c
     ORDER BY i.invoice_number COLLATE "C"
  """,
  "payments": f"""
    SELECT i.invoice_number, p.payment_date::text AS payment_date, trim_scale(p.amount)::text AS amount, p.currency,
           trim_scale(p.exchange_rate)::text AS exchange_rate, p.source, p.notes, p.link_basis,
           {_voucher("je")} AS voucher, t.description AS transaction
      FROM invoice_payments p
      JOIN invoices i ON i.id = p.invoice_id
      LEFT JOIN journal_entries je ON je.id = p.journal_entry_id
      LEFT JOIN transactions t ON t.id = p.transaction_id
     WHERE p.company_id = :c
     ORDER BY p.payment_date, i.invoice_number, p.amount
  """,
  "transactions": f"""
    SELECT t.date::text AS date, t.description, trim_scale(t.amount)::text AS amount, t.currency, t.category, t.is_business,
           t.link_basis, t.reconciliation_method, {_voucher("je")} AS voucher, i.invoice_number AS invoice
      FROM transactions t
      LEFT JOIN journal_entries je ON je.id = t.journal_entry_id
      LEFT JOIN invoices i ON i.id = t.invoice_id
     WHERE t.company_id = :c
     ORDER BY t.date, t.description, t.amount
  """,
}


def fixture() -> dict[str, Any]:
  return json.loads(FIXTURE.read_text(encoding="utf-8"))


@dataclass(frozen=True)
class FlowRun:
  # {dumps, register}, as the fixture holds them.
  recorded: dict[str, Any]
  # Per flow: its records, and the verifikat its door wrote as (id, source type).
  posted: list[tuple[Flow, Prepared, list[tuple[str, str]]]]


async def seed_all(session: AsyncSession, client: httpx.AsyncClient, user: User) -> Seed:
  """An aktiebolag under faktureringsmetoden, VAT-registered, with a Swedish and an EU customer."""
  company_id = await make_company(session, user)
  period_id = await insert_fiscal_period(session, user.id, company_id)
  owner = {"user_id": user.id, "company_id": company_id}
  await session.execute(
    text("""
      INSERT INTO company_settings
        (user_id, company_id, entity_type, accounting_method, vat_registered, vat_number, company_name, org_number,
         bankgiro, invoice_payment_accounts, address_line1, postal_code, city)
      VALUES (:user_id, :company_id, 'aktiebolag', 'accrual', true, 'SE556677889901', 'Konsultbolaget AB', '556677-8899',
              '5050-1055', CAST(:accounts AS jsonb), 'Testgatan 1', '111 22', 'Stockholm')
    """),
    {**owner, "accounts": json.dumps({"EUR": {"iban": "SE4550000000058398257466", "bic": "ESSESESS"}})},
  )
  # The day's Riksbanken rate, as the bank sync caches it, so the EUR drafts never call out.
  await session.execute(
    text("""
      INSERT INTO exchange_rates (currency, rate_date, rate, observation_date, source)
      VALUES ('EUR', '2026-03-10', 11.5, '2026-03-10', 'riksbanken') ON CONFLICT (currency, rate_date) DO NOTHING
    """)
  )
  domestic, eu = uuid4(), uuid4()
  address = {"address_line1": "Storgatan 1", "postal_code": "111 22", "city": "Stockholm"}
  swedish = {"name": "Kund AB", "customer_type": "swedish_business", "country": "SE", "org_number": "559900-1234", "vat_number": "SE559900123401"}
  german = {"name": "Kunde GmbH", "customer_type": "eu_business", "country": "DE", "vat_number": "DE123456789", "vat_number_validated": True}
  await insert_row(session, "customers", {"id": domestic, **owner, **address, **swedish})
  await insert_row(session, "customers", {"id": eu, **owner, **address, **german})
  return Seed(session, client, user.id, company_id, period_id, str(domestic), str(eu))


async def run_flows(seed: Seed) -> FlowRun:
  dumps: list[dict[str, Any]] = []
  posted: list[tuple[Flow, Prepared, list[tuple[str, str]]]] = []
  for flow in FLOWS:
    if flow.cash:
      await set_method(seed, "cash")
    prepared = await run_with_actor(USER, lambda flow=flow: flow.setup(seed))
    before = await source_types(seed)
    outcome = await run_with_actor(USER, lambda flow=flow, prepared=prepared: flow.run(seed, prepared))
    assert outcome.status == 200, f"{flow.name}: {outcome}"
    if flow.cash:
      await set_method(seed, "accrual")
    written = [(entry_id, source) for entry_id, source in (await source_types(seed)).items() if entry_id not in before]
    assert written, f"{flow.name}: the door wrote a verifikat"
    posted.append((flow, prepared, written))
    dumps.append({"flow": flow.name, "entries": await dump_entries(seed.session, seed.company_id, [entry_id for entry_id, _ in written])})
  register = {table: await rows(seed.session, sql, c=seed.company_id) for table, sql in REGISTER.items()}
  return FlowRun({"dumps": dumps, "register": register}, posted)


# ── the doors under a refusing database ──────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class DoorSet:
  """One door each, on records prepared beforehand (their registration verifikat drawn before the doors run): the dashboard
  mark-paid (generated and the person's own rows), the v1 mark-paid, the staged mark_invoice_paid, the kontantfaktura at
  issue, and two dashboard, two v1 and one staged bank match on free rows. Each posts one verifikat."""

  doors: list[Callable[[], Awaitable[Outcome]]]
  # The invoices the doors pay and the bank lines they match, to read their state after a refusal.
  invoices: list[str]
  bank_rows: list[str]

  async def run(self) -> list[Outcome]:
    return [await door() for door in self.doors]


async def prepare_doors(seed: Seed, n: int, day: str) -> DoorSet:
  # Distinct amounts per door and per set, so no door reads another's payment as its duplicate.
  def hours(k: int) -> int:
    return 40 + n * 12 + k

  full, own_rows, v1_paid, staged_paid = [await issued(seed, day, hours(k)) for k in range(4)]
  kontantfaktura = await draft(seed, day, hours(4))
  matches = [Prepared(await issued(seed, day, hours(k)), await bank_row(seed, day, f"Inbetalning {n}-{k}", hours(k) * 125)) for k in range(5, 10)]
  a, b, c, d, e = matches
  rows_300 = [line("1930", 300, 0), line("1510", 0, 300)]
  return DoorSet(
    [
      lambda: mark_paid(seed, full, day),
      lambda: mark_paid(seed, own_rows, day, lines=rows_300),
      lambda: v1_mark_paid(seed, v1_paid, day),
      lambda: approve(seed, "mark_invoice_paid", {"invoice_id": staged_paid, "payment_date": day}),
      lambda: issue(seed, kontantfaktura, "1930"),
      lambda: match_invoice(seed, a),
      lambda: match_invoice(seed, b),
      lambda: v1_match(seed, c),
      lambda: v1_match(seed, d),
      lambda: staged_match(seed, e),
    ],
    [full, own_rows, v1_paid, staged_paid, kontantfaktura, *(m.invoice for m in matches)],
    [m.bank_row for m in matches],
  )


async def prepare_session(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> AsyncSession:
  """The test's session with the refusing triggers (`refusing` switches them on), agent's stand-ins and the PDF stubs."""
  await session.execute(
    text("""
      CREATE FUNCTION pg_test_ip_refuse_insert() RETURNS trigger LANGUAGE plpgsql AS $$
      BEGIN
        IF coalesce(current_setting('pgtest.refuse_' || TG_TABLE_NAME, true), '') <> '' THEN
          RAISE EXCEPTION 'pg-test: % refused', TG_TABLE_NAME;
        END IF;
        RETURN NEW;
      END; $$
    """)
  )
  for table in EVENT_TABLES:
    await session.execute(text(f"CREATE TRIGGER pg_test_ip_refuse BEFORE INSERT ON {table} FOR EACH ROW EXECUTE FUNCTION pg_test_ip_refuse_insert()"))

  if payroll_parity._is_stub(commit_scope.run_in_operation_commit):
    monkeypatch.setattr(commit_scope, "run_in_operation_commit", payroll_parity.run_in_operation_commit)
    monkeypatch.setattr(commit_scope, "committing_operation_id", payroll_parity._committing.get)
  fake_if_stubbed(monkeypatch, agent, "commit_pending_operation", commit_pending_operation)

  async def render(**_: Any) -> SimpleNamespace:
    return SimpleNamespace(buffer=b"%PDF-1.4 pg-real")

  async def no_storage(*_: Any, **__: Any) -> None:
    raise RuntimeError("pg-real: no storage")

  monkeypatch.setattr(issue_and_book, "render_invoice_pdf_buffer", render)
  monkeypatch.setattr(issue_and_book, "upload_document", no_storage)
  return session


@pytest_asyncio.fixture
async def db(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> AsyncSession:
  return await prepare_session(session, monkeypatch)


@pytest.fixture
def seeded(db: AsyncSession, client: httpx.AsyncClient, user: User) -> Callable[[], Awaitable[Seed]]:
  """A freshly seeded company, the test user's active one."""
  return lambda: seed_all(db, client, user)


@pytest.fixture
def posting_events(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
  """vi.stubEnv('POSTING_EVENTS', mode)."""
  return lambda mode: monkeypatch.setattr(settings, "POSTING_EVENTS", mode)


class TestPostingParityInvoicePayments:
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

    # Every verifikat a moved door wrote has exactly one link; a storno made directly through the engine has none.
    counts = await link_counts(db, seed.company_id)
    written = {entry_id: 0 if source in flow.unmoved else 1 for flow, _, entries in shadow.posted for entry_id, source in entries}
    assert {entry_id: counts.get(entry_id) for entry_id in written} == written

    links = await event_links(db, seed.company_id)
    assert len({link["id"] for link in links if link["journal_entry_id"] in written}) == sum(len(flow.events) for flow in FLOWS)
    keys = {
      found["id"]: found["idempotency_key"]
      for found in await rows(db, "SELECT id::text AS id, idempotency_key FROM business_events WHERE company_id = :c", c=seed.company_id)
    }
    today = await scalar(db, "SELECT (now() AT TIME ZONE 'Europe/Stockholm')::date::text")
    operations: set[str] = set()
    for flow, prepared, entries in shadow.posted:
      # Every verifikat the door wrote belongs to one of its events, or to a storno made outside the doors.
      assert sorted(source for _, source in entries) == sorted([*(expected.entry for expected in flow.events), *flow.unmoved]), flow.name
      for expected in flow.events:
        label = f"{flow.name}: {expected.kind}"
        [wanted] = [entry_id for entry_id, source in entries if source == expected.entry]
        [owner] = {link["id"] for link in links if link["journal_entry_id"] == wanted}
        own = [link for link in links if link["id"] == owner]
        assert {link["journal_entry_id"] for link in own if link["entry_status"] in LIVE} == {wanted}, label
        assert {link["role"] for link in own} == {expected.role}, label
        event = own[0]
        party_id = None if expected.party is None else {"domestic": seed.domestic, "eu": seed.eu}[expected.party]
        fields = {
          "kind": expected.kind,
          "category": None,
          "occurred_on": today if expected.occurred_on == "today" else expected.occurred_on,
          "subject_type": expected.subject,
          "subject_id": prepared.invoice if expected.subject == "invoice" else prepared.row,
          "party_type": "customer" if party_id else None,
          "party_id": party_id,
          "currency": expected.currency,
          "amount": expected.amount,
          "amount_sek": expected.amount_sek,
          "tax_amounts": [] if expected.vat is None else [{"tax": "vat", "treatment": "standard_25", "amount_sek": expected.vat}],
          "jurisdiction": "SE",
          # The session and library doors run as the user, the v1 doors on the API key.
          "actor_type": "api_key" if "(v1)" in flow.name else "user",
        }
        assert {key: event[key] for key in fields} == fields, label
        assert keys[owner] is None, label
        evidence = event["evidence"]
        assert evidence.get("link_basis") == expected.link_basis, label
        assert evidence.get("direction") == expected.direction, label
        # References only: no customer name in the evidence.
        assert not re.search("Kund AB|Kunde GmbH", json.dumps(evidence, ensure_ascii=False)), label
        if expected.mapping_source:
          assert (event["mapping_version"] or "").startswith(f"{expected.mapping_source}@"), f"{label}: {event['mapping_version']}"
        else:
          assert event["mapping_version"] is None, label
        operation_id = event["pending_operation_id"]
        if "(staged)" in flow.name:
          # Inside an approval every event names its operation, the storno's included.
          assert operation_id is not None, label
          assert evidence.get("link_evidence") == {"pending_operation_id": operation_id}, label
          operations.add(operation_id)
        else:
          assert operation_id is None, label
          assert evidence.get("link_evidence") is None, label
    # The staged mark_invoice_paid, the three staged matches and the undo before one of them.
    assert len(operations) == 5

    # The payment sync ran on every reversed payment exactly as with the port off (the registers above are equal); here,
    # that it did run.
    reversed_flows = [(flow, prepared, entries) for flow, prepared, entries in shadow.posted if flow.unmoved]
    assert len(reversed_flows) == 3
    for flow, prepared, entries in reversed_flows:
      [found] = await rows(db, "SELECT status, paid_amount FROM invoices WHERE id = CAST(:i AS uuid)", i=prepared.invoice)
      assert found == {"status": "sent", "paid_amount": 0}, flow.name
      [payment] = [entry_id for entry_id, source in entries if source != "storno"]
      assert await scalar(db, "SELECT status FROM journal_entries WHERE id = CAST(:i AS uuid)", i=payment) == "reversed", flow.name

  async def test_shadow_posts_through_a_failed_event_or_link_write_and_strict_stops_every_door_before_a_voucher_number_is_drawn(
    self, seeded: Callable[[], Awaitable[Seed]], posting_events: Callable[[str], None]
  ) -> None:
    seed = await seeded()
    await run_with_actor(USER, lambda: self._failed_event_and_link_writes(seed, posting_events))

  async def _failed_event_and_link_writes(self, seed: Seed, posting_events: Callable[[str], None]) -> None:
    db = seed.session
    days = {"business_events": ("2026-08-03", "2026-08-17"), "business_event_entries": ("2026-08-10", "2026-08-24")}

    async def drawn_numbers() -> int:
      return await last_voucher_number(db, seed.company_id)

    async def written_since(before: dict[str, str]) -> list[str]:
      return [entry_id for entry_id in await source_types(seed) if entry_id not in before]

    for i, table in enumerate(EVENT_TABLES):
      # Shadow: every door posts, without the event (or its link).
      posting_events("shadow")
      doors = await prepare_doors(seed, 2 * i + 1, days[table][0])
      before, drawn = await source_types(seed), await drawn_numbers()
      async with refusing(db, table):
        outcomes = await doors.run()
      assert [outcome.status for outcome in outcomes] == [200] * 10, (table, outcomes)
      counts = await link_counts(db, seed.company_id)
      assert [counts[entry_id] for entry_id in await written_since(before)] == [0] * 10, table
      assert await drawn_numbers() == drawn + 10, table

      # Strict: each door stops before a voucher number is drawn.
      strict_doors = await prepare_doors(seed, 2 * i + 2, days[table][1])
      before, drawn = await source_types(seed), await drawn_numbers()
      posting_events("strict")
      async with refusing(db, table):
        for door, outcome in enumerate(await strict_doors.run()):
          assert outcome.status >= 400, (table, door, outcome)
      assert await drawn_numbers() == drawn, table
      # Nothing reached the books: no posted verifikat, no invoice paid, every bank line as it was.
      posted = await rows(db, "SELECT id FROM journal_entries WHERE id = ANY(CAST(:ids AS uuid[])) AND status <> 'cancelled'", ids=await written_since(before))
      assert posted == [], table
      invoices = await rows(db, "SELECT status, paid_amount FROM invoices WHERE id = ANY(CAST(:ids AS uuid[]))", ids=strict_doors.invoices)
      assert len(invoices) == 10
      assert all(found["paid_amount"] == 0 and found["status"] != "paid" for found in invoices), (table, invoices)
      for row_id in strict_doors.bank_rows:
        found = await transaction_row(seed, row_id)
        assert (found["journal_entry_id"], found["invoice_id"]) == (None, None), table

    # With nothing refused, strict books every door with its event, the next numbers in each series: none of the refusals
    # above left a gap.
    posting_events("shadow")
    doors = await prepare_doors(seed, 5, "2026-09-07")
    before, drawn = await source_types(seed), await drawn_numbers()
    posting_events("strict")
    outcomes = await doors.run()
    assert [outcome.status for outcome in outcomes] == [200] * 10, outcomes
    assert await drawn_numbers() == drawn + 10
    counts = await link_counts(db, seed.company_id)
    assert [counts[entry_id] for entry_id in await written_since(before)] == [1] * 10
    series = await rows(db, "SELECT DISTINCT voucher_series FROM journal_entries WHERE company_id = :c AND voucher_number IS NOT NULL", c=seed.company_id)
    assert series
    for found in series:
      assert await detect_voucher_gaps(db, seed.company_id, seed.fiscal_period_id, found["voucher_series"]) == [], found
