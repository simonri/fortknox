"""Port of src/lib/posting/__tests__/sql-posting-doors.rpc-input.test.ts: the callers of the engine's SQL posting doors
move behind the posting port, and every request a door sends its SQL function (the function's name and every parameter)
stays what the committed fixture (tests/fixtures/sql-posting-doors.rpc-input.json, taken before the move) recorded, in
every POSTING_EVENTS mode. The SQL functions are Python here, so a request is the function's arguments under their p_*
names, with the actor the function reads from its scope.

What runs now:
- the fixture's own case (each of the eight functions, event ids only where a verifikat is drafted);
- each producer that is ported, its function replaced by the scenario's answer, on seeded rows with POSTING_EVENTS off:
  its request and its answer are the fixture's, less what its own delta still brings (AHEAD);
- those requests again through the port's commit_sql_posting: the port, the adapter and the engine door hand the
  function exactly the recorded request.

The whole case (every scenario in every mode) waits for the producers at the pin: they call the port in their own
modules' deltas (PRODUCERS), the engine doors take the event ids with them, and the IB cascade and the two asset doors
are stubs of sie and closing.
"""

import inspect
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
import structlog
from api.bookkeeping import posting_port
from api.bookkeeping.actor_context import CommitActor, get_actor, run_with_actor
from api.expenses import claims_service, payout_batch_rpc
from api.invoices import supplier_voucher_matching, voucher_matching
from api.money import to_double
from api.reconciliation import match_batch_allocate
from api.reconciliation import service as reconciliation_service
from api.settings import settings
from api.supplier_invoices import service as supplier_invoices_service
from api.supplier_invoices import voucher_settlement_rpc
from api.tests.bookkeeping.link_rows import Books, open_books
from api.tests.bookkeeping.posting_port_doubles import accept_event_writes, events_of, refuse_event_writes
from api.transactions import bulk_book, match_batch
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE: dict[str, list[dict[str, Any]]] = json.loads((Path(__file__).parent.parent / "fixtures" / "sql-posting-doors.rpc-input.json").read_text())

SQL_POSTING_FUNCTIONS = {
  "bulk_book_transactions",
  "match_batch_allocate",
  "link_invoice_to_voucher",
  "link_supplier_invoice_to_voucher",
  "create_expense_payout_batch",
  "commit_opening_balance_replacement",
  "commit_asset_depreciation",
  "commit_asset_disposal",
}
PRODUCERS = ", ".join(
  (
    "files:src/lib/transactions/bulk-book.ts",
    "files:src/lib/transactions/match-batch.ts",
    "files:src/lib/invoices/voucher-matching.ts",
    "files:src/lib/invoices/supplier-voucher-matching.ts",
    "files:src/lib/expenses/expense-claims-service.ts",
    "api.sie.service.cascade_opening_balance_correction",
    "api.closing.service.commit_annual_postings",
    "api.closing.service.dispose_asset",
  )
)

COMPANY = "00000000-0000-4000-8000-00000000c001"
USER = "00000000-0000-4000-8000-00000000a001"
TX_1 = "00000000-0000-4000-8000-0000000b0001"
TX_2 = "00000000-0000-4000-8000-0000000b0002"
INVOICE_1 = "00000000-0000-4000-8000-0000000d0001"
INVOICE_2 = "00000000-0000-4000-8000-0000000d0002"
CUSTOMER = "00000000-0000-4000-8000-0000000e0001"
SUPPLIER_INVOICE = "00000000-0000-4000-8000-0000000d0101"
SUPPLIER = "00000000-0000-4000-8000-0000000e0101"
VOUCHER = "00000000-0000-4000-8000-000000009001"
CLAIM_1 = "00000000-0000-4000-8000-0000000c1001"
CLAIM_2 = "00000000-0000-4000-8000-0000000c1002"
EMPLOYEE = "00000000-0000-4000-8000-0000000e0201"
LOG = structlog.get_logger("test")

