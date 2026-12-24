"""Port of src/lib/salary/__tests__/correct-run.engine-input.test.ts (5 cases).

Posting port, step 2c: what the salary run correction hands the engine, recorded call by call and compared with
Accounted's committed fixture (fixtures/correct_run.engine-input.json, its content unchanged), taken before the producer went through
the port: every verifikat of the run in the order salary, avgifter, vacation, pension, with every argument. The retry
and failure scenarios pin the loop: a voucher an earlier attempt reversed is skipped, and a refused storno stops the
loop with the rest never tried.

The runs and their verifikat are real rows, written past the triggers (session_replication_role), and the business
events the real table. A storno the engine refuses takes the event it recorded with its savepoint, where the TS's stayed: the
next storno records it under the same key, so the stornos that stand share one event here too.
"""

import json
from pathlib import Path
from typing import Any

import pytest
from api.bookkeeping import engine
from api.bookkeeping.service import CannotReverseNonPostedError
from api.salary import correct_run
from api.settings import settings
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.fixtures.engine_input import event_inserts, event_links_of, left_out, record_engine_call, seed_recorded_company, without_event_links
from api.tests.salary.conftest import count
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent / "fixtures" / "correct_run.engine-input.json"
COMPANY = "00000000-0000-4000-8000-00000000c001"
USER = "00000000-0000-4000-8000-00000000a001"
SLOT_NUMBER = {"salary": 1, "avgifter": 2, "vacation": 3, "pension": 4}

SCENARIOS: list[dict[str, Any]] = [
  {
    "name": "four verifikat: salary, avgifter, vacation and pension reversed in that order",
    "slots": ["salary", "avgifter", "vacation", "pension"],
  },
  {"name": "two verifikat: salary and avgifter", "slots": ["salary", "avgifter"]},
  {
    "name": "a retry: the salary storno an earlier attempt posted is skipped, the rest are reversed",
    "slots": ["salary", "avgifter", "vacation"],
    "already_reversed": "salary",
  },
  {
    "name": "a storno refused on voucher 2: REVERSAL_FAILED, voucher 1 reversed, the rest never tried",
    "slots": ["salary", "avgifter", "vacation", "pension"],
    "refuse": "avgifter",
  },
]


def run_id_of(index: int) -> str:
  return f"00000000-0000-4000-8000-{index + 1:012d}"


def entry(index: int, slot: int) -> str:
  return f"00000000-0000-4000-8000-0000000{index + 1:02d}{slot:03d}"


async def seed_run(session: AsyncSession, index: int, scenario: dict[str, Any]) -> None:
  """The booked run as it stands before the correction, whatever an earlier round of the scenarios left."""
  await session.execute(text("SET LOCAL session_replication_role = replica"))
  await session.execute(text("DELETE FROM salary_runs WHERE company_id = :c"), {"c": COMPANY})
  await session.execute(
    text("""
      INSERT INTO journal_entries (id, company_id, user_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description, source_type, status)
      SELECT CAST(id AS uuid), :c, :u, :c, 0, 'L', DATE '2026-06-25', 'Lön', 'salary_payment', 'posted' FROM unnest(CAST(:ids AS text[])) id
      ON CONFLICT DO NOTHING
    """),
    {"c": COMPANY, "u": USER, "ids": [entry(index, SLOT_NUMBER[slot]) for slot in scenario["slots"]]},
  )
  await session.execute(
    text("""
      INSERT INTO salary_runs (id, company_id, user_id, status, period_year, period_month, payment_date, voucher_series,
                               salary_entry_id, avgifter_entry_id, vacation_entry_id, pension_entry_id)
      VALUES (:id, :c, :u, 'booked', 2026, 6, DATE '2026-06-25', 'L', :salary, :avgifter, :vacation, :pension)
    """),
    {"id": run_id_of(index), "c": COMPANY, "u": USER, **{s: entry(index, n) if s in scenario["slots"] else None for s, n in SLOT_NUMBER.items()}},
  )
  await session.execute(text("SET LOCAL session_replication_role = origin"))


