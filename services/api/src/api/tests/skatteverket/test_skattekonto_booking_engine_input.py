"""What the skattekonto booking hands the engine, call by call, against the fixture Accounted recorded before its producer went through
the posting port (__tests__/skattekonto-booking.engine-input.test.ts), and the event the port records of it while POSTING_EVENTS is on.

The engine really books: its calls are recorded on the way, with the company, user, period and verifikat ids as the fixture names them.
The approval of a staged operation is answered through committing_operation_id (agent's run_in_operation_commit is a stub)."""

import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import ANY

import pytest
import pytest_asyncio
from api.agent import commit_scope
from api.bookkeeping import engine
from api.settings import settings
from api.tests.banking.conftest import refuse
from api.tests.bookkeeping.posting_port_doubles import events_of
from api.tests.fixtures.engine_input import event_inserts, event_links_of, record_engine_call, without_event_links
from api.tests.skatteverket.skattekonto_books import SkattekontoBooks, book, draft

pytestmark = pytest.mark.asyncio

FIXTURE = json.loads((Path(__file__).parent.parent / "fixtures" / "skattekonto-booking.engine-input.json").read_text(), parse_float=Decimal)
COMPANY = "00000000-0000-4000-8000-00000000c001"
USER = "00000000-0000-4000-8000-00000000a001"
FISCAL_PERIOD = "00000000-0000-4000-8000-00000000f001"
OPERATION = "00000000-0000-4000-8000-0000000a0b01"
UUID_TEXT = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")


@dataclass
class Run:
  name: str
  drafts: list[list[Any]]
  commits: list[list[Any]]
  events: list[dict[str, Any]]
  attempts: int

  @property
  def recorded(self) -> dict[str, Any]:
    return {"name": self.name, "createDraftEntry": self.drafts, "commitEntry": self.commits}


type Scenarios = Callable[[], Awaitable[list[Run]]]


async def seed(books: SkattekontoBooks, scenario: dict[str, Any]) -> tuple[list[str], dict[str, Any]]:
  """The rows whose booking the scenario recorded, and the options it was booked with."""
  ids = []
  for _, _, _, _, entry in scenario["createDraftEntry"]:
    identity = entry["notes"].split("Skatteverket-id: ")[1].split(" ")[0]
    on_account = next(line for line in entry["lines"] if line["account_number"] == "1630")
    belopp = Decimal(on_account["debit_amount"]) - Decimal(on_account["credit_amount"])
    name = entry["description"].removeprefix("Skattekonto: ")
    identity_column = {} if identity == "-" else {"transaktionsidentitet": int(identity)}
    ids.append(await books.row(belopp, name, on=entry["entry_date"], row_id=entry["source_id"], **identity_column))
  if "öresutjämning" in scenario["name"]:
    await books.verifikat(("1650", "4749.90", 0), ("2650", 0, "4749.90"), on="2026-06-30")
  if "twin" in scenario["name"]:
    await books.verifikat(("2510", 1000, 0), ("1630", 0, 1000), on="2026-09-12", number=17, voucher_series="A")
    return ids, {"allow_duplicate_ids": ids, "duplicate_reason": "Skatteverket debiterade två gånger"}
  return ids, {}


