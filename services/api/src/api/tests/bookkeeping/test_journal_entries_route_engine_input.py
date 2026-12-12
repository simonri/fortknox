"""Port of src/app/api/bookkeeping/journal-entries/__tests__/route.engine-input.test.ts (5, bookkeeping.delta.04).

Posting port, step 2i: what the dashboard's own voucher doors hand the engine and the storno service, recorded call by
call and compared with Accounted's committed fixture (fixtures/journal_entries_route.engine-input.json, copied
verbatim), which was taken before the doors went through the port:

  POST /bookkeeping/journal-entries                  create_journal_entry, or
       ?as_draft=true                                create_draft_entry
  POST /bookkeeping/journal-entries/{id}/commit      commit_entry
  POST /bookkeeping/journal-entries/{id}/reverse     reverse_entry
  POST /bookkeeping/journal-entries/{id}/correct     storno_service.correct_entry
  POST /bookkeeping/journal-entries/{id}/recordate   storno_service.recordate_entry

The six functions are replaced at the module attributes the routes call, as the TS mocked them. Python passes the TS
options object as keyword arguments, so each recorded call is put back into the TS shape: the positional arguments as
they were (a None one is the TS's absent argument), then the keyword arguments that carry a value as one options
object with the TS's camelCase keys. reverse, correct and recordate always pass that object in the TS, so it is
recorded even when empty. The company and user ids of this run are mapped to the fixture's.

The correct door's `inFirstOpenPeriodWhenLocked` option arrives with storno-service's delta (bookkeeping.delta.28), so
the first case compares the correct calls without it and a second case, needs_stub on that delta, compares them whole.
The TS's other cases run the scenarios with POSTING_EVENTS=shadow and strict. The posting port and its mode are
bookkeeping.api.18 (api.bookkeeping.posting_mode is a stub), so they are needs_stub on it.
"""

import json
import re
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.bookkeeping import engine, storno_service
from api.bookkeeping.service import AccountsNotInChartError, CannotReverseNonPostedError, MeaninglessCorrectionError
from api.models.user import User
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.fixtures.engine_input import UNDEFINED, calls_without_event_links, event_links_of, record_engine_call, role_for_kind
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent / "fixtures" / "journal_entries_route.engine-input.json"
COMPANY = "00000000-0000-4000-8000-00000000c001"
USER = "00000000-0000-4000-8000-00000000a001"
PERIOD = "00000000-0000-4000-8000-00000000f001"
POSTING_MODE = "api.bookkeeping.posting_mode.posting_events_mode"
FIRST_OPEN_PERIOD = "api.bookkeeping.storno_service.correct_entry in_first_open_period_when_locked (bookkeeping.delta.28)"
TODAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# (the TS name, the module, the Python name, whether the TS always passes its options object)
ENGINE: list[tuple[str, Any, str, bool]] = [
  ("createJournalEntry", engine, "create_journal_entry", False),
  ("createDraftEntry", engine, "create_draft_entry", False),
  ("commitEntry", engine, "commit_entry", False),
  ("reverseEntry", engine, "reverse_entry", True),
  ("correctEntry", storno_service, "correct_entry", True),
  ("recordateEntry", storno_service, "recordate_entry", True),
]


def entry_id(index: int) -> str:
  return f"00000000-0000-4000-8000-0000000e{index + 1:04d}"


LINES = [
  {"account_number": "6110", "debit_amount": 400, "credit_amount": 0, "line_description": "Kontorsmaterial"},
  {"account_number": "2641", "debit_amount": 100, "credit_amount": 0},
  {"account_number": "1930", "debit_amount": 0, "credit_amount": 500},
]

VAT_SETTLEMENT_LINES = [
  {"account_number": "2611", "debit_amount": 2500, "credit_amount": 0},
  {"account_number": "2641", "debit_amount": 0, "credit_amount": 900},
  {"account_number": "2650", "debit_amount": 0, "credit_amount": 1600},
]


def body(**extra: Any) -> dict[str, Any]:
  return {"fiscal_period_id": PERIOD, "entry_date": "2026-04-14", "description": "Kontorsmaterial, Clas Ohlson", "lines": LINES, **extra}


CREATE = "/bookkeeping/journal-entries"


def _door(door: str) -> Any:
  return lambda i: f"{CREATE}/{entry_id(i)}/{door}"


