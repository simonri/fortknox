"""Port of src/lib/bookkeeping/__tests__/cancel-orphaned-entry.engine-input.test.ts (4 cases).

Posting port, step 2i: what the compensation of a verifikat a door could not keep (reverse_orphaned_journal_entry)
hands the engine, recorded call by call and compared with Accounted's committed fixture
(fixtures/cancel_orphaned_entry.engine-input.json, copied verbatim), taken before its last direct engine call went
through the port. Every argument of reverse_entry is recorded; the gap explanations are read back from the real
voucher_gap_explanations table.

The door's own storno event (stornoEvent) is the f55bc8614 signature of cancel-orphaned-entry.ts (bookkeeping.delta.18),
so the first case is behind the pin until that chunk lands. The other three run the scenarios with POSTING_EVENTS
shadow and strict; the posting port and its mode are bookkeeping.api.18 (api.bookkeeping.posting_mode is a stub), so
they are needs_stub on it.
"""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from api.bookkeeping import engine
from api.bookkeeping.cancel_orphaned_entry import reverse_orphaned_journal_entry
from api.bookkeeping.service import CannotReverseNonPostedError
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.bookkeeping.test_accruals_route_engine_input import events_of
from api.tests.fixtures.engine_input import event_links_of, record_engine_call, without_event_links
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent / "fixtures" / "cancel_orphaned_entry.engine-input.json"
COMPANY = "00000000-0000-4000-8000-00000000c001"
USER = "00000000-0000-4000-8000-00000000a001"
POSTING_MODE = "api.bookkeeping.posting_mode.posting_events_mode"
GAP_EXPLANATION = "Verifikation som inte kunde kopplas; automatisk storno."

SCENARIOS: list[dict[str, Any]] = [
  {"name": "a caller without its own storno event", "with_event": False},
  {"name": "a caller that hands down its storno event", "with_event": True},
  {"name": "the engine refuses the storno of a caller without an event", "with_event": False, "refuse": True},
]


def entry_id(index: int) -> str:
  return f"00000000-0000-4000-8000-0000000e{index + 1:04d}"


def door_event() -> dict[str, Any]:
  return {
    "kind": "ledger.storno",
    "occurredOn": "2026-03-20",
    "subject": {"type": "transaction", "id": "00000000-0000-4000-8000-00000000b001"},
    "evidence": {"link_basis": "system_derived"},
    "jurisdiction": "SE",
  }


async def _gap_explanations(session: AsyncSession) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("""
      SELECT company_id::text AS company_id, user_id::text AS user_id, fiscal_period_id::text AS fiscal_period_id, voucher_series,
             gap_start, gap_end, explanation
      FROM voucher_gap_explanations WHERE company_id = CAST(:c AS uuid) ORDER BY created_at
    """),
    {"c": COMPANY},
  )
  return [dict(r) for r in rows.mappings().all()]


async def run_scenarios(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  out: list[dict[str, Any]] = []
  for index, scenario in enumerate(SCENARIOS):
    reversals: list[list[Any]] = []

    async def reverse(*args: Any, refuse: bool = bool(scenario.get("refuse")), _calls: list[list[Any]] = reversals, **kwargs: Any) -> dict[str, Any]:
      _calls.append([*args, *([kwargs] if kwargs else [])])
      if refuse:
        raise CannotReverseNonPostedError("reversed")
      return {"id": f"storno-{args[3]}", "status": "posted"}

    monkeypatch.setattr(engine, "reverse_entry", reverse)
    before = await _gap_explanations(session)
    extra: list[Callable[[], dict[str, Any]]] = [door_event] if scenario["with_event"] else []
    await reverse_orphaned_journal_entry(session, COMPANY, USER, entry_id(index), GAP_EXPLANATION, *extra)  # type: ignore[call-arg]
    out.append(
      {
        "name": scenario["name"],
        "reversals": [record_engine_call(c) for c in reversals],
        "gapExplanations": (await _gap_explanations(session))[len(before) :],
      }
    )
  return out


class TestOrphanedVerifikatCompensationEngineInput:
  @behind_pin("files", "src/lib/bookkeeping/cancel-orphaned-entry.ts", "reverseOrphanedJournalEntry takes the door's stornoEvent")
  async def test_hands_the_engine_exactly_what_it_got_before_the_port(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "")
    recorded = await run_scenarios(session, monkeypatch)
    assert recorded == json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert (await session.execute(text("SELECT count(*) FROM business_events WHERE company_id = CAST(:c AS uuid)"), {"c": COMPANY})).scalar_one() == 0

  @pytest.mark.needs_stub(POSTING_MODE)
  async def test_with_posting_events_shadow_reverses_with_the_same_call_plus_only_the_event_link(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "off")
    off = await run_scenarios(session, monkeypatch)
    monkeypatch.setenv("POSTING_EVENTS", "shadow")
    shadow = await run_scenarios(session, monkeypatch)
    events: list[list[dict[str, Any]]] = []
    for run, off_run in zip(shadow, off, strict=True):
      assert run["gapExplanations"] == off_run["gapExplanations"], run["name"]
      assert [without_event_links(c) for c in run["reversals"]] == off_run["reversals"], run["name"]
      links = [link for c in run["reversals"] for link in event_links_of(c)]
      assert [{k: v for k, v in link.items() if k != "id"} for link in links] == [{"role": "reversal", "onFailure": "log"}], run["name"]
      events.append(await events_of(session, [link["id"] for link in links]))
      assert len(events[-1]) == 1, run["name"]
    # Without a door's event: ledger.storno of the verifikat reversed, nobody chose it.
    first = events[0][0]
    assert (first["kind"], first["subject_type"], first["subject_id"], first["evidence"]["link_basis"]) == (
      "ledger.storno",
      "journal_entry",
      entry_id(0),
      "system_derived",
    )
    assert (events[1][0]["kind"], events[1][0]["subject_type"]) == ("ledger.storno", "transaction")

  @pytest.mark.needs_stub(POSTING_MODE)
  async def test_with_posting_events_shadow_a_refused_event_write_still_reverses_with_exactly_the_off_call(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "off")
    off = await run_scenarios(session, monkeypatch)
    await refuse_writes(session, "business_events")
    monkeypatch.setenv("POSTING_EVENTS", "shadow")
    refused = await run_scenarios(session, monkeypatch)
    assert refused == off

  @pytest.mark.needs_stub(POSTING_MODE)
  async def test_with_posting_events_strict_a_refused_event_write_stops_the_compensation_before_the_engine_no_gap_documented(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await refuse_writes(session, "business_events")
    monkeypatch.setenv("POSTING_EVENTS", "strict")
    for run in await run_scenarios(session, monkeypatch):
      assert run["reversals"] == [], run["name"]
      assert run["gapExplanations"] == [], run["name"]
