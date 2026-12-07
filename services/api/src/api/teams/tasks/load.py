"""The reads behind the byrå's Uppgifter (port of src/lib/byra/tasks/load.ts): the byrå team, the clients a person
reaches, the team's members and which clients each can write for, the recurring task rules and the ticks of the days
shown.

Two doors. The dashboard page reads as the person, so the policies Fortknox has no RLS for are the explicit
predicates of the reads (a member limited to chosen clients sees only theirs). The agent doors (GET
/api/v1/byra/tasks, gnubok_list_byra_tasks) read as the service role did, for the clients byra_task_clients_for
answers for the key's user, within the key's own company allowlist. From the client list on, both read the same way:
every read names the client ids. The members' names are read without a policy (profiles RLS kept a profile to its
person), for exactly the team's member ids and the people who ticked a task shown.

Accounted also answered for a database that had no task tables or byra_task_clients_for yet (`available: false`, the
code shipped before its migration); Fortknox's migrations create them with the schema, so `available` is always true.
"""

from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.invoicer_role import is_bookkeeping_writer_role
from api.common.dates import today_iso_stockholm
from api.common.invariants.iso_date import is_sane_date_string
from api.companies.attribution import resolve_person_names
from api.companies.settings_names import fetch_company_settings_names
from api.parties.collation import sv_key
from api.reports.forecast_calendar import start_of_iso_week
from api.teams.byra import ByraMembership, get_byra_membership
from api.teams.tasks.week import TaskRuleRow, TaskTickRow, TaskWeek, build_task_week, shown_owner, tick_window
from api.teams.tasks.write import _RULE_COLUMNS, _TICK_COLUMNS, ID_READ_CHUNK, MEMBER_COMPANIES, READ_POLICY, _day, rule_row, tick_row

_IDS = bindparam("ids", type_=ARRAY(PG_UUID(as_uuid=False)))


@dataclass(frozen=True, slots=True)
class ByraTaskClient:
  id: str
  name: str


@dataclass(frozen=True, slots=True)
class ByraTaskMember:
  user_id: str
  name: str
  # The clients of the list above this member can write for now: the ones a task of theirs can be for, and the ones
  # they can tick.
  company_ids: list[str]


@dataclass(frozen=True, slots=True)
class ByraTasksPageData:
  # The signed-in person (on an agent door, the key's user).
  user_id: str
  team: dict[str, str]
  role: Literal["owner", "admin", "member"]
  today: str
  week: TaskWeek
  # The rules in force, for the list of recurring tasks and the edit dialog: each rule row with companyName, and
  # ownerId as TaskOccurrence.owner_id (None when the owner no longer reaches the client).
  rules: list[dict[str, Any]]
  clients: list[ByraTaskClient]
  members: list[ByraTaskMember]
  # Names by user id: the members, and whoever ticked a task shown (also after they left the team).
  names: dict[str, str]
  # False while the database had no task tables yet; always True here (see the module docstring).
  available: bool


def requested_week_start(value: str | None, today: str) -> str:
  """The Monday of the week asked for in the URL (any day of it), else of this week."""
  return start_of_iso_week(value if value and is_sane_date_string(value) else today)


async def load_byra_tasks_page(session: AsyncSession, user_id: UUID | str, *, week: str | None = None) -> ByraTasksPageData | None:
  """The dashboard page, as the person. None when they are not a member of a byrå team."""
  membership = await get_byra_membership(session, UUID(str(user_id)))
  if membership is None:
    return None
  # The team's live clients that the caller reaches (companies_select).
  rows = (
    await session.execute(
      text(f"""
        SELECT id::text AS id, name FROM companies
        WHERE team_id = CAST(:t AS uuid) AND archived_at IS NULL AND id IN {MEMBER_COMPANIES}
        ORDER BY id ASC
      """),
      {"t": membership.team_id},
    )
  ).all()
  companies = [(row.id, row.name) for row in rows]
  return await _load_for_clients(session, user_id=str(user_id), membership=membership, companies=companies, week=week, as_user=True)


async def load_byra_tasks_for_agent(
  session: AsyncSession, user_id: UUID | str, *, week: str | None = None, restrict_to: list[str] | None = None
) -> ByraTasksPageData | None:
  """The same view for an agent door, as the service role: the clients byra_task_clients_for answers for the key's
  user in their byrå team, within the key's company allowlist (`restrict_to`, None for every company, an empty list for none). None when the
  user is not a member of a byrå team."""
  membership = await get_byra_membership(session, UUID(str(user_id)))
  if membership is None:
    return None
  pairs = (
    await session.execute(
      text("""
        SELECT team_id::text AS team_id, company_id::text AS company_id
        FROM public.byra_task_clients_for(CAST(:u AS uuid), false)
        WHERE team_id = CAST(:t AS uuid)
        ORDER BY company_id ASC
      """),
      {"u": str(user_id), "t": membership.team_id},
    )
  ).all()
  allowed = {company_id.lower() for company_id in restrict_to} if restrict_to is not None else None
  ids = [pair.company_id for pair in pairs if pair.team_id == membership.team_id and (allowed is None or pair.company_id.lower() in allowed)]

  statement = text("SELECT id::text AS id, name FROM companies WHERE team_id = CAST(:t AS uuid) AND archived_at IS NULL AND id = ANY(:ids)").bindparams(_IDS)
  companies: list[tuple[str, str]] = []
  for start in range(0, len(ids), ID_READ_CHUNK):
    companies.extend(
      (row.id, row.name) for row in (await session.execute(statement, {"t": membership.team_id, "ids": ids[start : start + ID_READ_CHUNK]})).all()
    )
  return await _load_for_clients(session, user_id=str(user_id), membership=membership, companies=companies, week=week, as_user=False)


