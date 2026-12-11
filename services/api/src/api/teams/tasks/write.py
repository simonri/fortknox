"""The writes of the byrå's recurring tasks (port of src/lib/byra/tasks/write.ts): create rules for one client or
several, change one, remove one (it ends today, the weeks before keep it), and tick or untick a day it fell due on.

Two kinds of caller. The dashboard's routes write as the signed-in person (`as_user`), so the policies of
byra_task_rules and byra_task_completions, which Fortknox has no RLS for, are the explicit predicates below (the kept
public.byra_task_clients that the policies called), and the table guards apply underneath. The agent doors
(lib/operations/byra-tasks.ts: MCP and v1) write as the service role did for one client company they cleared first
(byra_task_clients_for), named in the scope, and say who the write is for. The checks here answer the common refusals
in words before the database would, and every write can be asked as a dry run.

Each write that the database can refuse runs in a savepoint, so the reads that follow a refusal run in a live
transaction.
"""

from dataclasses import dataclass
from datetime import date as date_
from typing import Any, Literal, TypedDict

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.invoicer_role import is_bookkeeping_writer_role
from api.common.dates import today_iso_stockholm
from api.common.js_error import UNDEFINED, database_error_fields
from api.teams.tasks.schedule import TaskSchedule, falls_due_on, same_schedule
from api.teams.tasks.schemas import TaskRuleCreateInput, TaskRuleUpdateInput
from api.teams.tasks.week import TaskRuleRow, TaskTickRow

# ID_READ_CHUNK of lib/supabase/read-in-slices.ts: ids per `.in()` read.
ID_READ_CHUNK = 100

_RULE_COLUMNS = (
  "id::text AS id, company_id::text AS company_id, title, note, cadence, weekday, month_day, assignee_user_id::text AS assignee_user_id, starts_on, ended_on"
)
_TICK_COLUMNS = "rule_id::text AS rule_id, occurrence_date, done_by::text AS done_by, done_at"

# The policies of the two tables: a read admits the caller's byrå clients (byra_task_clients()), a write the ones
# they can write for (byra_task_clients(true): no viewer membership).
READ_POLICY = "(team_id, company_id) IN (SELECT r.team_id, r.company_id FROM public.byra_task_clients(false) r)"
WRITE_POLICY = "(team_id, company_id) IN (SELECT r.team_id, r.company_id FROM public.byra_task_clients(true) r)"
# companies_select and companies_select_invoicer: every live company the caller is a member of.
MEMBER_COMPANIES = """(
  SELECT cm.company_id FROM public.company_members cm JOIN public.companies c ON c.id = cm.company_id
  WHERE cm.user_id = app.current_user_id() AND c.archived_at IS NULL
)"""

_IDS = bindparam("ids", type_=ARRAY(PG_UUID(as_uuid=False)))


@dataclass(frozen=True, slots=True)
class TaskWriteScope:
  """Who writes, and for which part of the firm."""

  # The byrå team of the rules.
  team_id: str
  # The person the write is for: recorded as created_by and done_by (a session records the signed-in user itself).
  user_id: str
  # An agent door's cleared client company: a rule of another client is not found, and rules are created for this
  # client alone. A session route leaves it out, as the policies decide there.
  company_id: str | None = None
  # Answer what the write would do, and write nothing.
  dry_run: bool = False
  # The write runs as the signed-in person (the dashboard's session), so the tables' policies apply; an agent door
  # writes as the service role did.
  as_user: bool = True


type RefusalCode = Literal["NOT_FOUND", "VALIDATION_ERROR", "CONFLICT", "FORBIDDEN"]


class TaskWriteRefusal(TypedDict, total=False):
  ok: Literal[False]
  code: RefusalCode
  message_sv: str
  message_en: str
  details: dict[str, Any]


# A TaskWriteResult is {ok: True, data}, {ok: True, dry_run: True, preview}, or a TaskWriteRefusal.
type TaskWriteResult = dict[str, Any]

# A member who reads a client's tasks but writes none (a viewer membership of the client).
READ_ONLY: TaskWriteRefusal = {
  "ok": False,
  "code": "FORBIDDEN",
  "message_sv": "Du kan se men inte ändra uppgifterna för den här klienten.",
  "message_en": "You can see but not change this client's tasks.",
}

NOT_FOUND: TaskWriteRefusal = {
  "ok": False,
  "code": "NOT_FOUND",
  "message_sv": "Uppgiften hittades inte.",
  "message_en": "The task was not found.",
}

