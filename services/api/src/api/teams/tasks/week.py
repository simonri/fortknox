"""A week of a byrå's recurring tasks, assembled from the rules and the ticks (port of src/lib/byra/tasks/week.ts; pure:
the reads live in .load). Every task of the shown week comes from the rules (.schedule); a tick only marks one done.
The current week also lists the tasks left undone in the weeks before it, as late.

The TS sorts names with localeCompare(…, 'sv'); here the caller passes that order as `sv`, a sort key over the names
(api.parties.collation.sv_key, which ranks them on Postgres' ICU Swedish collation). Without one names sort by code
point.
"""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any, Literal, TypedDict

from api.common.dates import add_days_iso
from api.reports.forecast_calendar import iso_week_label, start_of_iso_week
from api.teams.tasks.schedule import due_dates_between

type SvKey = Callable[[str], Any]

# How many weeks back a task left undone still shows as late: one quarter.
LATE_LOOKBACK_WEEKS = 13

RULE_COLUMNS = "id, company_id, title, note, cadence, weekday, month_day, assignee_user_id, starts_on, ended_on"


def late_window_start(week_start: str) -> str:
  """The first day whose undone tasks still show as late on the week starting `week_start`."""
  return add_days_iso(week_start, -7 * LATE_LOOKBACK_WEEKS)


class TaskRuleRow(TypedDict):
  id: str
  company_id: str
  title: str
  note: str | None
  cadence: Literal["weekly", "monthly"]
  weekday: int | None
  month_day: int | None
  assignee_user_id: str | None
  starts_on: str
  ended_on: str | None


class TaskTickRow(TypedDict):
  rule_id: str
  occurrence_date: str
  done_by: str | None
  done_at: str


@dataclass(frozen=True, slots=True)
class TaskDone:
  """Who ticked a task and when."""

  by_id: str | None
  at: str


@dataclass(frozen=True, slots=True)
class TaskOccurrence:
  # `<rule id>:<due date>`, unique within a week view.
  key: str
  rule_id: str
  company_id: str
  company_name: str
  title: str
  note: str | None
  due_date: str
  # The owner; None when the rule has none, or its owner no longer reaches the client or left the team.
  owner_id: str | None
  # Who ticked it and when, or None while it is open.
  done: TaskDone | None
  # Open, and its due date has passed.
  late: bool


@dataclass(frozen=True, slots=True)
class TaskDay:
  date: str
  tasks: list[TaskOccurrence] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class TaskWeek:
  # The Monday of the shown week, and its Sunday.
  week_start: str
  week_end: str
  # ISO 8601, e.g. 2026-W48.
  week_label: str
  is_current_week: bool
  # On the current week: the tasks of the rules in force left undone in the weeks before it, earliest first. Empty on
  # any other week.
  late: list[TaskOccurrence]
  # The seven days of the shown week, Monday first.
  days: list[TaskDay]


def _is_late(done: TaskDone | None, due_date: str, today: str) -> bool:
  """A task is late while it is open and its due date has passed (lib/dates/iso.ts isPastDue: dueDate < today)."""
  return done is None and due_date < today


def shown_owner(rule: Mapping[str, Any], reach: Mapping[str, set[str] | frozenset[str]]) -> str | None:
  """The owner a task shows: its assignee while they are in the team and reach the client, else none."""
  owner = rule.get("assignee_user_id")
  users = reach.get(rule["company_id"])
  return owner if owner and users is not None and owner in users else None


def tick_window(week_start: str, today: str) -> dict[str, str]:
  """The days whose ticks a week view needs: the shown week, and on the current week the late window before it."""
  to = add_days_iso(week_start, 6)
  if week_start != start_of_iso_week(today):
    return {"from": week_start, "to": to}
  return {"from": late_window_start(week_start), "to": to}


def _code_point(value: str) -> str:
  return value


