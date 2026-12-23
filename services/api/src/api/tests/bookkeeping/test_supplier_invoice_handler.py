"""lib/invoices/__tests__/supplier-invoice-handler.test.ts: the retroactive supplier-invoice match.

Registered on a bus of its own (as the TS cleared the singleton and re-registered); the supplier invoice and the
transactions are real rows, scored by invoicing's findSupplierInvoiceMatch. logMatchEvent is recorded as the TS mocked it.
"""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping.supplier_invoice_handler import register_supplier_invoice_handler
from api.events.bus import EventBus
from api.events.types import SupplierInvoiceConfirmed, SupplierInvoiceRegistered, event
from api.invoices import service as invoicing
from api.tests.fixtures.pg import Seeded, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class Recorder:
  def __init__(self) -> None:
    self.match_events: list[tuple[Any, ...]] = []


@pytest.fixture
def bus(monkeypatch: pytest.MonkeyPatch) -> tuple[EventBus, Recorder]:
  recorder = Recorder()

  async def log_match_event(_session: Any, user_id: Any, transaction_id: Any, action: str, opts: Any = None) -> None:
    recorder.match_events.append((user_id, transaction_id, action, opts))

  monkeypatch.setattr(invoicing, "log_match_event", log_match_event)
  fresh = EventBus()
  register_supplier_invoice_handler(fresh)
  return fresh, recorder


async def supplier_invoice(session: AsyncSession, s: Seeded, **cols: Any) -> UUID:
  supplier = await scalar(
    session, "INSERT INTO suppliers (user_id, company_id, name) VALUES (:u, :c, 'Rosholm Dell') RETURNING id", u=s.user_id, c=s.company_id
  )
  values = {"status": "registered", "total": 29890, "remaining_amount": 29890, "invoice_date": date(2026, 6, 5), "due_date": date(2026, 7, 5), **cols}
  return await scalar(
    session,
    """
      INSERT INTO supplier_invoices (user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, status, total,
                                     vat_amount, currency, paid_amount, remaining_amount)
      VALUES (:u, :c, :s, 1, 'L-1', :invoice_date, :due_date, :status, :total, 0, 'SEK', 0, :remaining_amount)
      RETURNING id
    """,
    u=s.user_id,
    c=s.company_id,
    s=supplier,
    **values,
  )


async def bank_row(session: AsyncSession, s: Seeded, *, amount: int = -29890, on: date = date(2026, 6, 8), supplier_invoice_id: UUID | None = None) -> UUID:
  return await scalar(
    session,
    """
      INSERT INTO transactions (company_id, user_id, currency, amount, date, description, is_ignored, category, supplier_invoice_id)
      VALUES (:c, :u, 'SEK', :amount, :d, 'Bg-bet via internet', false, 'uncategorized', :si) RETURNING id
    """,
    c=s.company_id,
    u=s.user_id,
    amount=amount,
    d=on,
    si=supplier_invoice_id,
  )


async def emit_registered(session: AsyncSession, bus_: EventBus, s: Seeded, invoice_id: UUID) -> None:
  payload = SupplierInvoiceRegistered(supplier_invoice={"id": str(invoice_id)}, user_id=str(s.user_id), company_id=str(s.company_id))
  await bus_.emit(event(payload), session=session)


def before_suggestion_write(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, statement: Any) -> list[int]:
  """Run `statement` right before the handler's suggestion write; the list holds one entry per write seen."""
  original = session.execute
  seen: list[int] = []

  async def execute(sql: Any, *args: Any, **kwargs: Any) -> Any:
    if "SET potential_supplier_invoice_id" in str(sql):
      seen.append(1)
      await original(statement)
    return await original(sql, *args, **kwargs)

  monkeypatch.setattr(session, "execute", execute)
  return seen


async def suggestions(session: AsyncSession, s: Seeded) -> list[Any]:
  result = await session.execute(text("SELECT potential_supplier_invoice_id FROM transactions WHERE company_id = :c"), {"c": s.company_id})
  return [row[0] for row in result if row[0] is not None]


async def test_never_books_on_supplier_invoice_confirmed(session: AsyncSession, bus: tuple[EventBus, Recorder]) -> None:
  bus_, recorder = bus
  s = await seed_company(session)
  invoice_id = await supplier_invoice(session, s)
  assert bus_.handlers_for("supplier_invoice.confirmed") == []
  payload = SupplierInvoiceConfirmed(
    inbox_item={"id": "inbox-1"}, supplier_invoice={"id": str(invoice_id)}, user_id=str(s.user_id), company_id=str(s.company_id)
  )
  await bus_.emit(event(payload), session=session)
  assert await scalar(session, "SELECT count(*) FROM journal_entries WHERE company_id = :c", c=s.company_id) == 0
  assert recorder.match_events == []