# (name, path of the index, query, body, the engine or storno service refuses)
SCENARIOS: list[tuple[str, Any, dict[str, str] | None, dict[str, Any] | None, bool]] = [
  ("create: a manual voucher posted from the form", lambda i: CREATE, None, body(notes="Kvitto i pärmen"), False),
  (
    "create: a momsredovisning booked from its template (vat_settlement)",
    lambda i: CREATE,
    None,
    body(description="Momsredovisning mars", source_type="vat_settlement", lines=VAT_SETTLEMENT_LINES),
    False,
  ),
  ("create: saved as a draft", lambda i: CREATE, {"as_draft": "true"}, body(voucher_series="B"), False),
  ("create: the engine refuses the voucher", lambda i: CREATE, None, body(), True),
  ("create: a draft the engine refuses", lambda i: CREATE, {"as_draft": "true"}, body(), True),
  ("commit: a draft posted from the draft list", _door("commit"), None, None, False),
  ("reverse: a posted voucher reversed", _door("reverse"), None, None, False),
  ("reverse: deep in a correction chain, reversed anyway", _door("reverse"), None, {"allow_deep_chain": True}, False),
  ("reverse: the engine refuses the storno", _door("reverse"), None, None, True),
  (
    "correct: a posted voucher corrected with new lines and its own text",
    _door("correct"),
    None,
    {
      "description": "Rättelse: förbrukningsinventarier, inte kontorsmaterial",
      "lines": [
        {"account_number": "5410", "debit_amount": 400, "credit_amount": 0},
        {"account_number": "2641", "debit_amount": 100, "credit_amount": 0},
        {"account_number": "1930", "debit_amount": 0, "credit_amount": 500},
      ],
    },
    False,
  ),
  (
    "correct: deep in a chain, corrected anyway, default text",
    _door("correct"),
    None,
    {
      "allow_deep_chain": True,
      "lines": [
        {"account_number": "6110", "debit_amount": 320, "credit_amount": 0},
        {"account_number": "2641", "debit_amount": 80, "credit_amount": 0},
        {"account_number": "1930", "debit_amount": 0, "credit_amount": 400},
      ],
    },
    False,
  ),
  ("correct: the storno service refuses the correction", _door("correct"), None, {"lines": LINES}, True),
  ("recordate: a posted voucher moved to the right year", _door("recordate"), None, {"new_entry_date": "2025-04-14"}, False),
  ("recordate: the storno service refuses the move", _door("recordate"), None, {"new_entry_date": "2025-04-15", "allow_deep_chain": True}, True),
]


def _camel(name: str) -> str:
  head, *rest = name.split("_")
  return head + "".join(part.capitalize() for part in rest)


def _number(value: Any) -> Any:
  """A Decimal amount as the JS number JSON records."""
  if isinstance(value, Decimal):
    return int(value) if value == value.to_integral_value() else float(value)
  return str(value)


def _record(args: tuple[Any, ...], kwargs: dict[str, Any], *, always_options: bool) -> list[Any]:
  options = {_camel(k): v for k, v in kwargs.items() if v is not None}
  positional = [UNDEFINED if i > 0 and a is None else a for i, a in enumerate(args)]
  return record_engine_call([*positional, *([options] if options or always_options else [])])


def posted(id_: str, **extra: Any) -> dict[str, Any]:
  return {"id": id_, "status": "posted", "voucher_series": "A", "voucher_number": 7, **extra}


def arm(monkeypatch: pytest.MonkeyPatch, index: int, refuse: bool) -> dict[str, list[list[Any]]]:
  """Replace the six functions for one scenario (mockReset + mockImplementation); the calls, per TS name."""
  id_ = entry_id(index)
  calls: dict[str, list[list[Any]]] = {}
  results: dict[str, Any] = {
    "createJournalEntry": AccountsNotInChartError(["6110"]) if refuse else posted(id_),
    "createDraftEntry": AccountsNotInChartError(["6110"]) if refuse else {"id": id_, "status": "draft", "voucher_series": "B", "voucher_number": 0},
    "commitEntry": posted(id_),
    "reverseEntry": CannotReverseNonPostedError("reversed") if refuse else posted(f"storno-{id_}", reverses_id=id_),
    "correctEntry": MeaninglessCorrectionError("identical_to_original")
    if refuse
    else {"reversal": posted(f"storno-{id_}"), "corrected": posted(f"correction-{id_}")},
    "recordateEntry": MeaninglessCorrectionError("no_date_change")
    if refuse
    else {"reversal": posted(f"storno-{id_}"), "corrected": posted(f"correction-{id_}", entry_date="2025-04-14")},
  }
  for ts_name, module, name, always_options in ENGINE:

    async def fake(*args: Any, _ts: str = ts_name, _always: bool = always_options, **kwargs: Any) -> Any:
      calls.setdefault(_ts, []).append(_record(args, kwargs, always_options=_always))
      result = results[_ts]
      if isinstance(result, Exception):
        raise result
      return result

    monkeypatch.setattr(module, name, fake)
  return calls


