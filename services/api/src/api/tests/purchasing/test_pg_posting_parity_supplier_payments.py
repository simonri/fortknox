"""Port of tests/pg/posting-parity-supplier-payments.pg.test.ts: the posting port, step 2e. Booking output does not change
when the supplier payments, the supplier bank matches, the single bank-line booking, the uncategorize stornos and the
inbox book-direct move onto the port.

Each producer is driven through its real door on a freshly seeded company: the dashboard mark-paid route (the 2440
clearing, the person's own rows, a kontantmetoden payment), the v1 mark-paid (an EUR payment with a kursdifferens, and one
whose invoice flip fails, so its payment is cancelled), the dashboard bank match route (a fee on top), the debit of a
signed payment order (book_supplier_bank_match with a rule basis, as order_auto_settle calls it), the v1 bank match (a row
categorized first, whose verifikat is reversed, and a kontantmetoden match), the dashboard book route (a withdrawal, a
foreign deposit, and one whose bank line refuses the link, so the verifikat is reversed), both uncategorize doors, and the
inbox book-direct (a receipt with and without its bank row, and one whose item refuses the claim). Every verifikat a door
writes is dumped normalised together with the supplier invoices, payment rows, bank lines, inbox items and underlag, and
compared with the committed fixture (tests/fixtures/posting-parity-supplier-payments.fixture.json), taken before these
producers went through the port. A flow's setup is not part of its dump. With POSTING_EVENTS=shadow the dump is the same
and every verifikat a door wrote has exactly one event. A failed event or link write still posts under shadow; under
strict each door stops before a voucher number is drawn, and no gap is left.

Doors another module has not ported yet (`Flow.needs`: invoicing's settle-supplier-payment, agent's inbox-book-direct) are
left out while they are stubs: the flow's setup runs, the voucher numbers its door drew in the fixture are skipped, and the
fixture's rows for its records are not compared. Each comes in by itself once its owner lands.

The TS's PostgREST shim and its grammar assertion have no counterpart: the session doors run over HTTP as the signed-in
owner, on the test's session. The v1 routes are public_api's, not ported: `v1_*` below call the function each route is
thin over, as an API key. Amounts are dumped through trim_scale. The refusing triggers stand from the start and are
switched on by a session setting, where the TS created and dropped them.
"""

import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
import structlog
from api.accounts import account_backfill
from api.accounts.account_backfill import backfill_standard_bas_accounts
from api.agent import service as agent
from api.bookkeeping import posting_port
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.bank_line_business_events import bank_line_storno_business_event
from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.journal_rpc import detect_voucher_gaps
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.rows import pg_row
from api.common.dates import today_iso_stockholm
from api.invoices import settle_supplier_payment
from api.invoices.book_supplier_bank_match import book_supplier_bank_match
from api.models.user import User
from api.settings import settings
from api.supplier_invoices.create import create_supplier_invoice
from api.tests.bookkeeping.test_pg_posting_parity_accruals import event_links, last_voucher_number, link_counts, rows
from api.tests.fixtures.payroll import insert_row
from api.tests.fixtures.pg import insert_fiscal_period, scalar
from api.tests.purchasing.inbox_harness import make_ctx, make_request, route
from api.tests.salary.test_pg_posting_parity_payroll import _is_stub
from api.tests.tenancy.conftest import make_company
from api.transactions.categorize_core import categorize_transaction
from api.transactions.payments.order_auto_settle import PAYMENT_ORDER_MATCH_METHOD
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent.parent / "fixtures" / "posting-parity-supplier-payments.fixture.json"
USER = CommitActor(type="user")
LIVE = ("draft", "posted", "reversed")
MARK_PAID = (settle_supplier_payment.plan_supplier_settlement, settle_supplier_payment.book_supplier_settlement)
BOOK_DIRECT = (agent.book_inbox_item_directly,)
# api.invoices.book_supplier_bank_match hands create_supplier_bank_match_entry no `posting`, so the event of a bank match
# names neither the debt settled nor the door's link basis. invoicing.api.22 passes it (FOLLOWUPS): turn this off then, and
# the flows' events below hold as Accounted recorded them.
BANK_MATCH_HANDS_NO_POSTING = True
log = structlog.get_logger()

type EventTable = Literal["business_events", "business_event_entries"]
EVENT_TABLES: tuple[EventTable, ...] = ("business_events", "business_event_entries")


def ported(needs: tuple[Callable[..., Any], ...]) -> bool:
  return not any(_is_stub(fn) for fn in needs)


@dataclass(frozen=True)
class Seed:
  """An aktiebolag under faktureringsmetoden, VAT-registered, with a Swedish and an EU supplier; the test user owns it."""

  session: AsyncSession
  client: httpx.AsyncClient
  user_id: UUID
  company_id: UUID
  fiscal_period_id: UUID
  domestic: str
  eu: str

  @property
  def ctx(self) -> OperationContext:
    return OperationContext(self.session, self.company_id, self.user_id, log)

  @property
  def api_key(self) -> CommitActor:
    return CommitActor(type="api_key", label="Bokföringsnyckel", user_id=self.user_id)


@dataclass(frozen=True)
class Prepared:
  """What a flow's setup made: the records its door acts on."""

  invoices: tuple[str, ...] = ()
  transactions: tuple[str, ...] = ()
  inbox_items: tuple[str, ...] = ()
  documents: tuple[str, ...] = ()


@dataclass(frozen=True)
class Outcome:
  """What a door answered: an HTTP status, or a library door's ok / refused as 200 / 409 (500 when it raised)."""

  status: int
  detail: Any


@dataclass(frozen=True)
class ExpectedEvent:
  """One business event shadow mode records for a flow, and the source type of the one verifikat it is linked to.
  `occurred_on`: 'today' for a storno, dated the day it is made. `vat` is the moms the payment books, in SEK, at 25 %."""

  kind: str
  occurred_on: str
  entry: Literal["supplier_invoice_paid", "supplier_invoice_cash_payment", "bank_transaction", "inbox_item", "storno"]
  subject: Literal["supplier_invoice", "transaction", "inbox_item"]
  role: Literal["produced", "reversal"] = "produced"
  party: Literal["domestic", "eu"] | None = None
  currency: str | None = None
  amount: int | None = None
  amount_sek: Decimal | int | None = None
  vat: int | None = None
  # The flow's one document and one inbox item stand in the evidence.
  underlag: bool = False
  link_basis: str | None = "user_created"
  link_evidence: dict[str, Any] | None = None
  direction: Literal["in", "out"] | None = None
  mapping_source: str | None = None


