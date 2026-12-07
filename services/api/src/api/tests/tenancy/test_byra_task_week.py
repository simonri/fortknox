"""Port of src/lib/byra/tasks/__tests__/week.test.ts (11 cases)."""

from typing import Any

import pytest
from api.teams.tasks.week import OwnerFilter, TaskDone, TaskWeek, build_task_week, filter_week_by_owner, tick_window, week_counts, with_ticks

OWNER = "user-owner"
COLLEAGUE = "user-colleague"
GONE = "user-gone"

COMPANY_NAMES = {"c-alfa": "Alfa AB", "c-beta": "Beta AB"}
REACH = {"c-alfa": {OWNER, COLLEAGUE}, "c-beta": {OWNER}}

# Today is Friday 27 November 2026, in week 48 (Monday 23 November).
TODAY = "2026-11-27"
WEEK_48 = "2026-11-23"


def rule(id_: str, company_id: str, **extra: Any) -> dict[str, Any]:
  return {
    "id": id_,
    "company_id": company_id,
    "title": "Leverantörsreskontra",
    "note": None,
    "cadence": "weekly",
    "weekday": 4,
    "month_day": None,
    "assignee_user_id": OWNER,
    "starts_on": "2026-10-01",
    "ended_on": None,
    **extra,
  }


def tick(rule_id: str, date: str, by: str, at: str) -> dict[str, Any]:
  return {"rule_id": rule_id, "occurrence_date": date, "done_by": by, "done_at": at}


def build(week_start: str, today: str, rules: list[dict[str, Any]], ticks: list[dict[str, Any]] | None = None) -> TaskWeek:
  return build_task_week(week_start=week_start, today=today, rules=rules, ticks=ticks or [], company_names=COMPANY_NAMES, reach=REACH)


class TestBuildTaskWeek:
  def test_one_rule_on_two_clients_shows_on_its_day_for_each(self) -> None:
    week = build(WEEK_48, "2026-11-26", [rule("r1", "c-alfa", starts_on="2026-11-23"), rule("r2", "c-beta", starts_on="2026-11-23")])
    assert week.week_label == "2026-W48"
    assert week.is_current_week is True
    thursday = week.days[3]
    assert thursday.date == "2026-11-26"
    assert [[t.company_name, t.title, t.owner_id, t.late] for t in thursday.tasks] == [
      ["Alfa AB", "Leverantörsreskontra", OWNER, False],
      ["Beta AB", "Leverantörsreskontra", OWNER, False],
    ]
    assert len([d for d in week.days if d.tasks]) == 1
    assert week.late == []

  def test_a_tick_marks_the_day_done_with_who_and_when_and_an_open_past_day_is_late(self) -> None:
    week = build(WEEK_48, TODAY, [rule("r1", "c-alfa"), rule("r2", "c-beta")], [tick("r1", "2026-11-26", COLLEAGUE, "2026-11-26T13:02:00Z")])
    alfa, beta = week.days[3].tasks
    assert alfa.done == TaskDone(by_id=COLLEAGUE, at="2026-11-26T13:02:00Z")
    assert alfa.late is False
    assert beta.done is None
    assert beta.late is True

  def test_lists_the_days_left_undone_in_earlier_weeks_as_late_within_the_lookback(self) -> None:
    week = build(WEEK_48, TODAY, [rule("r1", "c-alfa", starts_on="2026-11-05")], [tick("r1", "2026-11-12", OWNER, "2026-11-12T08:00:00Z")])
    assert [t.due_date for t in week.late] == ["2026-11-05", "2026-11-19"]
    assert all(t.late for t in week.late)

    # Thirteen weeks back and no further.
    old = build(WEEK_48, TODAY, [rule("r1", "c-alfa", starts_on="2026-01-01")])
    assert len(old.late) == 13
    assert old.late[0].due_date == "2026-08-27"

  def test_a_removed_or_rescheduled_rule_leaves_the_late_list_and_its_own_weeks_keep_its_days(self) -> None:
    # Ended today (Friday): its undone Thursdays are no longer something to do.
    ended = rule("r1", "c-alfa", starts_on="2026-11-05", ended_on=TODAY)
    current = build(WEEK_48, TODAY, [ended])
    assert current.late == []
    # Thursday of this week was before the end: it stays on its day.
    assert [t.due_date for t in current.days[3].tasks] == ["2026-11-26"]
    past = build("2026-11-16", TODAY, [ended])
    assert [[t.due_date, t.late] for t in past.days[3].tasks] == [["2026-11-19", True]]

  def test_another_week_has_no_late_list_and_marks_its_own_open_past_days_late(self) -> None:
    past = build("2026-11-16", TODAY, [rule("r1", "c-alfa")])
    assert past.is_current_week is False
    assert past.late == []
    assert past.days[3].tasks[0].late is True

    following = build("2026-11-30", TODAY, [rule("r1", "c-alfa")])
    assert following.late == []
    assert following.days[3].tasks[0].late is False

  def test_a_monthly_rule_on_the_31st_falls_on_the_last_day_of_november(self) -> None:
    week = build("2026-11-30", TODAY, [rule("r1", "c-alfa", cadence="monthly", weekday=None, month_day=31, title="Lönespecar")])
    assert [t.title for t in week.days[0].tasks] == ["Lönespecar"]

  def test_shows_no_owner_for_one_who_no_longer_reaches_the_client_and_leaves_out_unreached_clients(self) -> None:
    week = build(WEEK_48, TODAY, [rule("r1", "c-beta", assignee_user_id=GONE), rule("r2", "c-hidden")])
    assert [[t.company_id, t.owner_id] for t in week.days[3].tasks] == [["c-beta", None]]

  def test_sorts_by_the_given_swedish_order(self) -> None:
    names = {"c-a": "Åkeri AB", "c-b": "Ödla AB", "c-c": "Älg AB"}
    order = {"Leverantörsreskontra": 0, "Älg AB": 1, "Åkeri AB": 2, "Ödla AB": 3}
    week = build_task_week(
      week_start=WEEK_48,
      today=TODAY,
      rules=[rule("r1", "c-a"), rule("r2", "c-b"), rule("r3", "c-c")],
      ticks=[],
      company_names=names,
      reach={},
      sv=lambda s: order[s],
    )
    # localeCompare(…, 'sv') puts Å before Ä before Ö; the code point order would be Ä, Å, Ö.
    assert [t.company_name for t in week.days[3].tasks] == ["Älg AB", "Åkeri AB", "Ödla AB"]