async def run_scenarios(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  await seed_recorded_company(session, COMPANY, USER)
  out: list[dict[str, Any]] = []

  async def revoke(*_: Any) -> None:
    return None

  async def sync(*_: Any) -> dict[str, Any]:
    return {"ok": True}

  monkeypatch.setattr(correct_run, "revoke_links_for_run", revoke)
  monkeypatch.setattr(correct_run, "sync_vacation_ledger_for_employees", sync)
  for index, scenario in enumerate(SCENARIOS):
    await seed_run(session, index, scenario)
    calls: list[list[Any]] = []

    async def reverse(*args: Any, _index: int = index, _scenario: dict[str, Any] = scenario, _calls: list[list[Any]] = calls) -> dict[str, Any]:
      _calls.append(left_out(args))
      if "already_reversed" in _scenario and args[3] == entry(_index, SLOT_NUMBER[_scenario["already_reversed"]]):
        raise CannotReverseNonPostedError("reversed")
      if "refuse" in _scenario and args[3] == entry(_index, SLOT_NUMBER[_scenario["refuse"]]):
        raise RuntimeError("period locked")
      return {"id": f"storno-{args[3]}", "status": "posted"}

    monkeypatch.setattr(engine, "reverse_entry", reverse)
    connection = (await session.connection()).sync_connection
    with event_inserts(connection) as inserts:
      result = await correct_run.correct_salary_run(session, company_id=COMPANY, user_id=USER, run_id=run_id_of(index))
    outcome = (
      {"ok": True, "reversedEntryIds": result.reversed_entry_ids} if result.ok else {"ok": False, "code": result.code, "details": result.details or None}
    )
    out.append({"name": scenario["name"], "calls": [record_engine_call(c) for c in calls], "outcome": outcome, "event_inserts": len(inserts)})
  return out


def recorded(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
  return [{k: r[k] for k in ("name", "calls", "outcome")} for r in runs]


async def run_events(session: AsyncSession, index: int) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("SELECT *, id::text AS event_id FROM business_events WHERE company_id = :c AND subject_id = :r"), {"c": COMPANY, "r": run_id_of(index)}
  )
  return [dict(r) for r in rows.mappings()]


class TestSalaryRunCorrectionEngineInput:
  async def test_hands_the_engine_exactly_what_it_handed_it_before_the_port(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "")
    runs = await run_scenarios(session, monkeypatch)
    assert recorded(runs) == json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert await count(session, "SELECT count(*) FROM business_events WHERE company_id = :c", c=COMPANY) == 0
    assert all(r["calls"] for r in runs)

  async def test_with_posting_events_shadow_reverses_with_the_same_calls_every_storno_linked_to_the_runs_one_event(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "off")
    off = await run_scenarios(session, monkeypatch)
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    shadow = await run_scenarios(session, monkeypatch)
    for index, (run, before) in enumerate(zip(shadow, off, strict=True)):
      assert run["outcome"] == before["outcome"], run["name"]
      assert [without_event_links(c) for c in run["calls"]] == before["calls"], run["name"]
      # Tried once per storno; the first that stands records the event, the rest hit its key.
      assert run["event_inserts"] == len(run["calls"]), run["name"]
      (event,) = await run_events(session, index)
      refused = {SLOT_NUMBER[s] for s in (SCENARIOS[index].get("already_reversed"), SCENARIOS[index].get("refuse")) if s}
      for slot, call in enumerate(run["calls"], start=1):
        assert call[0] == 6, run["name"]
        (link,) = event_links_of(call)
        assert (link["role"], link["onFailure"]) == ("reversal", "log"), run["name"]
        if slot not in refused:
          assert link["id"] == event["event_id"], run["name"]

  async def test_with_posting_events_shadow_a_refused_event_write_still_reverses_with_exactly_the_off_calls(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "off")
    off = await run_scenarios(session, monkeypatch)
    await refuse_writes(session, "business_events")
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    refused = await run_scenarios(session, monkeypatch)
    assert recorded(refused) == recorded(off)

  async def test_with_posting_events_strict_a_refused_event_write_stops_the_correction_before_the_first_storno(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await refuse_writes(session, "business_events")
    monkeypatch.setattr(settings, "POSTING_EVENTS", "strict")
    for index, run in enumerate(await run_scenarios(session, monkeypatch)):
      assert run["calls"] == [], run["name"]
      assert (run["outcome"]["ok"], run["outcome"]["code"]) == (False, "REVERSAL_FAILED"), run["name"]
      assert (run["outcome"]["details"]["entry_id"], run["outcome"]["details"]["reversed_entry_ids"]) == (entry(index, 1), []), run["name"]

  async def test_records_what_happened_in_business_terms_a_storno_of_the_run_no_party_no_amount(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    await run_scenarios(session, monkeypatch)
    for index in range(len(SCENARIOS)):
      (event,) = await run_events(session, index)
      expected: dict[str, Any] = {
        "kind": "ledger.storno",
        "category": None,
        "subject_type": "salary_run",
        "party_type": None,
        "party_id": None,
        "currency": None,
        "amount": None,
        "amount_sek": None,
        "tax_amounts": [],
        "evidence": {"link_basis": "user_created"},
        "mapping_version": None,
        "jurisdiction": "SE",
        "idempotency_key": f"ledger.storno:salary_run:{run_id_of(index)}",
      }
      assert {k: event[k] for k in expected} == expected
      assert event["occurred_on"] is not None