CLIENT_NOT_FOUND: TaskWriteRefusal = {
  "ok": False,
  "code": "NOT_FOUND",
  "message_sv": "En eller flera av klienterna finns inte bland byråns klienter.",
  "message_en": "One or more of the clients is not among the firm's clients.",
}


class RescheduleRefused(Exception):
  """A RAISE of public.reschedule_byra_task_rule, with its SQLSTATE."""

  def __init__(self, message: str, sqlstate: str) -> None:
    super().__init__(message)
    self.sqlstate = sqlstate


def _sqlstate(error: BaseException) -> str | None:
  fields = database_error_fields(error)
  return fields["code"] if fields else None


def refuse_or_throw(error: DBAPIError | RescheduleRefused) -> TaskWriteRefusal:
  """A refusal of the table guards and policies in words, for the races the checks here cannot close (the rule changed
  or ended under the caller, the client or the owner stopped qualifying, a read-only membership). Any other failure
  is raised, for the door to answer as it is."""
  code = _sqlstate(error)
  if code == "22023":
    return {
      "ok": False,
      "code": "CONFLICT",
      "message_sv": "Uppgiften ändrades nyss eller kan inte sparas så längre. Ladda om sidan och försök igen.",
      "message_en": "The task just changed, or can no longer be saved this way. Reload the page and try again.",
    }
  if code == "42501":
    return READ_ONLY
  if code in ("23503", "P0002"):
    return NOT_FOUND
  raise error


def _owner_refusal(company_ids: list[str]) -> TaskWriteRefusal:
  return {
    "ok": False,
    "code": "VALIDATION_ERROR",
    "message_sv": "Den ansvariga når inte alla valda klienter. Välj någon i byrån som når dem.",
    "message_en": "The owner does not reach every chosen client. Choose someone in the firm who does.",
    "details": {"company_ids": company_ids},
  }


def _day(iso: str) -> date_:
  return date_.fromisoformat(iso)


def _iso(value: Any) -> Any:
  return value.isoformat() if value is not None and hasattr(value, "isoformat") else value


def rule_row(row: Any) -> TaskRuleRow:
  return {
    "id": row.id,
    "company_id": row.company_id,
    "title": row.title,
    "note": row.note,
    "cadence": row.cadence,
    "weekday": row.weekday,
    "month_day": row.month_day,
    "assignee_user_id": row.assignee_user_id,
    "starts_on": _iso(row.starts_on),
    "ended_on": _iso(row.ended_on),
  }


def tick_row(row: Any) -> TaskTickRow:
  return {"rule_id": row.rule_id, "occurrence_date": _iso(row.occurrence_date), "done_by": row.done_by, "done_at": _iso(row.done_at)}


async def _read_rule(session: AsyncSession, scope: TaskWriteScope, rule_id: str) -> TaskRuleRow | None:
  """The rule, if the caller reaches it (and, for an agent door, it is the cleared client's)."""
  sql = f"SELECT {_RULE_COLUMNS} FROM byra_task_rules WHERE id = CAST(:id AS uuid) AND team_id = CAST(:t AS uuid)"
  params: dict[str, Any] = {"id": rule_id, "t": scope.team_id}
  if scope.company_id:
    sql += " AND company_id = CAST(:c AS uuid)"
    params["c"] = scope.company_id
  if scope.as_user:
    sql += f" AND {READ_POLICY}"
  row = (await session.execute(text(sql), params)).one_or_none()
  return rule_row(row) if row is not None else None


async def _clients_out_of_reach(session: AsyncSession, scope: TaskWriteScope, owner_id: str, company_ids: list[str]) -> list[str]:
  """The given clients the owner does not reach as a member of the team."""
  member = (
    await session.execute(
      text("SELECT user_id FROM team_members WHERE team_id = CAST(:t AS uuid) AND user_id = CAST(:u AS uuid)"),
      {"t": scope.team_id, "u": owner_id},
    )
  ).one_or_none()
  if member is None:
    return company_ids
  # company_members_select: the caller sees the members of the companies they are a member of themselves.
  policy = " AND company_id IN (SELECT public.user_company_ids())" if scope.as_user else ""
  statement = text(
    f"SELECT company_id::text AS company_id, role FROM company_members WHERE user_id = CAST(:u AS uuid) AND company_id = ANY(:ids){policy}"
  ).bindparams(_IDS)
  reached: set[str] = set()
  for start in range(0, len(company_ids), ID_READ_CHUNK):
    rows = (await session.execute(statement, {"u": owner_id, "ids": company_ids[start : start + ID_READ_CHUNK]})).all()
    # The roles that can write for a client, as the guard's owner check.
    reached.update(row.company_id for row in rows if is_bookkeeping_writer_role(row.role))
  return [company_id for company_id in company_ids if company_id not in reached]