@dataclass(frozen=True)
class Flow:
  """One scripted booking through a real door. `refuse`: the column whose write the database refuses on the flow's own
  record while the door runs. `cash`: the company is on kontantmetoden during the flow."""

  name: str
  setup: Callable[[Seed], Awaitable[Prepared]]
  run: Callable[[Seed, Prepared], Awaitable[Outcome]]
  events: tuple[ExpectedEvent, ...]
  needs: tuple[Callable[..., Any], ...] = ()
  refuse: Callable[[Prepared], str] | None = None
  cash: bool = False
  answers: Callable[[Outcome], bool] = field(default=lambda outcome: outcome.status == 200)


def paid(occurred_on: str, **changes: Any) -> ExpectedEvent:
  """1 500 on a domestic invoice."""
  event = ExpectedEvent(
    "purchase.paid",
    occurred_on,
    "supplier_invoice_paid",
    "supplier_invoice",
    party="domestic",
    currency="SEK",
    amount=1500,
    amount_sek=1500,
    mapping_source="se.supplier-payment-lines",
  )
  return replace(event, **changes)


def categorized(occurred_on: str, amount: int, direction: Literal["in", "out"] = "out", **changes: Any) -> ExpectedEvent:
  """A bank line booked on the person's own rows."""
  event = ExpectedEvent(
    "bank.categorized", occurred_on, "bank_transaction", "transaction", currency="SEK", amount=amount, amount_sek=amount, direction=direction
  )
  return replace(event, **changes)


def storno(subject: Literal["transaction", "inbox_item"], link_basis: str) -> ExpectedEvent:
  return ExpectedEvent("ledger.storno", "today", "storno", subject, "reversal", link_basis=link_basis)


# ── the records ──────────────────────────────────────────────────────────────────────────────────────────────────────


def line(account: str, debit: float, credit: float, **extra: Any) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit, **extra}


RECEIPT_LINES = [line("6540", 79.2, 0), line("2641", 19.8, 0), line("1930", 0, 99)]


def own_rows(amount: int) -> list[dict[str, Any]]:
  return [line("6110", amount, 0), line("1930", 0, amount)]


async def register(seed: Seed, number: str, invoice_date: str) -> str:
  """A domestic invoice at 25 %: 1 000 on förbrukningsinventarier and 200 on kontorsmaterial."""
  items = [
    {"description": "Skärmar", "amount": 1000, "account_number": "5410", "vat_rate": 0.25},
    {"description": "Pärmar", "amount": 200, "account_number": "6110", "vat_rate": 0.25},
  ]
  return await register_body(
    seed,
    {"supplier_id": seed.domestic, "supplier_invoice_number": number, "invoice_date": invoice_date, "due_date": "2026-12-31", "items": items},
  )


async def register_body(seed: Seed, body: dict[str, Any]) -> str:
  result = await create_supplier_invoice(seed.session, seed.company_id, seed.user_id, log, body)
  assert result.ok, result
  assert result.invoice is not None
  return str(result.invoice["id"])


async def set_method(seed: Seed, method: Literal["accrual", "cash"]) -> None:
  await seed.session.execute(text("UPDATE company_settings SET accounting_method = :m WHERE company_id = :c"), {"m": method, "c": seed.company_id})


async def bank_row(seed: Seed, day: str, description: str, amount: int, **columns: Any) -> str:
  """A bank line as the feed leaves it: uncategorized, not linked."""
  row_id = uuid4()
  owner = {"id": row_id, "company_id": seed.company_id, "user_id": seed.user_id, "category": "uncategorized", "currency": "SEK"}
  await insert_row(seed.session, "transactions", {**owner, "date": date.fromisoformat(day), "description": description, "amount": amount, **columns})
  return str(row_id)


async def receipt(seed: Seed, file_name: str) -> Prepared:
  """An underlag in the archive, and the inbox item holding it, as the upload leaves them."""
  document_id, item_id = uuid4(), uuid4()
  owner = {"company_id": seed.company_id, "user_id": seed.user_id}
  await insert_row(
    seed.session,
    "document_attachments",
    {
      "id": document_id,
      **owner,
      "storage_path": f"documents/{seed.company_id}/{file_name}",
      "file_name": file_name,
      "sha256_hash": f"sha-{file_name}",
      "mime_type": "application/pdf",
    },
  )
  await seed.session.execute(
    text("INSERT INTO invoice_inbox_items (id, company_id, user_id, document_id, extracted_data) VALUES (:id, :c, :u, :d, CAST(:x AS jsonb))"),
    {
      "id": item_id,
      "c": seed.company_id,
      "u": seed.user_id,
      "d": document_id,
      "x": json.dumps({"documentKind": "receipt", "totals": {"total": 99}, "invoice": {"currency": "SEK"}}),
    },
  )
  return Prepared(documents=(str(document_id),), inbox_items=(str(item_id),))


async def categorize(seed: Seed, transaction_id: str) -> None:
  outcome = await categorize_transaction(
    seed.session,
    seed.user_id,
    seed.company_id,
    transaction_id,
    {"is_business": True, "category": "expense_office"},
    on_booked="refuse",
    invoice_match_intercept=False,
  )
  assert outcome["ok"], outcome


async def invoice_for_match(seed: Seed, invoice_id: str) -> dict[str, Any]:
  """The invoice as the doors read it, supplier and items embedded."""
  [found] = await rows(
    seed.session,
    """
    SELECT si.*, row_to_json(s) AS supplier,
           COALESCE((SELECT json_agg(i ORDER BY i.sort_order, i.created_at, i.id)
                        FROM supplier_invoice_items i WHERE i.supplier_invoice_id = si.id), '[]') AS items
      FROM supplier_invoices si JOIN suppliers s ON s.id = si.supplier_id
     WHERE si.id = CAST(:id AS uuid) AND si.company_id = :c
    """,
    id=invoice_id,
    c=seed.company_id,
  )
  return pg_row(found)


async def transaction_row(seed: Seed, transaction_id: str) -> dict[str, Any]:
  [found] = await rows(seed.session, "SELECT * FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = :c", id=transaction_id, c=seed.company_id)
  return found


# ── the doors ────────────────────────────────────────────────────────────────────────────────────────────────────────


async def post(seed: Seed, path: str, body: dict[str, Any]) -> Outcome:
  response = await seed.client.post(path, json=body)
  return Outcome(response.status_code, response.text)


