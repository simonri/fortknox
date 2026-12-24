"""Port of tests/pg/sql-posting-business-events.pg.test.ts: the posting port's SQL step, Accounted migrations
20261018210000 (the link helper) and 20261018210100 to 20261018210600, where the six SQL posting functions take the
port's event ids and link them to the drafts they write before commit_journal_entry draws the number.

In Fortknox the six are Python ports (db_objects python_service) and so is the helper
(api.common.business_event_links.link_business_events_to_draft, ported early by this chunk), over the kept
business_event_entries_guard. The service-role door is a session with no user, which takes p_user_id.

What runs now:
- the helper's case, in full (its warnings are structlog warnings);
- per scenario, "the old call shape books as before and links nothing", for the seven scenarios whose functions are
  ported (their deltas add p_event_ids / p_event_mode), and with event ids for bulk_book_transactions and
  match_batch_allocate;
- the five-argument link_supplier_invoice_to_voucher call.

What waits: the cases that pass event ids (shadow, a refused link under shadow, strict) need the ports' event
parameters (the deltas of the posting functions still behind, and the posting mode of bookkeeping.api.18); the IB replacement
scenario and the ten-argument call wait for import_export's commit_opening_balance_replacement port.

Not ported, under PLAN 4.1 step 4 (no database roles): the helper's grants case and the grants, SECURITY DEFINER,
search_path and comment of the six. Their one-signature half is asserted as no SQL function left (one definition, the
Python port).
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import journal_rpc
from api.common.business_event_links import link_business_events_to_draft
from api.common.db import DBContext, set_session_context
from api.expenses import payout_batch_rpc
from api.invoices import voucher_matching
from api.reconciliation import match_batch_allocate as match_batch_allocate_module
from api.sie import service as sie_service
from api.supplier_invoices import voucher_settlement_rpc
from api.tests.fixtures.pg import Line, Seeded, insert_draft_journal_entry, insert_fiscal_period, insert_lines, refused, scalar, seed_company
from api.transactions import bulk_book
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio

# The ports' event parameters: the deltas of the posting functions still behind at this pin, and the posting mode.
EVENT_PARAMS = ", ".join(
  (
    "function:bulk_book_transactions",
    "function:link_supplier_invoice_to_voucher",
    "function:create_expense_payout_batch",
    "api.bookkeeping.posting_mode.posting_events_mode",
  )
)
OPENING_BALANCE_REPLACEMENT = "api.sie.service.commit_opening_balance_replacement"


@dataclass(frozen=True, slots=True)
class Company:
  user_id: UUID
  company_id: UUID
  period_id: UUID
  period_2027: UUID
  customer_id: UUID
  supplier_id: UUID

  @property
  def seeded(self) -> Seeded:
    return Seeded(self.user_id, self.company_id, self.period_id)


async def seed(session: AsyncSession) -> Company:
  s = await seed_company(session)
  p = {"u": s.user_id, "c": s.company_id}
  await session.execute(
    text("INSERT INTO company_settings (user_id, company_id, entity_type, accounting_method, vat_registered) VALUES (:u, :c, 'aktiebolag', 'accrual', true)"),
    p,
  )
  period_2027 = await insert_fiscal_period(session, s.user_id, s.company_id, name="2027", period_start=date(2027, 1, 1), period_end=date(2027, 12, 31))
  await session.execute(
    text("""
      INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance, is_active)
      VALUES (:u, :c, '1930', 'Företagskonto', 1, 'asset', 'debit', true),
             (:u, :c, '1510', 'Kundfordringar', 1, 'asset', 'debit', true),
             (:u, :c, '2010', 'Eget kapital', 2, 'equity', 'credit', true),
             (:u, :c, '2440', 'Leverantörsskulder', 2, 'liability', 'credit', true),
             (:u, :c, '2893', 'Skuld till aktieägare', 2, 'liability', 'credit', true),
             (:u, :c, '6570', 'Bankkostnader', 6, 'expense', 'debit', true)
    """),
    p,
  )
  customer_id = await scalar(
    session, "INSERT INTO customers (user_id, company_id, name, customer_type) VALUES (:u, :c, 'Kund AB', 'swedish_business') RETURNING id", **p
  )
  supplier_id = await scalar(
    session,
    """INSERT INTO suppliers (user_id, company_id, name, supplier_type, default_currency)
       VALUES (:u, :c, 'Leverantör AB', 'swedish_business', 'SEK') RETURNING id""",
    **p,
  )
  return Company(s.user_id, s.company_id, s.fiscal_period_id, period_2027, customer_id, supplier_id)


async def insert_event(session: AsyncSession, company_id: UUID, kind: str = "bank.categorized") -> UUID:
  """A business event recorded as the port records it."""
  event_id = uuid4()
  await session.execute(
    text("INSERT INTO business_events (id, company_id, kind, occurred_on) VALUES (:id, :c, :k, '2026-05-05')"), {"id": event_id, "c": company_id, "k": kind}
  )
  return event_id


async def insert_tx(session: AsyncSession, c: Company, amount: int, on: str = "2026-05-05") -> UUID:
  tx_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO transactions (id, company_id, user_id, date, description, amount, currency, category)
      VALUES (:id, :c, :u, CAST(CAST(:d AS text) AS date), 'Bankrad', :a, 'SEK', 'uncategorized')
    """),
    {"id": tx_id, "c": c.company_id, "u": c.user_id, "d": on, "a": amount},
  )
  return tx_id


