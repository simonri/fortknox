"""Port of src/lib/core/bookkeeping/__tests__/storno-service.engine-input.test.ts (5 cases).

Posting port, step 2i: what the storno service writes for a correction (correct_entry: the storno and the corrected
verifikat, BFL 5 kap 5 §) and a move to another date (recordate_entry), recorded write by write and compared with
Accounted's committed fixture (fixtures/storno_service.engine-input.json, copied verbatim), taken before the
correction paths went through the port. The service builds both drafts itself and posts each through
commit_journal_entry, so its "engine input" is every insert, update and RPC call it makes, in order.

With the posting port's event links (business_events, which the port hands down while POSTING_EVENTS is shadow or
strict) the service must write exactly the same, plus each link right after its draft's header and before its lines and
number. A link refused under shadow is logged and the correction goes ahead; under strict a refused storno link cancels
the storno's draft before any number, and a refused correction link (the storno is numbered and posted by then) cancels
the corrected draft and the posted storno, which keeps its number as a cancelled verifikat.

The TS read the calls off a supabase mock. Here the correction runs on real rows and the writes are the statements the
session sends (refused ones included), with the three RPCs recorded as calls and their own statements left out; the
answers the TS queued (a refused line insert, a lost compare-and-set, a refused link) are temporary triggers. This run's
ids are mapped to the fixture's. Each scenario is rolled back after it has run.

All five wait for storno-service.ts at the pin (bookkeeping.delta.28): the port at the previous pin draws the number
before the draft, carries no note, moves only the bank rows and takes no business_events.
"""

import json
import re
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import journal_rpc, storno_service
from api.bookkeeping.actor_context import CommitActor, get_actor, run_with_actor
from api.bookkeeping.service import BookkeepingDatabaseError, EntryAlreadyReversedError
from api.documents import service as documents
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs, insert_accounts
from api.tests.fixtures.pg import insert_draft_journal_entry, insert_fiscal_period, post, seed_company
from api.tests.port_manifest import behind_pin
from sqlalchemy import event as sa_event
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [
  pytest.mark.asyncio,
  behind_pin("files", "src/lib/core/bookkeeping/storno-service.ts", "drafts without a number, the carried note, the record relinks and business_events"),
]

# The head module, untyped: the port at the previous pin takes no business_events.
storno: Any = storno_service

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "storno_service.engine-input.json").read_text(encoding="utf-8"))
COMPANY = "00000000-0000-4000-8000-00000000c001"
USER = "00000000-0000-4000-8000-00000000a001"
PERIOD = "00000000-0000-4000-8000-00000000f026"
PERIOD_2025 = "00000000-0000-4000-8000-00000000f025"
ORIGINAL = "00000000-0000-4000-8000-0000000e0001"
STORNO = "00000000-0000-4000-8000-0000000e0002"
CORRECTED = "00000000-0000-4000-8000-0000000e0003"
REVERSAL_EVENT = "00000000-0000-4000-8000-0000000be001"
CORRECTION_EVENT = "00000000-0000-4000-8000-0000000be002"
ACCOUNTS = ("6110", "2641", "1930", "5410")

ORIGINAL_LINES: list[dict[str, Any]] = [
  {"account": "6110", "debit": 400, "credit": 0, "description": "Pärmar", "dimensions": {"1": "BUTIK"}},
  {"account": "2641", "debit": 100, "credit": 0, "description": None, "dimensions": {}},
  {"account": "1930", "debit": 0, "credit": 500, "description": None, "dimensions": {}},
]
CORRECTED_LINES = [
  {"account_number": "5410", "debit_amount": 400, "credit_amount": 0, "line_description": "Skärm"},
  {"account_number": "2641", "debit_amount": 100, "credit_amount": 0},
  {"account_number": "1930", "debit_amount": 0, "credit_amount": 500},
]