async def mark_paid(seed: Seed, invoice_id: str, body: dict[str, Any]) -> Outcome:
  return await post(seed, f"/supplier-invoices/{invoice_id}/mark-paid", body)


async def match(seed: Seed, transaction_id: str, invoice_id: str) -> Outcome:
  return await post(seed, f"/transactions/{transaction_id}/match-supplier-invoice", {"supplier_invoice_id": invoice_id})


async def book(seed: Seed, transaction_id: str, day: str, description: str, lines: list[dict[str, Any]]) -> Outcome:
  body = {"fiscal_period_id": str(seed.fiscal_period_id), "entry_date": day, "description": description, "lines": lines}
  return await post(seed, f"/transactions/{transaction_id}/book", body)


async def uncategorize(seed: Seed, transaction_id: str) -> Outcome:
  return await post(seed, f"/transactions/{transaction_id}/uncategorize", {})


async def v1_mark_paid(seed: Seed, invoice_id: str, body: dict[str, Any]) -> Outcome:
  """v1 supplier-invoices/{id}/mark-paid: plan and book the settlement, as the API key."""

  async def door() -> Outcome:
    input_ = settle_supplier_payment.supplier_settlement_input(body)
    planned = await settle_supplier_payment.plan_supplier_settlement(seed.ctx, await invoice_for_match(seed, invoice_id), input_)
    if not planned.ok:
      return Outcome(409, planned.code)
    actor = {"user_id": str(seed.user_id), "actor_type": "api_key", "actor_label": seed.api_key.label}
    settled = await settle_supplier_payment.book_supplier_settlement(seed.ctx, planned.data, actor)
    return Outcome(200 if settled.ok else 409, settled.code)

  return await run_with_actor(seed.api_key, door)


async def bank_match(seed: Seed, transaction_id: str, invoice_id: str, **args: Any) -> Outcome:
  """bookSupplierBankMatch, which the dashboard and v1 doors and the payment order's debit all go through."""
  booked = await book_supplier_bank_match(
    seed.session,
    {
      "transaction": await transaction_row(seed, transaction_id),
      "invoice": await invoice_for_match(seed, invoice_id),
      "userId": seed.user_id,
      "companyId": seed.company_id,
      "log": log,
      **args,
    },
  )
  return Outcome(200 if booked["ok"] else 409, booked)


async def v1_match(seed: Seed, transaction_id: str, invoice_id: str, *, storno_existing: bool = False) -> Outcome:
  """v1 transactions/{id}/match-supplier-invoice: the bank match the caller named, as the API key."""
  return await run_with_actor(
    seed.api_key,
    lambda: bank_match(
      seed,
      transaction_id,
      invoice_id,
      match={"action": "matched", "method": "manual_confirm", "confidence": 1},
      linkBasis={"basis": "user_confirmed"},
      stornoExisting=storno_existing,
    ),
  )


async def v1_uncategorize(seed: Seed, transaction_id: str) -> Outcome:
  """v1 transactions/{id}/uncategorize: the storno through the posting port, then the row reset, as the API key."""

  async def door() -> Outcome:
    entry_id = (await transaction_row(seed, transaction_id))["journal_entry_id"]
    assert entry_id is not None
    try:
      await posting_port.reverse_journal_entry(
        seed.session,
        seed.company_id,
        seed.user_id,
        entry_id=str(entry_id),
        event=lambda: bank_line_storno_business_event(transaction_id, today_iso_stockholm(), link_basis_columns("user_created")),
      )
    except Exception as err:
      return Outcome(500, repr(err))
    await seed.session.execute(
      text("UPDATE transactions SET is_business = NULL, category = NULL, journal_entry_id = NULL WHERE id = CAST(:id AS uuid)"), {"id": transaction_id}
    )
    return Outcome(200, None)

  return await run_with_actor(seed.api_key, door)


async def book_direct(seed: Seed, item_id: str, day: str, description: str, lines: list[dict[str, Any]], **extra: Any) -> Outcome:
  """The Inkorg's own route handler, as the user."""
  body = {"fiscal_period_id": str(seed.fiscal_period_id), "entry_date": day, "description": description, "lines": lines, **extra}
  ctx, _, _ = make_ctx(seed.session, seed.company_id, seed.user_id)
  request = make_request("POST", f"/items/{item_id}/book-direct", body, query={"_id": item_id})
  response = await run_with_actor(USER, lambda: route("POST", "/items/:id/book-direct")(request, ctx))
  return Outcome(response.status_code, bytes(response.body).decode())


def refused(outcome: Outcome) -> bool:
  return outcome.status >= 400


# ── the flows ────────────────────────────────────────────────────────────────────────────────────────────────────────


def invoice(number: str, day: str) -> Callable[[Seed], Awaitable[Prepared]]:
  async def setup(seed: Seed) -> Prepared:
    return Prepared(invoices=(await register(seed, number, day),))

  return setup


def row(day: str, description: str, amount: int, **columns: Any) -> Callable[[Seed], Awaitable[Prepared]]:
  async def setup(seed: Seed) -> Prepared:
    return Prepared(transactions=(await bank_row(seed, day, description, amount, **columns),))

  return setup


def invoice_and_row(number: str, invoice_date: str, day: str, description: str, amount: int = -1500) -> Callable[[Seed], Awaitable[Prepared]]:
  async def setup(seed: Seed) -> Prepared:
    return Prepared(invoices=(await register(seed, number, invoice_date),), transactions=(await bank_row(seed, day, description, amount),))

  return setup


def receipt_item(file_name: str) -> Callable[[Seed], Awaitable[Prepared]]:
  return lambda seed: receipt(seed, file_name)


async def _eu_invoice(seed: Seed) -> Prepared:
  body = {
    "supplier_id": seed.eu,
    "supplier_invoice_number": "EU-2004",
    "invoice_date": "2026-03-10",
    "due_date": "2026-04-09",
    "currency": "EUR",
    "exchange_rate": 11.5,
    "items": [
      {"description": "Hosting", "amount": 150, "account_number": "6540", "vat_rate": 0, "reverse_charge_rate": 0.25},
      {"description": "Support", "amount": 50, "account_number": "6550", "vat_rate": 0},
    ],
  }
  return Prepared(invoices=(await register_body(seed, body),))


async def _categorized_first(seed: Seed) -> Prepared:
  prepared = await invoice_and_row("F-2008", "2026-04-03", "2026-06-22", "Kontorsbolaget F-2008")(seed)
  await categorize(seed, prepared.transactions[0])
  return prepared