def build_task_week(
  *,
  week_start: str,
  today: str,
  rules: Iterable[Mapping[str, Any]],
  ticks: Iterable[Mapping[str, Any]],
  company_names: Mapping[str, str],
  reach: Mapping[str, set[str] | frozenset[str]],
  sv: SvKey = _code_point,
) -> TaskWeek:
  """`reach`: per client company, the team members who reach it now."""
  week_end = add_days_iso(week_start, 6)
  is_current_week = week_start == start_of_iso_week(today)
  by_key = {f"{tick['rule_id']}:{tick['occurrence_date']}": tick for tick in ticks}

  def occurrence(rule: Mapping[str, Any], due_date: str) -> TaskOccurrence:
    key = f"{rule['id']}:{due_date}"
    tick = by_key.get(key)
    done = TaskDone(by_id=tick["done_by"], at=tick["done_at"]) if tick else None
    return TaskOccurrence(
      key=key,
      rule_id=rule["id"],
      company_id=rule["company_id"],
      company_name=company_names.get(rule["company_id"], ""),
      title=rule["title"],
      note=rule["note"],
      due_date=due_date,
      owner_id=shown_owner(rule, reach),
      done=done,
      late=_is_late(done, due_date, today),
    )

  def by_day_then_name(task: TaskOccurrence) -> tuple[Any, ...]:
    return (task.due_date, sv(task.company_name), sv(task.title))

  in_week: list[TaskOccurrence] = []
  late: list[TaskOccurrence] = []
  late_from = late_window_start(week_start)
  for rule in rules:
    # A client the caller no longer reaches has no name here: its rules stay out.
    if rule["company_id"] not in company_names:
      continue
    in_week.extend(occurrence(rule, day) for day in due_dates_between(rule, week_start, week_end))
    # Late is what is still to do: a removed or rescheduled rule leaves the late list (its own weeks keep its days).
    if not is_current_week or rule.get("ended_on") is not None:
      continue
    for day in due_dates_between(rule, late_from, add_days_iso(week_start, -1)):
      task = occurrence(rule, day)
      if not task.done:
        late.append(task)

  in_week.sort(key=by_day_then_name)
  late.sort(key=by_day_then_name)
  days = []
  for i in range(7):
    date = add_days_iso(week_start, i)
    days.append(TaskDay(date=date, tasks=[task for task in in_week if task.due_date == date]))

  return TaskWeek(
    week_start=week_start,
    week_end=week_end,
    week_label=iso_week_label(week_start),
    is_current_week=is_current_week,
    late=late,
    days=days,
  )


def with_ticks(week: TaskWeek, ticks: Mapping[str, TaskDone | None], today: str) -> TaskWeek:
  """The week with ticks made since it was read laid over it (key: TaskOccurrence.key; None is an untick)."""
  if not ticks:
    return week

  def tick(task: TaskOccurrence) -> TaskOccurrence:
    if task.key not in ticks:
      return task
    done = ticks[task.key]
    return replace(task, done=done, late=_is_late(done, task.due_date, today))

  return replace(
    week,
    late=[tick(task) for task in week.late],
    days=[replace(day, tasks=[tick(task) for task in day.tasks]) for day in week.days],
  )


@dataclass(frozen=True, slots=True)
class OwnerFilter:
  """The owner filter of the week view: everyone ('all'), the tasks without an owner ('none'), or one person's."""

  kind: Literal["all", "none", "person"]
  user_id: str | None = None


def matches_owner(owner_id: str | None, filter_: OwnerFilter) -> bool:
  """Whether a task or rule with this shown owner passes the filter."""
  if filter_.kind == "all":
    return True
  return owner_id is None if filter_.kind == "none" else owner_id == filter_.user_id


def filter_week_by_owner(week: TaskWeek, filter_: OwnerFilter) -> TaskWeek:
  if filter_.kind == "all":
    return week
  return replace(
    week,
    late=[task for task in week.late if matches_owner(task.owner_id, filter_)],
    days=[replace(day, tasks=[task for task in day.tasks if matches_owner(task.owner_id, filter_)]) for day in week.days],
  )


def week_counts(week: TaskWeek) -> dict[str, int]:
  """The counts of the line above the week: its tasks, how many are done, and how many are late (the week's and the
  ones before it)."""
  tasks = [task for day in week.days for task in day.tasks]
  return {
    "tasks": len(tasks),
    "done": sum(1 for task in tasks if task.done),
    # A late task ticked on this page stays in its list as done until the next read: it is no longer late.
    "late": sum(1 for task in [*week.late, *tasks] if task.late),
  }