# The modules a producer (or the engine door it calls at the pin) reaches each function through.
FUNCTIONS: dict[str, tuple[tuple[Any, str], ...]] = {
  "bulk_book_transactions": ((bulk_book, "bulk_book_transactions_rpc"),),
  "match_batch_allocate": ((reconciliation_service, "match_batch_allocate"), (match_batch_allocate, "match_batch_allocate")),
  "link_invoice_to_voucher": ((voucher_matching, "link_invoice_to_voucher_rpc"),),
  "link_supplier_invoice_to_voucher": (
    (supplier_invoices_service, "link_supplier_invoice_to_voucher"),
    (voucher_settlement_rpc, "link_supplier_invoice_to_voucher"),
  ),
  "create_expense_payout_batch": ((payout_batch_rpc, "create_expense_payout_batch"),),
}
# The parameters the doors name only when they send them (Accounted's bodies leave them out otherwise).
OPTIONAL = {"p_event_ids", "p_event_mode", "p_amount", "p_link_basis", "p_fee_lines", "p_cash_lines", "p_debt_lines"}
# A parameter the Python function names otherwise.
RENAMED = {"match_batch_allocate": {"transaction_id": "tx_id"}}


def plain(value: Any) -> Any:
  """A value as the request body carried it."""
  if isinstance(value, UUID):
    return str(value)
  if isinstance(value, Decimal):
    return to_double(value)
  if isinstance(value, date):
    return value.isoformat()
  if isinstance(value, dict):
    return {key: plain(item) for key, item in value.items()}
  if isinstance(value, list | tuple):
    return [plain(item) for item in value]
  return value


@dataclass
class Sql:
  """The SQL functions, each answering what the scenario says and keeping its requests."""

  answers: dict[str, Any] = field(default_factory=dict)
  requests: list[list[Any]] = field(default_factory=list)

  def take(self) -> list[list[Any]]:
    taken, self.requests = self.requests, []
    return taken


@pytest.fixture
def sql(monkeypatch: pytest.MonkeyPatch) -> Sql:
  recorded = Sql()

  def recorder(name: str, original: Any) -> Callable[..., Awaitable[Any]]:
    signature = inspect.signature(original)

    async def call(*args: Any, **kwargs: Any) -> Any:
      bound = signature.bind(*args, **kwargs)
      bound.apply_defaults()
      request = {f"p_{RENAMED.get(name, {}).get(key, key)}": plain(value) for key, value in bound.arguments.items() if key != "session"}
      actor = get_actor()
      request |= {"p_actor_type": actor.type if actor else None, "p_actor_label": actor.label if actor else None}
      unnamed = {key for key in OPTIONAL & request.keys() if request[key] == signature.parameters[key.removeprefix("p_")].default}
      recorded.requests.append([name, {key: value for key, value in request.items() if key not in unnamed}])
      return recorded.answers[name]

    return call

  for name, places in FUNCTIONS.items():
    for module, attribute in places:
      monkeypatch.setattr(module, attribute, recorder(name, getattr(module, attribute)))
  return recorded


@pytest_asyncio.fixture
async def books(session: AsyncSession) -> Books:
  books = await open_books(session)
  books.company = UUID(COMPANY)
  return books


type Producer = Callable[[Books], Awaitable[Any]]


async def bank_rows(books: Books, *rows: tuple[str, int, str]) -> None:
  for id_, amount, description in rows:
    await books.put("transactions", id_, twin=False, user_id=USER, amount=amount, amount_sek=amount, currency="SEK", description=description, date="2026-03-31")


async def invoice(books: Books, id_: str, **columns: Any) -> None:
  await books.put("invoices", id_, twin=False, customer_id=CUSTOMER, document_type="invoice", **{"paid_amount": 0, **columns})


async def supplier_invoice(books: Books) -> None:
  await books.put(
    "supplier_invoices", SUPPLIER_INVOICE, twin=False, supplier_id=SUPPLIER, currency="EUR", total=80, paid_amount=0, remaining_amount=80, status="registered"
  )


async def voucher(books: Books, entry_date: str) -> None:
  await books.put(
    "journal_entries",
    VOUCHER,
    twin=False,
    entry_date=entry_date,
    description="Verifikat",
    source_type="manual",
    status="posted",
    fiscal_period_id=VOUCHER,
    voucher_number=3,
  )


