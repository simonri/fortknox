"""Port of tests/pg/posting-parity-sql-producers.pg.test.ts: the posting port, the SQL step. Booking output does not
change when the SQL posting functions take the port's event ids and their callers move onto the port.

Six posting functions draft AND commit their verifikat in one transaction, so the port cannot link an event to their
drafts: bulk_book_transactions (bulk_book_transactions: a samlingsverifikat of N bank lines, or a link to a posted one),
match_batch_allocate (match_transaction_batch: one bank line against N customer or N supplier invoices),
link_invoice_to_voucher and link_supplier_invoice_to_voucher (the kursdifferens verifikat of a foreign invoice),
create_expense_payout_batch (create_payout_batch: N utlägg repaid in one transfer) and
commit_opening_balance_replacement (the IB cascade of correct_opening_balances). In Fortknox they are Python ports of
the RPCs (db_objects python_service).

Each flow is driven through its real door on a freshly seeded company, as the service door with the owner as the
asserted user (the v1, MCP and approval doors' shape), and the IB correction on the owner's own session (the dashboard
door). Every verifikat a flow writes is dumped normalised (series, number, date, description, source type, status and
every line) with each door's outcome and every call the doors make to the six functions (the rpc-input record: the
call's arguments under the RPC's p_* names, with the actor the port reads from its scope as actorRpcParams sent it, ids
replaced by their order of first appearance), and compared with the committed fixture
(tests/fixtures/posting-parity-sql-producers.fixture.json), taken before the functions took event ids. With the
functions taking event ids, the test also asserts that off equals the fixture and writes no event; that shadow books the
same, sends only p_event_ids and p_event_mode on top, and links every SQL verifikat to its events; and that through
every door a refused event or link write under shadow still books, strict books nothing and draws no voucher number,
strict with nothing refused links every verifikat, and detect_voucher_gaps finds no gap.

The TS's PostgREST shim and its grammar assertion have no counterpart: the doors run on the test's session, and the
rpc-input record wraps the Python ports where the doors call them.

What runs now: the bulk-book, match-batch, voucher-link and payout doors are ported at the previous pin (their deltas
bring them to this one), so the off-mode cases run the eleven flows before the IB correction as split halves: their
verifikat, outcomes and calls to the six functions equal the fixture's, and no business event is written. Left out of the half's comparison but
still run: the bulk link to a posted verifikat (the previous pin refuses rows dated apart from it,
BULK_BOOK_DATE_MISMATCH), the three match-batch flows (match_transaction_batch calls match_batch_allocate without the
user and the service door refuses, FOLLOWUPS), the voucher links' outcomes (no voucherRemaining before the pin) and the
bulk calls' bodies (no commit method before the pin, 'bulk_accept' at it). The IB correction flow waits for
import_export's opening balance services (import_export.api.08) and its replacement function; shadow and strict wait
for the posting port's mode (bookkeeping.api.18) and the doors posting through the port.

Amounts are compared by value: the dump trims their scale (trim_scale) and the fixture's are trimmed alike
(booked_by_value), as numeric keeps whatever scale each writer gave it.
"""

import dataclasses
import json
import re
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal
from uuid import UUID, uuid4

import pytest
import structlog
from api.bookkeeping import engine
from api.bookkeeping.actor_context import CommitActor, get_actor, run_with_actor
from api.bookkeeping.journal_rpc import detect_voucher_gaps
from api.common.db import DBContext, set_session_context
from api.expenses import claims_service, payout_batch_rpc
from api.invoices import supplier_voucher_matching, voucher_matching
from api.money import to_double
from api.reconciliation import service as reconciliation_service
from api.sie import service as sie_service
from api.supplier_invoices import service as supplier_invoices_service
from api.tests.fixtures.pg import insert_fiscal_period, scalar, seed_company, set_active_company
from api.transactions import bulk_book, match_batch
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent.parent / "fixtures" / "posting-parity-sql-producers.fixture.json"
OWNER = CommitActor(type="user")
LOG = structlog.get_logger("pg-test")

POSTING_MODE = "api.bookkeeping.posting_mode.posting_events_mode"
OPENING_BALANCES = ", ".join(
  (
    "api.sie.service.set_opening_balances",
    "api.sie.service.correct_opening_balances",
    "api.sie.service.cascade_opening_balance_correction",
    "api.sie.service.commit_opening_balance_replacement",
  )
)
# The doors at the pin: the bodies they send (bulk_book's commit method, match_batch's user) and, for shadow and
# strict, the event ids they pass the functions.
DOORS_AT_PIN = ", ".join(
  (
    "files:src/lib/transactions/bulk-book.ts",
    "files:src/lib/transactions/match-batch.ts",
    "files:src/lib/invoices/voucher-matching.ts",
    "files:src/lib/invoices/supplier-voucher-matching.ts",
    "files:src/lib/expenses/expense-claims-service.ts",
  )
)
ALL = f"{OPENING_BALANCES}, {DOORS_AT_PIN}"

# The six SQL posting functions whose calls the rpc-input record keeps: the module attribute each door calls through.
SQL_POSTING_FUNCTIONS: list[tuple[str, Any, str]] = [
  ("bulk_book_transactions", bulk_book, "bulk_book_transactions_rpc"),
  ("match_batch_allocate", reconciliation_service, "match_batch_allocate"),
  ("link_invoice_to_voucher", voucher_matching, "link_invoice_to_voucher_rpc"),
  ("link_supplier_invoice_to_voucher", supplier_invoices_service, "link_supplier_invoice_to_voucher"),
  ("create_expense_payout_batch", payout_batch_rpc, "create_expense_payout_batch"),
  ("commit_opening_balance_replacement", sie_service, "commit_opening_balance_replacement"),
]


def _jsonable(value: Any) -> Any:
  """A call argument as the PostgREST body carried it: ids as strings, money as numbers."""
  if isinstance(value, UUID):
    return str(value)
  if isinstance(value, Decimal):
    return to_double(value)
  if isinstance(value, date):
    return value.isoformat()
  if isinstance(value, dict):
    return {str(k): _jsonable(v) for k, v in value.items()}
  if isinstance(value, list | tuple):
    return [_jsonable(v) for v in value]
  return value


@dataclass
class Calls:
  """Every call to one of the six functions, in order: the function and its body."""

  calls: list[dict[str, Any]] = field(default_factory=list)

  def splice(self) -> list[dict[str, Any]]:
    taken, self.calls = self.calls, []
    return taken


OPTIONAL = {"p_event_ids", "p_event_mode", "p_amount", "p_link_basis"}


@pytest.fixture
def rpc_calls(monkeypatch: pytest.MonkeyPatch) -> Calls:
  import inspect

  recorded = Calls()
  for fn, module, attr in SQL_POSTING_FUNCTIONS:
    original = getattr(module, attr)
    signature = inspect.signature(original)

    def wrap(*args: Any, _fn: str = fn, _original: Any = original, _signature: Any = signature, **kwargs: Any) -> Any:
      bound = _signature.bind(*args, **kwargs)
      bound.apply_defaults()
      body = {f"p_{name}": _jsonable(value) for name, value in bound.arguments.items() if name != "session"}
      # Accounted's doors name the event parameters, a stated share and a link basis only when they send them.
      body = {k: v for k, v in body.items() if k not in OPTIONAL or v != _signature.parameters[k.removeprefix("p_")].default}
      actor = get_actor()
      body["p_actor_type"] = actor.type if actor else None
      body["p_actor_label"] = actor.label if actor else None
      recorded.calls.append({"fn": _fn, "body": body})
      return _original(*args, **kwargs)

    monkeypatch.setattr(module, attr, wrap)
  return recorded