async def create_task_rules(session: AsyncSession, scope: TaskWriteScope, input_: TaskRuleCreateInput) -> TaskWriteResult:
  if scope.company_id and any(company_id != scope.company_id for company_id in input_["company_ids"]):
    return dict(CLIENT_NOT_FOUND)
  policy = f" AND id IN {MEMBER_COMPANIES}" if scope.as_user else ""
  statement = text(f"SELECT id::text AS id FROM companies WHERE team_id = CAST(:t AS uuid) AND archived_at IS NULL AND id = ANY(:ids){policy}").bindparams(_IDS)
  found: set[str] = set()
  ids = input_["company_ids"]
  for start in range(0, len(ids), ID_READ_CHUNK):
    found.update((await session.execute(statement, {"t": scope.team_id, "ids": ids[start : start + ID_READ_CHUNK]})).scalars())
  if any(company_id not in found for company_id in ids):
    return dict(CLIENT_NOT_FOUND)

  out_of_reach = await _clients_out_of_reach(session, scope, input_["assignee_user_id"], ids)
  if out_of_reach:
    return dict(_owner_refusal(out_of_reach))

  rows = [
    {
      "team_id": scope.team_id,
      "company_id": company_id,
      "title": input_["title"],
      "note": input_["note"],
      "cadence": input_["cadence"],
      "weekday": input_["weekday"],
      "month_day": input_["month_day"],
      "assignee_user_id": input_["assignee_user_id"],
      "created_by": scope.user_id,
    }
    for company_id in ids
  ]
  if scope.dry_run:
    return {"ok": True, "dry_run": True, "preview": {"rules": [{**row, "starts_on": today_iso_stockholm()} for row in rows]}}

  insert = text(f"""
    INSERT INTO byra_task_rules (team_id, company_id, title, note, cadence, weekday, month_day, assignee_user_id, created_by)
    VALUES (CAST(:team_id AS uuid), CAST(:company_id AS uuid), :title, :note, :cadence, :weekday, :month_day,
            CAST(:assignee_user_id AS uuid), CAST(:created_by AS uuid))
    RETURNING {_RULE_COLUMNS}
  """)
  created: list[TaskRuleRow] = []
  try:
    # One statement in the TS: every rule is written, or none.
    async with session.begin_nested():
      for row in rows:
        created.append(rule_row((await session.execute(insert, row)).one()))
  except DBAPIError as error:
    return dict(refuse_or_throw(error))
  return {"ok": True, "data": {"rules": created}}


async def reschedule_byra_task_rule(
  session: AsyncSession,
  *,
  rule_id: str,
  title: str,
  note: str | None,
  assignee_user_id: str | None,
  schedule: TaskSchedule,
  created_by: str | None,
  as_user: bool,
) -> str:
  """public.reschedule_byra_task_rule (python_service): gives a rule a new schedule, ending it today and starting its
  successor today with the given title, note, owner and schedule, in one transaction (the caller's savepoint). The
  RPC ran as the caller, so the policies apply: the row lock needs the update policy (SELECT ... FOR UPDATE under RLS
  admits only rows the caller may update), and the guards run on both writes. Raises P0002 for a rule not found and
  22023 for an ended one, as the function did."""
  write_policy = f" AND {WRITE_POLICY}" if as_user else ""
  old = (
    await session.execute(
      text(f"SELECT id, team_id, company_id, ended_on FROM byra_task_rules WHERE id = CAST(:id AS uuid){write_policy} FOR UPDATE"),
      {"id": rule_id},
    )
  ).one_or_none()
  if old is None:
    raise RescheduleRefused("reschedule_byra_task_rule: rule not found", "P0002")
  # Read under the row lock: a rule ended meanwhile, today included, has its successor already.
  if old.ended_on is not None:
    raise RescheduleRefused("reschedule_byra_task_rule: an ended rule takes no change", "22023")

  # Ends today (the guard sets the day); the successor starts today.
  await session.execute(text(f"UPDATE byra_task_rules SET ended_on = public.stockholm_today() WHERE id = :id{write_policy}"), {"id": old.id})
  # created_by: in a session the guard writes the signed-in user instead.
  new_id = (
    await session.execute(
      text("""
        INSERT INTO byra_task_rules (team_id, company_id, title, note, cadence, weekday, month_day, assignee_user_id, created_by)
        VALUES (:t, :c, :title, :note, :cadence, :weekday, :month_day, CAST(:assignee AS uuid), CAST(:created_by AS uuid))
        RETURNING id::text
      """),
      {
        "t": old.team_id,
        "c": old.company_id,
        "title": title,
        "note": note,
        "cadence": schedule["cadence"],
        "weekday": schedule["weekday"],
        "month_day": schedule["month_day"],
        "assignee": assignee_user_id,
        "created_by": created_by,
      },
    )
  ).scalar_one()
  return new_id