NEW_TEXT = "correctEntry: new lines and its own text"
# correct_entry's keyword arguments, or the date recordate_entry moves the original to; `fault` is what goes wrong.
SCENARIOS: list[dict[str, Any]] = [
  {"name": NEW_TEXT, "options": {"description": "Rättelse: skärm, inte pärmar"}},
  {"name": "correctEntry: the corrected lines are refused, so both new verifikat are cancelled", "fault": "lines"},
  {
    "name": "correctEntry: a concurrent storno won, so both new verifikat are cancelled",
    "options": {"allow_deep_chain": True},
    "fault": "compare_and_set",
  },
  {"name": "recordateEntry: moved to the year before", "recordate": "2025-03-10"},
]

# (table, condition, what the trigger does): only the corrected verifikat credits 1930 with 500 from here on.
FAULTS = {
  "lines": (
    "INSERT ON journal_entry_lines",
    "NEW.account_number = '1930' AND NEW.credit_amount = 500",
    "RAISE EXCEPTION 'line insert refused' USING ERRCODE = '23514'",
  ),
  "compare_and_set": ("UPDATE ON journal_entries", "NEW.status = 'reversed'", "RETURN NULL"),
  "correction_link": (
    "INSERT ON business_event_entries",
    "NEW.role = 'correction'",
    "RAISE EXCEPTION 'business_event_entries refused' USING ERRCODE = '42501'",
  ),
}


async def inject(session: AsyncSession, fault: str) -> None:
  on, when, body = FAULTS[fault]
  name = f"fault_{uuid4().hex}"
  await session.execute(text(f"CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN {body}; END $$"))
  await session.execute(text(f"CREATE TRIGGER {name} BEFORE {on} FOR EACH ROW WHEN ({when}) EXECUTE FUNCTION {name}()"))


INSERT = re.compile(r'\s*INSERT INTO (?:public\.)?"?(\w+)"?\s*\((.*?)\)\s*VALUES\s*\((.*)\)', re.IGNORECASE | re.DOTALL)
UPDATE = re.compile(r'\s*UPDATE (?:public\.)?"?(\w+)"?\s+SET\s+(.*?)\s+WHERE\b', re.IGNORECASE | re.DOTALL)
WRITE = re.compile(r"\s*(INSERT|UPDATE|DELETE)\b", re.IGNORECASE)


def _sql_value(expression: str, parameters: Any) -> Any:
  """An inserted or assigned expression: its bind parameter (casts aside), or its literal."""
  if bind := re.search(r"\$(\d+)", expression):
    return parameters[int(bind[1]) - 1]
  literal = expression.strip()
  return None if literal.upper() == "NULL" else int(literal) if literal.isdigit() else literal.strip("'")


def _split(clause: str) -> list[str]:
  """A column or value list split at its top-level commas."""
  return [part.strip() for part in re.split(r",(?![^(]*\))", clause)]


def _json(value: Any) -> Any:
  """A bound value as the fixture's JSON has it."""
  if isinstance(value, Decimal):
    return float(value)
  if isinstance(value, date):
    return value.isoformat()
  return str(value) if isinstance(value, UUID) else value


def _renamed(value: Any, ids: dict[str, str]) -> Any:
  """A recorded payload with this run's ids as the fixture's."""
  if isinstance(value, dict):
    return {key: _renamed(v, ids) for key, v in value.items()}
  if isinstance(value, list):
    return [_renamed(v, ids) for v in value]
  return ids.get(value, value) if isinstance(value, str) else value


