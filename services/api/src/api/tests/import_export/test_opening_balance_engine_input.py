"""Port of src/lib/import/opening-balance/__tests__/service.engine-input.test.ts (5 cases).

Posting port, step 2h: what set_opening_balances and correct_opening_balances hand the engine, recorded call by call and
compared with Accounted's committed fixture (fixtures/opening_balance_service.engine-input.json, copied verbatim). With
POSTING_EVENTS shadow the engine must get the same arguments plus only the event link, and a refused event write still
posts; under strict it stops the ingående balans before any engine call.

The TS mocked the engine and the database. Here every scenario has a company of its own, the recorded calls go on to the
engine, and only the step a scenario needs to fail is refused. This run's ids are mapped to the fixture's, and the year's
voucher sequence stands at 6 so that the verifikat gets the fixture's number.
"""

import json
from pathlib import Path
from typing import Any

import pytest
import structlog
from api.bookkeeping import engine
from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.journal_rpc import RpcError
from api.common.dates import today_iso_stockholm
from api.settings import settings
from api.sie.opening_balance import service
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.bookkeeping.test_invoice_payment_entries_engine_input import as_recorded, events_of
from api.tests.fixtures.engine_input import event_inserts, event_links_of, left_out, record_engine_call, without_event_links
from api.tests.fixtures.pg import Seeded, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent / "fixtures" / "opening_balance_service.engine-input.json"
COMPANY = "00000000-0000-4000-8000-00000000c001"
USER = "00000000-0000-4000-8000-00000000a001"
PERIOD = "00000000-0000-4000-8000-00000000f001"
OLD_IB = "00000000-0000-4000-8000-0000000e0001"
NEW_IB = "00000000-0000-4000-8000-0000000e0002"

LINES = [
  {"account_number": account, "debit_amount": debit, "credit_amount": credit}
  for account, debit, credit in (
    ("1930", 98500, 0),
    ("1510", 20000, 0),
    ("2081", 0, 25000),
    ("2440", 0, 13500),
    ("2091", 0, 80000),
    # A zero row is dropped before the verifikat is built.
    ("1630", 0, 0),
  )
]
# (name, door, the step that fails, the verifikat's text)
SCENARIOS: list[tuple[str, str, str | None, str | None]] = [
  ("set: the IB of a year", "set", None, None),
  ("set: the IB of a year under its own text", "set", None, "IB enligt tidigare system"),
  ("correct: the corrected IB, the storno of the old one, the relink", "correct", None, None),
  ("correct whose relink is refused: the corrected IB is stornoed again", "correct", "relink", None),
  ("correct whose storno of the old IB fails: the corrected IB is stornoed again", "correct", "storno", None),
]


async def _old_ib(monkeypatch: pytest.MonkeyPatch, ctx: OperationContext, s: Seeded) -> str:
  """The year's IB, A1, booked with the posting events off so that it leaves none."""
  with monkeypatch.context() as patch:
    patch.setattr(settings, "POSTING_EVENTS", "off")
    booked = await service.set_opening_balances(
      ctx, {"fiscal_period_id": str(s.fiscal_period_id), "lines": LINES[:2] + [{**LINES[2], "credit_amount": 118500}]}
    )
  assert booked.ok, booked
  return booked.data["journal_entry_id"]


async def _run(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, scenario: tuple[str, str, str | None, str | None]) -> dict[str, Any]:
  name, door, failing, description = scenario
  s = await seed_company(session)
  ctx = OperationContext(session, s.company_id, s.user_id, structlog.get_logger("test"))
  ids = {str(s.company_id): COMPANY, str(s.user_id): USER, str(s.fiscal_period_id): PERIOD}
  old = await _old_ib(monkeypatch, ctx, s) if door == "correct" else None
  if old is not None:
    ids[old] = OLD_IB
  await session.execute(
    text("""
      INSERT INTO voucher_sequences (user_id, company_id, fiscal_period_id, voucher_series, last_number) VALUES (:u, :c, :p, 'A', 6)
      ON CONFLICT (company_id, fiscal_period_id, voucher_series) DO UPDATE SET last_number = 6
    """),
    {"u": s.user_id, "c": s.company_id, "p": s.fiscal_period_id},
  )

  calls: list[tuple[str, list[Any]]] = []
  create, reverse = engine.create_journal_entry, engine.reverse_entry

  def record(fn: str, args: tuple[Any, ...]) -> None:
    calls.append((fn, record_engine_call([args[0], str(args[1]), str(args[2]), *left_out(args)[3:]])))

  async def create_journal_entry(*args: Any) -> Any:
    record("createJournalEntry", args)
    entry = await create(*args)
    ids[str(entry["id"])] = NEW_IB
    return entry

  async def reverse_entry(*args: Any) -> Any:
    record("reverseEntry", args)
    if failing == "storno" and args[3] == old:
      raise RuntimeError("storno refused")
    return await reverse(*args)

  async def refused_link(*_: Any) -> None:
    raise RpcError("Insufficient role to relink opening balance")

  input_: dict[str, Any] = {"fiscal_period_id": str(s.fiscal_period_id), "lines": LINES}
  with monkeypatch.context() as patch, event_inserts((await session.connection()).sync_connection) as inserts:
    patch.setattr(engine, "create_journal_entry", create_journal_entry)
    patch.setattr(engine, "reverse_entry", reverse_entry)
    if failing == "relink":
      patch.setattr(service, "replace_period_opening_balance_link", refused_link)
    if door == "set":
      result = await service.set_opening_balances(ctx, {**input_, "description": description})
    else:
      result = await service.correct_opening_balances(ctx, input_)

  outcome = {"ok": True, "data": result.data} if result.ok else {"ok": False, "code": result.code}
  recorded = json.dumps(as_recorded({"name": name, "calls": [[fn, *call] for fn, call in calls], "outcome": outcome}), ensure_ascii=False)
  for real, fixture in ids.items():
    recorded = recorded.replace(real, fixture)
  return {**json.loads(recorded), "event_writes": len(inserts), "period": str(s.fiscal_period_id)}