async def posted_voucher(session: AsyncSession, c: Company, debit: str, credit: str, amount: int) -> UUID:
  """A posted verifikat written as the engine does (draft, lines, commit_journal_entry)."""
  entry_id = await insert_draft_journal_entry(session, c.seeded, entry_date=date(2026, 5, 5), description="Betalning")
  await insert_lines(session, entry_id, (Line(debit, debit_amount=amount), Line(credit, credit_amount=amount)))
  await journal_rpc.commit_journal_entry(session, c.company_id, entry_id)
  return entry_id


async def customer_invoice(session: AsyncSession, c: Company, currency: str, rate: Decimal | None, total: int) -> UUID:
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO invoices
        (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date,
         currency, exchange_rate, subtotal, vat_amount, total, total_sek,
         vat_treatment, vat_rate, status, paid_amount, remaining_amount)
      VALUES (:id, :u, :c, :cust, :n, '2026-04-01', '2026-05-01', :cur, :rate, :total, 0, :total, :total_sek, 'standard_25', 25, 'sent', 0, :total)
    """),
    {
      "id": invoice_id,
      "u": c.user_id,
      "c": c.company_id,
      "cust": c.customer_id,
      "n": f"F-{str(invoice_id)[:8]}",
      "cur": currency,
      "rate": rate,
      "total": total,
      "total_sek": total * rate if rate else total,
    },
  )
  return invoice_id


async def supplier_invoice(session: AsyncSession, c: Company, currency: str, rate: Decimal | None, total: int) -> UUID:
  invoice_id = uuid4()
  n = await scalar(session, "SELECT coalesce(max(arrival_number), 0)::int + 1 FROM supplier_invoices WHERE company_id = :c", c=c.company_id)
  await session.execute(
    text("""
      INSERT INTO supplier_invoices
        (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number,
         invoice_date, due_date, received_date, status, currency, exchange_rate,
         subtotal, vat_amount, total, paid_amount, remaining_amount,
         vat_treatment, reverse_charge, is_credit_note)
      VALUES (:id, :u, :c, :sup, :n, :number, '2026-04-01', '2026-05-01', '2026-04-01', 'approved', :cur, :rate,
              :total, 0, :total, 0, :total, 'standard_25', false, false)
    """),
    {"id": invoice_id, "u": c.user_id, "c": c.company_id, "sup": c.supplier_id, "n": n, "number": f"LF-{n}", "cur": currency, "rate": rate, "total": total},
  )
  return invoice_id


async def expense_claim(session: AsyncSession, c: Company, amount: int) -> UUID:
  claim_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO expense_claims
        (id, company_id, user_id, claimant_name, description, expense_date, amount_sek, vat_sek, expense_account, liability_account, status)
      VALUES (:id, :c, :u, 'Ägaren', 'Kvitto', '2026-05-01', :a, 0, '5410', '2893', 'registered')
    """),
    {"id": claim_id, "c": c.company_id, "u": c.user_id, "a": amount},
  )
  return claim_id