class Recorder:
  """The writes of one scenario as the fixture records them: [table, method, payload]."""

  def __init__(self) -> None:
    self.writes: list[list[Any]] = []
    self.in_rpc = 0

  def _row(self, columns: list[str], values: list[Any]) -> dict[str, Any]:
    row = {column.strip('"'): _json(value) for column, value in zip(columns, values, strict=True)}
    if isinstance(row.get("dimensions"), str):
      row["dimensions"] = json.loads(row["dimensions"])
    return row

  def on_execute(self, _conn: Any, _cursor: Any, statement: str, parameters: Any, _context: Any, executemany: bool) -> None:
    if self.in_rpc or not WRITE.match(statement):
      return
    for bound in parameters if executemany else [parameters]:
      if insert := INSERT.match(statement):
        self._insert(insert[1], self._row(_split(insert[2]), [_sql_value(v, bound) for v in _split(insert[3])]))
      elif update := UPDATE.match(statement):
        assignments = [a.split("=", 1) for a in _split(update[2])]
        self.writes.append([update[1], "update", self._row([a[0].strip() for a in assignments], [_sql_value(a[1], bound) for a in assignments])])
      else:
        self.writes.append(["unrecognised statement", statement, None])

  def _insert(self, table: str, row: dict[str, Any]) -> None:
    if table == "event_log":  # the event bus's outbox row, not the service's (the TS cleared the bus)
      return
    if table == "journal_entry_lines":
      # PostgREST inserts the draft's lines in one call; the engine sends one statement a line.
      if self.writes and self.writes[-1][:2] == [table, "insert"] and self.writes[-1][2][0]["journal_entry_id"] == row["journal_entry_id"]:
        self.writes[-1][2].append(row)
        return
      self.writes.append([table, "insert", [row]])
      return
    if table == "journal_entries":
      # A header column the service leaves out is not sent by the TS and NULL here.
      row = {column: value for column, value in row.items() if value is not None}
    self.writes.append([table, "insert", row])

  @contextmanager
  def rpc(self, name: str, payload: dict[str, Any]) -> Iterator[None]:
    self.writes.append([f"rpc:{name}", "rpc", {key: _json(value) for key, value in payload.items()}])
    self.in_rpc += 1
    try:
      yield
    finally:
      self.in_rpc -= 1


def record_rpcs(monkeypatch: pytest.MonkeyPatch, recorder: Recorder) -> None:
  commit, cancel, relink = journal_rpc.commit_journal_entry, journal_rpc.cancel_orphaned_entry, documents.relink_documents_to_correction

  async def recorded_commit(
    session: AsyncSession, company_id: Any, entry_id: Any, commit_method: str | None = None, rubric_version: str | None = None
  ) -> dict[str, int]:
    actor = get_actor()
    payload = {
      "p_company_id": company_id,
      "p_entry_id": entry_id,
      "p_commit_method": commit_method,
      "p_rubric_version": rubric_version,
      "p_actor_type": actor.type if actor else None,
      "p_actor_label": actor.label if actor else None,
    }
    with recorder.rpc("commit_journal_entry", payload):
      return await commit(session, company_id, entry_id, commit_method, rubric_version)

  async def recorded_cancel(session: AsyncSession, company_id: Any, entry_id: Any, user_id: Any = None, gap_explanation: str | None = None) -> dict[str, Any]:
    payload = {"p_company_id": company_id, "p_entry_id": entry_id, "p_user_id": user_id, "p_gap_explanation": gap_explanation}
    with recorder.rpc("cancel_orphaned_entry", payload):
      return await cancel(session, company_id, entry_id, user_id, gap_explanation)

  async def recorded_relink(session: AsyncSession, user_id: Any, from_entry_id: Any, to_entry_id: Any) -> int:
    with recorder.rpc("relink_documents_to_correction", {"p_user_id": user_id, "p_from_entry_id": from_entry_id, "p_to_entry_id": to_entry_id}):
      return await relink(session, user_id, from_entry_id, to_entry_id)

  monkeypatch.setattr(journal_rpc, "commit_journal_entry", recorded_commit)
  monkeypatch.setattr(journal_rpc, "cancel_orphaned_entry", recorded_cancel)
  monkeypatch.setattr(documents, "relink_documents_to_correction", recorded_relink)


