"""Ports of two head tests of the engine doors to the functions that post a verifikat outside commit_entry
(bulk_book_transactions, match_batch_allocate, create_expense_payout_batch, link_invoice_to_voucher and
link_supplier_invoice_to_voucher). Each function numbers and commits its verifikat itself, so the door is what announces
it with journal_entry.committed:

- src/lib/bookkeeping/__tests__/commit-bulk-booking.test.ts (5; 3 here).
- src/lib/bookkeeping/__tests__/commit-posting-rpc-doors.test.ts (39; 22 here).

The TS mocked the Supabase client and asserted the RPC payloads, the reload query and the emitted event. Here the doors
run the Python ports on real Postgres (the scenarios of tests/integrity/test_pg_sql_posting_business_events.py) and
the cases assert the outcome: the verifikat posted or not, the event announced or not, and for the actor, the stated
share, the named basis and the event ids, what the posted rows record.

Fortknox's ports of the five functions already commit through engine.commit_entry, which announces the verifikat; the
cases therefore assert exactly one journal_entry.committed per posted verifikat, so a door must not announce it a
second time. The doors are engine.ts at f55bc8614 (bookkeeping.delta.20): those cases are strict xfail until it closes. The actor,
the share, the basis and the event ids also need the functions' own deltas (banking.delta.19, reconciliation.delta.06,
invoicing.delta.18, purchasing.delta.11), so those cases are needs_stub on them.

Not ported (19), as in test_accrual_installment_commit.py: "a transport error is returned unchanged" (5) and "a failed
reload after the commit still answers the operation" (5) have no counterpart, the function and the reload run on the
request's own connection and transaction, there is no separate HTTP call to fail; "retries once without the actor
when the database predates it" (4) and "retries without the ids when the database predates them" (5) answer
PostgREST's PGRST202 for a function signature the database lacks, and the Python functions have no deploy skew.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import pytest
from api.bookkeeping import engine
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.common.db import DBContext, set_session_context
from api.expenses import payout_batch_rpc
from api.invoices import voucher_matching
from api.supplier_invoices import voucher_settlement_rpc
from api.tests.bookkeeping.engine_api05 import record_events
from api.tests.integrity.test_pg_sql_posting_business_events import (
  Company,
  customer_invoice,
  expense_claim,
  insert_event,
  insert_tx,
  links,
  posted_voucher,
  seed,
  supplier_invoice,
)
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ENGINE = behind_pin("files", "src/lib/bookkeeping/engine.ts", "the posting doors announce journal_entry.committed (bookkeeping.delta.20)")
BULK_BOOK = "function:bulk_book_transactions (banking.delta.19)"
MATCH_BATCH = "function:match_batch_allocate (reconciliation.delta.06)"
PAYOUT = "function:create_expense_payout_batch (purchasing.delta.11)"
LINK_INVOICE = "function:link_invoice_to_voucher (invoicing.delta.18)"
LINK_SUPPLIER = "function:link_supplier_invoice_to_voucher (purchasing.delta.11)"


@dataclass(frozen=True, slots=True)
class Booking:
  """One call through a door: its engine function, its params, and the answer key holding the verifikat it posts."""

  door: str
  params: dict[str, Any]
  posted_key: str

  async def call(self, session: AsyncSession, c: Company, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    return await getattr(engine, self.door)(session, c.company_id, c.user_id, {**self.params, **(extra or {})})


type Prepare = Callable[[AsyncSession, Company], Awaitable[Booking]]

FEES = {
  "description": "Bankavgifter",
  "lines": [{"account_number": "6570", "debit_amount": 125, "credit_amount": 0}, {"account_number": "1930", "debit_amount": 0, "credit_amount": 125}],
}


async def bulk_new(session: AsyncSession, c: Company) -> Booking:
  tx = [str(await insert_tx(session, c, -50)), str(await insert_tx(session, c, -75))]
  return Booking("commit_bulk_booking", {"tx_ids": tx, "existing_journal_entry_id": None, "new_entry": FEES}, "journal_entry_id")


async def match_batch(session: AsyncSession, c: Company) -> Booking:
  invoice = await customer_invoice(session, c, "SEK", None, 1250)
  tx = await insert_tx(session, c, 1250)
  allocations = [{"kind": "customer_invoice", "invoice_id": str(invoice), "amount": 1250}]
  return Booking("commit_match_batch_allocation", {"transaction_id": str(tx), "allocations": allocations}, "journal_entry_id")


async def payout(session: AsyncSession, c: Company) -> Booking:
  claims = [str(await expense_claim(session, c, 500)), str(await expense_claim(session, c, 750))]
  params = {"claim_ids": claims, "payout_date": "2026-05-06", "cash_account": "1930", "notes": None, "transaction_id": None}
  return Booking("commit_expense_payout_batch", params, "journal_entry_id")


async def link_invoice_fx(session: AsyncSession, c: Company) -> Booking:
  """A EUR invoice settled at another rate: the kursdifferens verifikat."""
  invoice = await customer_invoice(session, c, "EUR", Decimal("11.5"), 1000)
  voucher = await posted_voucher(session, c, "1930", "1510", 11200)
  return Booking("commit_invoice_voucher_link", {"invoice_id": str(invoice), "journal_entry_id": str(voucher), "notes": None}, "fx_journal_entry_id")


async def link_supplier_fx(session: AsyncSession, c: Company) -> Booking:
  invoice = await supplier_invoice(session, c, "EUR", Decimal("11.5"), 1000)
  voucher = await posted_voucher(session, c, "2440", "1930", 11200)
  params = {"supplier_invoice_id": str(invoice), "journal_entry_id": str(voucher), "notes": "Auto-länkad"}
  return Booking("commit_supplier_invoice_voucher_link", params, "fx_journal_entry_id")


DOORS: list[Any] = [
  pytest.param(match_batch, MATCH_BATCH, id="commitMatchBatchAllocation"),
  pytest.param(payout, PAYOUT, id="commitExpensePayoutBatch"),
  pytest.param(link_invoice_fx, LINK_INVOICE, id="commitInvoiceVoucherLink"),
  pytest.param(link_supplier_fx, LINK_SUPPLIER, id="commitSupplierInvoiceVoucherLink"),
]
EVENT_DOORS: list[Any] = [pytest.param(bulk_new, BULK_BOOK, id="commitBulkBooking"), *DOORS]


def on_the_function_delta(params: list[Any]) -> list[Any]:
  """The doors' cases that need the function's own delta: needs_stub on it."""
  return [pytest.param(*p.values, id=p.id, marks=pytest.mark.needs_stub(p.values[1])) for p in params]


async def refusal(session: AsyncSession, c: Company, prepare: Prepare) -> tuple[Booking, str]:
  """The door's call made to be refused, and the code: the TS's refusal answers, produced on the real functions."""
  booking = await prepare(session, c)
  if booking.door == "commit_match_batch_allocation":
    over = [{**booking.params["allocations"][0], "amount": 1500}]
    return Booking(booking.door, {**booking.params, "allocations": over}, booking.posted_key), "BATCH_OVERSHOOT"
  if booking.door == "commit_expense_payout_batch":
    first = booking.params["claim_ids"][:1]
    paid = await payout_batch_rpc.create_expense_payout_batch(session, c.company_id, first, "2026-05-05", "1930", None, c.user_id)
    assert paid["ok"] is True, paid
    return booking, "ALREADY_PAID"
  if booking.door == "commit_invoice_voucher_link":
    p = booking.params
    await voucher_matching.link_invoice_to_voucher_rpc(session, p["invoice_id"], p["journal_entry_id"], c.user_id, c.company_id, None)
    return booking, "LINK_VOUCHER_INVOICE_FULLY_PAID"
  p = booking.params
  await voucher_settlement_rpc.link_supplier_invoice_to_voucher(session, p["supplier_invoice_id"], p["journal_entry_id"], c.user_id, c.company_id, None)
  return booking, "LINK_SI_VOUCHER_INVOICE_FULLY_PAID"


async def signed_in(session: AsyncSession) -> Company:
  """The scenario company with its owner signed in on the session, as a request runs a door."""
  c = await seed(session)
  await set_session_context(session, DBContext(user_id=c.user_id, company_id=c.company_id))
  return c


async def entry_count(session: AsyncSession, c: Company) -> int:
  return (await session.execute(text("SELECT count(*) FROM journal_entries WHERE company_id = :c"), {"c": c.company_id})).scalar_one()


async def actor_of(session: AsyncSession, entry_id: str) -> tuple[str | None, str | None]:
  row = (await session.execute(text("SELECT committed_actor_type, committed_actor_label FROM journal_entries WHERE id = :id"), {"id": entry_id})).one()
  return row[0], row[1]


# ── commit-bulk-booking.test.ts ──────────────────────────────────────────────────────────────────────────────


class TestCommitBulkBooking:
  @ENGINE
  async def test_a_new_samlingsverifikat_emits_journal_entry_committed_with_the_posted_entry(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    c = await signed_in(session)
    booking = await bulk_new(session, c)
    emitted = record_events(monkeypatch)

    answer = await booking.call(session, c)

    assert (answer["ok"], answer["mode"], answer["linked_tx_count"]) == (True, "create_new", 2)
    (payload,) = emitted.of("journal_entry.committed")
    assert (payload.entry["id"], payload.entry["status"], payload.entry["company_id"]) == (answer["journal_entry_id"], "posted", str(c.company_id))
    assert sorted(line["account_number"] for line in payload.entry["lines"]) == ["1930", "6570"]
    assert (payload.user_id, payload.company_id) == (str(c.user_id), str(c.company_id))

  @ENGINE
  async def test_link_existing_posts_nothing_new_and_emits_nothing(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    c = await signed_in(session)
    voucher = await posted_voucher(session, c, "6570", "1930", 100)
    tx = [str(await insert_tx(session, c, -40)), str(await insert_tx(session, c, -60))]
    before = await entry_count(session, c)
    emitted = record_events(monkeypatch)

    answer = await engine.commit_bulk_booking(session, c.company_id, c.user_id, {"tx_ids": tx, "existing_journal_entry_id": str(voucher), "new_entry": None})  # type: ignore[attr-defined]

    assert (answer["ok"], answer["mode"]) == (True, "link_existing")
    assert await entry_count(session, c) == before
    assert emitted.events == []

  @ENGINE
  async def test_a_structured_refusal_is_returned_unchanged_and_emits_nothing(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    c = await signed_in(session)
    booking = await bulk_new(session, c)
    short = {**FEES, "lines": [{**FEES["lines"][0], "debit_amount": 100}, {**FEES["lines"][1], "credit_amount": 100}]}
    before = await entry_count(session, c)
    emitted = record_events(monkeypatch)

    answer = await Booking(booking.door, {**booking.params, "new_entry": short}, booking.posted_key).call(session, c)

    assert (answer["ok"], answer["code"]) == (False, "BULK_BOOK_AMOUNT_MISMATCH")
    assert await entry_count(session, c) == before
    assert emitted.events == []


# ── commit-posting-rpc-doors.test.ts ─────────────────────────────────────────────────────────────────────────


class TestSupplierLinkStatedShare:
  @pytest.mark.needs_stub(LINK_SUPPLIER)
  async def test_sends_the_amount_when_a_share_is_stated(self, session: AsyncSession) -> None:
    c = await signed_in(session)
    invoice = await supplier_invoice(session, c, "SEK", None, 5000)
    voucher = await posted_voucher(session, c, "2440", "1930", 5250)

    answer = await engine.commit_supplier_invoice_voucher_link(  # type: ignore[attr-defined]
      session, c.company_id, c.user_id, {"supplier_invoice_id": str(invoice), "journal_entry_id": str(voucher), "notes": None, "amount": 1250}
    )

    assert answer["ok"] is True
    paid = (await session.execute(text("SELECT paid_amount FROM supplier_invoices WHERE id = :id"), {"id": invoice})).scalar_one()
    assert paid == 1250

  @ENGINE
  @pytest.mark.parametrize("amount", [None, "absent"])
  async def test_leaves_the_amount_out_when_the_share_is_null_or_absent(self, session: AsyncSession, amount: Any) -> None:
    c = await signed_in(session)
    invoice = await supplier_invoice(session, c, "SEK", None, 900)
    voucher = await posted_voucher(session, c, "2440", "1930", 900)
    params: dict[str, Any] = {"supplier_invoice_id": str(invoice), "journal_entry_id": str(voucher), "notes": None}
    if amount is None:
      params["amount"] = None

    answer = await engine.commit_supplier_invoice_voucher_link(session, c.company_id, c.user_id, params)  # type: ignore[attr-defined]

    assert answer["ok"] is True
    paid = (await session.execute(text("SELECT paid_amount FROM supplier_invoices WHERE id = :id"), {"id": invoice})).scalar_one()
    assert paid == 900


class TestSupplierLinkNamedBasis:
  @pytest.mark.needs_stub(LINK_SUPPLIER)
  async def test_sends_the_link_basis_when_a_door_names_one(self, session: AsyncSession) -> None:
    c = await signed_in(session)
    invoice = await supplier_invoice(session, c, "SEK", None, 900)
    voucher = await posted_voucher(session, c, "2440", "1930", 900)

    answer = await engine.commit_supplier_invoice_voucher_link(  # type: ignore[attr-defined]
      session,
      c.company_id,
      c.user_id,
      {"supplier_invoice_id": str(invoice), "journal_entry_id": str(voucher), "notes": None, "link_basis": "rule_counterparty"},
    )

    assert answer["ok"] is True
    basis = (await session.execute(text("SELECT link_basis FROM supplier_invoice_payments WHERE supplier_invoice_id = :id"), {"id": invoice})).scalar_one()
    assert basis == "rule_counterparty"


class TestDoors:
  @ENGINE
  @pytest.mark.parametrize(("prepare", "_rpc"), DOORS)
  async def test_announces_the_verifikat_the_function_posted_with_journal_entry_committed(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, prepare: Prepare, _rpc: str
  ) -> None:
    c = await signed_in(session)
    booking = await prepare(session, c)
    emitted = record_events(monkeypatch)

    answer = await booking.call(session, c)

    assert answer["ok"] is True
    (payload,) = emitted.of("journal_entry.committed")
    assert (payload.entry["id"], payload.entry["status"]) == (answer[booking.posted_key], "posted")
    assert (payload.user_id, payload.company_id) == (str(c.user_id), str(c.company_id))

  @ENGINE
  @pytest.mark.parametrize(("prepare", "_rpc"), DOORS)
  async def test_a_structured_refusal_posts_nothing_returned_unchanged_nothing_announced(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, prepare: Prepare, _rpc: str
  ) -> None:
    c = await signed_in(session)
    booking, code = await refusal(session, c, prepare)
    before = await entry_count(session, c)
    emitted = record_events(monkeypatch)

    answer = await booking.call(session, c)

    assert (answer["ok"], answer["code"]) == (False, code)
    assert await entry_count(session, c) == before
    assert emitted.events == []


class TestLinkDoorsWithoutAKursdifferens:
  @ENGINE
  @pytest.mark.parametrize("door", ["commit_invoice_voucher_link", "commit_supplier_invoice_voucher_link"])
  async def test_posts_no_verifikat_so_announces_nothing(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, door: str) -> None:
    """The linked voucher was announced when it was posted."""
    c = await signed_in(session)
    if door == "commit_invoice_voucher_link":
      invoice = await customer_invoice(session, c, "SEK", None, 900)
      voucher = await posted_voucher(session, c, "1930", "1510", 900)
      params = {"invoice_id": str(invoice), "journal_entry_id": str(voucher), "notes": None}
    else:
      invoice = await supplier_invoice(session, c, "SEK", None, 900)
      voucher = await posted_voucher(session, c, "2440", "1930", 900)
      params = {"supplier_invoice_id": str(invoice), "journal_entry_id": str(voucher), "notes": "Auto-länkad"}
    before = await entry_count(session, c)
    emitted = record_events(monkeypatch)

    answer = await getattr(engine, door)(session, c.company_id, c.user_id, params)

    assert answer["ok"] is True
    assert answer.get("fx_journal_entry_id") is None
    assert await entry_count(session, c) == before
    assert emitted.events == []


class TestDoorsTheActor:
  @pytest.mark.parametrize(("prepare", "_rpc"), on_the_function_delta(DOORS))
  async def test_hands_the_actor_of_the_current_scope_to_the_function(self, session: AsyncSession, prepare: Prepare, _rpc: str) -> None:
    c = await signed_in(session)
    booking = await prepare(session, c)

    answer = await run_with_actor(CommitActor("api_key", "Bokföringsagent"), lambda: booking.call(session, c))

    assert await actor_of(session, answer[booking.posted_key]) == ("api_key", "Bokföringsagent")


class TestDoorsThePostingPortsEventIds:
  @pytest.mark.parametrize(("prepare", "_rpc"), on_the_function_delta(EVENT_DOORS))
  async def test_hands_the_ids_and_the_mode_to_the_function_in_one_call(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, prepare: Prepare, _rpc: str
  ) -> None:
    c = await signed_in(session)
    booking = await prepare(session, c)
    event_id = await insert_event(session, c.company_id)
    emitted = record_events(monkeypatch)

    answer = await run_with_actor(
      CommitActor("user", None), lambda: booking.call(session, c, {"business_events": {"ids": [str(event_id), None], "mode": "shadow"}})
    )

    assert answer["ok"] is True
    assert [(link["event"], link["entry"]) for link in await links(session, c.company_id)] == [(str(event_id), answer[booking.posted_key])]
    assert len(emitted.of("journal_entry.committed")) == 1