async def opening_balance(session: AsyncSession, c: Company) -> tuple[UUID, list[dict[str, Any]]]:
  """A posted IB on 2027 that the replacement can replace, and replacement lines for it."""
  rows = (
    await session.execute(
      text("SELECT id, account_number FROM chart_of_accounts WHERE company_id = :c AND account_number IN ('1930', '2010')"), {"c": c.company_id}
    )
  ).all()
  account_id = {r.account_number: r.id for r in rows}
  old_entry_id = await insert_draft_journal_entry(
    session, c.seeded, entry_date=date(2027, 1, 1), description="Ingående balanser", source_type="opening_balance", fiscal_period_id=c.period_2027
  )
  await session.execute(
    text("""
      INSERT INTO journal_entry_lines (journal_entry_id, account_number, account_id, debit_amount, credit_amount, currency, sort_order)
      VALUES (:e, '1930', :a1930, 100, 0, 'SEK', 0), (:e, '2010', :a2010, 0, 100, 'SEK', 1)
    """),
    {"e": old_entry_id, "a1930": account_id["1930"], "a2010": account_id["2010"]},
  )
  await journal_rpc.commit_journal_entry(session, c.company_id, old_entry_id)
  await session.execute(
    text("UPDATE fiscal_periods SET opening_balance_entry_id = :e, opening_balances_set = true WHERE id = :p"), {"e": old_entry_id, "p": c.period_2027}
  )

  def line(account: str, debit: int, credit: int, sort: int) -> dict[str, Any]:
    return {
      "account_number": account,
      "account_id": str(account_id[account]),
      "debit_amount": debit,
      "credit_amount": credit,
      "currency": "SEK",
      "amount_in_currency": None,
      "exchange_rate": None,
      "line_description": f"IB {account}",
      "tax_code": None,
      "dimensions": {},
      "sort_order": sort,
    }

  return old_entry_id, [line("1930", 150, 0, 0), line("2010", 0, 150, 1)]


type Booking = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


@dataclass(frozen=True, slots=True)
class Call:
  """One booking through a function: the call (with the extra event arguments), and what it drafts."""

  fn: str
  book: Booking
  events: int
  drafts: int
  table: bool = False


async def bulk_new(session: AsyncSession, c: Company) -> Call:
  tx = [await insert_tx(session, c, -50), await insert_tx(session, c, -75)]
  new_entry = {
    "description": "Bankavgifter",
    "lines": [{"account_number": "6570", "debit_amount": 125, "credit_amount": 0}, {"account_number": "1930", "debit_amount": 0, "credit_amount": 125}],
  }
  return Call(
    "bulk_book_transactions", lambda extra: bulk_book.bulk_book_transactions_rpc(session, tx, None, new_entry, c.company_id, c.user_id, **extra), 2, 1
  )


async def bulk_existing(session: AsyncSession, c: Company) -> Call:
  voucher = await posted_voucher(session, c, "6570", "1930", 100)
  tx = [await insert_tx(session, c, -40), await insert_tx(session, c, -60)]
  return Call("bulk_book_transactions", lambda extra: bulk_book.bulk_book_transactions_rpc(session, tx, voucher, None, c.company_id, c.user_id, **extra), 2, 0)


async def match_batch(session: AsyncSession, c: Company) -> Call:
  first = await customer_invoice(session, c, "SEK", None, 300)
  second = await customer_invoice(session, c, "SEK", None, 200)
  tx = await insert_tx(session, c, 500)
  allocations = [
    {"kind": "customer_invoice", "invoice_id": str(first), "amount": 300},
    {"kind": "customer_invoice", "invoice_id": str(second), "amount": 200},
  ]
  return Call(
    "match_batch_allocate", lambda extra: match_batch_allocate_module.match_batch_allocate(session, tx, allocations, c.company_id, c.user_id, **extra), 2, 1
  )


async def link_invoice_fx(session: AsyncSession, c: Company) -> Call:
  invoice = await customer_invoice(session, c, "EUR", Decimal("11.5"), 1000)
  voucher = await posted_voucher(session, c, "1930", "1510", 11200)
  return Call(
    "link_invoice_to_voucher",
    lambda extra: voucher_matching.link_invoice_to_voucher_rpc(session, invoice, voucher, c.user_id, c.company_id, None, **extra),
    1,
    1,
  )