async def run_scenarios(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, posting_events: str) -> list[dict[str, Any]]:
  monkeypatch.setattr(settings, "POSTING_EVENTS", posting_events)
  return [await _run(monkeypatch, session, scenario) for scenario in SCENARIOS]


def _links(run: dict[str, Any]) -> list[Any]:
  return [link for call in run["calls"] for link in event_links_of(call[1:])]


def _plain(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
  return [{key: run[key] for key in ("name", "calls", "outcome")} for run in runs]


class TestOpeningBalanceServiceEngineInput:
  async def test_hands_the_engine_exactly_what_it_handed_it_before_the_port(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    runs = await run_scenarios(monkeypatch, session, "")
    assert _plain(runs) == json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert [run["event_writes"] for run in runs] == [0] * len(runs)

  async def test_shadow_hands_the_engine_the_same_calls_plus_only_the_event_link(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    off = await run_scenarios(monkeypatch, session, "off")
    for run, before in zip(await run_scenarios(monkeypatch, session, "shadow"), off, strict=True):
      name = run["name"]
      assert run["outcome"] == before["outcome"], name
      assert [[call[0], *without_event_links(call[1:])] for call in run["calls"]] == before["calls"], name
      # The link is in the options, after the positions the call leaves out.
      assert [call[1] for call in run["calls"]] == [7 if call[0] == "createJournalEntry" else 6 for call in run["calls"]], name
      # One event per engine call: each IB and each storno.
      links = _links(run)
      assert run["event_writes"] == len(links) == len(run["calls"]), name
      roles = ["produced" if call[0] == "createJournalEntry" else "reversal" for call in run["calls"]]
      assert [(link["role"], link["onFailure"]) for link in links] == [(role, "log") for role in roles], name

  async def test_shadow_with_a_refused_event_write_still_posts_with_exactly_the_off_calls(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    off = await run_scenarios(monkeypatch, session, "off")
    await refuse_writes(session, "business_events")
    refused = await run_scenarios(monkeypatch, session, "shadow")
    assert _plain(refused) == _plain(off)
    assert [run["event_writes"] for run in refused] == [len(run["calls"]) for run in off]

  async def test_strict_with_a_refused_event_write_stops_the_ib_before_any_engine_call(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    await refuse_writes(session, "business_events")
    for run in await run_scenarios(monkeypatch, session, "strict"):
      code = "OB_EXECUTE_FAILED" if run["name"].startswith("set") else "OB_CORRECT_FAILED"
      assert (run["calls"], run["outcome"]) == ([], {"ok": False, "code": code}), run["name"]

  async def test_records_what_happened_in_business_terms(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    common = {
      "category": None,
      "subject_type": "fiscal_period",
      "party_type": None,
      "party_id": None,
      "currency": None,
      "amount": None,
      "amount_sek": None,
      "tax_amounts": [],
      "mapping_version": None,
      "jurisdiction": "SE",
      "idempotency_key": None,
      "pending_operation_id": None,
    }
    ib = {**common, "kind": "ledger.opening_balance", "occurred_on": "2026-01-01", "evidence": {"link_basis": "user_created"}}
    storno = {**common, "kind": "ledger.storno", "occurred_on": today_iso_stockholm(), "evidence": {"link_basis": "user_created"}}
    compensation = {**storno, "evidence": {"link_basis": "system_derived"}}
    # A refused relink comes before the storno of the old IB, so only the compensation follows it.
    expected = [[ib], [ib], [ib, storno], [ib, compensation], [ib, storno, compensation]]
    for run, happened in zip(await run_scenarios(monkeypatch, session, "shadow"), expected, strict=True):
      events = await events_of(session, [link["id"] for link in _links(run)])
      assert events == [{**event, "id": stored["id"], "subject_id": run["period"]} for event, stored in zip(happened, events, strict=True)], run["name"]