@pytest.fixture
def week() -> TaskWeek:
  return build(
    WEEK_48,
    TODAY,
    [
      rule("r1", "c-alfa", starts_on="2026-11-19"),
      rule("r2", "c-alfa", assignee_user_id=COLLEAGUE, title="Avstämning", weekday=1, starts_on=WEEK_48),
      rule("r3", "c-beta", assignee_user_id=GONE, weekday=2, starts_on=WEEK_48),
    ],
    [tick("r2", "2026-11-23", COLLEAGUE, "2026-11-23T09:00:00Z")],
  )


class TestFilterWeekByOwnerAndWeekCounts:
  def test_keeps_one_persons_tasks_or_the_ones_without_an_owner(self, week: TaskWeek) -> None:
    owners = filter_week_by_owner(week, OwnerFilter("person", OWNER))
    assert [t.rule_id for d in owners.days for t in d.tasks] == ["r1"]
    assert [t.rule_id for t in owners.late] == ["r1"]
    none = filter_week_by_owner(week, OwnerFilter("none"))
    assert [t.rule_id for d in none.days for t in d.tasks] == ["r3"]
    assert filter_week_by_owner(week, OwnerFilter("all")) is week

  def test_counts_the_weeks_tasks_the_done_ones_and_every_late_one(self, week: TaskWeek) -> None:
    # r2 Monday (done), r3 Tuesday (late), r1 Thursday (late); r1's 19 November from last week is late too.
    assert week_counts(week) == {"tasks": 3, "done": 1, "late": 3}

  def test_a_tick_made_on_the_page_marks_the_task_done_and_no_longer_late(self, week: TaskWeek) -> None:
    last_week = week.late[0]
    thursday = week.days[3].tasks[0]
    ticked = with_ticks(
      week,
      {last_week.key: TaskDone(by_id=OWNER, at="2026-11-27T10:00:00Z"), thursday.key: TaskDone(by_id=OWNER, at="2026-11-27T10:01:00Z")},
      TODAY,
    )
    assert ticked.late[0].done is not None
    assert ticked.late[0].done.by_id == OWNER
    assert ticked.late[0].late is False
    assert week_counts(ticked) == {"tasks": 3, "done": 2, "late": 1}
    # Taking a tick back makes it late again.
    undone = with_ticks(ticked, {thursday.key: None}, TODAY)
    assert undone.days[3].tasks[0].done is None
    assert undone.days[3].tasks[0].late is True


class TestTickWindow:
  def test_reads_the_thirteen_weeks_before_the_current_week_and_only_the_shown_week_otherwise(self) -> None:
    assert tick_window(WEEK_48, TODAY) == {"from": "2026-08-24", "to": "2026-11-29"}
    assert tick_window("2026-11-30", TODAY) == {"from": "2026-11-30", "to": "2026-12-06"}