async def link_invoice_sek(session: AsyncSession, c: Company) -> Call:
  invoice = await customer_invoice(session, c, "SEK", None, 900)
  voucher = await posted_voucher(session, c, "1930", "1510", 900)
  return Call(
    "link_invoice_to_voucher", lambda extra: voucher_matching.link_invoice_to_voucher_rpc(session, invoice, voucher, c.user_id, c.company_id, **extra), 1, 0
  )


async def link_supplier_fx(session: AsyncSession, c: Company) -> Call:
  invoice = await supplier_invoice(session, c, "EUR", Decimal("11.5"), 1000)
  voucher = await posted_voucher(session, c, "2440", "1930", 11200)
  return Call(
    "link_supplier_invoice_to_voucher",
    lambda extra: voucher_settlement_rpc.link_supplier_invoice_to_voucher(session, invoice, voucher, c.user_id, c.company_id, None, **extra),
    1,
    1,
  )


async def payout(session: AsyncSession, c: Company) -> Call:
  claims = [str(await expense_claim(session, c, 500)), str(await expense_claim(session, c, 300))]
  return Call(
    "create_expense_payout_batch",
    lambda extra: payout_batch_rpc.create_expense_payout_batch(session, c.company_id, claims, "2026-05-06", "1930", None, c.user_id, **extra),
    2,
    1,
  )


async def ib_replacement(session: AsyncSession, c: Company) -> Call:
  old_entry_id, lines = await opening_balance(session, c)

  async def book(extra: dict[str, Any]) -> dict[str, Any]:
    rows = await sie_service.commit_opening_balance_replacement(  # type: ignore[call-arg]
      session, c.company_id, str(c.period_2027), str(old_entry_id), c.user_id, "2027-01-01", "Ingående balanser (korrigerade)", "A", lines, **extra
    )
    return rows[0]

  return Call("commit_opening_balance_replacement", book, 2, 2, table=True)


SCENARIOS: list[Any] = [
  pytest.param(bulk_new, id="bulk_book_transactions: a new samlingsverifikat of two bank lines"),
  pytest.param(bulk_existing, id="bulk_book_transactions: rows linked to a posted verifikat (nothing drafted)"),
  pytest.param(match_batch, id="match_batch_allocate: a deposit against two customer invoices"),
  pytest.param(link_invoice_fx, id="link_invoice_to_voucher: a EUR invoice settled at another rate (kursdifferens)"),
  pytest.param(link_invoice_sek, id="link_invoice_to_voucher: a SEK invoice (nothing drafted)"),
  pytest.param(link_supplier_fx, id="link_supplier_invoice_to_voucher: a EUR invoice paid at another rate (kursdifferens)"),
  pytest.param(payout, id="create_expense_payout_batch: two claims repaid"),
  pytest.param(
    ib_replacement,
    id="commit_opening_balance_replacement: a new IB and the storno of the old",
    marks=pytest.mark.needs_stub(OPENING_BALANCE_REPLACEMENT),
  ),
]
# The calls with the event arguments: the functions at this pin take them, the others wait for their deltas.
TAKES_EVENTS = (bulk_new, bulk_existing, match_batch, link_invoice_fx, link_invoice_sek)
EVENT_SCENARIOS: list[Any] = [
  scenario
  if scenario.values[0] in TAKES_EVENTS
  else pytest.param(*scenario.values, id=scenario.id, marks=(*scenario.marks, pytest.mark.needs_stub(EVENT_PARAMS)))
  for scenario in SCENARIOS
]


async def entry_ids(session: AsyncSession, company_id: UUID) -> set[str]:
  rows = (await session.execute(text("SELECT id::text FROM journal_entries WHERE company_id = :c"), {"c": company_id})).scalars().all()
  return set(rows)


async def drawn(session: AsyncSession, company_id: UUID) -> int:
  return await scalar(session, "SELECT coalesce(sum(last_number), 0)::int FROM voucher_sequences WHERE company_id = :c", c=company_id)