async def seed_original(session: AsyncSession) -> tuple[Any, UUID, dict[str, str]]:
  """The posted verifikat A12 of 2026-03-10 with 2025 and 2026 open, both events recorded, and the id map."""
  s = await seed_company(session)
  fp_2025 = await insert_fiscal_period(session, s.user_id, s.company_id, name="2025", period_start=date(2025, 1, 1), period_end=date(2025, 12, 31))
  await insert_accounts(session, s.company_id, s.user_id, *ACCOUNTS)
  chart = {
    number: str(account_id)
    for number, account_id in await session.execute(text("SELECT account_number, id FROM chart_of_accounts WHERE company_id = :c"), {"c": s.company_id})
  }
  original = await insert_draft_journal_entry(session, s, entry_date=date(2026, 3, 10), voucher_number=12, description="Kontorsmaterial")
  await session.execute(text("UPDATE journal_entries SET notes = 'Kvitto i pärmen' WHERE id = :id"), {"id": original})
  for index, line in enumerate(ORIGINAL_LINES):
    await session.execute(
      text("""
        INSERT INTO journal_entry_lines (journal_entry_id, account_number, account_id, debit_amount, credit_amount, line_description, dimensions, sort_order)
        VALUES (:je, :account, CAST(:account_id AS uuid), :debit, :credit, :description, CAST(:dimensions AS jsonb), :index)
      """),
      {**line, "je": original, "account_id": chart[line["account"]], "dimensions": json.dumps(line["dimensions"]), "index": index},
    )
  await post(session, original)
  for event_id, kind in ((REVERSAL_EVENT, "ledger.storno"), (CORRECTION_EVENT, "ledger.correction")):
    await session.execute(
      text("INSERT INTO business_events (id, company_id, kind, occurred_on) VALUES (CAST(:id AS uuid), :c, :kind, '2026-03-10')"),
      {"id": event_id, "c": s.company_id, "kind": kind},
    )
  ids = {str(s.company_id): COMPANY, str(s.user_id): USER, str(s.fiscal_period_id): PERIOD, str(fp_2025): PERIOD_2025, str(original): ORIGINAL}
  return s, original, ids | {account_id: f"acc-{number}" for number, account_id in chart.items()}


@asynccontextmanager
async def rolled_back(session: AsyncSession) -> AsyncIterator[None]:
  savepoint = await session.begin_nested()
  try:
    yield
  finally:
    await savepoint.rollback()


async def run_scenario(session: AsyncSession, scenario: dict[str, Any], events: dict[str, Any] | None, refuse_link: str | None) -> dict[str, Any]:
  s, original, ids = await seed_original(session)
  recorder = Recorder()
  for fault in filter(None, (scenario.get("fault"), "correction_link" if refuse_link == "correction" else None)):
    await inject(session, fault)
  if refuse_link == "every":
    await refuse_writes(session, "business_event_entries")
  args = (session, s.company_id, s.user_id, str(original))
  handed = {"business_events": events} if events else {}

  async def call() -> dict[str, Any]:
    if "recordate" in scenario:
      return await storno.recordate_entry(*args, scenario["recordate"], **handed)
    return await storno.correct_entry(*args, CORRECTED_LINES, **scenario.get("options", {}), **handed)

  connection = (await session.connection()).sync_connection
  with pytest.MonkeyPatch.context() as patch:
    record_rpcs(patch, recorder)
    sa_event.listen(connection, "before_cursor_execute", recorder.on_execute)
    try:
      result = await run_with_actor(CommitActor(type="user"), call)
      outcome: dict[str, Any] = {key: result[key]["id"] for key in ("reversal", "corrected")}
    except (BookkeepingDatabaseError, EntryAlreadyReversedError) as e:
      outcome = {"error": type(e).__name__}
    finally:
      sa_event.remove(connection, "before_cursor_execute", recorder.on_execute)
  drafts = await session.execute(
    text("SELECT id::text, source_type FROM journal_entries WHERE company_id = :c AND source_type IN ('storno', 'correction')"), {"c": s.company_id}
  )
  ids |= {entry_id: STORNO if source_type == "storno" else CORRECTED for entry_id, source_type in drafts}
  writes = _renamed(recorder.writes, ids)
  return {
    "name": scenario["name"],
    "writes": [w for w in writes if not w[0].startswith("business_event")],
    "all_writes": writes,
    "outcome": _renamed(outcome, ids),
    "links": [w[2] for w in writes if w[0] == "business_event_entries"],
  }


