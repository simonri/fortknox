"""lib/bookkeeping/__tests__/reverse-entry-hook-registry.test.ts (new at f55bc8614): reverse_entry against the reversal
hook registry, with the hook list (api.common.composition.reversal_hooks.REVERSAL_HOOKS) swapped for the test's own:
there is no hooks parameter a caller could leave empty.

- A source type that needs a mirror with no hook registered refuses the storno before anything is written: no row, no
  voucher number.
- before_reversal runs before any write, and its raise refuses the storno.
- after_reversal hooks run after the storno is posted and the original is marked reversed, in list order, one at a
  time, before the emits; an unexpected raise propagates with the storno standing and the emits skipped.

On real Postgres rather than the TS's recorded Supabase calls: "nothing written" is read from journal_entries and the
next voucher number, and the storno handed to after_reversal carries its real entry_date (the TS mock answered none).
The engine reads the registry from REVERSAL_HOOKS at f55bc8614 (bookkeeping.delta.20, engine.ts); until that chunk
closes the cases that need it are behind the pin. The posting-port case waits for the port (bookkeeping.api.18).
"""

import asyncio
import importlib
from collections.abc import Iterator
from typing import Any

import pytest
from api.bookkeeping import engine
from api.bookkeeping.reversal_hooks import REVERSAL_MIRROR_REQUIRED, ReversalHook, ReversalHookContext
from api.bookkeeping.service import ReversalHookMissingError
from api.common.composition import reversal_hooks as composition
from api.events.bus import event_bus
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs, insert_accounts
from api.tests.fixtures.pg import Seeded, scalar, seed_company
from api.tests.port_manifest import behind_pin
from api.transactions import service as banking
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ENGINE_HEAD = behind_pin("files", "src/lib/bookkeeping/engine.ts", "reverseEntry selects and runs REVERSAL_HOOKS, refusing a required mirror with none")
# The posting port (bookkeeping.api.18), as test_invoice_cash_installment_event.py names it.
POSTING_PORT = "api.bookkeeping.posting_mode.posting_events_mode"