async def update_task_rule(session: AsyncSession, scope: TaskWriteScope, rule_id: str, input_: TaskRuleUpdateInput) -> TaskWriteResult:
  """Title, note and owner change in place. Another schedule is another rule: this one ends today and its successor
  starts today (reschedule_byra_task_rule), so the weeks before keep their days and ticks."""
  rule = await _read_rule(session, scope, rule_id)
  if rule is None:
    return dict(NOT_FOUND)
  if rule["ended_on"] is not None:
    return {
      "ok": False,
      "code": "CONFLICT",
      "message_sv": "Uppgiften är borttagen och kan inte ändras.",
      "message_en": "The task has been removed and cannot be changed.",
    }

  title = rule["title"] if input_["title"] is UNDEFINED else input_["title"]
  note = rule["note"] if input_["note"] is UNDEFINED else input_["note"]
  owner = rule["assignee_user_id"] if input_["assignee_user_id"] is UNDEFINED else input_["assignee_user_id"]
  schedule: TaskSchedule = (
    {"cadence": rule["cadence"], "weekday": rule["weekday"], "month_day": rule["month_day"]} if input_["schedule"] is UNDEFINED else input_["schedule"]
  )
  rescheduled = not same_schedule(schedule, rule)

  if owner and (rescheduled or owner != rule["assignee_user_id"]):
    out_of_reach = await _clients_out_of_reach(session, scope, owner, [rule["company_id"]])
    if out_of_reach:
      return dict(_owner_refusal(out_of_reach))

  if scope.dry_run:
    return {
      "ok": True,
      "dry_run": True,
      "preview": {
        "rule_id": rule["id"],
        "company_id": rule["company_id"],
        "title": title,
        "note": note,
        "assignee_user_id": owner,
        "cadence": schedule["cadence"],
        "weekday": schedule["weekday"],
        "month_day": schedule["month_day"],
        # A new schedule ends this rule today and starts its successor today.
        "replaces_rule": rescheduled,
      },
    }

  if rescheduled:
    try:
      async with session.begin_nested():
        new_id = await reschedule_byra_task_rule(
          session,
          rule_id=rule["id"],
          title=title,
          note=note,
          assignee_user_id=owner,
          schedule=schedule,
          created_by=scope.user_id,
          as_user=scope.as_user,
        )
    except (DBAPIError, RescheduleRefused) as error:
      return dict(refuse_or_throw(error))
    successor = await _read_rule(session, scope, new_id)
    if successor is None:
      return dict(NOT_FOUND)
    return {"ok": True, "data": {"rule": successor, "replaced_rule_id": rule["id"]}}

  # Only the fields the request names, so two people editing at once each change their own.
  changes = {key: input_[key] for key in ("title", "note", "assignee_user_id") if input_[key] is not UNDEFINED}
  if not changes:
    return {"ok": True, "data": {"rule": rule, "replaced_rule_id": None}}
  assignments = ", ".join(f"{key} = CAST(:{key} AS uuid)" if key == "assignee_user_id" else f"{key} = :{key}" for key in changes)
  policy = f" AND {WRITE_POLICY}" if scope.as_user else ""
  try:
    async with session.begin_nested():
      row = (
        await session.execute(
          text(f"UPDATE byra_task_rules SET {assignments} WHERE id = CAST(:id AS uuid) AND team_id = CAST(:t AS uuid){policy} RETURNING {_RULE_COLUMNS}"),
          {**changes, "id": rule["id"], "t": scope.team_id},
        )
      ).one_or_none()
  except DBAPIError as error:
    return dict(refuse_or_throw(error))
  if row is None:
    return dict(NOT_FOUND)
  return {"ok": True, "data": {"rule": rule_row(row), "replaced_rule_id": None}}


