"""Port of tests/pg/behandlingshistorik-sources.pg.test.ts: behandlingshistorik_sources and behandlingshistorik_decisions
(migration 20261023094050), the report's source rows in one statement each, and the history indexes
idx_audit_log_history_window / idx_audit_log_history_entry (20261123091600, 20261123091700, 20261123104000).

Each result is compared with the reader's rules applied directly (no pruning), so the functions answer what the
TypeScript reader used to fetch, minus only the rows no event can come from. The fiscal year is 2020 so every row the
fixtures' triggers write (created now) is logged after the window, like a storno or bokslut after year end.

Both functions are python_service (db_objects) and the report's AUDITED_TABLES / GLOBAL_ACTIONS are reports'; all are
stubs in api.reports.behandlingshistorik until reports.api.03 ports them, so every case is needs_stub. The history-index
cases read the plans of the statements the call runs through auto_explain (api.tests.fixtures.nested_plans' method),
which reports the Python port's statements as it reported the plpgsql function's: the port keeps the two audit reads'
markers ('SELECT coalesce(json_agg(a)' for the window, 'outside_window AS' for the rows outside it) or updates them here.

Accounted's withUserContext is `as_user`, runAsServiceRole the user-less server path. The TS's beforeAll world is the
`world` fixture, built in each test's transaction.
"""