@dataclass
class Seed:
  """An aktiebolag on faktureringsmetoden with two open years, the chart the functions check, a customer and a
  supplier."""

  session: AsyncSession
  calls: Calls
  user_id: str
  company_id: str
  periods: dict[str, str]
  customer_id: str
  supplier_id: str
  template_id: str


@dataclass
class Posted:
  """What a flow wrote, in writing order, and what its doors answered and sent; `refs` are the flow's own records."""

  entry_ids: list[str]
  outcomes: list[Any]
  rpc: list[dict[str, Any]]
  refs: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ExpectedEvent:
  """One business event shadow mode records for a flow and the verifikat it is linked to (`entries`: indices into the
  flow's entry_ids). `port` marks an event the port writes itself (the base IB correction), not a SQL function."""

  kind: str
  role: Literal["produced", "reversal"]
  entries: tuple[int, ...]
  subject: tuple[str, str]
  party: tuple[str, str] | None
  currency: str | None
  amount: str | None
  amount_sek: str | None
  occurred_on: str
  link_basis: str
  direction: Literal["in", "out"] | None
  template: bool
  mapping: str | None
  port: bool = False

  def expected(self) -> dict[str, Any]:
    d = dataclasses.asdict(self)
    d.pop("port")
    d["entries"] = list(self.entries)
    d["subject"] = list(self.subject)
    d["party"] = list(self.party) if self.party else None
    return d


@dataclass
class Flow:
  name: str
  run: Callable[[Seed], Awaitable[Posted]]
  events: list[ExpectedEvent]


async def as_owner[T](fn: Callable[[], Awaitable[T]]) -> T:
  return await run_with_actor(OWNER, fn)


async def owner_session[T](seed: Seed, fn: Callable[[], Awaitable[T]]) -> T:
  """The dashboard door: the owner's own session (the TS's authenticated PostgREST client)."""
  await set_session_context(seed.session, DBContext(user_id=UUID(seed.user_id), company_id=UUID(seed.company_id), actor_type="user"))
  try:
    return await as_owner(fn)
  finally:
    await set_session_context(seed.session, DBContext())


async def company_entry_ids(seed: Seed) -> set[str]:
  rows = await seed.session.execute(text("SELECT id::text FROM journal_entries WHERE company_id = CAST(:c AS uuid)"), {"c": seed.company_id})
  return {r[0] for r in rows.all()}


async def written(seed: Seed, fn: Callable[[], Awaitable[list[Any]]], refs: dict[str, str] | None = None) -> Posted:
  """The verifikat the company got while `fn` ran (creation, then number order) and the calls to the six functions."""
  before = await company_entry_ids(seed)
  seed.calls.splice()
  outcomes = await fn()
  rpc = seed.calls.splice()
  rows = await seed.session.execute(
    text("SELECT id::text FROM journal_entries WHERE company_id = CAST(:c AS uuid) ORDER BY created_at, voucher_number"), {"c": seed.company_id}
  )
  return Posted([r[0] for r in rows.all() if r[0] not in before], outcomes, rpc, refs or {})


_KEEP = (
  "mode",
  "voucher_series",
  "voucher_number",
  "linked_tx_count",
  "tx_sum",
  "docs_linked",
  "total_allocated",
  "leftover",
  "invoiceStatus",
  "paidAmount",
  "remainingAmount",
  "paymentAmount",
  "voucherRemaining",
  "total_sek",
  "claim_count",
  "lines_created",
  "total_debit",
  "total_credit",
)


def _number(value: Any) -> Any:
  return to_double(value) if isinstance(value, Decimal) else value


def outcome_of(outcome: Any) -> Any:
  """An outcome without ids. A payout answers its data alone (the TS's ok outcome around it)."""
  fields_ = {f.name: getattr(outcome, f.name) for f in dataclasses.fields(outcome)} if dataclasses.is_dataclass(outcome) else dict(outcome)
  ok = fields_.get("ok", True)
  if not ok:
    return {"ok": False, "code": fields_.get("code")}
  data = fields_.get("data") if fields_.get("data") is not None else fields_.get("result") if fields_.get("result") is not None else fields_
  if dataclasses.is_dataclass(data):
    data = {f.name: getattr(data, f.name) for f in dataclasses.fields(data)}
  kept: dict[str, Any] = {"ok": True}
  for key in _KEEP:
    if key in data:
      kept[key] = _number(data[key])
  if isinstance(data.get("allocations"), list):
    # The function settles in invoice id order (random ids): compared as a set.
    kept["allocations"] = sorted(
      ({k: _number(a.get(k)) for k in ("kind", "status", "amount", "paid_amount", "remaining_amount")} for a in data["allocations"]),
      key=lambda a: json.dumps(a, sort_keys=True),
    )
  cascade = data.get("cascade")
  if cascade:
    kept["cascade"] = {"corrected": [c.get("period_name") for c in cascade["corrected"]], "skipped": len(cascade["skipped"])}
  return kept


_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)


def normalise_ids(value: Any, ids: dict[str, str]) -> Any:
  """A request body with every id replaced by its order of first appearance in the flow."""
  if isinstance(value, str) and _UUID.match(value):
    if value not in ids:
      ids[value] = f"<id:{len(ids) + 1}>"
    return ids[value]
  if isinstance(value, list):
    return [normalise_ids(v, ids) for v in value]
  if isinstance(value, dict):
    return {k: normalise_ids(value[k], ids) for k in sorted(value)}
  return value


def rpc_record(seed: Seed, calls: list[dict[str, Any]]) -> list[Any]:
  """The rpc-input record of a flow: function and normalised body, the seed's ids named. The IB cascade's p_lines are
  the old IB's lines as the cascade reads them back (an unordered read): compared as a set, sort_order left out, each
  account_id named by its account."""
  ids = {seed.company_id: "<company>", seed.user_id: "<user>"}
  out: list[Any] = []
  for c in calls:
    body = dict(c["body"])
    if c["fn"] == "commit_opening_balance_replacement" and isinstance(body.get("p_lines"), list):
      body["p_lines"] = sorted(
        ({**line, "account_id": f"<account:{line['account_number']}>", "sort_order": None} for line in body["p_lines"]),
        key=lambda line: json.dumps(line, sort_keys=True),
      )
    out.append({"fn": c["fn"], "body": normalise_ids(body, ids)})
  return out


def bulk_lines_as_set[T](value: T) -> T:
  """A bulk booking's request lines, order-free: the door builds a line pair per bank row in the order its unordered
  read returns the rows. Compared as a set (sorted, sort_order left out) on both sides of every comparison."""
  copy = json.loads(json.dumps(value))

  def visit(node: Any) -> None:
    if isinstance(node, list):
      for item in node:
        visit(item)
      return
    if not isinstance(node, dict):
      return
    entry = node.get("body", {}).get("p_new_entry") if node.get("fn") == "bulk_book_transactions" and isinstance(node.get("body"), dict) else None
    if isinstance(entry, dict) and isinstance(entry.get("lines"), list):
      entry["lines"] = sorted(({**line, "sort_order": None} for line in entry["lines"]), key=lambda line: json.dumps(line, sort_keys=True))
      return
    for v in node.values():
      visit(v)

  visit(copy)
  return copy