async def _event_rows(session: AsyncSession, company: UUID) -> list[dict[str, Any]]:
  """The company's business_events rows, oldest first, as the TS read the inserted payloads."""
  rows = await session.execute(
    text("""
      SELECT id::text AS id, kind, category, occurred_on::text AS occurred_on, subject_type, subject_id::text AS subject_id, party_type,
             party_id::text AS party_id, amount::float8 AS amount, currency, mapping_version, jurisdiction, actor_type, evidence
        FROM business_events WHERE company_id = :c ORDER BY created_at, id
    """),
    {"c": company},
  )
  return [dict(r) for r in rows.mappings()]


async def run_scenarios(client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  """Every scenario once: its engine calls, its outcome and the business_events rows it inserted."""
  ids = {str(company): COMPANY, str(user.id): USER}
  out: list[dict[str, Any]] = []
  for index, (name, path, query, payload, refuse) in enumerate(SCENARIOS):
    calls = arm(monkeypatch, index, refuse)
    before = {e["id"] for e in await _event_rows(session, company)}
    res = await client.post(path(index), params=query, json=payload) if payload is not None else await client.post(path(index), params=query)
    try:
      error = res.json().get("error")
      error = error if isinstance(error, str) else (error or {}).get("code")
    except ValueError:
      error = res.text
    recorded = json.dumps(calls, default=_number, ensure_ascii=False)
    for real, fixture_id in ids.items():
      recorded = recorded.replace(real, fixture_id)
    out.append(
      {
        "name": name,
        "calls": json.loads(recorded),
        "outcome": {"status": res.status_code, "error": error},
        "events": [e for e in await _event_rows(session, company) if e["id"] not in before],
      }
    )
  return out


def view(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
  return [{k: run[k] for k in ("name", "calls", "outcome")} for run in runs]


def _without_first_open_period(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """The runs with the correct door's inFirstOpenPeriodWhenLocked option taken out (bookkeeping.delta.28)."""
  out = json.loads(json.dumps(runs))
  for run in out:
    for call in run["calls"].get("correctEntry", []):
      call[-1].pop("inFirstOpenPeriodWhenLocked", None)
  return out


class TestDashboardVoucherDoorsEngineInput:
  async def test_hands_the_engine_and_the_storno_service_exactly_what_they_got_before_the_port(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "")
    runs = await run_scenarios(client, session, user, company, monkeypatch)
    assert view(runs) == _without_first_open_period(json.loads(FIXTURE.read_text(encoding="utf-8")))
    assert [e for run in runs for e in run["events"]] == []

  @pytest.mark.needs_stub(FIRST_OPEN_PERIOD)
  async def test_hands_the_correct_door_its_first_open_period_option(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "")
    runs = await run_scenarios(client, session, user, company, monkeypatch)
    assert view(runs) == json.loads(FIXTURE.read_text(encoding="utf-8"))

  @pytest.mark.needs_stub(POSTING_MODE)
  async def test_with_posting_events_shadow_calls_the_engine_the_same_plus_only_one_event_link_per_new_verifikat(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "off")
    off = await run_scenarios(client, session, user, company, monkeypatch)
    monkeypatch.setenv("POSTING_EVENTS", "shadow")
    shadow = await run_scenarios(client, session, user, company, monkeypatch)
    for run, before in zip(shadow, off, strict=True):
      assert run["outcome"] == before["outcome"], run["name"]
      assert calls_without_event_links(run["calls"]) == before["calls"], run["name"]
      links = [link for calls in run["calls"].values() for call in calls for link in event_links_of(call)]
      assert [link["id"] for link in links] == [e["id"] for e in run["events"]], run["name"]
      for link, event in zip(links, run["events"], strict=True):
        assert link == {"id": event["id"], "role": role_for_kind(event["kind"]), "onFailure": "log"}, run["name"]
    count = {run["name"]: len(run["events"]) for run in shadow}
    assert count["commit: a draft posted from the draft list"] == 0
    assert count["create: saved as a draft"] == 1
    assert count["reverse: a posted voucher reversed"] == 1
    assert count["correct: a posted voucher corrected with new lines and its own text"] == 2
    assert count["recordate: a posted voucher moved to the right year"] == 2

  @pytest.mark.needs_stub(POSTING_MODE)
  async def test_with_posting_events_shadow_a_refused_event_write_still_books_with_exactly_the_off_calls(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "off")
    off = await run_scenarios(client, session, user, company, monkeypatch)
    await refuse_writes(session, "business_events")
    monkeypatch.setenv("POSTING_EVENTS", "shadow")
    assert view(await run_scenarios(client, session, user, company, monkeypatch)) == view(off)

  @pytest.mark.needs_stub(POSTING_MODE)
  async def test_with_posting_events_strict_a_refused_event_write_stops_every_door_that_records_one_before_the_engine(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "off")
    off = await run_scenarios(client, session, user, company, monkeypatch)
    await refuse_writes(session, "business_events")
    monkeypatch.setenv("POSTING_EVENTS", "strict")
    refused = await run_scenarios(client, session, user, company, monkeypatch)
    for run, before in zip(refused, off, strict=True):
      if run["name"].startswith("commit:"):
        # A draft's commit records nothing, so nothing can be refused.
        assert (run["calls"], run["outcome"]) == (before["calls"], before["outcome"]), run["name"]
        continue
      assert run["calls"] == {}, run["name"]
      assert run["outcome"]["status"] >= 400, run["name"]

  @pytest.mark.needs_stub(POSTING_MODE)
  async def test_records_what_happened_in_business_terms_the_persons_own_voucher_storno_and_correction(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "shadow")
    events = {run["name"]: run["events"] for run in await run_scenarios(client, session, user, company, monkeypatch)}
    common = {
      "category": None,
      "party_type": None,
      "party_id": None,
      "amount": None,
      "currency": None,
      "mapping_version": None,
      "jurisdiction": "SE",
      "actor_type": "user",
    }

    def terms(event: dict[str, Any], *keys: str) -> dict[str, Any]:
      return {k: event[k] for k in (*common, *keys)}

    [manual] = events["create: a manual voucher posted from the form"]
    assert terms(manual, "kind", "occurred_on", "subject_type", "subject_id", "evidence") == {
      **common,
      "kind": "ledger.manual",
      "occurred_on": "2026-04-14",
      "subject_type": None,
      "subject_id": None,
      "evidence": {"link_basis": "user_created"},
    }
    [settled] = events["create: a momsredovisning booked from its template (vat_settlement)"]
    assert terms(settled, "kind", "occurred_on") == {**common, "kind": "vat.settled", "occurred_on": "2026-04-14"}
    [draft] = events["create: saved as a draft"]
    assert terms(draft, "kind") == {**common, "kind": "ledger.manual"}
    [reversed_] = events["reverse: a posted voucher reversed"]
    assert terms(reversed_, "kind", "subject_type", "subject_id", "evidence") == {
      **common,
      "kind": "ledger.storno",
      "subject_type": "journal_entry",
      "subject_id": entry_id(6),
      "evidence": {"link_basis": "user_created"},
    }
    assert TODAY.match(reversed_["occurred_on"])
    storno, correction = events["correct: a posted voucher corrected with new lines and its own text"]
    assert terms(storno, "kind", "subject_type", "subject_id") == {
      **common,
      "kind": "ledger.storno",
      "subject_type": "journal_entry",
      "subject_id": entry_id(9),
    }
    assert terms(correction, "kind", "subject_type", "subject_id") == {
      **common,
      "kind": "ledger.correction",
      "subject_type": "journal_entry",
      "subject_id": entry_id(9),
    }
    assert [e["kind"] for e in events["recordate: a posted voucher moved to the right year"]] == ["ledger.storno", "ledger.correction"]