async def _booked_row(seed: Seed) -> Prepared:
  prepared = await row("2026-05-11", "Felbokad rad", -300)(seed)
  booked = await book(seed, prepared.transactions[0], "2026-05-11", "Felbokad rad", own_rows(300))
  assert booked.status == 200, booked
  return prepared


async def _categorized_row(seed: Seed) -> Prepared:
  prepared = await row("2026-05-12", "Kontorsvaror", -500)(seed)
  await categorize(seed, prepared.transactions[0])
  return prepared


async def _receipt_and_row(seed: Seed) -> Prepared:
  return replace(await receipt(seed, "kvitto-2016.pdf"), transactions=(await bank_row(seed, "2026-05-15", "SPOTIFY", -99),))


PARTIAL_ROWS = [line("2440", 600, 0, line_description="Delbetalning"), line("1930", 0, 600)]
LICENCE_ROWS = [line("5420", 1000, 0), line("2641", 250, 0), line("1930", 0, 1250)]
ORDER_RULE = {"rule_id": f"{PAYMENT_ORDER_MATCH_METHOD}:end_to_end_id", "score": 1}
CASH_VAT = {"vat": 300, "entry": "supplier_invoice_cash_payment"}

FLOWS = [
  Flow(
    "mark-paid (dashboard): a registered invoice paid in full from the default account",
    invoice("F-2001", "2026-03-02"),
    lambda seed, p: mark_paid(seed, p.invoices[0], {"payment_date": "2026-03-20"}),
    (paid("2026-03-20"),),
    needs=MARK_PAID,
  ),
  Flow(
    "mark-paid (dashboard): a partial payment on the person's own rows",
    invoice("F-2002", "2026-03-03"),
    lambda seed, p: mark_paid(seed, p.invoices[0], {"payment_date": "2026-03-21", "amount": 600, "lines": PARTIAL_ROWS}),
    # The person's own rows: no rule made them, and no payment account was named.
    (paid("2026-03-21", amount=600, amount_sek=None, mapping_source=None),),
    needs=MARK_PAID,
  ),
  Flow(
    "mark-paid (dashboard): kontantmetoden books a never-registered invoice with its moms at payment",
    invoice("F-2003", "2026-03-04"),
    lambda seed, p: mark_paid(seed, p.invoices[0], {"payment_date": "2026-03-22"}),
    (paid("2026-03-22", **CASH_VAT),),
    needs=MARK_PAID,
    cash=True,
  ),
  Flow(
    "mark-paid (v1): an EUR invoice cleared at the booked rate, the kursdifferens from amount_sek",
    _eu_invoice,
    lambda seed, p: v1_mark_paid(seed, p.invoices[0], {"payment_date": "2026-04-02", "amount_sek": 2311.4}),
    (paid("2026-04-02", party="eu", currency="EUR", amount=200, amount_sek=Decimal("2311.4"), link_basis="client_asserted"),),
    needs=MARK_PAID,
  ),
  Flow(
    "mark-paid (v1): the invoice flip fails, so the payment is cancelled",
    invoice("F-2005", "2026-03-12"),
    lambda seed, p: v1_mark_paid(seed, p.invoices[0], {"payment_date": "2026-04-03"}),
    (paid("2026-04-03", link_basis="client_asserted"),),
    needs=MARK_PAID,
    refuse=lambda p: p.invoices[0],
    answers=lambda outcome: outcome.detail == "SI_PAID_FAILED",
  ),
  Flow(
    "bank match (dashboard): a SEK row paying more than owed, the excess on 6570",
    invoice_and_row("F-2006", "2026-04-01", "2026-04-15", "Kontorsbolaget F-2006", -1525),
    lambda seed, p: match(seed, p.transactions[0], p.invoices[0]),
    (paid("2026-04-15", amount_sek=1525, direction="out", link_basis="user_confirmed"),),
  ),
  Flow(
    "bank match (payment order debit): a signed payment settled from its debit on a rule",
    invoice_and_row("F-2007", "2026-04-02", "2026-04-16", "Betalning F-2007"),
    lambda seed, p: bank_match(
      seed,
      p.transactions[0],
      p.invoices[0],
      match={"action": "auto_matched", "method": PAYMENT_ORDER_MATCH_METHOD, "confidence": 1},
      linkBasis={"basis": "rule_ocr_reference", "evidence": ORDER_RULE},
    ),
    (paid("2026-04-16", direction="out", link_basis="rule_ocr_reference", link_evidence=ORDER_RULE),),
  ),
  Flow(
    "bank match (v1): a row categorized first has that verifikat reversed, then the payment is booked",
    _categorized_first,
    # The row is booked by its own categorization: the match reverses it only when asked (accounted#58).
    lambda seed, p: v1_match(seed, p.transactions[0], p.invoices[0], storno_existing=True),
    # The caller chose this storno: user_created, which an API key records as client_asserted.
    (storno("transaction", "client_asserted"), paid("2026-06-22", direction="out", link_basis="client_asserted")),
  ),
  Flow(
    "bank match (v1): kontantmetoden settles a never-registered invoice from the row",
    invoice_and_row("F-2009", "2026-04-04", "2026-04-21", "Kontorsbolaget F-2009"),
    lambda seed, p: v1_match(seed, p.transactions[0], p.invoices[0]),
    (paid("2026-04-21", direction="out", link_basis="client_asserted", **CASH_VAT),),
    cash=True,
  ),
  Flow(
    "book (dashboard): a withdrawal booked on the person's own rows",
    row("2026-05-04", "Programvarulicens", -1250),
    lambda seed, p: book(seed, p.transactions[0], "2026-05-04", "Programvarulicens", LICENCE_ROWS),
    (categorized("2026-05-04", 1250),),
  ),
  Flow(
    "book (dashboard): a foreign deposit booked on the person's own rows",
    row("2026-05-06", "Consulting GmbH", 100, currency="EUR", amount_sek=Decimal("1150.25"), exchange_rate=Decimal("11.5025")),
    lambda seed, p: book(seed, p.transactions[0], "2026-05-06", "Konsultuppdrag EU", [line("1930", 1150.25, 0), line("3308", 0, 1150.25)]),
    (categorized("2026-05-06", 100, "in", currency="EUR", amount_sek=Decimal("1150.25")),),
  ),
  Flow(
    "book (dashboard): the bank line refuses the link, so the verifikat is reversed",
    row("2026-05-08", "Kontorsmaterial", -400),
    lambda seed, p: book(seed, p.transactions[0], "2026-05-08", "Kontorsmaterial", own_rows(400)),
    (categorized("2026-05-08", 400), storno("transaction", "system_derived")),
    refuse=lambda p: p.transactions[0],
    answers=refused,
  ),
  Flow(
    "uncategorize (dashboard): a booked row's verifikat is reversed",
    _booked_row,
    lambda seed, p: uncategorize(seed, p.transactions[0]),
    (storno("transaction", "user_created"),),
  ),
  Flow(
    "uncategorize (v1): a categorized row's verifikat is reversed",
    _categorized_row,
    lambda seed, p: v1_uncategorize(seed, p.transactions[0]),
    (storno("transaction", "client_asserted"),),
  ),
  Flow(
    "book-direct (inbox): a receipt without a bank row books the inbox item",
    receipt_item("kvitto-2015.pdf"),
    lambda seed, p: book_direct(seed, p.inbox_items[0], "2026-05-14", "Kvitto lunchmöte", RECEIPT_LINES, notes="Deltagare: Anna, Per. Syfte: kundmöte"),
    (ExpectedEvent("purchase.document_booked", "2026-05-14", "inbox_item", "inbox_item", underlag=True),),
    needs=BOOK_DIRECT,
  ),
  Flow(
    "book-direct (inbox): a receipt booked against the bank row the person picked",
    _receipt_and_row,
    lambda seed, p: book_direct(seed, p.inbox_items[0], "2026-05-15", "Kvitto från Spotify", RECEIPT_LINES, transaction_id=p.transactions[0]),
    (categorized("2026-05-15", 99, underlag=True),),
    needs=BOOK_DIRECT,
  ),
  Flow(
    "book-direct (inbox): the item refuses the claim, so the verifikat is reversed",
    receipt_item("kvitto-2017.pdf"),
    lambda seed, p: book_direct(seed, p.inbox_items[0], "2026-05-18", "Kvitto taxi", RECEIPT_LINES),
    (
      ExpectedEvent("purchase.document_booked", "2026-05-18", "inbox_item", "inbox_item", underlag=True),
      storno("inbox_item", "system_derived"),
    ),
    needs=BOOK_DIRECT,
    refuse=lambda p: p.inbox_items[0],
    answers=refused,
  ),
]
PORTED = [flow for flow in FLOWS if ported(flow.needs)]