async def bulk_new(books: Books) -> Any:
  await bank_rows(books, (TX_1, -300, "Bankavgift mars"), (TX_2, -200, "Bankavgift kort"))
  for number in ("6570", "1930"):
    await books.put(
      "chart_of_accounts",
      twin=False,
      account_number=number,
      account_name=number,
      account_class=int(number[0]),
      account_group=number[:2],
      account_type="asset",
      normal_balance="debit",
      is_active=True,
    )
  body = {
    "tx_ids": [TX_1, TX_2],
    "entry_description": "Bankavgifter mars",
    "manual_lines": [
      {"account_number": "6570", "debit_amount": 500, "credit_amount": 0, "currency": "SEK", "line_description": "Bankavgifter"},
      {"account_number": "1930", "debit_amount": 0, "credit_amount": 500, "currency": "SEK"},
    ],
  }
  return await bulk_book.bulk_book_transactions(books.session, COMPANY, USER, LOG, body)


async def bulk_link(books: Books) -> Any:
  await bank_rows(books, (TX_1, -300, "Stripe"), (TX_2, -200, "Stripe"))
  body = {"tx_ids": [TX_1, TX_2], "existing_journal_entry_id": VOUCHER}
  return await bulk_book.bulk_book_transactions(books.session, COMPANY, USER, LOG, body)


async def match_two(books: Books) -> Any:
  await bank_rows(books, (TX_1, 1750, "Inbetalning"))
  await invoice(books, INVOICE_1, currency="SEK", remaining_amount=1250, total=1250)
  await invoice(books, INVOICE_2, currency="SEK", remaining_amount=500, total=500)
  allocations = [
    {"kind": "customer_invoice", "invoice_id": INVOICE_1, "amount": 1250},
    {"kind": "customer_invoice", "invoice_id": INVOICE_2, "amount": 500},
  ]
  return await match_batch.match_transaction_batch(books.session, COMPANY, USER, LOG, TX_1, {"allocations": allocations})


async def link_eur(books: Books) -> Any:
  await invoice(books, INVOICE_1, currency="EUR", total=100, remaining_amount=100)
  await voucher(books, "2026-05-04")
  return await voucher_matching.link_invoice_to_voucher(books.session, USER, COMPANY, invoice_id=INVOICE_1, journal_entry_id=VOUCHER, notes="Länkad")


async def link_sek(books: Books) -> Any:
  await invoice(books, INVOICE_1, currency="SEK", total=1250, remaining_amount=1250)
  await voucher(books, "2026-05-04")
  return await voucher_matching.link_invoice_to_voucher(books.session, USER, COMPANY, invoice_id=INVOICE_1, journal_entry_id=VOUCHER)


async def supplier_eur(books: Books) -> Any:
  await supplier_invoice(books)
  await voucher(books, "2026-05-06")
  return await supplier_voucher_matching.link_supplier_invoice_to_voucher(
    books.session, USER, COMPANY, supplier_invoice_id=SUPPLIER_INVOICE, journal_entry_id=VOUCHER, notes="Auto-länkad"
  )


async def supplier_share(books: Books) -> Any:
  await supplier_invoice(books)
  await voucher(books, "2026-05-06")
  link: Any = supplier_voucher_matching.link_supplier_invoice_to_voucher
  return await link(books.session, USER, COMPANY, supplier_invoice_id=SUPPLIER_INVOICE, journal_entry_id=VOUCHER, amount=40)


async def payout(books: Books) -> Any:
  for id_, amount in ((CLAIM_1, 450), (CLAIM_2, 120.5)):
    await books.put(
      "expense_claims",
      id_,
      twin=False,
      employee_id=EMPLOYEE,
      expense_account="5810",
      claimant_name="Anställd",
      amount_sek=amount,
      status="registered",
      description="Utlägg",
      expense_date="2026-05-20",
    )
  input_ = {"claim_ids": [CLAIM_1, CLAIM_2, CLAIM_1], "payout_date": "2026-06-10", "cash_account": "1930", "notes": "Utlägg maj", "transaction_id": TX_1}
  return await claims_service.create_payout_batch(books.session, COMPANY, USER, input_)


def link_answer(**answer: Any) -> dict[str, Any]:
  return {"ok": True, "journal_entry_id": VOUCHER, "fx_journal_entry_id": None, **answer}