# -- Setup rows (not part of a flow's dump) -----------------------------------------------------------------------


async def insert_tx(seed: Seed, *, date_: str, description: str, amount: float) -> str:
  tx_id = str(uuid4())
  await seed.session.execute(
    text("""
      INSERT INTO transactions (id, company_id, user_id, date, description, amount, currency, category)
      VALUES (CAST(:id AS uuid), CAST(:c AS uuid), CAST(:u AS uuid), CAST(CAST(:d AS text) AS date), :desc, :amount, 'SEK', 'uncategorized')
    """),
    {"id": tx_id, "c": seed.company_id, "u": seed.user_id, "d": date_, "desc": description, "amount": amount},
  )
  return tx_id


async def posted_voucher(seed: Seed, *, date_: str, description: str, debit: str, credit: str, amount: float) -> str:
  """A posted verifikat written through the engine (draft, lines, commit): the voucher a link names."""
  entry = await engine.create_journal_entry(
    seed.session,
    seed.company_id,
    seed.user_id,
    {
      "fiscal_period_id": seed.periods["2026"],
      "entry_date": date_,
      "description": description,
      "source_type": "manual",
      "lines": [
        {"account_number": debit, "debit_amount": amount, "credit_amount": 0, "currency": "SEK"},
        {"account_number": credit, "debit_amount": 0, "credit_amount": amount, "currency": "SEK"},
      ],
    },
  )
  return str(entry["id"])


async def customer_invoice(seed: Seed, *, number: str, currency: str, rate: float | None, total: float, total_sek: float | None) -> str:
  invoice_id = str(uuid4())
  await seed.session.execute(
    text("""
      INSERT INTO invoices
        (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date,
         currency, exchange_rate, subtotal, vat_amount, total, total_sek,
         vat_treatment, vat_rate, status, paid_amount, remaining_amount)
      VALUES (CAST(:id AS uuid), CAST(:u AS uuid), CAST(:c AS uuid), CAST(:customer AS uuid), :number, '2026-02-01', '2026-03-01',
              :currency, :rate, :total, 0, :total, :total_sek, 'standard_25', 25, 'sent', 0, :total)
    """),
    {
      "id": invoice_id,
      "u": seed.user_id,
      "c": seed.company_id,
      "customer": seed.customer_id,
      "number": number,
      "currency": currency,
      "rate": rate,
      "total": total,
      "total_sek": total_sek,
    },
  )
  return invoice_id


async def supplier_invoice(seed: Seed, *, number: str, currency: str, rate: float | None, total: float) -> str:
  invoice_id = str(uuid4())
  arrival = await scalar(
    seed.session, "SELECT coalesce(max(arrival_number), 0)::int + 1 FROM supplier_invoices WHERE company_id = CAST(:c AS uuid)", c=seed.company_id
  )
  await seed.session.execute(
    text("""
      INSERT INTO supplier_invoices
        (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number,
         invoice_date, due_date, received_date, status, currency, exchange_rate,
         subtotal, vat_amount, total, paid_amount, remaining_amount,
         vat_treatment, reverse_charge, is_credit_note)
      VALUES (CAST(:id AS uuid), CAST(:u AS uuid), CAST(:c AS uuid), CAST(:supplier AS uuid), :arrival, :number,
              '2026-02-01', '2026-03-01', '2026-02-01', 'approved', :currency, :rate,
              :total, 0, :total, 0, :total, 'standard_25', false, false)
    """),
    {
      "id": invoice_id,
      "u": seed.user_id,
      "c": seed.company_id,
      "supplier": seed.supplier_id,
      "arrival": arrival,
      "number": number,
      "currency": currency,
      "rate": rate,
      "total": total,
    },
  )
  return invoice_id


async def expense_claim(seed: Seed, *, description: str, date_: str, amount: float) -> str:
  claim_id = str(uuid4())
  await seed.session.execute(
    text("""
      INSERT INTO expense_claims
        (id, company_id, user_id, claimant_name, description, expense_date, amount_sek, vat_sek, expense_account, liability_account, status)
      VALUES (CAST(:id AS uuid), CAST(:c AS uuid), CAST(:u AS uuid), 'Ägaren', :desc, CAST(CAST(:d AS text) AS date), :amount, 0, '5410', '2893', 'registered')
    """),
    {"id": claim_id, "c": seed.company_id, "u": seed.user_id, "desc": description, "d": date_, "amount": amount},
  )
  return claim_id


type Line = tuple[str, float, float]


def ib_lines(rows: list[Line]) -> list[dict[str, Any]]:
  return [{"account_number": a, "debit_amount": d, "credit_amount": c} for a, d, c in rows]


IB_2026: list[Line] = [("1930", 100000, 0), ("2081", 0, 25000), ("2091", 0, 75000)]
# 2 000 kronor less in the bank: an owner withdrawal booked in the wrong year.
IB_2026_CORRECTED: list[Line] = [("1930", 98000, 0), ("2081", 0, 25000), ("2091", 0, 73000)]
IB_2027: list[Line] = [("1930", 120000, 0), ("2081", 0, 25000), ("2091", 0, 95000)]


# -- The flows ----------------------------------------------------------------------------------------------------


def bank_line(ref: str, amount: str, occurred_on: str, *, template: bool = False, mapping: str | None = None) -> ExpectedEvent:
  """A bank line booked into a samlingsverifikat: bank.categorized, the person's own rows."""
  return ExpectedEvent(
    "bank.categorized", "produced", (0,), ("transaction", ref), None, "SEK", amount, amount, occurred_on, "user_created", "out", template, mapping
  )


def customer_payment(ref: str, currency: str, amount: str, amount_sek: str | None, occurred_on: str, direction: Literal["in"] | None) -> ExpectedEvent:
  return ExpectedEvent(
    "sale.payment_received",
    "produced",
    (0,),
    ("invoice", ref),
    ("customer", "customer"),
    currency,
    amount,
    amount_sek,
    occurred_on,
    "user_confirmed",
    direction,
    False,
    "se.customer-payment-lines",
  )


def supplier_payment(ref: str, currency: str, amount: str, amount_sek: str | None, occurred_on: str, direction: Literal["out"] | None) -> ExpectedEvent:
  return ExpectedEvent(
    "purchase.paid",
    "produced",
    (0,),
    ("supplier_invoice", ref),
    ("supplier", "supplier"),
    currency,
    amount,
    amount_sek,
    occurred_on,
    "user_confirmed",
    direction,
    False,
    "se.supplier-payment-lines",
  )


def payout(ref: str, amount_sek: str, occurred_on: str = "2026-03-20", direction: Literal["out"] | None = None) -> ExpectedEvent:
  return ExpectedEvent(
    "expense.paid_out",
    "produced",
    (0,),
    ("expense_claim", ref),
    None,
    None,
    None,
    amount_sek,
    occurred_on,
    "user_created",
    direction,
    False,
    "se.expense-claim",
  )


def ib(entry: int, period: str, occurred_on: str, *, storno: bool = False, port: bool = False) -> ExpectedEvent:
  return ExpectedEvent(
    "ledger.storno" if storno else "ledger.opening_balance",
    "reversal" if storno else "produced",
    (entry,),
    ("fiscal_period", period),
    None,
    None,
    None,
    None,
    "today" if storno else occurred_on,
    "user_created",
    None,
    False,
    None,
    port,
  )