# ── the dump ─────────────────────────────────────────────────────────────────────────────────────────────────────────


async def dump_entries(session: AsyncSession, company_id: UUID, entry_ids: list[str]) -> list[dict[str, Any]]:
  """The verifikat a flow's door wrote, in series and number order, normalised: no ids, no timestamps. A storno lists its
  original's lines in the order reverse_entry reads them back, so lines are compared in account, amount, text and dimension
  order."""
  return await rows(
    session,
    """
    SELECT je.voucher_series, je.voucher_number, je.entry_date::text AS entry_date, je.description, je.source_type, je.status, je.notes,
           coalesce((
             SELECT jsonb_agg(jsonb_build_object(
                      'account_number', l.account_number,
                      'debit_amount', trim_scale(l.debit_amount)::text,
                      'credit_amount', trim_scale(l.credit_amount)::text,
                      'currency', l.currency,
                      'amount_in_currency', trim_scale(l.amount_in_currency)::text,
                      'exchange_rate', trim_scale(l.exchange_rate)::text,
                      'line_description', l.line_description,
                      'tax_code', l.tax_code,
                      'dimensions', l.dimensions)
                    ORDER BY l.account_number, l.debit_amount, l.credit_amount, l.line_description, l.dimensions::text)
               FROM journal_entry_lines l
              WHERE l.journal_entry_id = je.id
           ), '[]'::jsonb) AS lines
      FROM journal_entries je
     WHERE je.company_id = :c AND je.id = ANY(CAST(:ids AS uuid[]))
     ORDER BY je.voucher_series, je.voucher_number NULLS LAST, je.entry_date, je.created_at
    """,
    c=company_id,
    ids=entry_ids,
  )


def _voucher(alias: str) -> str:
  return f"{alias}.voucher_series || coalesce({alias}.voucher_number::text, '-') || ':' || {alias}.status"


REGISTER = {
  "invoices": f"""
    SELECT si.supplier_invoice_number, si.status, si.currency, trim_scale(si.paid_amount)::text AS paid_amount,
           trim_scale(si.remaining_amount)::text AS remaining_amount, si.paid_at::text AS paid_at,
           {_voucher("pje")} AS payment_voucher, t.description AS transaction
      FROM supplier_invoices si
      LEFT JOIN journal_entries pje ON pje.id = si.payment_journal_entry_id
      LEFT JOIN transactions t ON t.id = si.transaction_id
     WHERE si.company_id = :c
     ORDER BY si.arrival_number
  """,
  "payments": f"""
    SELECT si.supplier_invoice_number, p.payment_date::text AS payment_date, trim_scale(p.amount)::text AS amount, p.currency,
           trim_scale(p.exchange_rate_difference)::text AS exchange_rate_difference, p.notes, p.link_basis, p.link_evidence,
           {_voucher("je")} AS voucher, t.description AS transaction
      FROM supplier_invoice_payments p
      JOIN supplier_invoices si ON si.id = p.supplier_invoice_id
      LEFT JOIN journal_entries je ON je.id = p.journal_entry_id
      LEFT JOIN transactions t ON t.id = p.transaction_id
     WHERE p.company_id = :c
     ORDER BY si.supplier_invoice_number COLLATE "C", p.payment_date
  """,
  "transactions": f"""
    SELECT t.date::text AS date, t.description, trim_scale(t.amount)::text AS amount, t.currency, t.category, t.is_business,
           t.link_basis, {_voucher("je")} AS voucher, si.supplier_invoice_number AS supplier_invoice
      FROM transactions t
      LEFT JOIN journal_entries je ON je.id = t.journal_entry_id
      LEFT JOIN supplier_invoices si ON si.id = t.supplier_invoice_id
     WHERE t.company_id = :c
     ORDER BY t.date, t.description, t.amount
  """,
  "inbox": f"""
    SELECT d.file_name, {_voucher("je")} AS voucher, t.description AS matched_transaction
      FROM invoice_inbox_items i
      LEFT JOIN document_attachments d ON d.id = i.document_id
      LEFT JOIN journal_entries je ON je.id = i.created_journal_entry_id
      LEFT JOIN transactions t ON t.id = i.matched_transaction_id
     WHERE i.company_id = :c
     ORDER BY d.file_name
  """,
  "documents": f"""
    SELECT d.file_name, {_voucher("je")} AS voucher, d.link_basis
      FROM document_attachments d
      LEFT JOIN journal_entries je ON je.id = d.journal_entry_id
     WHERE d.company_id = :c
     ORDER BY d.file_name
  """,
}
# What names a row of the register: the records of a flow left out are not compared.
KEYS = {"invoices": "supplier_invoice_number", "payments": "supplier_invoice_number", "transactions": "description", "inbox": "file_name"}
LEFT_OUT_RECORDS = {
  *(() if ported(MARK_PAID) else ("F-2001", "F-2002", "F-2003", "EU-2004", "F-2005")),
  *(() if ported(BOOK_DIRECT) else ("kvitto-2015.pdf", "kvitto-2016.pdf", "kvitto-2017.pdf", "SPOTIFY")),
}


