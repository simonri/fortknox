"""Port of src/lib/bookkeeping/__tests__/rot-rut-entries.engine-input.test.ts (5 cases).

Posting port, step 2f-2: what the ROT/RUT generators hand the engine, recorded call by call and compared with
Accounted's committed fixture (fixtures/rot_rut_entries.engine-input.json, copied verbatim), taken before the producers
went through the port. create_rot_rut_payout_set_entry is Skatteverket's payout (one begäran through
create_rot_rut_payout_entry, or several paid in one transfer), create_rot_rut_reclaim_entry the refused share booked
back onto the customer, and create_migrated_deduction_entry the migrated invoice's deduction moved from 1510 to 1513.
Every argument of every create_journal_entry call is recorded (record_engine_call), trailing absent ones dropped, with
the seeded company and user as the fixture's ids.

The door's posting context (`posting`, read only while the port is on) and create_migrated_deduction_entry are
rot-rut-entries.ts at f55bc8614 (bookkeeping.delta.22), so the first case is behind the pin until that chunk lands. The
other four run the scenarios with POSTING_EVENTS shadow and strict; the posting port and its mode are
bookkeeping.api.18 (api.bookkeeping.posting_mode is a stub), so they are needs_stub on it.
"""

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from api.bookkeeping import engine, rot_rut_entries
from api.bookkeeping.service import BookkeepingDatabaseError
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.bookkeeping.invoice_fakes import fake_invoice_owner_stubs
from api.tests.bookkeeping.test_invoice_payment_entries_engine_input import as_recorded, event_ids, events_of, matches, trim_trailing_undefined
from api.tests.fixtures.engine_input import RECORDED_UNDEFINED, event_links_of, record_engine_call
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.port_manifest import behind_pin
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent / "fixtures" / "rot_rut_entries.engine-input.json"
COMPANY = "00000000-0000-4000-8000-00000000c001"
USER = "00000000-0000-4000-8000-00000000a001"
PERIOD = "00000000-0000-4000-8000-00000000f001"
OPERATION = "00000000-0000-4000-8000-00000000e002"
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
POSTING_MODE = "api.bookkeeping.posting_mode.posting_events_mode"
ROT_RUT_ENTRIES_HEAD = behind_pin(
  "files", "src/lib/bookkeeping/rot-rut-entries.ts", "the generators take the door's posting context; createMigratedDeductionEntry"
)

# What a door hands down for the event (read only while the port is on).
HEADLESS: dict[str, Any] = {"linkBasis": {"link_basis": "user_created", "link_evidence": None}, "bankLine": False}
MATCHED: dict[str, Any] = {"linkBasis": {"link_basis": "user_confirmed", "link_evidence": None}, "bankLine": True}
STAGED_MATCH: dict[str, Any] = {
  "linkBasis": {"link_basis": "agent_proposed_user_approved", "link_evidence": {"pending_operation_id": OPERATION}},
  "bankLine": True,
}
CARRIED_OVER: dict[str, Any] = {"linkBasis": {"link_basis": "import_carried_over", "link_evidence": {"source_system": "visma"}}}


def row_id(kind: str, index: int) -> str:
  """A stable UUID: a begäran (r) or an invoice (i)."""
  return f"00000000-0000-4000-8000-{'2' if kind == 'r' else '3'}{index + 1:011d}"


