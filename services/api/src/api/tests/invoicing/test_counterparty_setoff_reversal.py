"""Port of src/lib/invoices/counterparty-setoff/__tests__/reversal.test.ts (10 cases): the set-off side of a storno, refused before it
while an invoice of the set-off has been credited or written off since; afterwards reverse_counterparty_setoff is called with the
storno, and a failure is logged, never raised (the storno stands). Against real rows; the engine's own storno runs the pair of them."""

from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping import engine
from api.common.db import DBContext, sanctioned, set_session_context
from api.invoices import counterparty_setoff_reversal
from api.invoices.counterparty_setoff_errors import SetoffReversalRefusedError
from api.invoices.counterparty_setoff_reversal import assert_counterparty_setoff_reversible, sync_counterparty_setoff_after_reversal
from api.parties import setoff_rpc
from api.tests.fixtures.pg import Seeded, scalar, seed_company
from api.tests.parties.test_counterparty_setoff_pg import Pair, book, d, insert_pair, invoice_state, supplier_invoice_state
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio


class Booked:
  def __init__(self, session: AsyncSession, s: Seeded, pair: Pair, setoff_id: UUID, entry_id: str) -> None:
    self.session, self.s, self.pair, self.setoff_id, self.entry_id = session, s, pair, setoff_id, entry_id

  async def set_statuses(self, invoice: str, supplier: str) -> None:
    # The written-off status is only ever set by a recorded kundförlust.
    async with sanctioned(self.session, "gnubok.customer_loss_status"):
      for table, status, id_ in (("invoices", invoice, self.pair.invoice_id), ("supplier_invoices", supplier, self.pair.supplier_invoice_id)):
        await self.session.execute(text(f"UPDATE {table} SET status = :status WHERE id = :id"), {"status": status, "id": id_})

  async def check(self) -> None:
    await assert_counterparty_setoff_reversible(self.session, self.s.company_id, self.entry_id)

  async def sync(self, storno_id: str) -> None:
    await sync_counterparty_setoff_after_reversal(self.session, self.s.company_id, str(self.s.user_id), self.entry_id, {"id": storno_id})


@pytest_asyncio.fixture
async def booked(session: AsyncSession) -> Booked:
  s = await seed_company(session)
  pair, setoff_id = await insert_pair(session, s), uuid4()
  result = await book(session, s, pair, setoff_id=setoff_id)
  assert result["ok"], result
  await set_session_context(session, DBContext(user_id=s.user_id, company_id=s.company_id, actor_type="user"))
  return Booked(session, s, pair, setoff_id, result["journal_entry_id"])


@pytest.fixture
def reversals(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
  state: dict[str, Any] = {"calls": [], "answer": {"ok": True}}

  async def reverse(_session: AsyncSession, *args: Any) -> dict[str, Any]:
    state["calls"].append(args)
    if isinstance(state["answer"], Exception):
      raise state["answer"]
    return state["answer"]

  monkeypatch.setattr(setoff_rpc, "reverse_counterparty_setoff", reverse)
  return state


class TestAssertReversible:
  async def test_lets_a_voucher_without_a_live_setoff_through(self, session: AsyncSession, booked: Booked) -> None:
    await booked.set_statuses("credited", "credited")
    await assert_counterparty_setoff_reversible(session, booked.s.company_id, str(uuid4()))
    await assert_counterparty_setoff_reversible(session, uuid4(), booked.entry_id)
    with pytest.raises(SetoffReversalRefusedError):
      await booked.check()

  async def test_lets_a_setoff_of_two_open_or_paid_invoices_through(self, booked: Booked) -> None:
    await booked.check()

  @pytest.mark.parametrize(("invoice", "supplier"), [("written_off", "partially_paid"), ("credited", "paid"), ("paid", "credited"), ("paid", "reversed")])
  async def test_refuses_when_an_invoice_has_moved_on(self, booked: Booked, invoice: str, supplier: str) -> None:
    await booked.set_statuses(invoice, supplier)
    with pytest.raises(SetoffReversalRefusedError):
      await booked.check()

  async def test_raises_on_a_failed_read_unknown_is_never_reversible(self, booked: Booked, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(*_: Any, **__: Any) -> Any:
      raise DBAPIError("statement", {}, Exception("boom"))

    monkeypatch.setattr(counterparty_setoff_reversal, "read_row", fail)
    with pytest.raises(DBAPIError, match="boom"):
      await booked.check()


class TestSyncAfterReversal:
  async def test_calls_the_reversal_with_the_setoff_the_storno_and_the_actor(self, booked: Booked, reversals: dict[str, Any]) -> None:
    storno_id = uuid4()
    with capture_logs() as logs:
      await booked.sync(str(storno_id))
    assert reversals["calls"] == [(booked.s.company_id, booked.setoff_id, storno_id, booked.s.user_id)]
    assert logs == []

  async def test_does_nothing_for_a_voucher_without_a_live_setoff(self, session: AsyncSession, booked: Booked, reversals: dict[str, Any]) -> None:
    await sync_counterparty_setoff_after_reversal(session, booked.s.company_id, str(booked.s.user_id), str(uuid4()), {"id": str(uuid4())})
    assert reversals["calls"] == []

  async def test_logs_a_refusal_or_an_error_and_never_raises(self, booked: Booked, reversals: dict[str, Any]) -> None:
    for answer in ({"ok": False, "code": "SETOFF_REVERSAL_BLOCKED"}, RuntimeError("down")):
      reversals["answer"] = answer
      with capture_logs() as logs:
        await booked.sync(str(uuid4()))
      assert [(entry["log_level"], entry["event"]) for entry in logs] == [("error", "counterparty set-off not restored after a storno")]


async def test_the_engines_storno_gives_both_invoices_back(session: AsyncSession, booked: Booked) -> None:
  storno = await engine.reverse_entry(session, booked.s.company_id, booked.s.user_id, booked.entry_id)
  assert await invoice_state(session, booked.pair.invoice_id) == ("overdue", d(0), d(1388))
  assert (await supplier_invoice_state(session, booked.pair.supplier_invoice_id))[1:] == (d(0), d(4504), None)
  assert await scalar(session, "SELECT status FROM counterparty_setoffs WHERE id = :id", id=booked.setoff_id) == "reversed"
  assert str(await scalar(session, "SELECT reversal_journal_entry_id FROM counterparty_setoffs WHERE id = :id", id=booked.setoff_id)) == storno["id"]

  # A reversed set-off holds nothing back, whatever becomes of its invoices.
  await booked.set_statuses("credited", "credited")
  await booked.check()