def compared(recorded: dict[str, Any]) -> dict[str, Any]:
  """The dumps and register rows of the flows whose door is ported."""
  names = {flow.name for flow in PORTED}
  return {
    "dumps": [dump for dump in recorded["dumps"] if dump["flow"] in names],
    "register": {
      table: [found for found in rows_ if found[KEYS.get(table, "file_name")] not in LEFT_OUT_RECORDS] for table, rows_ in recorded["register"].items()
    },
  }


def recorded_event(expected: ExpectedEvent) -> ExpectedEvent:
  """The event as shadow mode records it today."""
  if BANK_MATCH_HANDS_NO_POSTING and expected.kind == "purchase.paid" and expected.direction == "out":
    return replace(expected, amount=None, link_basis=None, link_evidence=None)
  return expected


def fixture() -> dict[str, Any]:
  return json.loads(FIXTURE.read_text(encoding="utf-8"))


@dataclass(frozen=True)
class FlowRun:
  seed: Seed
  dumps: list[dict[str, Any]]
  register: dict[str, Any]
  # Per ported flow: its records, and the verifikat its door wrote as (id, source type).
  posted: list[tuple[Flow, Prepared, list[tuple[str, str]]]]

  @property
  def recorded(self) -> dict[str, Any]:
    return compared({"dumps": self.dumps, "register": self.register})


async def seed_all(session: AsyncSession, client: httpx.AsyncClient, user: User) -> Seed:
  company_id = await make_company(session, user)
  period_id = await insert_fiscal_period(session, user.id, company_id)
  owner = {"user_id": user.id, "company_id": company_id}
  await insert_row(session, "company_settings", {**owner, "entity_type": "aktiebolag", "accounting_method": "accrual", "vat_registered": True})
  domestic, eu = uuid4(), uuid4()
  for supplier_id, name, supplier_type, currency in (
    (domestic, "Kontorsbolaget AB", "swedish_business", "SEK"),
    (eu, "Hosting GmbH", "eu_business", "EUR"),
  ):
    await insert_row(session, "suppliers", {"id": supplier_id, **owner, "name": name, "supplier_type": supplier_type, "default_currency": currency})
  return Seed(session, client, user.id, company_id, period_id, str(domestic), str(eu))


async def source_types(seed: Seed) -> dict[str, str]:
  """Every verifikat of the company, live or not, with its source type."""
  found = await rows(seed.session, "SELECT id::text AS id, source_type FROM journal_entries WHERE company_id = :c", c=seed.company_id)
  return {entry["id"]: entry["source_type"] for entry in found}


async def skip_vouchers(seed: Seed, flow: Flow) -> None:
  """The numbers the fixture's door drew in a flow left out, so the flows after it draw the fixture's own."""
  [recorded] = [dump for dump in fixture()["dumps"] if dump["flow"] == flow.name]
  for entry in recorded["entries"]:
    await seed.session.execute(
      text("""
        INSERT INTO voucher_sequences (user_id, company_id, fiscal_period_id, voucher_series, last_number) VALUES (:u, :c, :p, :s, 1)
        ON CONFLICT (company_id, fiscal_period_id, voucher_series) DO UPDATE SET last_number = voucher_sequences.last_number + 1
      """),
      {"u": seed.user_id, "c": seed.company_id, "p": seed.fiscal_period_id, "s": entry["voucher_series"]},
    )


@asynccontextmanager
async def refusing(session: AsyncSession, setting: Literal["record", "business_events", "business_event_entries"], value: str = "on") -> AsyncIterator[None]:
  """While the block runs the database refuses every insert into the event table, or (record) to point the record with the
  id `value` at its verifikat."""
  statement = text("SELECT set_config(:name, :value, false)")
  await session.execute(statement, {"name": f"pgtest.refuse_{setting}", "value": value})
  try:
    yield
  finally:
    await session.execute(statement, {"name": f"pgtest.refuse_{setting}", "value": ""})


async def run_flows(seed: Seed) -> FlowRun:
  dumps: list[dict[str, Any]] = []
  posted: list[tuple[Flow, Prepared, list[tuple[str, str]]]] = []
  for flow in FLOWS:
    if flow.cash:
      await set_method(seed, "cash")
    prepared = await run_with_actor(USER, lambda flow=flow: flow.setup(seed))
    if flow in PORTED:
      before = await source_types(seed)
      async with refusing(seed.session, "record", flow.refuse(prepared)) if flow.refuse else nullcontext():
        outcome = await run_with_actor(USER, lambda flow=flow, prepared=prepared: flow.run(seed, prepared))
      assert flow.answers(outcome), f"{flow.name}: {outcome}"
      written = [(entry_id, source) for entry_id, source in (await source_types(seed)).items() if entry_id not in before]
      assert written, f"{flow.name}: the door wrote a verifikat"
      posted.append((flow, prepared, written))
      dumps.append({"flow": flow.name, "entries": await dump_entries(seed.session, seed.company_id, [entry_id for entry_id, _ in written])})
    else:
      await skip_vouchers(seed, flow)
    if flow.cash:
      await set_method(seed, "accrual")
  register_ = {table: await rows(seed.session, sql, c=seed.company_id) for table, sql in REGISTER.items()}
  return FlowRun(seed, dumps, register_, posted)


# ── the doors under a refusing database ──────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class DoorSet:
  """One door each, on records prepared beforehand (their own verifikat drawn before the door runs): a dashboard and a v1
  payment, a dashboard and a v1 bank match, a bank line booked, a booked row uncategorized on each door, and an underlag
  booked with and without its bank row. Each posts one verifikat."""

  doors: list[Callable[[], Awaitable[Outcome]]]
  # The invoices and the bank line the doors pay and book, to read their state after a refusal.
  invoices: list[str]
  booked_row: str

  async def run(self) -> list[Outcome]:
    return [await door() for door in self.doors]