class TestRetroactiveMatchOnRegistered:
  async def test_writes_a_suggestion_never_an_auto_link_for_an_exact_in_window_payment(self, session: AsyncSession, bus: tuple[EventBus, Recorder]) -> None:
    bus_, recorder = bus
    s = await seed_company(session)
    invoice_id = await supplier_invoice(session, s)
    tx = await bank_row(session, s)
    await emit_registered(session, bus_, s, invoice_id)
    assert await suggestions(session, s) == [invoice_id]
    assert await scalar(session, "SELECT supplier_invoice_id FROM transactions WHERE id = :t", t=tx) is None
    assert len(recorder.match_events) == 1
    user_id, tx_id, action, opts = recorder.match_events[0]
    assert (user_id, str(tx_id), action) == (str(s.user_id), str(tx), "auto_suggested")
    # The handler hands the row's uuid; log_match_event writes it as text, as the TS string was.
    assert str(opts["supplierInvoiceId"]) == str(invoice_id) and opts["matchMethod"] == "amount_date" and opts["matchConfidence"] == 0.85

  async def test_no_ops_when_the_invoice_is_already_tied_to_a_transaction(self, session: AsyncSession, bus: tuple[EventBus, Recorder]) -> None:
    bus_, recorder = bus
    s = await seed_company(session)
    existing = await bank_row(session, s, amount=-1)
    invoice_id = await supplier_invoice(session, s)
    await session.execute(text("UPDATE supplier_invoices SET transaction_id = :t WHERE id = :i"), {"t": existing, "i": invoice_id})
    await bank_row(session, s)
    await emit_registered(session, bus_, s, invoice_id)
    assert await suggestions(session, s) == []
    assert recorder.match_events == []

  async def test_no_ops_when_a_transaction_is_already_linked_to_the_invoice(self, session: AsyncSession, bus: tuple[EventBus, Recorder]) -> None:
    bus_, recorder = bus
    s = await seed_company(session)
    invoice_id = await supplier_invoice(session, s)
    await bank_row(session, s, amount=-100, supplier_invoice_id=invoice_id)
    await bank_row(session, s)
    await emit_registered(session, bus_, s, invoice_id)
    assert await suggestions(session, s) == []
    assert recorder.match_events == []

  @pytest.mark.parametrize("actor_type", ["user", "mcp", "api_key", "system", None])
  async def test_suggests_the_payment_whatever_emitted_the_event(self, session: AsyncSession, bus: tuple[EventBus, Recorder], actor_type: str | None) -> None:
    """The TS's three request modes (session cookie, anonymous cookie client, no request scope): the emitting
    transaction's actor and the company it acts in never decide what the handler reads."""
    bus_, recorder = bus
    s, elsewhere = await seed_company(session), await seed_company(session)
    invoice_id = await supplier_invoice(session, s)
    await bank_row(session, s)
    await session.execute(
      text("SELECT set_config('app.actor_type', :a, true), set_config('app.user_id', '', true), set_config('app.company_id', :c, true)"),
      {"a": actor_type or "", "c": str(elsewhere.company_id)},
    )
    await emit_registered(session, bus_, s, invoice_id)
    assert await suggestions(session, s) == [invoice_id]
    assert [action for _, _, action, _ in recorder.match_events] == ["auto_suggested"]

  async def test_logs_no_suggestion_when_the_transaction_was_linked_between_the_scan_and_the_write(
    self, session: AsyncSession, bus: tuple[EventBus, Recorder], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    bus_, recorder = bus
    s = await seed_company(session)
    invoice_id = await supplier_invoice(session, s)
    tx = await bank_row(session, s)
    writes = before_suggestion_write(
      monkeypatch, session, text("UPDATE transactions SET supplier_invoice_id = :i WHERE id = :t").bindparams(i=invoice_id, t=tx)
    )
    await emit_registered(session, bus_, s, invoice_id)
    assert len(writes) == 1
    assert await suggestions(session, s) == []
    assert recorder.match_events == []

  async def test_logs_no_suggestion_when_the_suggestion_write_was_refused(
    self, session: AsyncSession, bus: tuple[EventBus, Recorder], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    bus_, recorder = bus
    s = await seed_company(session)
    invoice_id = await supplier_invoice(session, s)
    await bank_row(session, s)
    writes = before_suggestion_write(monkeypatch, session, text("SELECT 1 / 0"))
    await emit_registered(session, bus_, s, invoice_id)
    assert len(writes) == 1
    assert await suggestions(session, s) == []
    assert recorder.match_events == []

  async def test_no_ops_when_no_candidate_transaction_matches(self, session: AsyncSession, bus: tuple[EventBus, Recorder]) -> None:
    bus_, recorder = bus
    s = await seed_company(session)
    invoice_id = await supplier_invoice(session, s)
    await emit_registered(session, bus_, s, invoice_id)
    assert await suggestions(session, s) == []
    assert recorder.match_events == []

  async def test_the_best_candidate_gets_the_suggestion_ties_go_to_the_closest_date(
    self, session: AsyncSession, bus: tuple[EventBus, Recorder], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """Not a TS case: the handler's own path (the reads, the tie-break, the guarded write) with the scorer replaced
    by one that scores every candidate 0.85."""
    bus_, recorder = bus
    s = await seed_company(session)
    invoice_id = await supplier_invoice(session, s)
    await bank_row(session, s, on=date(2026, 6, 20))
    closest = await bank_row(session, s, on=date(2026, 6, 6))
    await bank_row(session, s, on=date(2026, 1, 1))  # outside the 90-day window

    def find_supplier_invoice_match(tx: dict[str, Any], invoices: list[dict[str, Any]]) -> dict[str, Any] | None:
      assert invoices[0]["supplier"]["name"] == "Rosholm Dell"
      return {"supplierInvoice": invoices[0], "confidence": 0.85, "matchMethod": "amount_date"}

    monkeypatch.setattr(invoicing, "find_supplier_invoice_match", find_supplier_invoice_match)
    await emit_registered(session, bus_, s, invoice_id)
    assert await scalar(session, "SELECT potential_supplier_invoice_id FROM transactions WHERE id = :t", t=closest) == invoice_id
    assert await suggestions(session, s) == [invoice_id]
    assert [(str(tx), action) for _, tx, action, _ in recorder.match_events] == [(str(closest), "auto_suggested")]