async def _in_slices(session: AsyncSession, sql: str, company_ids: list[str], params: dict[str, Any]) -> list[Any]:
  statement = text(sql).bindparams(_IDS)
  rows: list[Any] = []
  for start in range(0, len(company_ids), ID_READ_CHUNK):
    rows.extend((await session.execute(statement, {**params, "ids": company_ids[start : start + ID_READ_CHUNK]})).all())
  return rows


async def _load_for_clients(
  session: AsyncSession,
  *,
  user_id: str,
  membership: ByraMembership,
  companies: list[tuple[str, str]],
  week: str | None,
  as_user: bool,
) -> ByraTasksPageData:
  """Everything after the client list, every read naming the client ids."""
  today = today_iso_stockholm()
  week_start = requested_week_start(week, today)
  team = {"t": membership.team_id}

  company_ids = [company_id for company_id, _ in companies]
  settings_names = {row["company_id"]: row["company_name"] for row in await fetch_company_settings_names(session, company_ids, as_user=as_user)}
  clients = [ByraTaskClient(id=company_id, name=settings_names.get(company_id) or name) for company_id, name in companies]

  # The team's members, and which of these clients each can write for now (byra_task_clients_for(.., true)).
  member_ids = list(dict.fromkeys((await session.execute(text("SELECT user_id::text FROM team_members WHERE team_id = CAST(:t AS uuid)"), team)).scalars()))
  member_set = set(member_ids)
  # company_members_select: the caller sees the members of the companies they are a member of themselves.
  member_policy = " AND company_id IN (SELECT public.user_company_ids())" if as_user else ""
  access = await _in_slices(
    session,
    f"SELECT company_id::text AS company_id, user_id::text AS user_id, role FROM company_members WHERE company_id = ANY(:ids){member_policy} ORDER BY id ASC",
    company_ids,
    {},
  )
  reach: dict[str, set[str]] = {}
  for row in access:
    if not is_bookkeeping_writer_role(row.role) or row.user_id not in member_set:
      continue
    reach.setdefault(row.company_id, set()).add(row.user_id)

  # The rules in force during the days shown (the rules in force now, and those that ended after the window began),
  # and the ticks of those days, of these clients.
  window = tick_window(week_start, today)
  policy = f" AND {READ_POLICY}" if as_user else ""
  rule_sql = f"SELECT {_RULE_COLUMNS} FROM byra_task_rules WHERE team_id = CAST(:t AS uuid) AND company_id = ANY(:ids){policy}"
  in_force = await _in_slices(session, f"{rule_sql} AND ended_on IS NULL ORDER BY id ASC", company_ids, team)
  ended_in_window = await _in_slices(
    session, f"{rule_sql} AND ended_on > CAST(:from AS date) ORDER BY id ASC", company_ids, {**team, "from": _day(window["from"])}
  )
  tick_rows = await _in_slices(
    session,
    f"""
      SELECT {_TICK_COLUMNS} FROM byra_task_completions
      WHERE team_id = CAST(:t AS uuid) AND company_id = ANY(:ids){policy}
        AND occurrence_date >= CAST(:from AS date) AND occurrence_date <= CAST(:to AS date)
      ORDER BY id ASC
    """,
    company_ids,
    {**team, "from": _day(window["from"]), "to": _day(window["to"])},
  )
  # Two statements: a rule that ends between them is in both, and counts once.
  by_id: dict[str, TaskRuleRow] = {}
  for row in [*in_force, *ended_in_window]:
    rule = rule_row(row)
    by_id[rule["id"]] = rule
  rules = list(by_id.values())
  ticks: list[TaskTickRow] = [tick_row(row) for row in tick_rows]

  names = await resolve_person_names(session, [*member_ids, *(tick["done_by"] for tick in ticks)])
  sv = await sv_key([*(c.name for c in clients), *names.values(), *(rule["title"] for rule in rules)], session)

  clients.sort(key=lambda c: sv(c.name))
  company_names = {c.id: c.name for c in clients}
  members = [
    ByraTaskMember(user_id=member_id, name=names.get(member_id, ""), company_ids=[c.id for c in clients if member_id in reach.get(c.id, set())])
    for member_id in member_ids
  ]
  members.sort(key=lambda m: (0, 0) if m.user_id == user_id else (1, sv(m.name)))

  task_week = build_task_week(week_start=week_start, today=today, rules=rules, ticks=ticks, company_names=company_names, reach=reach, sv=sv)
  active_rules = [
    {**rule, "companyName": company_names.get(rule["company_id"], ""), "ownerId": shown_owner(rule, reach)}
    for rule in rules
    if rule["ended_on"] is None and rule["company_id"] in company_names
  ]
  active_rules.sort(key=lambda rule: (sv(rule["companyName"]), sv(rule["title"])))

  return ByraTasksPageData(
    user_id=user_id,
    team={"id": membership.team_id, "name": membership.team_name},
    role=membership.role,
    today=today,
    week=task_week,
    rules=active_rules,
    clients=clients,
    members=members,
    names=names,
    available=True,
  )