async def prepare_doors(seed: Seed, n: int, day: str) -> DoorSet:
  paid_, v1_paid, matched, v1_matched = [await register(seed, f"FAIL-{n}-{i}", day) for i in range(1, 5)]
  # Distinct amounts and days, so no door reads another's row as a duplicate.
  match_row = await bank_row(seed, day, f"Betalning {n} a", -1500)
  v1_match_row = await bank_row(seed, day, f"Betalning {n} b", -1500)
  book_row = await bank_row(seed, day, f"Kontorsvaror {n}", -(100 + n))
  booked_row = await bank_row(seed, day, f"Bokad rad {n}", -(200 + n))
  categorized_row = await bank_row(seed, day, f"Kategoriserad rad {n}", -(300 + n))
  # The rows the uncategorize doors reverse, booked before the doors run.
  booked = await book(seed, booked_row, day, "Bokad rad", own_rows(200 + n))
  assert booked.status == 200, booked
  await categorize(seed, categorized_row)

  doors: list[Callable[[], Awaitable[Outcome]]] = [
    lambda: match(seed, match_row, matched),
    lambda: v1_match(seed, v1_match_row, v1_matched),
    lambda: book(seed, book_row, day, "Kontorsvaror", own_rows(100 + n)),
    lambda: uncategorize(seed, booked_row),
    lambda: v1_uncategorize(seed, categorized_row),
  ]
  if ported(MARK_PAID):
    doors += [lambda: mark_paid(seed, paid_, {"payment_date": day}), lambda: v1_mark_paid(seed, v1_paid, {"payment_date": day})]
  if ported(BOOK_DIRECT):
    [alone] = (await receipt(seed, f"kvitto-fail-{n}-a.pdf")).inbox_items
    [with_row] = (await receipt(seed, f"kvitto-fail-{n}-b.pdf")).inbox_items
    receipt_row = await bank_row(seed, day, f"Kvitto {n}", -(400 + n))
    doors += [
      lambda: book_direct(seed, alone, day, "Kvitto", RECEIPT_LINES),
      lambda: book_direct(seed, with_row, day, "Kvitto", own_rows(400 + n), transaction_id=receipt_row),
    ]
  return DoorSet(doors, [paid_, v1_paid, matched, v1_matched], book_row)