async def bulk(seed: Seed, body: dict[str, Any]) -> Any:
  return outcome_of(await as_owner(lambda: bulk_book.bulk_book_transactions(seed.session, seed.company_id, seed.user_id, LOG, body)))


async def match(seed: Seed, tx_id: str, allocations: list[dict[str, Any]]) -> Any:
  return outcome_of(
    await as_owner(lambda: match_batch.match_transaction_batch(seed.session, seed.company_id, seed.user_id, LOG, tx_id, {"allocations": allocations}))
  )


async def link_invoice(seed: Seed, invoice_id: str, entry_id: str) -> Any:
  return await as_owner(
    lambda: voucher_matching.link_invoice_to_voucher(seed.session, seed.user_id, seed.company_id, invoice_id=invoice_id, journal_entry_id=entry_id)
  )


async def link_supplier_invoice(seed: Seed, invoice_id: str, entry_id: str) -> Any:
  return await as_owner(
    lambda: supplier_voucher_matching.link_supplier_invoice_to_voucher(
      seed.session, seed.user_id, seed.company_id, supplier_invoice_id=invoice_id, journal_entry_id=entry_id
    )
  )


async def pay_out(seed: Seed, input_: dict[str, Any]) -> Any:
  return await as_owner(lambda: claims_service.create_payout_batch(seed.session, seed.company_id, seed.user_id, input_))


async def flow_bulk_own_lines(seed: Seed) -> Posted:
  a = await insert_tx(seed, date_="2026-03-10", description="Avgift kort", amount=-50)
  b = await insert_tx(seed, date_="2026-03-10", description="Avgift konto", amount=-75)

  async def run() -> list[Any]:
    return [
      await bulk(
        seed,
        {
          "tx_ids": [a, b],
          "entry_description": "Bankavgifter mars",
          "manual_lines": [
            {"account_number": "6570", "debit_amount": 125, "credit_amount": 0, "currency": "SEK", "line_description": "Bankavgifter"},
            {"account_number": "1930", "debit_amount": 0, "credit_amount": 125, "currency": "SEK"},
          ],
        },
      )
    ]

  return await written(seed, run, {"a": a, "b": b})


async def flow_bulk_template(seed: Seed) -> Posted:
  a = await insert_tx(seed, date_="2026-03-11", description="Avgift A", amount=-20)
  b = await insert_tx(seed, date_="2026-03-11", description="Avgift B", amount=-30)
  c = await insert_tx(seed, date_="2026-03-11", description="Avgift C", amount=-45)

  async def run() -> list[Any]:
    return [await bulk(seed, {"tx_ids": [a, b, c], "template_id": seed.template_id, "mode": "one_line_per_tx", "entry_description": "Bankavgifter, mall"})]

  return await written(seed, run, {"a": a, "b": b, "c": c})


async def flow_bulk_link_existing(seed: Seed) -> Posted:
  voucher = await as_owner(lambda: posted_voucher(seed, date_="2026-03-12", description="Avgiftsfaktura banken", debit="6570", credit="1930", amount=100))
  a = await insert_tx(seed, date_="2026-03-12", description="Avgift del 1", amount=-40)
  b = await insert_tx(seed, date_="2026-03-13", description="Avgift del 2", amount=-60)

  async def run() -> list[Any]:
    return [await bulk(seed, {"tx_ids": [a, b], "existing_journal_entry_id": voucher})]

  return await written(seed, run, {"a": a, "b": b})


async def flow_match_two_customer_invoices(seed: Seed) -> Posted:
  first = await customer_invoice(seed, number="F-1001", currency="SEK", rate=None, total=1250, total_sek=1250)
  # 0.40 kr under the remaining: öresavrundning settles it in full.
  second = await customer_invoice(seed, number="F-1002", currency="SEK", rate=None, total=1750.4, total_sek=1750.4)
  tx = await insert_tx(seed, date_="2026-03-14", description="Inbetalning kund", amount=3000)

  async def run() -> list[Any]:
    return [
      await match(
        seed,
        tx,
        [{"kind": "customer_invoice", "invoice_id": first, "amount": 1250}, {"kind": "customer_invoice", "invoice_id": second, "amount": 1750}],
      )
    ]

  return await written(seed, run, {"first": first, "second": second})


async def flow_match_eur_invoice(seed: Seed) -> Posted:
  # 100 EUR booked at 11.40: 1 140 kr on 1510; 1 120 kr arrives.
  invoice = await customer_invoice(seed, number="F-1003", currency="EUR", rate=11.4, total=100, total_sek=1140)
  tx = await insert_tx(seed, date_="2026-03-15", description="Inbetalning EUR-kund", amount=1120)

  async def run() -> list[Any]:
    return [await match(seed, tx, [{"kind": "customer_invoice", "invoice_id": invoice, "amount": 1120}])]

  return await written(seed, run, {"invoice": invoice})


async def flow_match_two_supplier_invoices(seed: Seed) -> Posted:
  first = await supplier_invoice(seed, number="LF-2001", currency="SEK", rate=None, total=800)
  second = await supplier_invoice(seed, number="LF-2002", currency="SEK", rate=None, total=1200)
  tx = await insert_tx(seed, date_="2026-03-16", description="Betalning leverantörer", amount=-2000)

  async def run() -> list[Any]:
    return [
      await match(
        seed,
        tx,
        [
          {"kind": "supplier_invoice", "supplier_invoice_id": first, "amount": 800},
          {"kind": "supplier_invoice", "supplier_invoice_id": second, "amount": 1200},
        ],
      )
    ]

  return await written(seed, run, {"first": first, "second": second})


async def flow_link_eur_customer_invoice(seed: Seed) -> Posted:
  # 1 000 EUR booked at 11.50 (11 500 kr); the voucher settles 11 200 kr: 300 kr to 7960.
  invoice = await customer_invoice(seed, number="F-1004", currency="EUR", rate=11.5, total=1000, total_sek=11500)
  voucher = await as_owner(lambda: posted_voucher(seed, date_="2026-03-17", description="Inbetalning F-1004", debit="1930", credit="1510", amount=11200))

  async def run() -> list[Any]:
    return [outcome_of(await link_invoice(seed, invoice, voucher))]

  return await written(seed, run, {"invoice": invoice})


async def flow_link_sek_customer_invoice(seed: Seed) -> Posted:
  invoice = await customer_invoice(seed, number="F-1005", currency="SEK", rate=None, total=900, total_sek=900)
  voucher = await as_owner(lambda: posted_voucher(seed, date_="2026-03-18", description="Inbetalning F-1005", debit="1930", credit="1510", amount=900))

  async def run() -> list[Any]:
    return [outcome_of(await link_invoice(seed, invoice, voucher))]

  return await written(seed, run, {"invoice": invoice})


async def flow_link_eur_supplier_invoice(seed: Seed) -> Posted:
  # 1 000 EUR booked at 11.50 (11 500 kr); paid 11 200 kr: 300 kr to 3960.
  invoice = await supplier_invoice(seed, number="LF-2003", currency="EUR", rate=11.5, total=1000)
  voucher = await as_owner(lambda: posted_voucher(seed, date_="2026-03-19", description="Betalning LF-2003", debit="2440", credit="1930", amount=11200))

  async def run() -> list[Any]:
    return [outcome_of(await link_supplier_invoice(seed, invoice, voucher))]

  return await written(seed, run, {"invoice": invoice})