BULK = {"ok": True, "voucher_series": "A", "linked_tx_count": 2, "tx_sum": -500, "docs_linked": 0}
CUSTOMER_LINK = {"payment_id": "pay-1", "payment_date": "2026-05-04"}

# The scenarios in the fixture's order: the producer, and what its SQL function answers.
SCENARIOS: list[tuple[Producer, dict[str, Any]]] = [
  (bulk_new, {**BULK, "mode": "create_new", "journal_entry_id": "je-bulk", "voucher_number": 7}),
  (bulk_link, {**BULK, "mode": "link_existing", "journal_entry_id": VOUCHER, "voucher_number": 3}),
  (
    match_two,
    {
      "ok": True,
      "tx_id": TX_1,
      "journal_entry_id": "je-batch",
      "voucher_series": "A",
      "voucher_number": 12,
      "allocations": [],
      "total_allocated": 1750,
      "leftover": 0,
    },
  ),
  (
    link_eur,
    link_answer(**CUSTOMER_LINK, invoice_status="paid", paid_amount=100, remaining_amount=0, payment_amount=100, currency="EUR", fx_journal_entry_id="je-fx"),
  ),
  (link_sek, link_answer(**CUSTOMER_LINK, invoice_status="partially_paid", paid_amount=1000, remaining_amount=250, payment_amount=1000, currency="SEK")),
  (
    supplier_eur,
    link_answer(
      payment_id="spay-1", invoice_status="paid", paid_amount=80, remaining_amount=0, payment_amount=80, fx_journal_entry_id="je-fx", voucher_remaining=0
    ),
  ),
  (
    supplier_share,
    link_answer(payment_id="spay-1", invoice_status="partially_paid", paid_amount=40, remaining_amount=40, payment_amount=40, voucher_remaining=60),
  ),
  (payout, {"ok": True, "batch_id": "batch-1", "journal_entry_id": "je-payout", "voucher_number": 19, "total_sek": 570.5, "claim_count": 2}),
]
# What a producer's own delta still brings: (the request's parameters, the answer's keys) at the pin.
AHEAD: dict[str, tuple[set[str], set[str]]] = {
  "bulk_book_transactions": ({"p_commit_method"}, set()),
  "match_batch_allocate": ({"p_user_id"}, set()),
  "link_invoice_to_voucher": (set(), {"saleJournalEntryId", "voucherRemaining"}),
  "link_supplier_invoice_to_voucher": (set(), {"registrationJournalEntryId", "voucherRemaining"}),
}
DOORS = [pytest.param(i, id=producer.__name__) for i, (producer, _) in enumerate(SCENARIOS)]
# supplier_share states an amount, which its producer (invoicing's supplier-voucher-matching.ts) takes with its delta.
PORTED = [param for param in DOORS if param.id != "supplier_share"]


def answer_of(outcome: Any) -> Any:
  """A producer's answer as the TS returned it."""
  if isinstance(outcome, dict):
    return plain({**outcome, "ok": True} if "ok" not in outcome else outcome)
  answer = {"ok": outcome.ok, **({"data": outcome.data} if hasattr(outcome, "data") else {"result": outcome.result})}
  return plain(answer) if outcome.ok else plain({"ok": False, "code": outcome.code, "details": outcome.details})


def without(value: dict[str, Any], keys: set[str]) -> dict[str, Any]:
  return {key: without(item, keys) if isinstance(item, dict) else item for key, item in value.items() if key not in keys}


async def run(sql: Sql, books: Books, index: int) -> tuple[list[list[Any]], Any]:
  producer, answer = SCENARIOS[index]
  sql.answers = dict.fromkeys(SQL_POSTING_FUNCTIONS, answer)
  outcome = await run_with_actor(CommitActor(type="user"), lambda: producer(books))
  return sql.take(), answer_of(outcome)


