"""Port of src/app/api/transactions/[id]/uncategorize/__tests__/route.engine-input.test.ts (5): what the two uncategorize
doors (POST /transactions/{id}/uncategorize and its v1 twin) hand the engine, recorded call by call and compared with
Accounted's committed fixture (uncategorize.engine-input.json beside this file, copied verbatim).

The rows are database rows, so their ids stand in for the fixture's; reverse_entry is replaced by a recorder. Its options
are recorded under the fixture's camelCase keys. The POSTING_EVENTS cases wait for the posting port (bookkeeping.api.18),
the v1 scenarios for the v1 route.
"""

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from uuid import UUID, uuid4

import httpx
import pytest
from api.api_keys.service import generate_api_key
from api.bookkeeping import engine
from api.bookkeeping.service import CannotReverseNonPostedError
from api.models.user import User
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.banking.conftest import fetch_row, insert_transaction, refuse, replica
from api.tests.fixtures.engine_input import event_links_of, record_engine_call, without_event_links
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE: list[dict[str, Any]] = json.loads((Path(__file__).parent / "uncategorize.engine-input.json").read_text())
COMPANY = "00000000-0000-4000-8000-00000000c001"
USER = "00000000-0000-4000-8000-00000000a001"

POSTING_PORT = pytest.mark.needs_stub("api.bookkeeping.posting_mode.posting_events_mode")
V1_DOOR = pytest.mark.needs_stub("route:POST /api/v1/companies/[companyId]/transactions/[id]/uncategorize")

Door = Literal["session", "v1"]
DOORS = [pytest.param("session", id="session"), pytest.param("v1", id="v1", marks=V1_DOOR)]
# The bank line's verifikat: posted, not posted, or one the engine refuses to reverse.
ENTRIES = ("posted", "draft", "refused")
NAMES = {
  "posted": "a categorized row has its posted verifikat reversed",
  "draft": "a verifikat that is not posted is refused before the engine",
  "refused": "the engine refuses the storno",
}


@dataclass
class Run:
  name: str
  transaction_id: str
  entry_id: str
  reversals: list[list[Any]] = field(default_factory=list)
  resets: list[dict[str, Any]] = field(default_factory=list)
  outcome: dict[str, Any] = field(default_factory=dict)
  events: list[dict[str, Any]] = field(default_factory=list)