async def flow_payout_two_claims(seed: Seed) -> Posted:
  first = await expense_claim(seed, description="Kontorsstol", date_="2026-03-02", amount=500)
  second = await expense_claim(seed, description="Skrivarpapper", date_="2026-03-03", amount=300)

  async def run() -> list[Any]:
    return [outcome_of(await pay_out(seed, {"claim_ids": [first, second], "payout_date": "2026-03-20", "cash_account": "1930"}))]

  return await written(seed, run, {"first": first, "second": second})


async def flow_payout_matched(seed: Seed) -> Posted:
  claim = await expense_claim(seed, description="Tågbiljett", date_="2026-03-04", amount=265)
  tx = await insert_tx(seed, date_="2026-03-21", description="Utlägg Ägaren", amount=-265)

  async def run() -> list[Any]:
    return [outcome_of(await pay_out(seed, {"claim_ids": [claim], "payout_date": "2026-03-21", "cash_account": "1930", "transaction_id": tx}))]

  return await written(seed, run, {"claim": claim})


async def set_ib(seed: Seed, period: str, rows: list[Line]) -> Any:
  return await owner_session(
    seed, lambda: sie_service.set_opening_balances(seed.session, seed.company_id, seed.user_id, LOG, {"fiscal_period_id": period, "lines": ib_lines(rows)})
  )


async def flow_ib_cascade(seed: Seed) -> Posted:
  for period, rows in ((seed.periods["2026"], IB_2026), (seed.periods["2027"], IB_2027)):
    outcome = await set_ib(seed, period, rows)
    assert outcome_of(outcome)["ok"] is True, outcome

  async def run() -> list[Any]:
    return [
      outcome_of(
        await owner_session(
          seed,
          lambda: sie_service.correct_opening_balances(
            seed.session,
            seed.company_id,
            seed.user_id,
            LOG,
            {"fiscal_period_id": seed.periods["2026"], "lines": ib_lines(IB_2026_CORRECTED), "cascade": True},
          ),
        )
      )
    ]

  return await written(seed, run)


FLOWS: list[Flow] = [
  Flow(
    "bulk book: a samlingsverifikat of two bank fees, own lines",
    flow_bulk_own_lines,
    [bank_line("a", "50.00", "2026-03-10"), bank_line("b", "75.00", "2026-03-10")],
  ),
  Flow(
    "bulk book: three bank fees through a company template, one line per row",
    flow_bulk_template,
    [bank_line(ref, amount, "2026-03-11", template=True, mapping="se.booking-template") for ref, amount in (("a", "20.00"), ("b", "30.00"), ("c", "45.00"))],
  ),
  Flow("bulk book: two rows linked to a posted verifikat (no new verifikat)", flow_bulk_link_existing, []),
  Flow(
    "match batch: one deposit against two customer invoices",
    flow_match_two_customer_invoices,
    [
      customer_payment("first", "SEK", "1250.00", "1250.00", "2026-03-14", "in"),
      # The debt settled in full (öresavrundning), the kronor that arrived for it.
      customer_payment("second", "SEK", "1750.40", "1750.00", "2026-03-14", "in"),
    ],
  ),
  Flow(
    "match batch: one deposit against a EUR invoice (kursdifferens inside)",
    flow_match_eur_invoice,
    [customer_payment("invoice", "EUR", "100.00", "1120.00", "2026-03-15", "in")],
  ),
  Flow(
    "match batch: one payment against two supplier invoices",
    flow_match_two_supplier_invoices,
    [supplier_payment("first", "SEK", "800.00", "800.00", "2026-03-16", "out"), supplier_payment("second", "SEK", "1200.00", "1200.00", "2026-03-16", "out")],
  ),
  Flow(
    "voucher link: a EUR customer invoice settled by a SEK voucher (kursdifferens verifikat)",
    flow_link_eur_customer_invoice,
    [customer_payment("invoice", "EUR", "1000.00", None, "2026-03-17", None)],
  ),
  Flow("voucher link: a SEK customer invoice (no verifikat of its own)", flow_link_sek_customer_invoice, []),
  Flow(
    "voucher link: a EUR supplier invoice paid by a SEK voucher (kursdifferens verifikat)",
    flow_link_eur_supplier_invoice,
    [supplier_payment("invoice", "EUR", "1000.00", None, "2026-03-19", None)],
  ),
  Flow("utlägg payout: two claims repaid in one transfer", flow_payout_two_claims, [payout("first", "500.00"), payout("second", "300.00")]),
  Flow("utlägg payout matched to its bank transfer", flow_payout_matched, [payout("claim", "265.00", "2026-03-21", "out")]),
  Flow(
    "IB correction with cascade: the next year IB replaced in SQL",
    flow_ib_cascade,
    # The corrected 2026 IB and the storno of the old one are the port's (step 2h); the 2027 replacement and its storno
    # are the SQL cascade's.
    [
      ib(0, "period2026", "2026-01-01", port=True),
      ib(1, "period2026", "", storno=True, port=True),
      ib(2, "period2027", "2027-01-01"),
      ib(3, "period2027", "", storno=True),
    ],
  ),
]
# The flows whose doors are ported (at the previous pin): all but the IB correction, which is last.
PORTED_FLOWS = FLOWS[:-1]
# Flows the doors at the previous pin answer differently; they still run in the halves, so the voucher numbers after
# them hold, and their dumps are compared by the whole cases. bulk_book refuses rows dated apart from the posted
# verifikat they link to (BULK_BOOK_DATE_MISMATCH), which the pin allows; match_transaction_batch calls
# match_batch_allocate without the user, which the service door refuses (BATCH_UNAUTHORIZED, FOLLOWUPS).
AHEAD_OF_THE_PORT = {
  "bulk book: two rows linked to a posted verifikat (no new verifikat)",
  "match batch: one deposit against two customer invoices",
  "match batch: one deposit against a EUR invoice (kursdifferens inside)",
  "match batch: one payment against two supplier invoices",
}
# Flows whose verifikat equal the fixture's at the previous pin but whose outcome does not: the voucher links answer no
# voucherRemaining before invoicing's voucher-matching deltas.
# Flows whose verifikat equal the fixture's but whose call body does not: bulk_book sends no commit method ('bulk_accept'
# at the pin).
BODIES_AHEAD_OF_THE_PORT = {
  "bulk book: a samlingsverifikat of two bank fees, own lines",
  "bulk book: three bank fees through a company template, one line per row",
}
OUTCOMES_AHEAD_OF_THE_PORT = {
  "voucher link: a EUR customer invoice settled by a SEK voucher (kursdifferens verifikat)",
  "voucher link: a SEK customer invoice (no verifikat of its own)",
  "voucher link: a EUR supplier invoice paid by a SEK voucher (kursdifferens verifikat)",
}


# -- The dump -----------------------------------------------------------------------------------------------------

DUMP_SQL = """
  SELECT je.voucher_series, je.voucher_number, je.entry_date::text AS entry_date, je.description,
         je.source_type, je.status, r.voucher_number AS reverses_voucher,
         coalesce((
           SELECT jsonb_agg(jsonb_build_object(
                    'account_number', l.account_number,
                    'debit_amount', trim_scale(l.debit_amount)::text,
                    'credit_amount', trim_scale(l.credit_amount)::text,
                    'currency', l.currency,
                    'amount_in_currency', trim_scale(l.amount_in_currency)::text,
                    'line_description', l.line_description,
                    'dimensions', l.dimensions)
                  ORDER BY l.account_number, l.debit_amount, l.credit_amount, l.line_description)
             FROM journal_entry_lines l
            WHERE l.journal_entry_id = je.id
         ), '[]'::jsonb) AS lines
    FROM journal_entries je
    LEFT JOIN journal_entries r ON r.id = je.reverses_id
   WHERE je.company_id = CAST(:c AS uuid) AND je.id = ANY(CAST(:ids AS uuid[]))
   ORDER BY je.voucher_series, je.voucher_number, je.created_at
"""