@pytest_asyncio.fixture
async def db(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> AsyncSession:
  """The test's session with the refusing triggers (`refusing` switches them on) in place."""
  await session.execute(
    text("""
      CREATE FUNCTION pg_test_sp_refuse_link() RETURNS trigger LANGUAGE plpgsql AS $$
      BEGIN
        IF NEW.id::text = current_setting('pgtest.refuse_record', true)
           AND to_jsonb(NEW) ->> TG_ARGV[0] IS NOT NULL AND to_jsonb(NEW) ->> TG_ARGV[0] IS DISTINCT FROM to_jsonb(OLD) ->> TG_ARGV[0] THEN
          RAISE EXCEPTION 'pg-test: update refused';
        END IF;
        RETURN NEW;
      END; $$
    """)
  )
  await session.execute(
    text("""
      CREATE FUNCTION pg_test_sp_refuse_insert() RETURNS trigger LANGUAGE plpgsql AS $$
      BEGIN
        IF coalesce(current_setting('pgtest.refuse_' || TG_TABLE_NAME, true), '') <> '' THEN
          RAISE EXCEPTION 'pg-test: % refused', TG_TABLE_NAME;
        END IF;
        RETURN NEW;
      END; $$
    """)
  )
  for table, column in (
    ("supplier_invoices", "payment_journal_entry_id"),
    ("transactions", "journal_entry_id"),
    ("invoice_inbox_items", "created_journal_entry_id"),
  ):
    await session.execute(text(f"CREATE TRIGGER pg_test_sp_refuse BEFORE UPDATE ON {table} FOR EACH ROW EXECUTE FUNCTION pg_test_sp_refuse_link('{column}')"))
  for table in EVENT_TABLES:
    await session.execute(text(f"CREATE TRIGGER pg_test_sp_refuse BEFORE INSERT ON {table} FOR EACH ROW EXECUTE FUNCTION pg_test_sp_refuse_insert()"))
  # The purchasing suite's shared fakes switch the on-demand BAS accounts off; these companies start without a chart.
  monkeypatch.setattr(account_backfill, "backfill_standard_bas_accounts", backfill_standard_bas_accounts)
  return session


@pytest.fixture
def seeded(db: AsyncSession, client: httpx.AsyncClient, user: User) -> Callable[[], Awaitable[Seed]]:
  """A freshly seeded company, the test user's active one."""
  return lambda: seed_all(db, client, user)


@pytest.fixture
def posting_events(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
  """vi.stubEnv('POSTING_EVENTS', mode)."""
  return lambda mode: monkeypatch.setattr(settings, "POSTING_EVENTS", mode)


class TestPostingParitySupplierPayments:
  async def test_books_the_flows_exactly_as_before_the_move_with_posting_events_off(
    self, seeded: Callable[[], Awaitable[Seed]], posting_events: Callable[[str], None]
  ) -> None:
    posting_events("off")
    assert (await run_flows(await seeded())).recorded == compared(fixture())

  async def test_off_writes_no_business_event(self, db: AsyncSession, seeded: Callable[[], Awaitable[Seed]], posting_events: Callable[[str], None]) -> None:
    posting_events("off")
    seed = await seeded()
    await run_flows(seed)
    assert await event_links(db, seed.company_id) == []

  async def test_books_the_same_verifikat_with_shadow_and_links_exactly_one_event_to_every_verifikat_a_door_wrote(
    self, db: AsyncSession, seeded: Callable[[], Awaitable[Seed]], posting_events: Callable[[str], None]
  ) -> None:
    posting_events("off")
    off = await run_flows(await seeded())
    posting_events("shadow")
    seed = await seeded()
    shadow = await run_flows(seed)
    assert shadow.recorded == off.recorded
    assert shadow.recorded == compared(fixture())

    # Every verifikat the moved doors wrote has exactly one link.
    written = {entry_id for _, _, entries in shadow.posted for entry_id, _ in entries}
    counts = await link_counts(db, seed.company_id)
    assert {entry_id: counts.get(entry_id) for entry_id in written} == dict.fromkeys(written, 1)

    links = await event_links(db, seed.company_id)
    assert len({link["id"] for link in links if link["journal_entry_id"] in written}) == sum(len(flow.events) for flow in PORTED)
    keys = {
      event["id"]: event["idempotency_key"]
      for event in await rows(db, "SELECT id::text AS id, idempotency_key FROM business_events WHERE company_id = :c", c=seed.company_id)
    }
    today = await scalar(db, "SELECT (now() AT TIME ZONE 'Europe/Stockholm')::date::text")
    for flow, posted, entries in shadow.posted:
      # Every verifikat the door wrote belongs to one of its events.
      assert sorted(source for _, source in entries) == sorted(expected.entry for expected in flow.events), flow.name
      for expected in map(recorded_event, flow.events):
        label = f"{flow.name}: {expected.kind}"
        [wanted] = [entry_id for entry_id, source in entries if source == expected.entry]
        [owner] = {link["id"] for link in links if link["journal_entry_id"] == wanted}
        own = [link for link in links if link["id"] == owner]
        # A cancelled voucher keeps its event, and the fixture holds its status.
        cancelled = {link["journal_entry_id"] for link in own if link["entry_status"] == "cancelled"}
        assert {link["journal_entry_id"] for link in own if link["entry_status"] in LIVE} == {wanted} - cancelled, label
        assert {link["role"] for link in own} == {expected.role}, label
        event = own[0]
        subjects = {"supplier_invoice": posted.invoices, "transaction": posted.transactions, "inbox_item": posted.inbox_items}
        party_id = None if expected.party is None else {"domestic": seed.domestic, "eu": seed.eu}[expected.party]
        fields = {
          "kind": expected.kind,
          "category": None,
          "occurred_on": today if expected.occurred_on == "today" else expected.occurred_on,
          "subject_type": expected.subject,
          "subject_id": subjects[expected.subject][0],
          "party_type": "supplier" if party_id else None,
          "party_id": party_id,
          "currency": expected.currency,
          "amount": expected.amount,
          "amount_sek": expected.amount_sek,
          "tax_amounts": [] if expected.vat is None else [{"tax": "vat", "treatment": "standard_25", "amount_sek": expected.vat}],
          "jurisdiction": "SE",
          "pending_operation_id": None,
          # The session doors and the library door run as the user, the v1 doors on the API key.
          "actor_type": "api_key" if "(v1)" in flow.name else "user",
        }
        assert {key: event[key] for key in fields} == fields, label
        assert keys[owner] is None, label
        evidence = event["evidence"]
        assert evidence.get("link_basis") == expected.link_basis, label
        assert evidence.get("link_evidence") == expected.link_evidence, label
        assert evidence.get("direction") == expected.direction, label
        assert evidence.get("document_id") == (posted.documents[0] if expected.underlag else None), label
        assert evidence.get("inbox_item_id") == (posted.inbox_items[0] if expected.underlag else None), label
        # References only: no supplier name in the evidence.
        assert not re.search("Kontorsbolaget|Hosting GmbH", json.dumps(evidence)), label
        if expected.mapping_source:
          assert (event["mapping_version"] or "").startswith(f"{expected.mapping_source}@"), f"{label}: {event['mapping_version']}"
        else:
          assert event["mapping_version"] is None, label

  async def test_shadow_posts_through_a_failed_event_or_link_write_and_strict_stops_every_door_before_a_voucher_number_is_drawn(
    self, seeded: Callable[[], Awaitable[Seed]], posting_events: Callable[[str], None]
  ) -> None:
    seed = await seeded()
    await run_with_actor(USER, lambda: self._failed_event_and_link_writes(seed, posting_events))

  async def _failed_event_and_link_writes(self, seed: Seed, posting_events: Callable[[str], None]) -> None:
    db = seed.session
    days = {"business_events": ("2026-07-06", "2026-07-20"), "business_event_entries": ("2026-07-13", "2026-07-27")}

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
      assert [outcome.status for outcome in outcomes] == [200] * len(doors.doors), (table, outcomes)
      written = await written_since(before)
      counts = await link_counts(db, seed.company_id)
      assert [counts[entry_id] for entry_id in written] == [0] * len(doors.doors), table
      assert await drawn_numbers() == drawn + len(doors.doors), table

      # Strict: each door stops before a voucher number is drawn.
      strict_doors = await prepare_doors(seed, 2 * i + 2, days[table][1])
      before = await source_types(seed)
      async with refusing(db, table):
        posting_events("strict")
        drawn = await drawn_numbers()
        for door, outcome in enumerate(await strict_doors.run()):
          assert outcome.status >= 400, (table, door, outcome)
        assert await drawn_numbers() == drawn, table
      # Nothing reached the books: no posted verifikat, the invoices unpaid, the bank line unbooked.
      assert (
        await rows(
          db,
          "SELECT id FROM journal_entries WHERE id = ANY(CAST(:ids AS uuid[])) AND status <> 'cancelled'",
          ids=await written_since(before),
        )
        == []
      ), table
      invoices = await rows(
        db, "SELECT status, payment_journal_entry_id FROM supplier_invoices WHERE id = ANY(CAST(:ids AS uuid[]))", ids=strict_doors.invoices
      )
      assert len(invoices) == 4
      assert all(found["payment_journal_entry_id"] is None and found["status"] != "paid" for found in invoices), table
      assert (await transaction_row(seed, strict_doors.booked_row))["journal_entry_id"] is None, table

    # With nothing refused, strict books every door with its event, the next numbers in each series: none of the refusals
    # above left a gap.
    posting_events("shadow")
    doors = await prepare_doors(seed, 5, "2026-08-03")
    before = await source_types(seed)
    posting_events("strict")
    drawn = await drawn_numbers()
    outcomes = await doors.run()
    assert [outcome.status for outcome in outcomes] == [200] * len(doors.doors), outcomes
    assert await drawn_numbers() == drawn + len(doors.doors)
    counts = await link_counts(db, seed.company_id)
    assert [counts[entry_id] for entry_id in await written_since(before)] == [1] * len(doors.doors)
    series = await rows(db, "SELECT DISTINCT voucher_series FROM journal_entries WHERE company_id = :c AND voucher_number IS NOT NULL", c=seed.company_id)
    assert series
    for found in series:
      assert await detect_voucher_gaps(db, seed.company_id, seed.fiscal_period_id, found["voucher_series"]) == [], found