import json
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.common.db import DBContext, set_session_context
from api.reports import behandlingshistorik as bh
from api.tests.fixtures.nested_plans import PlanNode
from api.tests.fixtures.pg import (
  Seeded,
  as_user,
  insert_company,
  insert_company_member,
  insert_draft_journal_entry,
  insert_fiscal_period,
  insert_posted_journal_entry,
  insert_transaction,
  insert_user,
  scalar,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [
  pytest.mark.asyncio,
  pytest.mark.needs_stub("api.reports.behandlingshistorik.behandlingshistorik_sources/behandlingshistorik_decisions"),
]


def at(iso: str) -> datetime:
  return datetime.fromisoformat(iso.replace("Z", "+00:00"))


FROM = at("2020-01-01T00:00:00.000Z")
TO = at("2020-12-31T23:59:59.999Z")
MAY_FROM = at("2020-05-01T00:00:00.000Z")
MAY_TO = at("2020-05-31T23:59:59.999Z")

# auditRowToEvent renders nothing for these (pinned in behandlingshistorik.test.ts).
NO_EVENT = """coalesce(
  (a.table_name = 'journal_entries' AND a.action IN ('INSERT', 'COMMIT'))
  OR (a.table_name = 'journal_entries' AND a.action = 'UPDATE'
      AND coalesce(a.old_state->>'status', '') NOT IN ('posted', 'reversed')
      AND coalesce(a.new_state->>'status', '') NOT IN ('posted', 'reversed'))
  OR (a.table_name = 'document_attachments' AND a.action IN ('INSERT', 'UPDATE')),
  false)"""


@dataclass
class World:
  user_id: UUID
  outsider_id: UUID
  company_id: UUID
  other_company_id: UUID
  p20: UUID
  p21: UUID
  e: dict[str, UUID] = field(default_factory=dict)
  audit: dict[str, UUID] = field(default_factory=dict)
  rattelse: dict[str, UUID] = field(default_factory=dict)
  decision: dict[str, UUID] = field(default_factory=dict)
  op: dict[str, UUID] = field(default_factory=dict)


def ids(rows: Iterable[dict[str, Any]]) -> list[str]:
  return sorted(str(r["id"]) for r in rows)


def strs(values: Iterable[UUID]) -> list[str]:
  return sorted(str(v) for v in values)


def as_datetime(value: Any) -> datetime:
  return value if isinstance(value, datetime) else at(str(value))


async def insert_audit(
  session: AsyncSession,
  w: World,
  *,
  action: str,
  table: str | None,
  at_iso: str,
  company: UUID | None | str = "default",
  record_id: UUID | None = None,
  old_state: Any = None,
  new_state: Any = None,
  description: str | None = None,
) -> UUID:
  return (
    await session.execute(
      text("""
        INSERT INTO audit_log (user_id, company_id, action, table_name, record_id, actor_id, old_state, new_state, description, created_at)
        VALUES (:u, :c, :action, :t, :r, :u, CAST(:old AS jsonb), CAST(:new AS jsonb), :d, :at) RETURNING id
      """),
      {
        "u": w.user_id,
        "c": w.company_id if company == "default" else company,
        "action": action,
        "t": table,
        "r": record_id or uuid4(),
        "old": None if old_state is None else json.dumps(old_state),
        "new": None if new_state is None else json.dumps(new_state),
        "d": description,
        "at": at(at_iso),
      },
    )
  ).scalar_one()


async def insert_rattelse(session: AsyncSession, w: World, company: UUID, entry_id: UUID, at_iso: str) -> UUID:
  return (
    await session.execute(
      text("""
        INSERT INTO journal_entry_rattelse_log (company_id, journal_entry_id, rattelse_type, old_description, new_description, actor, created_at)
        VALUES (:c, :e, 'metadata', 'före', 'efter', :u, :at) RETURNING id
      """),
      {"c": company, "e": entry_id, "u": w.user_id, "at": at(at_iso)},
    )
  ).scalar_one()


async def insert_operation(session: AsyncSession, w: World, company: UUID, status: str, result_data: Any) -> UUID:
  return (
    await session.execute(
      text("""
        INSERT INTO pending_operations (user_id, company_id, operation_type, status, title, result_data, actor_type, actor_label, resolved_at)
        VALUES (:u, :c, 'categorize_transaction', :s, 'Kontera', CAST(:r AS jsonb), 'api_key', 'Zapier', '2020-05-01T10:00:00Z')
        RETURNING id
      """),
      {"u": w.user_id, "c": company, "s": status, "r": json.dumps(result_data)},
    )
  ).scalar_one()


async def insert_decision(
  session: AsyncSession, w: World, *, at_iso: str, final: Any, company: UUID | None = None, pending_operation_id: UUID | None = None
) -> UUID:
  company = company or w.company_id
  kind = "operation" if pending_operation_id else "bank_line"
  transaction_id = None if pending_operation_id else await insert_transaction(session, company, w.user_id)
  return (
    await session.execute(
      text("""
        INSERT INTO suggestion_log (company_id, kind, transaction_id, pending_operation_id, suggestions, final, outcome, actor_type, resolved_by, created_at)
        VALUES (:c, :k, :t, :p, '[]'::jsonb, CAST(:f AS jsonb), 'manual', 'user', :u, :at) RETURNING id
      """),
      {"c": company, "k": kind, "t": transaction_id, "p": pending_operation_id, "f": json.dumps(final), "u": w.user_id, "at": at(at_iso)},
    )
  ).scalar_one()


@asynccontextmanager
async def as_service(session: AsyncSession) -> AsyncIterator[None]:
  await set_session_context(session, DBContext())
  yield


async def sources(
  session: AsyncSession, w: World, from_at: datetime, to_at: datetime, fiscal_year: bool, period: UUID | None = None, company: UUID | None = None
) -> dict[str, list[dict[str, Any]]]:
  return await bh.behandlingshistorik_sources(session, company or w.company_id, period or w.p20, from_at, to_at, fiscal_year)


async def decisions(session: AsyncSession, w: World, from_at: datetime, to_at: datetime, fiscal_year: bool) -> dict[str, list[dict[str, Any]]]:
  return await bh.behandlingshistorik_decisions(session, w.company_id, w.p20, from_at, to_at, fiscal_year)


async def expected_audit_ids(
  session: AsyncSession, w: World, from_at: datetime, to_at: datetime, fiscal_year: bool, period: UUID | None = None, company: UUID | None = None
) -> list[str]:
  """The audit rows the reader asked PostgREST for (window + record-id unions), minus NO_EVENT."""
  rows = await session.execute(
    text(f"""
      WITH pe AS (SELECT id, import_batch_id FROM journal_entries WHERE company_id = :c AND fiscal_period_id = :p)
      SELECT a.id FROM audit_log a
       WHERE a.company_id = :c
         AND NOT {NO_EVENT}
         AND ((a.created_at >= :f AND a.created_at <= :t
               AND (a.table_name = ANY (:tables) OR a.action = ANY (:actions)))
              OR (:fy AND a.table_name = 'journal_entries' AND a.record_id IN (SELECT id FROM pe))
              OR (:fy AND a.action = 'GUARD_BYPASSED' AND a.new_state->>'journal_entry_id' IN (SELECT id::text FROM pe))
              OR (:fy AND a.table_name = 'sie_import_chunks'
                  AND a.new_state->>'import_id' IN (SELECT import_batch_id::text FROM pe WHERE import_batch_id IS NOT NULL)))
    """),
    {
      "c": company or w.company_id,
      "p": period or w.p20,
      "f": from_at,
      "t": to_at,
      "fy": fiscal_year,
      "tables": list(bh.audited_tables()),
      "actions": list(bh.global_actions()),
    },
  )
  return strs(rows.scalars())


@pytest_asyncio.fixture
async def world(session: AsyncSession) -> World:
  user_id = await insert_user(session)
  outsider_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  other_company_id = await insert_company(session, outsider_id)
  await insert_company_member(session, company_id, user_id)
  await insert_company_member(session, other_company_id, outsider_id)
  p20 = await insert_fiscal_period(session, user_id, company_id, period_start=date(2020, 1, 1), period_end=date(2020, 12, 31), name="2020")
  p21 = await insert_fiscal_period(session, user_id, company_id, period_start=date(2021, 1, 1), period_end=date(2021, 12, 31), name="2021")
  other_period = await insert_fiscal_period(session, outsider_id, other_company_id, period_start=date(2020, 1, 1), period_end=date(2020, 12, 31))
  w = World(user_id, outsider_id, company_id, other_company_id, p20, p21)
  s20 = Seeded(user_id, company_id, p20)
  e, audit = w.e, w.audit

  # Verifikat (their trigger rows are logged now: after the window).
  async def posted(key: str, n: int, committed: str, source_type: str = "manual") -> None:
    e[key] = await insert_posted_journal_entry(
      session, s20, voucher_number=n, entry_date=date.fromisoformat(committed[:10]), committed_at=at(committed), source_type=source_type
    )

  await posted("e1", 1, "2020-03-01T10:00:00.000Z")
  await posted("e2", 2, "2020-06-01T10:00:00.000Z")
  await posted("imported", 3, "2020-02-01T10:00:00.000Z", "import")
  await posted("storno", 4, "2020-08-01T10:00:00.000Z")
  await posted("mayCommit", 5, "2020-05-20T10:00:00.000Z")
  await posted("beforeMay", 6, "2020-04-30T23:59:59.999Z")
  # Committed 0.5 ms before May ends: the reader truncates to milliseconds, so inside.
  await posted("mayLastInstant", 7, "2020-05-31T23:59:59.999500Z")
  await posted("unreferenced", 8, "2020-09-01T10:00:00.000Z")
  e["draft"] = await insert_draft_journal_entry(session, s20, entry_date=date(2020, 7, 1))
  e["e3"] = await insert_posted_journal_entry(
    session, Seeded(user_id, company_id, p21), voucher_number=1, entry_date=date(2021, 2, 1), committed_at=at("2021-02-01T10:00:00.000Z")
  )
  e["foreign"] = await insert_posted_journal_entry(
    session,
    Seeded(outsider_id, other_company_id, other_period),
    voucher_number=1,
    entry_date=date(2020, 3, 1),
    committed_at=at("2020-03-01T10:00:00.000Z"),
  )
  import_id = await scalar(session, "SELECT import_batch_id FROM journal_entries WHERE id = :id", id=e["imported"])

  async def log(key: str | None, **row: Any) -> None:
    audit_id = await insert_audit(session, w, **row)
    if key is not None:
      audit[key] = audit_id

  # Inside the window: one row per audited table and per global action.
  for table in bh.audited_tables():
    await log(f"table:{table}", action="DELETE", table=table, at_iso="2020-02-10T08:00:00Z", old_state={"name": table, "status": "posted"})
  for action in bh.global_actions():
    await log(f"action:{action}", action=action, table="parties", at_iso="2020-02-11T08:00:00Z", description=action)
  # A global action on an audited table, and one on no table: the window read keeps each once, through the global
  # actions (20261123104000).
  await log("globalOnAudited", action="RETENTION_BLOCK", table="journal_entries", record_id=e["e1"], at_iso="2020-02-11T09:00:00Z")
  await log("globalOnNoTable", action="SECURITY_EVENT", table=None, at_iso="2020-02-11T09:00:01Z")
  await log("register", action="INSERT", table="parties", at_iso="2020-02-12T08:00:00Z")
  await log("entryInsert", action="INSERT", table="journal_entries", record_id=e["e1"], at_iso="2020-03-01T10:00:00Z")
  await log("entryCommit", action="COMMIT", table="journal_entries", record_id=e["e1"], at_iso="2020-03-01T10:00:00Z")
  await log(
    "draftEdit",
    action="UPDATE",
    table="journal_entries",
    record_id=e["draft"],
    at_iso="2020-07-02T08:00:00Z",
    old_state={"status": "draft", "description": "a"},
    new_state={"status": "draft", "description": "b"},
  )
  await log(
    "postedEdit",
    action="UPDATE",
    table="journal_entries",
    record_id=e["e1"],
    at_iso="2020-03-02T08:00:00Z",
    old_state={"status": "posted", "notes": "a"},
    new_state={"status": "posted", "notes": "b"},
  )
  await log("documentInsert", action="INSERT", table="document_attachments", at_iso="2020-03-03T08:00:00Z")
  await log("documentUpdate", action="UPDATE", table="document_attachments", at_iso="2020-03-03T08:00:01Z")
  await log("foreignAccount", company=other_company_id, action="INSERT", table="chart_of_accounts", at_iso="2020-02-10T08:00:00Z")
  await log("global", company=None, action="UPDATE", table="salary_payroll_config", at_iso="2020-02-10T08:00:00Z")
  # In May: a storno, a bypassed guard, a settings change.
  await log(
    "mayReverse",
    action="REVERSE",
    table="journal_entries",
    record_id=e["e1"],
    at_iso="2020-05-10T08:00:00Z",
    old_state={"status": "posted"},
    new_state={"status": "reversed", "reversed_by_id": str(e["storno"])},
  )
  await log(
    "mayGuard",
    action="GUARD_BYPASSED",
    table="supplier_invoices",
    at_iso="2020-05-11T08:00:00Z",
    new_state={
      "guard": "supplier_invoice_duplicate_payment",
      "journal_entry_id": str(e["mayCommit"]),
      "candidates": [{"journal_entry_id": str(e["e2"])}, "not an object", {"journal_entry_id": str(e["e3"])}],
    },
  )

  # Outside the window, about the year's verifikat.
  reversed_state = {"old_state": {"status": "posted"}, "new_state": {"status": "reversed"}}
  await log("lateReverse", action="REVERSE", table="journal_entries", record_id=e["e2"], at_iso="2021-02-01T08:00:00Z", **reversed_state)
  await log("lateCommit", action="COMMIT", table="journal_entries", record_id=e["e2"], at_iso="2021-02-01T08:00:00Z")
  await log("otherPeriodOverride", action="COMMITTED_AT_OVERRIDE", table="journal_entries", record_id=e["e3"], at_iso="2021-02-01T08:00:00Z")
  guard = "supplier_invoice_duplicate_payment"
  await log(
    "lateGuard", action="GUARD_BYPASSED", table="supplier_invoices", at_iso="2021-03-01T08:00:00Z", new_state={"guard": guard, "journal_entry_id": str(e["e2"])}
  )
  await log(
    "otherPeriodGuard",
    action="GUARD_BYPASSED",
    table="supplier_invoices",
    at_iso="2021-03-01T08:00:00Z",
    new_state={"guard": guard, "journal_entry_id": str(e["e3"])},
  )
  chunk = {"phase": "vouchers", "chunk_no": 1}
  await log("chunk", action="COMMIT", table="sie_import_chunks", at_iso="2021-04-01T08:00:00Z", new_state={"import_id": str(import_id), **chunk})
  await log("otherChunk", action="COMMIT", table="sie_import_chunks", at_iso="2021-04-01T08:00:00Z", new_state={"import_id": str(uuid4()), **chunk})
  # Before the window: the company logged something before the year opened, so the year's verifikat created outside
  # the window are looked up there.
  await log(
    "earlyEdit",
    action="UPDATE",
    table="journal_entries",
    record_id=e["e1"],
    at_iso="2019-12-15T08:00:00Z",
    old_state={"status": "posted", "notes": "x"},
    new_state={"status": "posted", "notes": "y"},
  )
  # Created inside the window (its INSERT row a day after it opened): rows after the window are still found.
  await log(None, action="INSERT", table="journal_entries", record_id=e["mayCommit"], at_iso="2020-05-20T09:00:00Z")
  await log("mayCommitLateReverse", action="REVERSE", table="journal_entries", record_id=e["mayCommit"], at_iso="2021-01-10T08:00:00Z", **reversed_state)

  # Rättelser.
  w.rattelse["may"] = await insert_rattelse(session, w, company_id, e["imported"], "2020-05-15T08:00:00Z")
  w.rattelse["late"] = await insert_rattelse(session, w, company_id, e["e2"], "2021-01-05T08:00:00Z")
  w.rattelse["otherPeriod"] = await insert_rattelse(session, w, company_id, e["e3"], "2021-01-05T08:00:00Z")
  w.rattelse["foreign"] = await insert_rattelse(session, w, other_company_id, e["foreign"], "2020-05-15T08:00:00Z")

  # Decisions and the staged operations their receipts read.
  op = w.op
  op["named"] = await insert_operation(session, w, company_id, "committed", {"journal_entry_id": str(e["mayCommit"])})
  op["byEntry"] = await insert_operation(session, w, company_id, "committed", {"journal_entry_id": str(e["e1"])})
  op["byRegistration"] = await insert_operation(session, w, company_id, "committed", {"registration_journal_entry_id": str(e["e2"])})
  op["notCommitted"] = await insert_operation(session, w, company_id, "pending", {"journal_entry_id": str(e["e1"])})
  op["foreign"] = await insert_operation(session, w, other_company_id, "committed", {"journal_entry_id": str(e["e1"])})
  d = w.decision
  d["may"] = await insert_decision(session, w, at_iso="2020-05-02T08:00:00Z", final={"journal_entry_id": str(e["e1"])})
  d["late"] = await insert_decision(session, w, at_iso="2021-01-12T08:00:00Z", final={"journal_entry_id": str(e["e2"])})
  d["otherPeriod"] = await insert_decision(session, w, at_iso="2021-01-12T08:00:00Z", final={"journal_entry_id": str(e["e3"])})
  d["foreign"] = await insert_decision(session, w, company=other_company_id, at_iso="2020-05-02T08:00:00Z", final={"journal_entry_id": str(e["foreign"])})
  d["named"] = await insert_decision(
    session, w, at_iso="2020-05-03T08:00:00Z", final={"journal_entry_id": str(e["mayCommit"])}, pending_operation_id=op["named"]
  )
  d["noFinal"] = await insert_decision(session, w, at_iso="2020-05-04T08:00:00Z", final=None)
  d["malformed"] = await insert_decision(session, w, at_iso="2020-05-05T08:00:00Z", final={"journal_entry_id": "not-a-uuid"})
  return w


AUDIT_ROW_KEYS = sorted(
  ["action", "actor_id", "actor_label", "actor_type", "company_id", "created_at", "description", "id"]
  + ["new_state", "old_state", "record_id", "table_name", "trace_id", "user_id"]
)
ENTRY_KEYS = sorted(
  ["commit_method", "committed_actor_label", "committed_actor_type", "committed_at", "committed_auth_role", "committed_auth_uid"]
  + ["correction_of_id", "description", "entry_date", "id", "import_batch_id", "reverses_id", "source_type", "status", "user_id"]
  + ["voucher_number", "voucher_series"]
)
DECISION_ROW_KEYS = sorted(
  ["acted_on", "actor_type", "agent_reason", "checks", "confidence_band", "created_at", "document_id", "final", "id", "inbox_item_id"]
  + ["input_hash", "kind", "outcome", "pending_operation_id", "policy_version", "resolved_by", "rule_version", "suggestions"]
  + ["transaction_id"]
)
EMPTY_SOURCES: dict[str, list[Any]] = {"entries": [], "audit": [], "audit_outside": [], "rattelse": []}


class TestBehandlingshistorikSources:
  async def test_fiscal_year_mode_the_rows_the_reader_fetched_minus_rows_without_events(self, session: AsyncSession, world: World) -> None:
    w = world
    async with as_user(session, w.user_id, w.company_id):
      result = await sources(session, w, FROM, TO, True)
    got = [*result["audit"], *result["audit_outside"]]
    assert ids(got) == await expected_audit_ids(session, w, FROM, TO, True)
    # Inside and outside the window are disjoint.
    assert len({str(r["id"]) for r in got}) == len(got)
    assert all(as_datetime(r["created_at"]) < FROM or as_datetime(r["created_at"]) > TO for r in result["audit_outside"])

    every = {str(r["id"]) for r in got}
    present = [f"table:{t}" for t in bh.audited_tables()] + [f"action:{a}" for a in bh.global_actions()]
    present += ["postedEdit", "mayReverse", "mayGuard", "lateReverse", "lateGuard", "chunk", "earlyEdit", "mayCommitLateReverse"]
    present += ["globalOnAudited", "globalOnNoTable"]
    for key in present:
      assert str(w.audit[key]) in every, key
    absent = ["register", "entryInsert", "entryCommit", "draftEdit", "documentInsert", "documentUpdate", "foreignAccount", "global"]
    absent += ["lateCommit", "otherPeriodOverride", "otherPeriodGuard", "otherChunk"]
    for key in absent:
      assert str(w.audit[key]) not in every, key
    # The rows come whole, as select * did.
    row = next(r for r in got if str(r["id"]) == str(w.audit["lateReverse"]))
    assert sorted(row) == AUDIT_ROW_KEYS
    assert (row["action"], row["table_name"], str(row["record_id"])) == ("REVERSE", "journal_entries", str(w.e["e2"]))
    assert row["new_state"] == {"status": "reversed"}

  async def test_fiscal_year_mode_every_verifikat_of_the_period_with_the_columns_the_reader_reads(self, session: AsyncSession, world: World) -> None:
    w = world
    async with as_user(session, w.user_id, w.company_id):
      result = await sources(session, w, FROM, TO, True)
    period_entries = await session.execute(
      text("SELECT id FROM journal_entries WHERE company_id = :c AND fiscal_period_id = :p"), {"c": w.company_id, "p": w.p20}
    )
    assert ids(result["entries"]) == strs(period_entries.scalars())
    assert sorted(result["entries"][0]) == ENTRY_KEYS
    assert ids(result["rattelse"]) == strs([w.rattelse["may"], w.rattelse["late"]])

  async def test_date_range_mode_the_window_only_and_the_verifikat_committed_in_it_or_looked_up_by_its_rows(self, session: AsyncSession, world: World) -> None:
    w = world
    async with as_user(session, w.user_id, w.company_id):
      result = await sources(session, w, MAY_FROM, MAY_TO, False)
    assert ids(result["audit"]) == await expected_audit_ids(session, w, MAY_FROM, MAY_TO, False)
    assert ids(result["audit"]) == strs([w.audit["mayReverse"], w.audit["mayGuard"]])
    assert result["audit_outside"] == []
    assert ids(result["rattelse"]) == strs([w.rattelse["may"]])
    # Committed in May (the last half millisecond included, as the reader truncates), the storno the REVERSE row
    # names, the vouchers the guard names, the verifikat the rättelse corrected. Not the other period's verifikat the
    # guard also names, not the rest of the year.
    assert ids(result["entries"]) == strs([w.e[k] for k in ("mayCommit", "mayLastInstant", "storno", "e2", "imported")])

  async def test_scopes_to_the_caller_an_outsider_reads_nothing_the_service_path_reads_the_same_rows(self, session: AsyncSession, world: World) -> None:
    w = world
    async with as_user(session, w.outsider_id):
      outsider = await sources(session, w, FROM, TO, True)
    assert outsider == EMPTY_SOURCES
    async with as_user(session, w.user_id, w.company_id):
      member = await sources(session, w, FROM, TO, True)
    async with as_service(session):
      service = await sources(session, w, FROM, TO, True)
    assert ids(service["entries"]) == ids(member["entries"])
    assert ids([*service["audit"], *service["audit_outside"]]) == ids([*member["audit"], *member["audit_outside"]])
    assert ids(service["rattelse"]) == ids(member["rattelse"])

  async def test_fiscal_year_mode_a_year_after_everything_the_company_logged(self, session: AsyncSession, world: World) -> None:
    # Rows about its verifikat from before it opened. Nothing is logged after this window, so only the look-up before
    # it finds the year's rows: the fixtures' trigger rows, written now.
    owner = await insert_user(session)
    company = await insert_company(session, owner)
    await insert_company_member(session, company, owner)
    period = await insert_fiscal_period(session, owner, company, period_start=date(2099, 1, 1), period_end=date(2099, 12, 31), name="2099")
    preset = await insert_posted_journal_entry(
      session, Seeded(owner, company, period), voucher_number=1, entry_date=date(2099, 2, 1), committed_at=at("2099-02-01T10:00:00.000Z")
    )
    from_at, to_at = at("2099-01-01T00:00:00.000Z"), at("2099-12-31T23:59:59.999Z")
    async with as_user(session, owner, company):
      result = await sources(session, world, from_at, to_at, True, period, company)
    expected = await expected_audit_ids(session, world, from_at, to_at, True, period, company)
    assert ids([*result["audit"], *result["audit_outside"]]) == expected
    # The preset registration time is logged (set_committed_at), before the window.
    override = await session.execute(text("SELECT id FROM audit_log WHERE record_id = :r AND action = 'COMMITTED_AT_OVERRIDE'"), {"r": preset})
    override_ids = strs(override.scalars())
    assert len(override_ids) == 1
    assert expected == override_ids

  async def test_answers_empty_arrays_for_a_period_without_history(self, session: AsyncSession, world: World) -> None:
    w = world
    empty = await insert_fiscal_period(session, w.user_id, w.company_id, period_start=date(2018, 1, 1), period_end=date(2018, 12, 31), name="2018")
    async with as_user(session, w.user_id, w.company_id):
      result = await sources(session, w, at("2018-01-01T00:00:00.000Z"), at("2018-12-31T23:59:59.999Z"), True, empty)
    assert result == EMPTY_SOURCES


class TestBehandlingshistorikDecisions:
  async def test_fiscal_year_mode_the_windows_decisions_and_those_that_booked_the_years_verifikat(self, session: AsyncSession, world: World) -> None:
    # With what their receipts read.
    w, d, op = world, world.decision, world.op
    async with as_user(session, w.user_id, w.company_id):
      result = await decisions(session, w, FROM, TO, True)
    assert ids(result["rows"]) == strs([d["may"], d["late"], d["named"], d["noFinal"], d["malformed"]])
    assert sorted(result["rows"][0]) == DECISION_ROW_KEYS
    # The vouchers they booked; a malformed id matches nothing instead of failing the read.
    assert ids(result["entries"]) == strs([w.e["e1"], w.e["e2"], w.e["mayCommit"]])
    voucher = next(r for r in result["entries"] if str(r["id"]) == str(w.e["e1"]))
    assert sorted(voucher) == ["commit_method", "committed_actor_label", "committed_actor_type", "id", "status", "voucher_number", "voucher_series"]
    assert (voucher["voucher_series"], voucher["voucher_number"], voucher["status"]) == ("A", 1, "posted")
    # The operation a row names, whatever its state; the committed ones found by the voucher for rows that name none.
    assert ids(result["operations"]) == strs([op["named"]])
    assert ids(result["legacy_by_entry"]) == strs([op["byEntry"]])
    assert ids(result["legacy_by_registration"]) == strs([op["byRegistration"]])
    legacy = result["legacy_by_entry"][0]
    assert (str(legacy["journal_entry_id"]), legacy["registration_journal_entry_id"], legacy["actor_label"]) == (str(w.e["e1"]), None, "Zapier")

  async def test_date_range_mode_the_decisions_registered_in_the_window_only(self, session: AsyncSession, world: World) -> None:
    w, d = world, world.decision
    async with as_user(session, w.user_id, w.company_id):
      result = await decisions(session, w, MAY_FROM, MAY_TO, False)
    assert ids(result["rows"]) == strs([d["may"], d["named"], d["noFinal"], d["malformed"]])
    assert ids(result["entries"]) == strs([w.e["e1"], w.e["mayCommit"]])
    assert ids(result["legacy_by_registration"]) == []

  async def test_scopes_to_the_caller(self, session: AsyncSession, world: World) -> None:
    w = world
    async with as_user(session, w.outsider_id):
      outsider = await decisions(session, w, FROM, TO, True)
    assert outsider == {"rows": [], "entries": [], "operations": [], "legacy_by_entry": [], "legacy_by_registration": []}
    async with as_service(session):
      service = await decisions(session, w, FROM, TO, True)
    async with as_user(session, w.user_id, w.company_id):
      member = await decisions(session, w, FROM, TO, True)
    for key in ("rows", "entries", "operations", "legacy_by_entry", "legacy_by_registration"):
      assert ids(service[key]) == ids(member[key]), key


# idx_audit_log_history_window and idx_audit_log_history_entry (migrations 20261123091600 and 20261123091700) hold only
# the audit rows an event can come from, so the two audit reads stop fetching a verifikat's INSERT and COMMIT rows from
# the heap only to drop them (production, 2026-11-23: a month and a fiscal year of the largest company past the 8 s
# statement timeout). The planner can use a partial index only when it proves the index's predicate from the
# statement's own WHERE clause, and each predicate is that statement's exclusion word for word: an edit to one without
# the other leaves the index unusable, and the first test fails. Which index production's planner prefers is a matter
# of size and is not asked here: these tables are nearly empty, so each call runs with only one side's indexes (the
# other audit_log indexes dropped, or the history ones) and sequential scans priced out.

HISTORY_INDEXES = ("idx_audit_log_history_window", "idx_audit_log_history_entry")
# Kept on both sides: the primary key, and the action index the window's other arm (global actions) reads.
SHARED_INDEXES = ("audit_log_pkey", "idx_audit_log_action")
_EXPLAIN_SETTINGS = ("log_min_duration = 0", "log_nested_statements = on", "log_format = json", "log_level = notice")


@dataclass
class Explained:
  query: str
  scans: list[tuple[str, str]]
  conditions: list[str]

  @property
  def indexes(self) -> list[str]:
    return [index for index, _ in self.scans]


def index_scans(node: PlanNode) -> list[tuple[str, str]]:
  """Every index scan in the plan, with its index condition."""
  raw = cast(dict[str, Any], node)
  own: list[tuple[str, str]] = [(raw["Index Name"], raw.get("Index Cond", ""))] if "Index Name" in raw else []
  return own + [scan for child in node.get("Plans", []) for scan in index_scans(child)]


def conditions(node: PlanNode) -> list[str]:
  """Every condition in the plan: index conditions, rechecks and filters."""
  own = [c for c in (node.get("Index Cond"), node.get("Recheck Cond"), node.get("Filter")) if c]
  return own + [c for child in node.get("Plans", []) for c in conditions(child)]


async def call(
  session: AsyncSession, w: World, from_at: datetime, to_at: datetime, fiscal_year: bool, side: str, settings: Iterable[str] = ()
) -> tuple[dict[str, list[dict[str, Any]]], list[Explained]]:
  """One call as the member, in a savepoint that is rolled back, with only the history indexes on audit_log or only
  the others: the result, and each statement it ran with the indexes its plan names (auto_explain reports them)."""
  connection = await session.connection()
  driver = (await connection.get_raw_connection()).driver_connection
  assert driver is not None
  notices: list[str] = []

  def on_notice(_conn: Any, message: Any) -> None:
    if message.message:
      notices.append(message.message)

  driver.add_log_listener(on_notice)
  savepoint = await session.begin_nested()
  try:
    names = await session.execute(text("SELECT indexname FROM pg_indexes WHERE schemaname = 'public' AND tablename = 'audit_log'"))
    for index in [n for n in names.scalars() if n not in SHARED_INDEXES and (n in HISTORY_INDEXES) == (side == "others")]:
      await session.execute(text(f"DROP INDEX public.{index}"))
    for setting in ("enable_seqscan = off", *settings):
      await session.execute(text(f"SET LOCAL {setting}"))
    await session.execute(text("LOAD 'auto_explain'"))
    for setting in _EXPLAIN_SETTINGS:
      await session.execute(text(f"SET LOCAL auto_explain.{setting}"))
    async with as_user(session, w.user_id, w.company_id):
      result = await sources(session, w, from_at, to_at, fiscal_year)
  finally:
    await savepoint.rollback()
    driver.remove_log_listener(on_notice)
  plans: list[Explained] = []
  for message in notices:
    if '"Plan"' not in message:
      continue
    explained = json.loads(message[message.index("{") :])
    plans.append(Explained(explained["Query Text"], index_scans(explained["Plan"]), conditions(explained["Plan"])))
  return result, plans


def find(plans: list[Explained], marker: str) -> Explained:
  """The one statement whose text contains `marker`."""
  found = [p for p in plans if marker in p.query]
  assert len(found) == 1, marker
  return found[0]


WINDOW = "SELECT coalesce(json_agg(a)"
OUTSIDE = "outside_window AS"
RANGES = ((FROM, TO, True), (MAY_FROM, MAY_TO, False))


class TestHistoryIndexes:
  async def test_reads_the_window_through_the_window_index_and_the_years_verifikat_through_the_entry_index(self, session: AsyncSession, world: World) -> None:
    # Fiscal-year mode: the window, then the rows about the year's verifikat logged after it (the fixtures' trigger
    # rows are logged now).
    _, year = await call(session, world, FROM, TO, True, "history")
    assert "idx_audit_log_history_window" in find(year, WINDOW).indexes
    assert "idx_audit_log_history_entry" in find(year, OUTSIDE).indexes
    _, month = await call(session, world, MAY_FROM, MAY_TO, False, "history")
    assert "idx_audit_log_history_window" in find(month, WINDOW).indexes

  async def test_reads_the_audited_tables_apart_from_the_global_actions_so_the_table_list_is_an_index_condition(
    self, session: AsyncSession, world: World
  ) -> None:
    # With the table list in one OR with the global actions, only the company and the dates were index conditions, and
    # the rows of every other table were fetched and dropped. Read apart (20261123104000), the table list is an index
    # condition in a bitmap plan and in a plain one alike. PostgreSQL below 17 may still plan a lower-order IN list as
    # a filter when the table is nearly empty, so the index condition is checked on 17 and later, and on every version
    # that no condition holds the table list together with the global actions.
    index_condition = int(await scalar(session, "SHOW server_version_num")) >= 170000
    global_actions = f"action = ANY ('{{{','.join(bh.global_actions())}}}'"
    for settings in (["enable_indexscan = off"], ["enable_bitmapscan = off"]):
      for from_at, to_at, fiscal_year in RANGES:
        _, plans = await call(session, world, from_at, to_at, fiscal_year, "history", settings)
        window = find(plans, WINDOW)
        label = f"{','.join(settings)} {'year' if fiscal_year else 'month'}"
        assert [c for c in window.conditions if "table_name = ANY" in c and global_actions in c] == [], label
        scans = [cond for index, cond in window.scans if index == "idx_audit_log_history_window"]
        assert len(scans) > 0, label
        if index_condition:
          assert all("table_name = ANY" in cond for cond in scans), label

  async def test_returns_the_same_rows_through_the_history_indexes_as_through_the_others(self, session: AsyncSession, world: World) -> None:
    # Each array comes in the order its plan reads the rows, so they are compared by id. The report orders its events
    # itself, by time, source and id.
    for from_at, to_at, fiscal_year in RANGES:
      history, _ = await call(session, world, from_at, to_at, fiscal_year, "history")
      others, other_plans = await call(session, world, from_at, to_at, fiscal_year, "others")
      assert [i for p in other_plans for i in p.indexes if i in HISTORY_INDEXES] == []
      for key in ("entries", "audit", "audit_outside", "rattelse"):
        assert ids(history[key]) == ids(others[key]), key
      # What the indexes leave out is what the function drops: the noise is absent and the rows the report shows are
      # there.
      got = {str(r["id"]) for r in [*history["audit"], *history["audit_outside"]]}
      for key in ("entryInsert", "entryCommit", "draftEdit", "documentInsert", "documentUpdate", "lateCommit"):
        assert str(world.audit[key]) not in got, key
      shown = (
        ("postedEdit", "mayReverse", "mayGuard", "lateReverse", "mayCommitLateReverse", "globalOnAudited", "globalOnNoTable")
        if fiscal_year
        else ("mayReverse", "mayGuard")
      )
      for key in shown:
        assert str(world.audit[key]) in got, key