async def run_scenarios(
  session: AsyncSession, *, events: dict[str, Any] | None = None, refuse_link: str | None = None, only: str | None = None
) -> list[dict[str, Any]]:
  out = []
  for scenario in SCENARIOS:
    if only is None or scenario["name"] == only:
      async with rolled_back(session):
        out.append(await run_scenario(session, scenario, events, refuse_link))
  return out


def links(on_failure: str) -> dict[str, Any]:
  return {
    "reversal": {"id": REVERSAL_EVENT, "role": "reversal", "onFailure": on_failure},
    "correction": {"id": CORRECTION_EVENT, "role": "correction", "onFailure": on_failure},
  }


def recorded(run: dict[str, Any]) -> dict[str, Any]:
  return {key: run[key] for key in ("name", "writes", "outcome")}


def sent(run: dict[str, Any]) -> list[str]:
  return [f"{table}.{method}" for table, method, _ in run["all_writes"]]


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_engine_owner_stubs(monkeypatch)


class TestStornoServiceWrites:
  async def test_writes_exactly_what_it_wrote_before_the_port(self, session: AsyncSession) -> None:
    runs = await run_scenarios(session)
    assert [recorded(r) for r in runs] == FIXTURE
    assert [link for r in runs for link in r["links"]] == []

  async def test_with_the_ports_links_writes_the_same_plus_each_link_right_after_its_drafts_header(self, session: AsyncSession) -> None:
    runs = await run_scenarios(session, events=links("log"))
    assert [recorded(r) for r in runs] == FIXTURE
    header_link_lines = ["journal_entries", "business_event_entries", "journal_entry_lines"]
    for run in runs:
      tables = [table for table, _, _ in run["all_writes"]]
      # Storno header, its link, then its lines; the corrected header, its link, then its lines.
      assert tables[:3] == header_link_lines, run["name"]
      second = tables.index("journal_entries", 1)
      assert tables[second : second + 3] == header_link_lines, run["name"]
      assert run["links"] == [
        {"business_event_id": REVERSAL_EVENT, "journal_entry_id": STORNO, "company_id": COMPANY, "role": "reversal"},
        {"business_event_id": CORRECTION_EVENT, "journal_entry_id": CORRECTED, "company_id": COMPANY, "role": "correction"},
      ], run["name"]

  async def test_under_shadow_a_refused_link_is_logged_and_the_correction_writes_exactly_what_it_wrote_before(self, session: AsyncSession) -> None:
    runs = await run_scenarios(session, events=links("log"), refuse_link="every")
    assert [recorded(r) for r in runs] == FIXTURE

  async def test_under_strict_a_refused_storno_link_cancels_the_storno_draft_before_any_number_is_drawn(self, session: AsyncSession) -> None:
    [run] = await run_scenarios(session, events=links("abort"), refuse_link="every", only=NEW_TEXT)
    assert run["outcome"] == {"error": "BookkeepingDatabaseError"}
    assert sent(run) == ["journal_entries.insert", "business_event_entries.insert", "rpc:cancel_orphaned_entry.rpc"]
    assert run["all_writes"][2][2]["p_entry_id"] == STORNO

  async def test_under_strict_a_refused_correction_link_after_the_storno_is_numbered_cancels_the_corrected_draft_and_the_posted_storno(
    self, session: AsyncSession
  ) -> None:
    [run] = await run_scenarios(session, events=links("abort"), refuse_link="correction", only=NEW_TEXT)
    assert run["outcome"] == {"error": "BookkeepingDatabaseError"}
    assert sent(run) == [
      "journal_entries.insert",
      "business_event_entries.insert",
      "journal_entry_lines.insert",
      "rpc:commit_journal_entry.rpc",
      "journal_entries.insert",
      "business_event_entries.insert",
      "rpc:cancel_orphaned_entry.rpc",
      "rpc:cancel_orphaned_entry.rpc",
    ]
    # The corrected draft first (no number yet), then the storno, which keeps its number as a cancelled verifikat.
    assert [write[2]["p_entry_id"] for write in run["all_writes"][6:]] == [CORRECTED, STORNO]