@pytest.fixture
def trace(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
  """Every emit and the bank-row release RPC, in order, as the TS trace recorded them."""
  fake_engine_owner_stubs(monkeypatch)
  steps: list[str] = []

  async def emit(evt: Any, *, session: Any) -> None:
    del session
    steps.append(f"emit {evt.type}")

  release = banking.release_reversed_entry_transactions

  async def traced_release(*args: Any, **kwargs: Any) -> Any:
    steps.append("rpc release_reversed_entry_transactions")
    return await release(*args, **kwargs)

  monkeypatch.setattr(event_bus, "emit", emit)
  monkeypatch.setattr(banking, "release_reversed_entry_transactions", traced_release)
  yield steps


@pytest.fixture
def hooks(monkeypatch: pytest.MonkeyPatch) -> list[ReversalHook]:
  """The registry, empty: a test registers the hooks it needs."""
  registry: list[ReversalHook] = []
  monkeypatch.setattr(composition, "REVERSAL_HOOKS", registry)
  return registry


async def posted_original(session: AsyncSession, trace: list[str], source_type: str) -> tuple[Seeded, dict[str, Any]]:
  """A posted verifikat of `source_type`; the trace starts after its own commit."""
  s = await seed_company(session)
  await insert_accounts(session, s.company_id, s.user_id, "1510", "1930")
  original = await engine.create_journal_entry(
    session,
    s.company_id,
    s.user_id,
    {
      "fiscal_period_id": str(s.fiscal_period_id),
      "entry_date": "2026-03-10",
      "description": "Original",
      "source_type": source_type,
      "source_id": str(s.fiscal_period_id) if source_type != "manual" else None,
      "lines": [
        {"account_number": "1930", "debit_amount": 100, "credit_amount": 0},
        {"account_number": "1510", "debit_amount": 0, "credit_amount": 100},
      ],
    },
  )
  trace.clear()
  return s, original


async def entry_count(session: AsyncSession, s: Seeded) -> int:
  return await scalar(session, "SELECT count(*) FROM journal_entries WHERE company_id = :c", c=s.company_id)


async def status_of(session: AsyncSession, entry_id: str) -> str:
  return await scalar(session, "SELECT status FROM journal_entries WHERE id = CAST(:id AS uuid)", id=entry_id)


async def assert_nothing_written(session: AsyncSession, s: Seeded, original: dict[str, Any]) -> None:
  assert await entry_count(session, s) == 1
  assert await status_of(session, original["id"]) == "posted"
  # No voucher number was spent: the next one follows the original.
  series = original["voucher_series"]
  assert await engine.get_next_voucher_number(session, s.company_id, original["fiscal_period_id"], series) == original["voucher_number"] + 1


def reverse(session: AsyncSession, s: Seeded, original: dict[str, Any]) -> Any:
  return engine.reverse_entry(session, str(s.company_id), str(s.user_id), original["id"])


class TestAMissingRequiredHookRefusesTheStorno:
  @ENGINE_HEAD
  async def test_refuses_a_rot_rut_reclaim_storno_with_reversal_hook_missing_before_any_write(
    self, session: AsyncSession, trace: list[str], hooks: list[ReversalHook]
  ) -> None:
    s, original = await posted_original(session, trace, "rot_rut_reclaim")
    with pytest.raises(ReversalHookMissingError) as refusal:
      await reverse(session, s, original)
    assert (refusal.value.code, getattr(refusal.value, "sourceType", None)) == ("REVERSAL_HOOK_MISSING", "rot_rut_reclaim")
    assert trace == []
    await assert_nothing_written(session, s, original)

  @ENGINE_HEAD
  @pytest.mark.parametrize("source_type", REVERSAL_MIRROR_REQUIRED)
  async def test_refuses_a_required_source_type_with_no_hook_registered_writing_nothing(
    self, session: AsyncSession, trace: list[str], hooks: list[ReversalHook], source_type: str
  ) -> None:
    s, original = await posted_original(session, trace, source_type)
    with pytest.raises(ReversalHookMissingError):
      await reverse(session, s, original)
    await assert_nothing_written(session, s, original)

  async def test_reverses_a_source_type_that_needs_no_mirror_with_no_hook_registered(
    self, session: AsyncSession, trace: list[str], hooks: list[ReversalHook]
  ) -> None:
    s, original = await posted_original(session, trace, "manual")
    storno = await reverse(session, s, original)
    assert await status_of(session, storno["id"]) == "posted"
    assert await status_of(session, original["id"]) == "reversed"
    assert trace[-2:] == ["emit journal_entry.committed", "emit journal_entry.reversed"]


class TestRunningTheRegisteredHooks:
  @ENGINE_HEAD
  async def test_hands_each_hook_the_session_the_company_the_actor_and_the_original_as_read(
    self, session: AsyncSession, trace: list[str], hooks: list[ReversalHook]
  ) -> None:
    s, original = await posted_original(session, trace, "manual")
    seen: list[ReversalHookContext] = []

    async def probe(ctx: ReversalHookContext) -> None:
      seen.append(ctx)

    hooks.append(ReversalHook(id="probe", module="ledger", source_types=("manual",), before_reversal=probe, after_reversal=probe))
    storno = await reverse(session, s, original)
    assert len(seen) == 2
    before, after = seen
    assert (before.session, before.company_id, before.user_id, before.storno) == (session, str(s.company_id), str(s.user_id), None)
    assert (before.entry["id"], before.entry["status"], before.entry["source_type"]) == (original["id"], "posted", "manual")
    # after_reversal also gets the storno it follows.
    assert (after.session, after.company_id, after.user_id) == (session, str(s.company_id), str(s.user_id))
    assert after.entry is before.entry
    assert after.storno == {"id": storno["id"], "entry_date": "2026-03-10"}

  @ENGINE_HEAD
  async def test_refuses_before_any_write_when_a_before_reversal_raises_and_runs_no_after_reversal(
    self, session: AsyncSession, trace: list[str], hooks: list[ReversalHook]
  ) -> None:
    s, original = await posted_original(session, trace, "manual")
    after_calls: list[ReversalHookContext] = []

    async def refuse(ctx: ReversalHookContext) -> None:
      raise RuntimeError("held")

    async def after(ctx: ReversalHookContext) -> None:
      after_calls.append(ctx)

    hooks.append(ReversalHook(id="refuser", module="ledger", source_types=("manual",), before_reversal=refuse, after_reversal=after))
    with pytest.raises(RuntimeError, match="held"):
      await reverse(session, s, original)
    assert trace == []
    await assert_nothing_written(session, s, original)
    assert after_calls == []

  @ENGINE_HEAD
  async def test_runs_after_reversal_hooks_in_list_order_one_at_a_time_after_the_cas_and_before_the_emits(
    self, session: AsyncSession, trace: list[str], hooks: list[ReversalHook]
  ) -> None:
    s, original = await posted_original(session, trace, "manual")

    async def first(ctx: ReversalHookContext) -> None:
      # The CAS has landed when the hooks run.
      trace.append(f"first:start original={await status_of(session, original['id'])}")
      # Yields to the event loop: hooks started together would interleave here.
      await asyncio.sleep(0.005)
      trace.append("first:end")

    async def second(ctx: ReversalHookContext) -> None:
      trace.append("second")

    hooks.extend(
      [
        ReversalHook(id="first", module="ledger", source_types=("manual",), after_reversal=first),
        ReversalHook(id="second", module="invoicing", source_types=("manual",), after_reversal=second),
      ]
    )
    await reverse(session, s, original)
    at = trace.index
    assert "first:start original=reversed" in trace
    assert at("first:start original=reversed") > at("rpc release_reversed_entry_transactions")
    assert at("first:end") == at("first:start original=reversed") + 1
    assert at("second") == at("first:end") + 1
    assert at("emit journal_entry.committed") > at("second")

  @ENGINE_HEAD
  async def test_propagates_an_after_reversal_raise_the_storno_stands_later_hooks_and_the_emits_are_skipped(
    self, session: AsyncSession, trace: list[str], hooks: list[ReversalHook]
  ) -> None:
    s, original = await posted_original(session, trace, "manual")
    second_calls: list[ReversalHookContext] = []

    async def failing(ctx: ReversalHookContext) -> None:
      raise RuntimeError("mirror failed")

    async def second(ctx: ReversalHookContext) -> None:
      second_calls.append(ctx)

    hooks.extend(
      [
        ReversalHook(id="failing", module="ledger", source_types=("manual",), after_reversal=failing),
        ReversalHook(id="second", module="ledger", source_types=("manual",), after_reversal=second),
      ]
    )
    with pytest.raises(RuntimeError, match="mirror failed"):
      await reverse(session, s, original)
    assert await status_of(session, original["id"]) == "reversed"
    storno_statuses = (
      (await session.execute(text("SELECT status FROM journal_entries WHERE reverses_id = CAST(:id AS uuid)"), {"id": original["id"]})).scalars().all()
    )
    assert storno_statuses == ["posted"]
    assert second_calls == []
    assert [step for step in trace if step.startswith("emit ")] == []


STORNO_EVENT: dict[str, Any] = {
  "kind": "ledger.storno",
  "occurredOn": "2026-10-18",
  "subject": {"type": "journal_entry", "id": "00000000-0000-4000-8000-0000000e0001"},
  "evidence": {"link_basis": "user_created"},
}


class TestReverseEntryThroughThePostingPort:
  """Step 2i: the registry refuses exactly as before, in every POSTING_EVENTS mode."""

  @pytest.mark.needs_stub(POSTING_PORT)
  @pytest.mark.parametrize("mode", ["off", "shadow", "strict"])
  async def test_a_storno_of_a_source_type_with_no_required_hook_refuses_with_reversal_hook_missing_no_verifikat_written(
    self, session: AsyncSession, trace: list[str], hooks: list[ReversalHook], monkeypatch: pytest.MonkeyPatch, mode: str
  ) -> None:
    monkeypatch.setenv("POSTING_EVENTS", mode)
    port = importlib.import_module("api.bookkeeping.posting_port")
    s, original = await posted_original(session, trace, "rot_rut_reclaim")
    with pytest.raises(ReversalHookMissingError) as refusal:
      await port.reverse_journal_entry(
        session=session,
        company_id=str(s.company_id),
        user_id=str(s.user_id),
        entry_id=original["id"],
        event=STORNO_EVENT,
        role="reversal",
      )
    assert (refusal.value.code, getattr(refusal.value, "sourceType", None)) == ("REVERSAL_HOOK_MISSING", "rot_rut_reclaim")
    await assert_nothing_written(session, s, original)
    # Only the event the port records first (shadow, strict); nothing on the journal.
    events = await scalar(session, "SELECT count(*) FROM business_events WHERE company_id = :c", c=s.company_id)
    assert events == (0 if mode == "off" else 1)
