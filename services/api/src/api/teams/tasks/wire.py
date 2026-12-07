"""The week of the byrå's tasks as the agent doors answer it (port of src/lib/byra/tasks/wire.ts; GET
/api/v1/byra/tasks, gnubok_list_byra_tasks): snake_case, names beside the ids, and the owner filter the dashboard's
person picker applies."""

from typing import Any

from api.teams.tasks.load import ByraTasksPageData
from api.teams.tasks.week import OwnerFilter, TaskOccurrence, filter_week_by_owner, matches_owner, week_counts


def owner_filter_of(owner: str | None) -> OwnerFilter:
  """The owner filter from the doors' `owner` argument: a user id, `none` (no owner) or absent (everyone)."""
  if not owner:
    return OwnerFilter("all")
  return OwnerFilter("none") if owner == "none" else OwnerFilter("person", owner.lower())


def byra_task_week_wire(data: ByraTasksPageData, filter_: OwnerFilter) -> dict[str, Any]:
  def name_of(user_id: str | None) -> str | None:
    return data.names.get(user_id) if user_id else None

  week = filter_week_by_owner(data.week, filter_)

  def task(t: TaskOccurrence) -> dict[str, Any]:
    return {
      "rule_id": t.rule_id,
      "company_id": t.company_id,
      "company_name": t.company_name,
      "title": t.title,
      "note": t.note,
      "due_date": t.due_date,
      "owner_user_id": t.owner_id,
      "owner_name": name_of(t.owner_id),
      "done": {"done_by_user_id": t.done.by_id, "done_by_name": name_of(t.done.by_id), "done_at": t.done.at} if t.done else None,
      "late": t.late,
    }

  return {
    "team": data.team,
    "week": {"start": week.week_start, "end": week.week_end, "label": week.week_label, "is_current": week.is_current_week},
    "summary": week_counts(week),
    "late": [task(t) for t in week.late],
    "days": [{"date": day.date, "tasks": [task(t) for t in day.tasks]} for day in week.days],
    "rules": [
      {
        "rule_id": rule["id"],
        "company_id": rule["company_id"],
        "company_name": rule["companyName"],
        "title": rule["title"],
        "note": rule["note"],
        "cadence": rule["cadence"],
        "weekday": rule["weekday"],
        "month_day": rule["month_day"],
        "owner_user_id": rule["ownerId"],
        "owner_name": name_of(rule["ownerId"]),
        "starts_on": rule["starts_on"],
      }
      for rule in data.rules
      if matches_owner(rule["ownerId"], filter_)
    ],
    "people": [
      {
        "user_id": member.user_id,
        "name": member.name,
        "is_you": member.user_id == data.user_id,
        # The clients this person can own and tick tasks for.
        "company_ids": member.company_ids,
      }
      for member in data.members
    ],
  }