async def dump_entries(session: AsyncSession, company_id: str, entry_ids: list[str]) -> list[dict[str, Any]]:
  """The verifikat a flow wrote, normalised: no ids, no timestamps, lines as a set."""
  return [dict(row) for row in (await session.execute(text(DUMP_SQL), {"c": company_id, "ids": entry_ids})).mappings().all()]


async def seed_all(session: AsyncSession, calls: Calls) -> Seed:
  seeded = await seed_company(session)
  user_id, company_id = seeded.user_id, seeded.company_id
  await set_active_company(session, user_id, company_id)
  await session.execute(
    text("""
      INSERT INTO company_settings (user_id, company_id, entity_type, accounting_method, vat_registered)
      VALUES (:u, :c, 'aktiebolag', 'accrual', true)
      ON CONFLICT (company_id) DO UPDATE SET entity_type = 'aktiebolag', accounting_method = 'accrual', vat_registered = true
    """),
    {"u": user_id, "c": company_id},
  )
  period_2027 = await insert_fiscal_period(session, user_id, company_id, period_start=date(2027, 1, 1), period_end=date(2027, 12, 31), name="2027")
  await session.execute(
    text("""
      INSERT INTO chart_of_accounts
        (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance, is_active)
      VALUES (:u, :c, '1930', 'Företagskonto', 1, 'asset', 'debit', true),
             (:u, :c, '1510', 'Kundfordringar', 1, 'asset', 'debit', true),
             (:u, :c, '2440', 'Leverantörsskulder', 2, 'liability', 'credit', true),
             (:u, :c, '2893', 'Skuld till aktieägare', 2, 'liability', 'credit', true),
             (:u, :c, '6570', 'Bankkostnader', 6, 'expense', 'debit', true)
    """),
    {"u": user_id, "c": company_id},
  )
  customer_id = await scalar(
    session,
    "INSERT INTO customers (user_id, company_id, name, customer_type) VALUES (:u, :c, 'Kund AB', 'swedish_business') RETURNING id::text",
    u=user_id,
    c=company_id,
  )
  supplier_id = await scalar(
    session,
    """
    INSERT INTO suppliers (user_id, company_id, name, supplier_type, default_currency)
    VALUES (:u, :c, 'Leverantör AB', 'swedish_business', 'SEK') RETURNING id::text
    """,
    u=user_id,
    c=company_id,
  )
  template_id = await scalar(
    session,
    """
    INSERT INTO booking_template_library (company_id, created_by, name, category, lines)
    VALUES (:c, :u, 'Bankavgift', 'other', CAST(:lines AS jsonb)) RETURNING id::text
    """,
    c=company_id,
    u=user_id,
    lines=json.dumps(
      [
        {"account": "6570", "label": "Bankavgift", "side": "debit", "type": "business"},
        {"account": "1930", "label": "Bank", "side": "credit", "type": "settlement"},
      ]
    ),
  )
  return Seed(
    session,
    calls,
    str(user_id),
    str(company_id),
    {"2026": str(seeded.fiscal_period_id), "2027": str(period_2027)},
    customer_id,
    supplier_id,
    template_id,
  )


@dataclass
class FlowRun:
  seed: Seed
  dumps: list[dict[str, Any]]
  posted: list[Posted]


async def run_flows(session: AsyncSession, calls: Calls, flows: list[Flow] = FLOWS) -> FlowRun:
  seed = await seed_all(session, calls)
  dumps: list[dict[str, Any]] = []
  posted: list[Posted] = []
  for flow in flows:
    result = await flow.run(seed)
    entries = await dump_entries(session, seed.company_id, result.entry_ids)
    assert len(entries) == len(result.entry_ids), f"{flow.name}: one dump row per verifikat"
    posted.append(result)
    dumps.append({"flow": flow.name, "outcomes": result.outcomes, "entries": entries, "rpc": rpc_record(seed, result.rpc)})
  return FlowRun(seed, dumps, posted)


def fixture() -> dict[str, Any]:
  return json.loads(FIXTURE.read_text(encoding="utf-8"))


def booked(dumps: list[dict[str, Any]]) -> list[dict[str, Any]]:
  return [{"flow": d["flow"], "outcomes": d["outcomes"], "entries": d["entries"]} for d in dumps]


def _trimmed(amount: str | None) -> str | None:
  return None if amount is None else format(Decimal(amount).normalize(), "f")