@pytest.fixture
def scenarios(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> Any:
  async def run_one(door: Door, entry: str) -> Run:
    index = [s["name"] for s in FIXTURE].index(f"{door}: {NAMES[entry]}")
    entry_id = await posted_entry(session, company, user)
    async with replica(session):
      if entry == "draft":
        await session.execute(text("UPDATE journal_entries SET status = 'draft' WHERE id = :id"), {"id": entry_id})
      tx_id = await insert_transaction(session, company, user.id, journal_entry_id=entry_id, is_business=True, category="expense_other")
    run = Run(FIXTURE[index]["name"], str(tx_id), str(entry_id))
    # The ids of this run as the fixture spells them.
    ids = {str(company): COMPANY, str(user.id): USER, str(entry_id): f"00000000-0000-4000-8000-0000000e{index + 1:04d}"}

    async def reverse_entry(*args: Any, **kwargs: Any) -> Any:
      options = {{"business_event": "businessEvent"}.get(k, k): v for k, v in kwargs.items() if v is not None and v is not False}
      run.reversals.append(record_engine_call([*(ids.get(str(a), a) for a in args), *([options] if options else [])]))
      if entry == "refused":
        raise CannotReverseNonPostedError("reversed")
      return {"id": str(uuid4()), "status": "posted"}

    monkeypatch.setattr(engine, "reverse_entry", reverse_entry)
    if door == "session":
      res = await client.post(f"/transactions/{tx_id}/uncategorize")
    else:
      key, key_hash, prefix = generate_api_key("live")
      await session.execute(
        text("""
          INSERT INTO api_keys (user_id, company_id, key_hash, key_prefix, name, scopes, mode)
          VALUES (:u, :c, :hash, :prefix, 'CI key', ARRAY['transactions:write'], 'live')
        """),
        {"u": user.id, "c": company, "hash": key_hash, "prefix": prefix},
      )
      res = await client.post(
        f"/api/v1/companies/{company}/transactions/{tx_id}/uncategorize",
        headers={"Authorization": f"Bearer {key}", "Idempotency-Key": f"engine-input-uncategorize-{uuid4()}"},
      )
    error = res.json().get("error")
    run.outcome = {"status": res.status_code, "error": error.get("code") if isinstance(error, dict) else error}
    row = await fetch_row(session, "transactions", tx_id)
    if row["journal_entry_id"] is None:
      run.resets = [{k: row[k] for k in ("is_business", "category", "journal_entry_id")}]
    events = await session.execute(text("SELECT * FROM business_events WHERE company_id = :c AND subject_id = :t"), {"c": company, "t": str(tx_id)})
    run.events = [dict(e) for e in events.mappings().all()]
    return run

  async def run_all(door: Door) -> list[Run]:
    return [await run_one(door, entry) for entry in ENTRIES]

  return run_all


def recorded(run: Run) -> dict[str, Any]:
  return {"name": run.name, "reversals": run.reversals, "resets": run.resets, "outcome": run.outcome}


@pytest.mark.parametrize("door", DOORS)
class TestUncategorizeEngineInput:
  async def test_hands_the_engine_exactly_what_it_handed_it_before_the_port(self, scenarios: Any, door: Door) -> None:
    runs = await scenarios(door)
    assert [recorded(run) for run in runs] == [s for s in FIXTURE if s["name"].startswith(f"{door}:")]
    assert [run.events for run in runs] == [[], [], []]

  @POSTING_PORT
  async def test_with_posting_events_shadow_reverses_with_the_same_call_plus_only_the_event_link(
    self, scenarios: Any, door: Door, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "off")
    off = await scenarios(door)
    monkeypatch.setenv("POSTING_EVENTS", "shadow")
    for run, before in zip(await scenarios(door), off, strict=True):
      assert (run.outcome, run.resets) == (before.outcome, before.resets)
      assert [without_event_links(call) for call in run.reversals] == before.reversals
      assert len(run.events) == len(before.reversals)
      for call, event in zip(run.reversals, run.events, strict=True):
        assert event_links_of(call) == [{"id": str(event["id"]), "role": "reversal", "onFailure": "log"}]

  @POSTING_PORT
  async def test_with_posting_events_shadow_a_refused_event_write_still_reverses_with_exactly_the_off_call(
    self, scenarios: Any, session: AsyncSession, door: Door, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "off")
    off = await scenarios(door)
    monkeypatch.setenv("POSTING_EVENTS", "shadow")
    async with refuse(session, "business_events", "INSERT", "business_events refused", "42501"):
      refused = await scenarios(door)
    assert [recorded(run) for run in refused] == [recorded(run) for run in off]

  @POSTING_PORT
  async def test_with_posting_events_strict_a_refused_event_write_stops_the_uncategorize_before_the_storno(
    self, scenarios: Any, session: AsyncSession, door: Door, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "strict")
    async with refuse(session, "business_events", "INSERT", "business_events refused", "42501"):
      for run in await scenarios(door):
        assert (run.reversals, run.resets) == ([], [])
        assert run.outcome["status"] >= 400

  @POSTING_PORT
  async def test_records_what_happened_in_business_terms_a_storno_of_the_bank_line_asked_for_by_the_caller(
    self, scenarios: Any, door: Door, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "shadow")
    run = (await scenarios(door))[0]
    [event] = run.events
    storno = {
      "kind": "ledger.storno",
      "category": None,
      "subject_type": "transaction",
      "party_type": None,
      "party_id": None,
      "currency": None,
      "amount": None,
      "amount_sek": None,
      "tax_amounts": [],
      "mapping_version": None,
      "jurisdiction": "SE",
      "idempotency_key": None,
    }
    assert {key: event[key] for key in storno} == storno
    assert str(event["subject_id"]) == run.transaction_id
    # On an API key the caller's request is client_asserted.
    assert event["evidence"]["link_basis"] == ("user_created" if door == "session" else "client_asserted")
    assert event["occurred_on"] is not None