class TestTheSqlPostingDoorsThroughThePort:
  @pytest.mark.parametrize("index", PORTED)
  async def test_a_ported_producer_sends_its_function_the_recorded_request_with_posting_events_off(
    self, sql: Sql, books: Books, monkeypatch: pytest.MonkeyPatch, index: int
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "")
    recorded = FIXTURE["off"][index]
    [[fn, expected]] = recorded["requests"]
    parameters, keys = AHEAD.get(fn, (set(), set()))
    [[called, request]], answer = await run(sql, books, index)
    assert called == fn
    assert without(request, parameters) == without(expected, parameters)
    assert answer == without(recorded["answer"], keys)
    assert await events_of(books.session, COMPANY) == []

  @pytest.mark.parametrize("mode", ["", "shadow", "strict"])
  @pytest.mark.parametrize("index", DOORS)
  async def test_the_port_the_adapter_and_the_door_hand_the_function_the_recorded_request(
    self, sql: Sql, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, index: int, mode: str
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", mode)
    [[fn, expected]] = FIXTURE["off"][index]["requests"]
    sql.answers = {fn: SCENARIOS[index][1]}
    names = {"p_tx_id": "transaction_id"}
    own = {"p_company_id", "p_user_id", "p_actor_type", "p_actor_label"}
    input_ = {names.get(key, key.removeprefix("p_")): value for key, value in expected.items() if key not in own}
    answer = await run_with_actor(CommitActor(type="user"), lambda: posting_port.commit_sql_posting(session, COMPANY, USER, fn=fn, args=[input_]))
    assert sql.take() == [[fn, expected]]
    assert answer == SCENARIOS[index][1]
    assert await events_of(session, COMPANY) == []

  @pytest.mark.needs_stub(PRODUCERS)
  @pytest.mark.parametrize("label", list(FIXTURE))
  async def test_sends_every_sql_posting_function_exactly_the_requests_it_got_before_the_move(
    self, sql: Sql, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, label: str
  ) -> None:
    """The producers above in one mode. The IB cascade and the asset doors join SCENARIOS and FUNCTIONS when sie and
    closing port them."""
    monkeypatch.setattr(settings, "POSTING_EVENTS", label.split(",")[0])
    for index, recorded in enumerate(FIXTURE[label]):
      async with session.begin_nested() as scenario:
        books = await open_books(session)
        books.company = UUID(COMPANY)
        if label.endswith("refused"):
          await refuse_event_writes(session)
        requests, answer = await run(sql, books, index)
        if label.endswith("refused"):
          await accept_event_writes(session)
        events = [row["id"] for row in await events_of(session, COMPANY)]
        for _, request in requests:
          if "p_event_ids" in request:
            request["p_event_ids"] = [None if id_ is None else f"<event {events.index(id_)}>" for id_ in request["p_event_ids"]]
        assert requests == recorded["requests"], recorded["name"]
        assert answer == recorded["answer"], recorded["name"]
        await scenario.rollback()

  async def test_covers_each_of_the_eight_functions_with_event_ids_in_shadow_and_strict_where_it_drafts_a_verifikat(self) -> None:
    def functions(label: str) -> set[str]:
      return {fn for scenario in FIXTURE[label] for fn, _ in scenario["requests"]}

    def with_ids(label: str) -> set[str]:
      return {fn for scenario in FIXTURE[label] for fn, params in scenario["requests"] if "p_event_ids" in params}

    for label in ("off", "shadow", "strict", "shadow, every event write refused"):
      assert functions(label) == SQL_POSTING_FUNCTIONS, label
    assert with_ids("off") == set()
    assert with_ids("shadow, every event write refused") == set()
    assert with_ids("shadow") == SQL_POSTING_FUNCTIONS - {"commit_asset_depreciation", "commit_asset_disposal"}
    # Strict with every event write refused sends a function nothing whenever an event was to be recorded; what records
    # none goes through: a link to a posted verifikat, a voucher link in kronor or with a stated share, and a disposal
    # that books no verifikat (the register update alone).
    refused = "strict, every event write refused"
    assert functions(refused) == {"bulk_book_transactions", "link_invoice_to_voucher", "link_supplier_invoice_to_voucher", "commit_asset_disposal"}
    assert [scenario["name"] for scenario in FIXTURE[refused] if scenario["requests"]] == [
      "bulk_book_transactions: two bank lines linked to a posted verifikat (no event)",
      "link_invoice_to_voucher: a kronor invoice (no event)",
      "link_supplier_invoice_to_voucher: a stated share of a verifikat that pays several (no event, p_amount)",
      "commit_asset_disposal: a fully written-off asset scrapped for nothing (no verifikat)",
    ]