def booked_by_value(dumps: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """The verifikat with every amount at its value: numeric keeps the scale each writer gave it ('300.0000000000000000'
  from the SQL function's division, '800.00' from round()), and the Python ports write other scales; the dump trims
  them (trim_scale) and the fixture's are trimmed the same way here."""
  return [
    {
      **d,
      "entries": [
        {
          **e,
          "lines": [{**line, **{k: _trimmed(line[k]) for k in ("debit_amount", "credit_amount", "amount_in_currency")}} for line in e["lines"]],
        }
        for e in d["entries"]
      ],
    }
    for d in dumps
  ]


# -- Shadow and failure-path helpers ------------------------------------------------------------------------------


def canonical(value: Any) -> str:
  """JSON with every object's keys sorted, for comparing as sets."""
  return json.dumps(value, sort_keys=True)


def without_event_params(calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
  return [{"fn": c["fn"], "body": {k: v for k, v in c["body"].items() if k not in ("p_event_ids", "p_event_mode")}} for c in calls]


EVENT_LINKS_SQL = """
  SELECT e.id::text AS id, e.kind, e.category, e.occurred_on::text AS occurred_on,
         e.subject_type, e.subject_id::text AS subject_id, e.party_type, e.party_id::text AS party_id,
         e.currency, e.amount::text AS amount, e.amount_sek::text AS amount_sek, e.tax_amounts, e.evidence,
         e.actor_type, e.mapping_version, e.jurisdiction, e.idempotency_key,
         l.role, l.journal_entry_id::text AS journal_entry_id
    FROM business_events e
    LEFT JOIN business_event_entries l ON l.business_event_id = e.id
   WHERE e.company_id = CAST(:c AS uuid)
   ORDER BY e.created_at
"""


async def event_links(session: AsyncSession, company_id: str) -> list[dict[str, Any]]:
  """Every event of the company, once per link."""
  return [dict(row) for row in (await session.execute(text(EVENT_LINKS_SQL), {"c": company_id})).mappings().all()]


async def link_counts(session: AsyncSession, entry_ids: list[str]) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("""
      SELECT je.id::text AS id, (SELECT count(*)::int FROM business_event_entries l WHERE l.journal_entry_id = je.id) AS links
        FROM journal_entries je WHERE je.id = ANY(CAST(:ids AS uuid[]))
    """),
    {"ids": entry_ids},
  )
  return [dict(row) for row in rows.mappings().all()]


async def last_voucher_number(session: AsyncSession, company_id: str) -> int:
  """How many voucher numbers the company has drawn, over every year and series."""
  return await scalar(session, "SELECT coalesce(sum(last_number), 0)::int FROM voucher_sequences WHERE company_id = CAST(:c AS uuid)", c=company_id)


async def fail_inserts(session: AsyncSession, table: Literal["business_events", "business_event_entries"]) -> Callable[[], Awaitable[None]]:
  """A trigger that refuses every insert into `table`."""
  fn = f"pg_test_sqlp_fail_{table}"
  await session.execute(
    text(f"CREATE OR REPLACE FUNCTION {fn}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'pg-test: % refused', TG_TABLE_NAME; END; $$")
  )
  await session.execute(text(f"CREATE TRIGGER {fn} BEFORE INSERT ON {table} FOR EACH ROW EXECUTE FUNCTION {fn}()"))

  async def restore() -> None:
    await session.execute(text(f"DROP TRIGGER IF EXISTS {fn} ON {table}"))
    await session.execute(text(f"DROP FUNCTION IF EXISTS {fn}()"))

  return restore


async def prepare_doors(seed: Seed, n: int) -> list[tuple[str, Callable[[], Awaitable[bool]]]]:
  """One fresh booking per door, answering whether it booked: a bulk booking, a batch allocation, both voucher links
  (EUR invoices settled at another rate: a kursdifferens verifikat each), an utlägg payout and the IB cascade (in its
  storno mode, as correct_opening_balances runs it after the base correction; it replaces the 2027 IB: two verifikat).
  Records are made with the port off; `n` keeps each round's numbers apart."""
  day = f"2026-04-{10 + n:02d}"
  # Amounts of their own per round: the booking-time duplicate guard refuses a row like one booked days before.
  fee_a = 10 + 3 * n
  fee_b = 15 + 5 * n
  a = await insert_tx(seed, date_=day, description=f"Avgift {n}a", amount=-fee_a)
  b = await insert_tx(seed, date_=day, description=f"Avgift {n}b", amount=-fee_b)
  due = 400 + 7 * n
  invoice = await customer_invoice(seed, number=f"F-9{n}01", currency="SEK", rate=None, total=due, total_sek=due)
  deposit = await insert_tx(seed, date_=day, description=f"Inbetalning {n}", amount=due)
  eur_invoice = await customer_invoice(seed, number=f"F-9{n}02", currency="EUR", rate=11.5, total=100, total_sek=1150)
  eur_voucher = await as_owner(lambda: posted_voucher(seed, date_=day, description=f"Inbetalning F-9{n}02", debit="1930", credit="1510", amount=1120))
  eur_supplier_invoice = await supplier_invoice(seed, number=f"LF-9{n}03", currency="EUR", rate=11.5, total=100)
  eur_payment = await as_owner(lambda: posted_voucher(seed, date_=day, description=f"Betalning LF-9{n}03", debit="2440", credit="1930", amount=1120))
  claim = await expense_claim(seed, description=f"Utlägg {n}", date_=day, amount=120)

  async def bulk_door() -> bool:
    outcome = await bulk(
      seed,
      {
        "tx_ids": [a, b],
        "entry_description": f"Bankavgifter {n}",
        "manual_lines": [
          {"account_number": "6570", "debit_amount": fee_a + fee_b, "credit_amount": 0, "currency": "SEK"},
          {"account_number": "1930", "debit_amount": 0, "credit_amount": fee_a + fee_b, "currency": "SEK"},
        ],
      },
    )
    return outcome["ok"]

  async def match_door() -> bool:
    return (await match(seed, deposit, [{"kind": "customer_invoice", "invoice_id": invoice, "amount": due}]))["ok"]

  async def link_door() -> bool:
    return outcome_of(await link_invoice(seed, eur_invoice, eur_voucher))["ok"]

  async def supplier_link_door() -> bool:
    return outcome_of(await link_supplier_invoice(seed, eur_supplier_invoice, eur_payment))["ok"]

  async def payout_door() -> bool:
    return outcome_of(await pay_out(seed, {"claim_ids": [claim], "payout_date": day, "cash_account": "1930"}))["ok"]

  async def cascade_door() -> bool:
    result = await owner_session(
      seed,
      lambda: sie_service.cascade_opening_balance_correction(
        seed.session, seed.company_id, seed.user_id, base_period_start="2026-01-01", deltas={"1930": -100, "2091": 100}, lock_date=None, log=LOG
      ),
    )
    return len(result["corrected"]) == 1

  return [
    ("bulk_book_transactions", bulk_door),
    ("match_batch_allocate", match_door),
    ("link_invoice_to_voucher", link_door),
    ("link_supplier_invoice_to_voucher", supplier_link_door),
    ("create_expense_payout_batch", payout_door),
    ("commit_opening_balance_replacement", cascade_door),
  ]


@pytest.fixture
def posting_events(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[str], None]]:
  """vi.stubEnv('POSTING_EVENTS', mode): the environment variable the TS's postingEventsMode read."""
  yield lambda mode: monkeypatch.setenv("POSTING_EVENTS", mode)