SCENARIOS: list[dict[str, Any]] = [
  {
    "name": "payout: one RUT begäran paid in full to 1930",
    "kind": "payout",
    "params": {
      "requestId": row_id("r", 0),
      "requestName": "RUT 2026-01",
      "deductionType": "rut",
      "paymentDate": "2026-09-10",
      "amount": 2500,
    },
    "posting": HEADLESS,
  },
  {
    "name": "payout: one ROT begäran to 1940, the öre its invoices carried on 1513 to 3740",
    "kind": "payout",
    "params": {
      "requestId": row_id("r", 1),
      "requestName": "ROT 2026-02",
      "deductionType": "rot",
      "paymentDate": "2026-09-11",
      "amount": 6750,
      "oreRounding": 0.75,
      "invoiceCount": 2,
      "bankAccount": "1940",
    },
    "posting": MATCHED,
  },
  {
    "name": "payout: a grön teknik begäran",
    "kind": "payout",
    "params": {
      "requestId": row_id("r", 2),
      "requestName": "GT 2026-01",
      "deductionType": "gron_teknik",
      "paymentDate": "2026-09-12",
      "amount": 9700,
    },
  },
  {
    "name": "payout set: a ROT and a RUT begäran paid in one transfer",
    "kind": "payout_set",
    "params": {
      "paymentDate": "2026-09-14",
      "legs": [
        {
          "requestId": row_id("r", 3),
          "requestName": "ROT 2026-03",
          "deductionType": "rot",
          "amount": 4000,
          "oreRounding": 0.5,
          "invoiceCount": 1,
        },
        {"requestId": row_id("r", 4), "requestName": "RUT 2026-04", "deductionType": "rut", "amount": 1500.25},
      ],
    },
    "posting": STAGED_MATCH,
  },
  {
    "name": "payout set: two RUT begäran on 1940",
    "kind": "payout_set",
    "params": {
      "paymentDate": "2026-09-15",
      "bankAccount": "1940",
      "legs": [
        {"requestId": row_id("r", 5), "requestName": "RUT 2026-05", "deductionType": "rut", "amount": 3000},
        {"requestId": row_id("r", 6), "requestName": "RUT 2026-06", "deductionType": "rut", "amount": 2000},
      ],
    },
    "posting": MATCHED,
  },
  {
    "name": "payout set: no begäran refused before anything is read",
    "kind": "payout_set",
    "params": {"paymentDate": "2026-09-15", "legs": []},
  },
  {
    "name": "payout set: öre rounding beyond what the invoices could leave refused",
    "kind": "payout_set",
    "params": {
      "paymentDate": "2026-09-15",
      "legs": [
        {
          "requestId": row_id("r", 7),
          "requestName": "RUT 2026-07",
          "deductionType": "rut",
          "amount": 100,
          "oreRounding": 1.5,
          "invoiceCount": 1,
        },
      ],
    },
  },
  {
    "name": "payout: no open fiscal period, refused",
    "kind": "payout",
    "params": {
      "requestId": row_id("r", 8),
      "requestName": "RUT 2026-08",
      "deductionType": "rut",
      "paymentDate": "2026-09-16",
      "amount": 1000,
    },
    "no_period": True,
  },
  {
    "name": "reclaim: a RUT begäran refused for two invoices",
    "kind": "reclaim",
    "params": {
      "requestId": row_id("r", 9),
      "requestName": "RUT 2026-09",
      "deductionType": "rut",
      "bookingDate": "2026-09-20",
      "legs": [
        {"invoiceId": row_id("i", 0), "invoiceNumber": "1001", "amount": 2500},
        {"invoiceId": row_id("i", 1), "invoiceNumber": None, "amount": 1250.5},
      ],
    },
    "posting": HEADLESS,
  },
  {
    "name": "reclaim: a ROT share, legs of zero dropped",
    "kind": "reclaim",
    "params": {
      "requestId": row_id("r", 10),
      "requestName": "ROT 2026-10",
      "deductionType": "rot",
      "bookingDate": "2026-09-21",
      "legs": [
        {"invoiceId": row_id("i", 2), "invoiceNumber": "1003", "amount": 0},
        {"invoiceId": row_id("i", 3), "invoiceNumber": "1004", "amount": 3000},
      ],
    },
  },
  {
    "name": "reclaim: nothing refused, refused",
    "kind": "reclaim",
    "params": {
      "requestId": row_id("r", 11),
      "requestName": "RUT 2026-11",
      "deductionType": "rut",
      "bookingDate": "2026-09-22",
      "legs": [],
    },
  },
  {
    "name": "reclaim: no open fiscal period, refused",
    "kind": "reclaim",
    "params": {
      "requestId": row_id("r", 12),
      "requestName": "RUT 2026-12",
      "deductionType": "rut",
      "bookingDate": "2026-09-23",
      "legs": [{"invoiceId": row_id("i", 4), "invoiceNumber": "1005", "amount": 500}],
    },
    "no_period": True,
  },
  {
    "name": "reclassification: a migrated invoice's RUT deduction to 1513",
    "kind": "reclassification",
    "params": {
      "invoiceId": row_id("i", 5),
      "invoiceNumber": "V-1042",
      "deductionType": "rut",
      "amount": 3750,
      "bookingDate": "2026-09-24",
    },
    "posting": CARRIED_OVER,
  },
  {
    "name": "reclassification: a ROT deduction on an invoice without a number",
    "kind": "reclassification",
    "params": {
      "invoiceId": row_id("i", 6),
      "invoiceNumber": None,
      "deductionType": "rot",
      "amount": 1234.56,
      "bookingDate": "2026-09-25",
    },
  },
  {
    "name": "reclassification: a zero deduction, refused",
    "kind": "reclassification",
    "params": {
      "invoiceId": row_id("i", 7),
      "invoiceNumber": "V-1044",
      "deductionType": "rut",
      "amount": 0,
      "bookingDate": "2026-09-26",
    },
  },
  {
    "name": "reclassification: no open fiscal period, refused",
    "kind": "reclassification",
    "params": {
      "invoiceId": row_id("i", 8),
      "invoiceNumber": "V-1045",
      "deductionType": "rut",
      "amount": 100,
      "bookingDate": "2026-09-27",
    },
    "no_period": True,
  },
]