async def end_task_rule(session: AsyncSession, scope: TaskWriteScope, rule_id: str, today: str) -> TaskWriteResult:
  """Removing a task ends its rule today: it no longer falls due, and the weeks before keep it. Removing it again
  changes nothing."""
  rule = await _read_rule(session, scope, rule_id)
  if rule is None:
    return dict(NOT_FOUND)
  if rule["ended_on"] is not None:
    return {"ok": True, "dry_run": True, "preview": {"rule": rule, "changes": False}} if scope.dry_run else {"ok": True, "data": {"rule": rule}}
  if scope.dry_run:
    return {"ok": True, "dry_run": True, "preview": {"rule": {**rule, "ended_on": today}, "changes": True}}

  policy = f" AND {WRITE_POLICY}" if scope.as_user else ""
  try:
    async with session.begin_nested():
      row = (
        await session.execute(
          text(f"""
            UPDATE byra_task_rules SET ended_on = CAST(:today AS date)
            WHERE id = CAST(:id AS uuid) AND team_id = CAST(:t AS uuid){policy} RETURNING {_RULE_COLUMNS}
          """),
          {"today": _day(today), "id": rule["id"], "t": scope.team_id},
        )
      ).one_or_none()
  except DBAPIError as error:
    # Ended meanwhile by someone else: removed is removed.
    now = await _read_rule(session, scope, rule_id) if _sqlstate(error) == "22023" else None
    if now is not None and now["ended_on"]:
      return {"ok": True, "data": {"rule": now}}
    return dict(refuse_or_throw(error))
  if row is None:
    return dict(NOT_FOUND)
  return {"ok": True, "data": {"rule": rule_row(row)}}


async def set_task_done(session: AsyncSession, scope: TaskWriteScope, rule_id: str, date: str, done: bool) -> TaskWriteResult:
  """Ticks the task of one day done, or takes the tick back. Ticking a day that is already done keeps who ticked it
  and when; untick removes the tick whoever made it."""
  rule = await _read_rule(session, scope, rule_id)
  if rule is None:
    return dict(NOT_FOUND)
  if done and not falls_due_on(rule, date):
    return {
      "ok": False,
      "code": "VALIDATION_ERROR",
      "message_sv": "Uppgiften infaller inte den dagen.",
      "message_en": "The task does not fall due on that day.",
      "details": {"occurrence_date": date},
    }

  read_policy = f" AND {READ_POLICY}" if scope.as_user else ""
  write_policy = f" AND {WRITE_POLICY}" if scope.as_user else ""

  async def read_tick() -> TaskTickRow | None:
    row = (
      await session.execute(
        text(f"SELECT {_TICK_COLUMNS} FROM byra_task_completions WHERE rule_id = CAST(:r AS uuid) AND occurrence_date = CAST(:d AS date){read_policy}"),
        {"r": rule["id"], "d": _day(date)},
      )
    ).one_or_none()
    return tick_row(row) if row is not None else None

  if scope.dry_run:
    tick = await read_tick()
    # Ticking a day already done keeps the first tick; untick takes any tick away.
    return {
      "ok": True,
      "dry_run": True,
      "preview": {
        "rule_id": rule["id"],
        "occurrence_date": date,
        "is_completed": done,
        "done": tick if done else None,
        "changes": tick is None if done else tick is not None,
      },
    }

  if not done:
    removed = (
      await session.execute(
        text(f"DELETE FROM byra_task_completions WHERE rule_id = CAST(:r AS uuid) AND occurrence_date = CAST(:d AS date){write_policy} RETURNING id"),
        {"r": rule["id"], "d": _day(date)},
      )
    ).all()
    # The policies let a read-only member see a tick but not take it back: the delete then removes nothing.
    if not removed and await read_tick():
      return dict(READ_ONLY)
    return {"ok": True, "data": {"done": None}}

  if scope.as_user:
    # byra_task_completions_insert's WITH CHECK: a client the caller cannot write for is refused (42501).
    allowed = (
      await session.execute(
        text("SELECT 1 WHERE (CAST(:t AS uuid), CAST(:c AS uuid)) IN (SELECT r.team_id, r.company_id FROM public.byra_task_clients(true) r)"),
        {"t": scope.team_id, "c": rule["company_id"]},
      )
    ).one_or_none()
    if allowed is None:
      return dict(READ_ONLY)
  try:
    async with session.begin_nested():
      row = (
        await session.execute(
          text(f"""
            INSERT INTO byra_task_completions (rule_id, team_id, company_id, occurrence_date, done_by)
            VALUES (CAST(:r AS uuid), CAST(:t AS uuid), CAST(:c AS uuid), CAST(:d AS date), CAST(:u AS uuid))
            RETURNING {_TICK_COLUMNS}
          """),
          {"r": rule["id"], "t": scope.team_id, "c": rule["company_id"], "d": _day(date), "u": scope.user_id},
        )
      ).one()
  except DBAPIError as error:
    if _sqlstate(error) != "23505":
      return dict(refuse_or_throw(error))
    # Already ticked: the first tick stands.
    return {"ok": True, "data": {"done": await read_tick()}}
  return {"ok": True, "data": {"done": tick_row(row)}}
