"""Port of src/lib/transactions/__tests__/ingest-matcher.test.ts (5): the matcher run (IngestMatcherRun): which matchers a row
reaches, in which order, and what a raise or an outcome does to the rest of the run."""

from typing import Any, cast

import pytest
from api.common.port_stub import PortStub
from api.transactions.ingest_matcher import IngestBatch, IngestClaims, IngestMatcher, IngestMatcherRun, IngestRow, PassOutcome
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def row(amount: int, reread: bool = False) -> IngestRow:
  return IngestRow(tx={"id": f"tx-{amount}", "amount": amount}, raw={}, reread=reread)


@pytest.fixture
def batch(session: AsyncSession) -> IngestBatch:
  return cast(IngestBatch, type("Batch", (), {"session": session, "company_id": "company-1"})())


class Recorder:
  def __init__(self) -> None:
    self.calls: list[str] = []
    self.tallies: list[tuple[str, PassOutcome]] = []

  def tally(self, pass_: str, outcome: PassOutcome) -> None:
    self.tallies.append((pass_, outcome))

  def matcher(self, id_: str, order: int, direction: Any, outcome: Any, **extra: Any) -> IngestMatcher:
    async def match(_batch: IngestBatch, state: Any, _row: IngestRow) -> Any:
      self.calls.append(id_ if state is None else f"{id_}({state})")
      if isinstance(outcome, BaseException):
        raise outcome
      return outcome

    return IngestMatcher(**{"id": id_, "order": order, "module": "invoicing", "direction": direction, "on_reread": True, "match": match, **extra})


def state_of(value: str) -> Any:
  async def prepare(_batch: IngestBatch) -> str:
    return value

  return prepare


@pytest.mark.asyncio
class TestIngestMatcherRun:
  async def test_runs_the_matchers_of_the_row_direction_by_order_past_a_hint_a_nothing_and_a_throw_until_one_explains(self, batch: IngestBatch) -> None:
    r = Recorder()
    matchers = [
      r.matcher("explains", 50, "expense", "explained"),
      r.matcher("throws", 10, "expense", RuntimeError("throws failed")),
      r.matcher("income-only", 15, "income", "explained"),
      r.matcher("hints", 20, "expense", "hinted"),
      r.matcher("nothing", 30, "expense", "none"),
      r.matcher("after", 60, "expense", "explained"),
    ]
    assert await IngestMatcherRun(matchers, batch, r.tally).match(row(-100)) is True
    assert r.calls == ["throws", "hints", "nothing", "explains"]
    assert r.tallies == [("throws", "failed"), ("hints", "hinted"), ("explains", "explained")]

  async def test_answers_false_when_no_matcher_explains_the_row_and_a_zero_row_reaches_none(self, batch: IngestBatch) -> None:
    r = Recorder()
    run = IngestMatcherRun([r.matcher("in", 1, "income", "hinted"), r.matcher("out", 2, "expense", "explained")], batch, r.tally)
    assert await run.match(row(100)) is False
    assert await run.match(row(0)) is False
    assert r.calls == ["in"]

  async def test_gives_a_reread_only_the_matchers_that_take_one(self, batch: IngestBatch) -> None:
    r = Recorder()
    run = IngestMatcherRun([r.matcher("new-only", 1, "income", "none", on_reread=False), r.matcher("both", 2, "income", "none")], batch, r.tally)
    await run.match(row(100, reread=True))
    await run.match(row(100))
    assert r.calls == ["both", "new-only", "both"]

  async def test_hands_each_matcher_the_state_its_own_prepare_read_and_finish_the_inbound_ids(self, batch: IngestBatch) -> None:
    r = Recorder()
    finished: list[Any] = []
    matchers = [
      r.matcher("prepared", 1, "income", "none", prepare=state_of("state-a")),
      r.matcher("finisher", 2, "income", "none", prepare=state_of("state-b"), finish=lambda *args: finished.append(args)),
    ]
    prepared = IngestMatcherRun(matchers, batch, r.tally)
    await prepared.prepare()
    await prepared.match(row(100))
    prepared.finish(["tx-1"])
    assert r.calls == ["prepared(state-a)", "finisher(state-b)"]
    assert finished == [(batch, "state-b", ["tx-1"])]
    # A raw insert never prepares, but its batch still finishes.
    IngestMatcherRun(matchers, batch, r.tally).finish(["tx-2"])
    assert finished[-1] == (batch, None, ["tx-2"])

  async def test_a_failed_statement_leaves_the_batch_usable_and_an_unported_piece_is_never_swallowed(self, batch: IngestBatch) -> None:
    """Fortknox's own: one session runs the batch, so a refused statement must not poison the next matcher's."""
    r = Recorder()

    async def refused(b: IngestBatch, _state: Any, _row: IngestRow) -> Any:
      await b.session.execute(text("SELECT 1 / 0"))

    async def reads(b: IngestBatch, _state: Any, _row: IngestRow) -> Any:
      assert (await b.session.execute(text("SELECT 1"))).scalar() == 1
      return "explained"

    run = IngestMatcherRun([r.matcher("a", 1, "income", None, match=refused), r.matcher("b", 2, "income", None, match=reads)], batch, r.tally)
    assert await run.match(row(100)) is True
    assert r.tallies == [("a", "failed"), ("b", "explained")]
    with pytest.raises(PortStub):
      await IngestMatcherRun([r.matcher("stub", 1, "income", PortStub("x.ts:y"))], batch, r.tally).match(row(100))


def test_claims_keep_one_set_per_kind_and_expose_the_live_set() -> None:
  claims = IngestClaims()
  customer = claims.ids("customer_invoice")
  claims.add("customer_invoice", "inv-1")
  claims.add("supplier_invoice", "si-1")
  assert claims.has("customer_invoice", "inv-1")
  assert not claims.has("supplier_invoice", "inv-1")
  assert "inv-1" in customer
  assert claims.ids("payment_order") == set()