GENERATORS = {
  "payout": "create_rot_rut_payout_entry",
  "payout_set": "create_rot_rut_payout_set_entry",
  "reclaim": "create_rot_rut_reclaim_entry",
  "reclassification": "create_migrated_deduction_entry",
}


@pytest_asyncio.fixture
async def seeded(session: AsyncSession) -> Seeded:
  """A company with no cash accounts: a payout naming no account books on the 1930 fallback."""
  return await seed_company(session)


async def run_scenarios(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, seeded: Seeded) -> list[dict[str, Any]]:
  fake_invoice_owner_stubs(monkeypatch)
  ids = {str(seeded.company_id): COMPANY, str(seeded.user_id): USER}
  out: list[dict[str, Any]] = []
  for index, scenario in enumerate(SCENARIOS):
    calls: list[list[Any]] = []

    async def find_fiscal_period(*_: Any, _no_period: bool = bool(scenario.get("no_period"))) -> str | None:
      return None if _no_period else PERIOD

    async def create_journal_entry(*args: Any, _calls: list[list[Any]] = calls, _index: int = index, **kwargs: Any) -> dict[str, Any]:
      _calls.append([args[0], ids[str(args[1])], ids[str(args[2])], *args[3:], *([kwargs] if kwargs else [])])
      return {"id": f"je-{_index}", **args[3]}

    monkeypatch.setattr(engine, "find_fiscal_period", find_fiscal_period)
    monkeypatch.setattr(engine, "create_journal_entry", create_journal_entry)
    reads = [0]
    posting: Callable[[], dict[str, Any]] | None = None
    if scenario.get("posting"):

      def posting(_value: dict[str, Any] = scenario["posting"], _reads: list[int] = reads) -> dict[str, Any]:
        _reads[0] += 1
        return _value

    generate = getattr(rot_rut_entries, GENERATORS[scenario["kind"]])
    outcome: dict[str, Any]
    try:
      entry = await generate(session, seeded.company_id, seeded.user_id, scenario["params"], posting)
      outcome = {"posted": entry["id"]}
    except BookkeepingDatabaseError:
      outcome = {"threw": "BookkeepingDatabaseError"}
    except ValueError as err:
      outcome = {"threw": str(err)}
    out.append({"name": scenario["name"], "calls": [as_recorded(record_engine_call(c)) for c in calls], "outcome": outcome, "postingReads": reads[0]})
  return out