async def links(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  rows = (
    (
      await session.execute(
        text("""
          SELECT l.business_event_id::text AS event, l.journal_entry_id::text AS entry, l.role, je.status, je.source_type
            FROM business_event_entries l JOIN journal_entries je ON je.id = l.journal_entry_id
           WHERE l.company_id = :c
        """),
        {"c": company_id},
      )
    )
    .mappings()
    .all()
  )
  return [dict(r) for r in rows]


async def run(session: AsyncSession, call: Call, extra: dict[str, Any] | None = None) -> dict[str, Any]:
  """The call as the service role (the v1, MCP and approval doors): a backend session, no user, which takes p_user_id."""
  await set_session_context(session, DBContext(actor_type="system"))
  try:
    return await call.book(extra or {})
  finally:
    await set_session_context(session, DBContext())


def booked(call: Call, answer: dict[str, Any]) -> None:
  if call.table:
    assert answer["new_entry_id"]
  else:
    assert answer.get("ok") is True, answer


class TestLinkBusinessEventsToDraft:
  async def test_links_nothing_without_ids_each_id_once_raises_under_strict_and_logs_under_shadow(self, session: AsyncSession) -> None:
    c = await seed(session)
    other = await seed(session)
    draft = await insert_draft_journal_entry(session, c.seeded, entry_date=date(2026, 5, 5), description="Utkast")
    event = await insert_event(session, c.company_id, "ledger.manual")
    foreign = await insert_event(session, other.company_id, "ledger.manual")

    async def link(ids: list[UUID | None] | None, mode: str | None, role: str = "produced") -> int:
      return await link_business_events_to_draft(session, c.company_id, draft, ids, role, mode)

    async def count() -> int:
      return await scalar(session, "SELECT count(*)::int FROM business_event_entries WHERE journal_entry_id = :e", e=draft)

    assert await link(None, "strict") == 0
    assert await link([], "strict") == 0
    assert await link([None], "strict") == 0
    assert await count() == 0

    # Shadow: another company's event is refused by the link guard, logged, nothing written.
    with capture_logs() as logs:
      assert await link([foreign], "shadow") == 0
      assert await link([foreign], None) == 0
    warnings = [entry["event"] for entry in logs if entry["log_level"] == "warning"]
    assert len(warnings) == 2
    assert "business event link not written (shadow)" in warnings[0]
    assert await count() == 0

    # Each id once.
    assert await link([event, event, None], "shadow") == 1
    assert await count() == 1

    # Strict: the refusal raises.
    async with refused(session, match="BUSINESS_EVENT_LINK_COMPANY_MISMATCH"):
      await link([foreign], "strict")
    assert await count() == 1


class TestTheSixPostingFunctionsSignature:
  @pytest.mark.parametrize(
    "name",
    [
      "bulk_book_transactions",
      "match_batch_allocate",
      "link_invoice_to_voucher",
      "link_supplier_invoice_to_voucher",
      "create_expense_payout_batch",
      "commit_opening_balance_replacement",
      "link_business_events_to_draft",
    ],
  )
  async def test_has_no_sql_function_left(self, session: AsyncSession, name: str) -> None:
    assert await scalar(session, "SELECT count(*)::int FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname = :n", n=name) == 0


@pytest.mark.parametrize("prepare", SCENARIOS)
class TestScenario:
  async def test_the_old_call_shape_books_as_before_and_links_nothing(self, session: AsyncSession, prepare: Any) -> None:
    c = await seed(session)
    call: Call = await prepare(session, c)
    before = await entry_ids(session, c.company_id)
    numbers = await drawn(session, c.company_id)
    booked(call, await run(session, call))
    fresh = (await entry_ids(session, c.company_id)) - before
    assert len(fresh) == call.drafts
    assert await drawn(session, c.company_id) == numbers + call.drafts
    assert await links(session, c.company_id) == []


@pytest.mark.parametrize("prepare", EVENT_SCENARIOS)
class TestScenarioWithEvents:
  async def test_with_ids_under_shadow_each_draft_it_writes_is_linked_to_its_events_nothing_else(self, session: AsyncSession, prepare: Any) -> None:
    c = await seed(session)
    call: Call = await prepare(session, c)
    events = [str(await insert_event(session, c.company_id)) for _ in range(call.events)]
    before = await entry_ids(session, c.company_id)
    booked(call, await run(session, call, {"event_ids": events, "event_mode": "shadow"}))
    fresh = (await entry_ids(session, c.company_id)) - before
    assert len(fresh) == call.drafts
    linked = await links(session, c.company_id)
    # Only the verifikat the function drafted, every one posted now.
    assert all(link["entry"] in fresh and link["status"] == "posted" for link in linked)
    if call.drafts == 0:
      assert linked == []
    elif call.fn == "commit_opening_balance_replacement":
      # By position: the new IB (produced), the storno (reversal).
      assert sorted(({"event": link["event"], "role": link["role"], "source_type": link["source_type"]} for link in linked), key=lambda x: x["role"]) == [
        {"event": events[0], "role": "produced", "source_type": "opening_balance"},
        {"event": events[1], "role": "reversal", "source_type": "storno"},
      ]
    else:
      assert {link["event"] for link in linked} == set(events)
      assert all(link["role"] == "produced" for link in linked)

  async def test_a_refused_link_under_shadow_still_books_without_the_link(self, session: AsyncSession, prepare: Any) -> None:
    c = await seed(session)
    other = await seed(session)
    call: Call = await prepare(session, c)
    foreign = [str(await insert_event(session, other.company_id)) for _ in range(call.events)]
    numbers = await drawn(session, c.company_id)
    booked(call, await run(session, call, {"event_ids": foreign, "event_mode": "shadow"}))
    assert await drawn(session, c.company_id) == numbers + call.drafts
    assert await links(session, c.company_id) == []

  async def test_a_refused_link_under_strict_books_nothing_and_draws_no_number(self, session: AsyncSession, prepare: Any) -> None:
    c = await seed(session)
    other = await seed(session)
    call: Call = await prepare(session, c)
    foreign = [str(await insert_event(session, other.company_id)) for _ in range(call.events)]
    before = await entry_ids(session, c.company_id)
    numbers = await drawn(session, c.company_id)
    if call.drafts == 0:
      # Nothing drafted, nothing to link: it books as before.
      booked(call, await run(session, call, {"event_ids": foreign, "event_mode": "strict"}))
    else:
      async with refused(session, match="BUSINESS_EVENT_LINK_COMPANY_MISMATCH"):
        await run(session, call, {"event_ids": foreign, "event_mode": "strict"})
      assert (await entry_ids(session, c.company_id)) - before == set()
      assert await drawn(session, c.company_id) == numbers
    assert await links(session, c.company_id) == []
    for period in (c.period_id, c.period_2027):
      assert await journal_rpc.detect_voucher_gaps(session, c.company_id, period, "A") == []


class TestPositionalSqlCallersStillResolve:
  async def test_link_supplier_invoice_to_voucher_with_five_arguments(self, session: AsyncSession) -> None:
    c = await seed(session)
    invoice = await supplier_invoice(session, c, "EUR", Decimal("11.5"), 1000)
    voucher = await posted_voucher(session, c, "2440", "1930", 11200)
    answer = await run(
      session,
      Call(
        "link_supplier_invoice_to_voucher",
        lambda _: voucher_settlement_rpc.link_supplier_invoice_to_voucher(session, invoice, voucher, c.user_id, c.company_id, "Provider migration"),
        0,
        1,
      ),
    )
    assert answer["ok"] is True
    assert answer["fx_journal_entry_id"]
    assert await links(session, c.company_id) == []

  @pytest.mark.needs_stub(OPENING_BALANCE_REPLACEMENT)
  async def test_commit_opening_balance_replacement_with_its_ten_arguments(self, session: AsyncSession) -> None:
    c = await seed(session)
    old_entry_id, lines = await opening_balance(session, c)

    async def book(_: dict[str, Any]) -> dict[str, Any]:
      [row] = await sie_service.commit_opening_balance_replacement(
        session, c.company_id, str(c.period_2027), str(old_entry_id), c.user_id, "2027-01-01", "Ingående balanser (korrigerade)", "A", lines
      )
      return row

    row = await run(session, Call("commit_opening_balance_replacement", book, 0, 2, table=True))
    assert row["new_entry_id"]
    assert await links(session, c.company_id) == []