@pytest_asyncio.fixture
async def scenarios(books: SkattekontoBooks, monkeypatch: pytest.MonkeyPatch) -> Scenarios:
  # Accounted's fixture ran on the first seed rules; a later migration moved an aktiebolag's preliminärskatt to 2518.
  await books.execute("UPDATE skattekonto_rules SET counter_account = '2510' WHERE company_id IS NULL AND counter_account = '2518'")
  names = {str(books.seeded.company_id): COMPANY, str(books.seeded.user_id): USER, str(books.seeded.fiscal_period_id): FISCAL_PERIOD}
  create_draft_entry, commit_entry = engine.create_draft_entry, engine.commit_entry

  def as_fixture(value: Any) -> Any:
    if isinstance(value, dict):
      return {key: as_fixture(item) for key, item in value.items()}
    return names.get(str(value), value) if not isinstance(value, list) else [as_fixture(item) for item in value]

  async def run(index: int, scenario: dict[str, Any]) -> Run:
    drafts: list[list[Any]] = []
    commits: list[list[Any]] = []

    async def drafting(*args: Any) -> Any:
      drafts.append(as_fixture(record_engine_call(list(args))))
      entry = await create_draft_entry(*args)
      names[str(entry["id"])] = f"je-{index}-{len(drafts) - 1}"
      return entry

    async def committing(*args: Any) -> Any:
      commits.append(as_fixture(record_engine_call(list(args))))
      return await commit_entry(*args)

    monkeypatch.setattr(engine, "create_draft_entry", drafting)
    monkeypatch.setattr(engine, "commit_entry", committing)
    async with books.session.begin_nested() as savepoint:
      ids, options = await seed(books, scenario)
      with event_inserts((await books.session.connection()).sync_connection) as attempts:
        if scenario["commitEntry"]:
          assert all(row["ok"] for row in await book(books, *ids, **options))
        else:
          await draft(books, ids[0], **options)
      events = await events_of(books.session, books.seeded.company_id)
      await savepoint.rollback()
    return Run(scenario["name"], drafts, commits, events, len(attempts))

  async def run_all() -> list[Run]:
    return [await run(index, scenario) for index, scenario in enumerate(FIXTURE)]

  return run_all


async def test_hands_the_engine_exactly_what_it_handed_it_before_the_port(scenarios: Scenarios, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "POSTING_EVENTS", "")
  runs = await scenarios()
  assert [run.recorded for run in runs] == FIXTURE
  assert [event for run in runs for event in run.events] == []


async def test_shadow_drafts_with_only_the_link_added_and_commits_as_before(scenarios: Scenarios, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
  for run, before in zip(await scenarios(), FIXTURE, strict=True):
    assert [without_event_links(call) for call in run.drafts] == before["createDraftEntry"]
    assert [call[0] for call in run.drafts] == [5] * len(run.drafts)
    assert run.commits == before["commitEntry"]
    # One event per verifikat.
    assert [event_links_of(call) for call in run.drafts] == [[{"id": event["id"], "role": "produced", "onFailure": "log"}] for event in run.events]


async def test_shadow_posts_as_before_when_the_event_is_refused(books: SkattekontoBooks, scenarios: Scenarios, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
  async with refuse(books.session, "business_events", "INSERT", "business_events refused", "42501"):
    runs = await scenarios()
  assert [run.recorded for run in runs] == FIXTURE
  assert [run.attempts for run in runs] == [len(run.drafts) for run in runs]
  assert [event for run in runs for event in run.events] == []


async def test_records_what_happened_in_business_terms(scenarios: Scenarios, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
  runs = await scenarios()
  happened = [[(event["occurred_on"], event["amount"], event["evidence"]["direction"]) for event in run.events] for run in runs]
  assert happened == [
    [("2026-07-12", 1000, "out"), ("2026-07-14", 1000, "in"), ("2026-07-31", 12, "out")],
    [("2026-08-12", 1500, "out")],
    [("2026-08-20", 3, "in")],
    [("2026-08-26", 4750, "in")],
    [("2026-09-12", 1000, "out")],
  ]
  common = {
    "kind": "se.tax_account.booked",
    "category": "se.tax.settlement",
    "subject_type": None,
    "party_type": None,
    "currency": "SEK",
    "pending_operation_id": None,
    "jurisdiction": "SE",
  }
  for event in [event for run in runs for event in run.events]:
    assert event == {**event, **common, "id": ANY, "amount_sek": event["amount"]}
    assert UUID_TEXT.fullmatch(event["id"])
    assert event["evidence"]["link_basis"] == "user_created"
    assert event["mapping_version"].startswith("se.skattekonto-rules@")


async def test_names_the_staged_operation_inside_its_approval(scenarios: Scenarios, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
  monkeypatch.setattr(commit_scope, "committing_operation_id", lambda: OPERATION)
  events = [event for run in await scenarios() for event in run.events]
  assert len(events) == 7
  for event in events:
    assert event["pending_operation_id"] == OPERATION
    assert event["evidence"]["link_basis"] == "agent_proposed_user_approved"
    assert event["evidence"]["link_evidence"] == {"pending_operation_id": OPERATION}