class TestRotRutGeneratorsEngineInput:
  @ROT_RUT_ENTRIES_HEAD
  async def test_hands_the_engine_exactly_what_it_handed_it_before_the_port(
    self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "")
    runs = await run_scenarios(monkeypatch, session, seeded)
    recorded = [{"name": r["name"], "calls": [trim_trailing_undefined(c) for c in r["calls"]], "outcome": r["outcome"]} for r in runs]
    assert recorded == json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert [event_ids(r) for r in runs] == [[] for _ in runs]
    # Off, the door's context is never even read.
    assert [r["postingReads"] for r in runs] == [0 for _ in runs]

  @pytest.mark.needs_stub(POSTING_MODE)
  async def test_with_posting_events_shadow_hands_the_engine_the_same_arguments_plus_only_the_event_link(
    self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "off")
    off = await run_scenarios(monkeypatch, session, seeded)
    monkeypatch.setenv("POSTING_EVENTS", "shadow")
    shadow = await run_scenarios(monkeypatch, session, seeded)
    for run, before in zip(shadow, off, strict=True):
      assert run["outcome"] == before["outcome"], run["name"]
      assert len(run["calls"]) == len(before["calls"]), run["name"]
      # A refusal before the engine: nothing posted and nothing recorded.
      events = await events_of(session, event_ids(run))
      assert len(events) == len(before["calls"]), run["name"]
      for call, before_call in zip(run["calls"], before["calls"], strict=True):
        # Off, the adapter's six-argument call: the producer's four plus two undefined positions.
        assert trim_trailing_undefined(before_call)[0] == 4, run["name"]
        assert call[0] == 7, run["name"]
        assert call[1:5] == before_call[1:5], run["name"]
        assert call[5:7] == [RECORDED_UNDEFINED, RECORDED_UNDEFINED], run["name"]
        assert event_links_of(call) == [{"id": events[0]["id"], "role": "produced", "onFailure": "log"}], run["name"]

  @pytest.mark.needs_stub(POSTING_MODE)
  async def test_with_posting_events_shadow_a_refused_event_write_still_posts_with_exactly_the_off_call(
    self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "off")
    off = await run_scenarios(monkeypatch, session, seeded)
    await refuse_writes(session, "business_events")
    monkeypatch.setenv("POSTING_EVENTS", "shadow")
    refused = await run_scenarios(monkeypatch, session, seeded)
    assert [{"calls": r["calls"], "outcome": r["outcome"]} for r in refused] == [{"calls": r["calls"], "outcome": r["outcome"]} for r in off]

  @pytest.mark.needs_stub(POSTING_MODE)
  async def test_with_posting_events_strict_a_refused_event_write_stops_the_posting_before_the_engine_is_called(
    self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "off")
    off = await run_scenarios(monkeypatch, session, seeded)
    await refuse_writes(session, "business_events")
    monkeypatch.setenv("POSTING_EVENTS", "strict")
    for run, before in zip(await run_scenarios(monkeypatch, session, seeded), off, strict=True):
      assert run["calls"] == [], run["name"]
      # A generator's own refusal comes first, as before; a posting stops on the event.
      assert run["outcome"] == ({"threw": "BookkeepingDatabaseError"} if before["calls"] else before["outcome"]), run["name"]

  @pytest.mark.needs_stub(POSTING_MODE)
  async def test_records_what_happened_in_business_terms(self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "shadow")
    runs = await run_scenarios(monkeypatch, session, seeded)
    events = {r["name"]: await events_of(session, event_ids(r)) for r in runs}

    def event(prefix: str) -> dict[str, Any]:
      return next(rows for name, rows in events.items() if name.startswith(prefix))[0]

    # Skatteverket's payout: no subject (a begäran has no handle), no party, no moms.
    matches(
      event("payout: one RUT begäran"),
      {
        "kind": "se.rot_rut.payout_received",
        "category": None,
        "occurred_on": "2026-09-10",
        "subject_type": None,
        "subject_id": None,
        "party_type": None,
        "party_id": None,
        "currency": "SEK",
        "amount": 2500,
        "amount_sek": 2500,
        "tax_amounts": [],
        "evidence": {"link_basis": "user_created"},
        "pending_operation_id": None,
        "jurisdiction": "SE",
        "idempotency_key": None,
      },
    )
    assert re.match(r"^se\.rot-rut-lines@", event("payout: one RUT begäran")["mapping_version"])
    # The kronor that reached the bank: the öre cleared on 3740 is not money in.
    matches(event("payout: one ROT begäran to 1940"), {"amount": 6750, "amount_sek": 6750, "evidence": {"direction": "in", "link_basis": "user_confirmed"}})
    # Without a context from the door: no link basis, never a guess.
    matches(event("payout: a grön teknik begäran"), {"amount": 9700, "evidence": {}})
    assert "link_basis" not in event("payout: a grön teknik begäran")["evidence"]
    # One event for the whole transfer.
    matches(
      event("payout set: a ROT and a RUT"),
      {
        "amount": 5500.25,
        "amount_sek": 5500.25,
        "evidence": {"direction": "in", "link_basis": "agent_proposed_user_approved", "link_evidence": {"pending_operation_id": OPERATION}},
        "pending_operation_id": OPERATION,
      },
    )
    matches(event("payout set: two RUT begäran on 1940"), {"amount": 5000})
    # The refused share, every invoice's together; zero legs dropped as in the lines.
    matches(
      event("reclaim: a RUT begäran refused"),
      {
        "kind": "se.rot_rut.reclaimed",
        "occurred_on": "2026-09-20",
        "subject_type": None,
        "party_type": None,
        "currency": "SEK",
        "amount": 3750.5,
        "amount_sek": 3750.5,
        "tax_amounts": [],
        "evidence": {"link_basis": "user_created"},
      },
    )
    matches(event("reclaim: a ROT share"), {"amount": 3000})
    # The migrated invoice is the subject; the deduction came over from the provider.
    matches(
      event("reclassification: a migrated invoice's RUT"),
      {
        "kind": "se.rot_rut.reclassified",
        "occurred_on": "2026-09-24",
        "subject_type": "invoice",
        "subject_id": row_id("i", 5),
        "party_type": None,
        "currency": "SEK",
        "amount": 3750,
        "amount_sek": 3750,
        "tax_amounts": [],
        "evidence": {"link_basis": "import_carried_over", "link_evidence": {"source_system": "visma"}},
      },
    )
    matches(event("reclassification: a ROT deduction"), {"amount": 1234.56, "subject_id": row_id("i", 6)})
    for rows in events.values():
      for row in rows:
        assert UUID_RE.match(row["id"])