class TestPostingParitySqlProducers:
  async def test_books_the_ported_flows_exactly_as_before_the_move_with_posting_events_off(
    self, session: AsyncSession, rpc_calls: Calls, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.delenv("POSTING_EVENTS", raising=False)
    run = await run_flows(session, rpc_calls, PORTED_FLOWS)
    expected = booked(fixture()["dumps"][: len(PORTED_FLOWS)])

    def half(dumps: list[dict[str, Any]]) -> list[dict[str, Any]]:
      return [{**d, "outcomes": None} if d["flow"] in OUTCOMES_AHEAD_OF_THE_PORT else d for d in booked_by_value(dumps) if d["flow"] not in AHEAD_OF_THE_PORT]

    assert half(booked(run.dumps)) == half(expected)

    # The calls to the six functions, where the doors at the previous pin send the pin's body.
    def bodies(dumps: list[dict[str, Any]]) -> dict[str, Any]:
      return {d["flow"]: bulk_lines_as_set(d["rpc"]) for d in dumps if d["flow"] not in AHEAD_OF_THE_PORT | BODIES_AHEAD_OF_THE_PORT}

    assert bodies(run.dumps) == bodies(fixture()["dumps"][: len(PORTED_FLOWS)])
    assert all(d["rpc"] for d in run.dumps if d["flow"] not in AHEAD_OF_THE_PORT)

  async def test_off_writes_no_business_event_for_the_ported_flows(self, session: AsyncSession, rpc_calls: Calls, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("POSTING_EVENTS", raising=False)
    run = await run_flows(session, rpc_calls, PORTED_FLOWS)
    assert await event_links(session, run.seed.company_id) == []
    for posted in run.posted:
      for call in posted.rpc:
        assert "p_event_ids" not in call["body"]

  @pytest.mark.needs_stub(ALL)
  async def test_books_the_flows_exactly_as_before_the_move_with_posting_events_off(
    self, session: AsyncSession, rpc_calls: Calls, posting_events: Callable[[str], None]
  ) -> None:
    posting_events("off")
    run = await run_flows(session, rpc_calls)
    assert bulk_lines_as_set({"dumps": booked_by_value(run.dumps)}) == bulk_lines_as_set({"dumps": booked_by_value(fixture()["dumps"])})

  @pytest.mark.needs_stub(ALL)
  async def test_off_writes_no_business_event(self, session: AsyncSession, rpc_calls: Calls, posting_events: Callable[[str], None]) -> None:
    posting_events("off")
    run = await run_flows(session, rpc_calls)
    assert await event_links(session, run.seed.company_id) == []
    for posted in run.posted:
      for call in posted.rpc:
        assert "p_event_ids" not in call["body"]

  @pytest.mark.needs_stub(f"{ALL}, {POSTING_MODE}")
  async def test_books_the_same_with_shadow_sends_only_the_event_ids_on_top_and_links_every_sql_verifikat_to_its_events(
    self, session: AsyncSession, rpc_calls: Calls, posting_events: Callable[[str], None]
  ) -> None:
    posting_events("off")
    off = await run_flows(session, rpc_calls)
    posting_events("shadow")
    shadow = await run_flows(session, rpc_calls)

    # Verifikat and outcomes: as off, as the fixture.
    assert booked(shadow.dumps) == booked(off.dumps)
    assert booked_by_value(booked(shadow.dumps)) == booked_by_value(booked(fixture()["dumps"]))

    # Requests: the same, plus only the two event parameters.
    for i, flow in enumerate(FLOWS):
      assert bulk_lines_as_set(rpc_record(shadow.seed, without_event_params(shadow.posted[i].rpc))) == bulk_lines_as_set(off.dumps[i]["rpc"]), flow.name

    seed = shadow.seed
    links = await event_links(session, seed.company_id)
    # Every event the doors recorded is linked: none stands alone.
    assert [link for link in links if link["journal_entry_id"] is None] == []
    today = await scalar(session, "SELECT (now() AT TIME ZONE 'Europe/Stockholm')::date::text")
    for i, flow in enumerate(FLOWS):
      posted = shadow.posted[i]
      names = {
        seed.customer_id: "customer",
        seed.supplier_id: "supplier",
        seed.periods["2026"]: "period2026",
        seed.periods["2027"]: "period2027",
        **{record_id: name for name, record_id in posted.refs.items()},
      }
      in_flow = [link for link in links if link["journal_entry_id"] in posted.entry_ids]
      by_event: dict[str, list[dict[str, Any]]] = {}
      for link in in_flow:
        by_event.setdefault(link["id"], []).append(link)
      actual = []
      for rows in by_event.values():
        e = rows[0]
        assert len({r["role"] for r in rows}) == 1, flow.name
        assert {k: e[k] for k in ("category", "tax_amounts", "jurisdiction", "actor_type", "idempotency_key")} == {
          "category": None,
          "tax_amounts": [],
          "jurisdiction": "SE",
          "actor_type": "user",
          "idempotency_key": None,
        }, flow.name
        actual.append(
          {
            "kind": e["kind"],
            "role": e["role"],
            "entries": sorted(posted.entry_ids.index(r["journal_entry_id"]) for r in rows),
            "subject": [e["subject_type"], names.get(e["subject_id"], e["subject_id"])],
            "party": [e["party_type"], names.get(e["party_id"], e["party_id"])] if e["party_type"] else None,
            "currency": e["currency"],
            "amount": e["amount"],
            "amount_sek": e["amount_sek"],
            "occurred_on": "today" if e["occurred_on"] == today else e["occurred_on"],
            "link_basis": e["evidence"].get("link_basis"),
            "direction": e["evidence"].get("direction"),
            "template": e["evidence"].get("template_id") == seed.template_id,
            "mapping": e["mapping_version"].split("@")[0] if e["mapping_version"] else None,
          }
        )
      assert sorted(map(canonical, actual)) == sorted(canonical(event.expected()) for event in flow.events), flow.name

      # The functions got exactly their events' ids, in the doors' order, and the mode; a function that drafted nothing
      # got none.
      sql_events = [event for event in flow.events if not event.port]
      if not sql_events:
        for call in posted.rpc:
          assert "p_event_ids" not in call["body"], flow.name
        continue
      assert [call["body"].get("p_event_mode") for call in posted.rpc] == ["shadow"] * len(posted.rpc), flow.name
      sent = [event_id for call in posted.rpc for event_id in call["body"].get("p_event_ids") or []]
      linked_to_sql = {link["id"] for link in in_flow if any(posted.entry_ids.index(link["journal_entry_id"]) in event.entries for event in sql_events)}
      assert set(sent) == linked_to_sql, flow.name
      assert len(sent) == len(sql_events), flow.name

    # The cascade's ids by position: 1 the new IB, 2 the storno.
    cascade = shadow.posted[-1]
    ids = cascade.rpc[0]["body"]["p_event_ids"]
    first = next(link for link in links if link["id"] == ids[0])
    second = next(link for link in links if link["id"] == ids[1])
    assert (first["journal_entry_id"], first["role"], first["kind"]) == (cascade.entry_ids[2], "produced", "ledger.opening_balance")
    assert (second["journal_entry_id"], second["role"], second["kind"]) == (cascade.entry_ids[3], "reversal", "ledger.storno")

  @pytest.mark.needs_stub(f"{ALL}, {POSTING_MODE}")
  async def test_through_every_door_shadow_books_past_a_refused_event_or_link_and_strict_books_nothing_and_draws_no_number(
    self, session: AsyncSession, rpc_calls: Calls, posting_events: Callable[[str], None]
  ) -> None:
    seed = await seed_all(session, rpc_calls)
    # The cascade door needs a 2027 IB to replace (set as the dashboard does).
    posting_events("off")
    opening = await set_ib(seed, seed.periods["2027"], IB_2027)
    assert outcome_of(opening)["ok"] is True, opening

    phases: list[tuple[Literal["shadow", "strict"], Literal["business_events", "business_event_entries"] | None, bool]] = [
      ("shadow", "business_event_entries", True),
      ("shadow", "business_events", True),
      ("strict", "business_event_entries", False),
      ("strict", "business_events", False),
      ("strict", None, True),
    ]
    for n, (mode, refuse, books) in enumerate(phases):
      label = f"{mode}, {refuse or 'nothing'} refused"
      posting_events("off")
      doors = await prepare_doors(seed, n)
      posting_events(mode)
      restore = await fail_inserts(session, refuse) if refuse else None
      before = await company_entry_ids(seed)
      drawn = await last_voucher_number(session, seed.company_id)
      outcomes: list[tuple[str, bool]] = []
      try:
        for name, door in doors:
          outcomes.append((name, await door()))
      finally:
        if restore:
          await restore()
      assert outcomes == [(name, books) for name, _ in doors], label
      fresh = [entry_id for entry_id in await company_entry_ids(seed) if entry_id not in before]
      if not books:
        # Nothing booked, no number drawn: every door stopped before commit_journal_entry.
        assert fresh == [], label
        assert await last_voucher_number(session, seed.company_id) == drawn, label
        continue
      # One verifikat per door, numbered in sequence.
      assert len(fresh) == len(doors) + 1, label
      assert await last_voucher_number(session, seed.company_id) == drawn + len(doors) + 1, label
      counts = await link_counts(session, fresh)
      if refuse:
        assert [c for c in counts if c["links"] > 0] == [], label
      else:
        assert [c for c in counts if c["links"] == 0] == [], label

    series = (
      await session.execute(
        text("SELECT DISTINCT fiscal_period_id::text, voucher_series FROM voucher_sequences WHERE company_id = CAST(:c AS uuid)"), {"c": seed.company_id}
      )
    ).all()
    assert len(series) > 1
    for fiscal_period_id, voucher_series in series:
      assert await detect_voucher_gaps(session, seed.company_id, fiscal_period_id, voucher_series) == [], f"{voucher_series} {fiscal_period_id}"
