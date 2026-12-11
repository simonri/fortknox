/**
 * The browser half of src/lib/byra/tasks/week.ts (tenancy.web.08's web copy): what ByraTasksView lays over the read
 * week (ticks made on the page, the owner filter and the counts line). The scenarios are those of Accounted's
 * src/lib/byra/tasks/__tests__/week.test.ts for these helpers; the server half is tests/tenancy/test_byra_task_week.py.
 */
import { describe, expect, it } from "vitest";
import { sameSchedule, scheduleFor } from "./schedule";
import {
  buildTaskWeek,
  filterWeekByOwner,
  matchesOwner,
  type TaskRuleRow,
  weekCounts,
  withTicks,
} from "./week";

const rule = (over: Partial<TaskRuleRow>): TaskRuleRow => ({
  id: "r1",
  company_id: "c1",
  title: "Stäm av banken",
  note: null,
  cadence: "weekly",
  weekday: 1,
  month_day: null,
  assignee_user_id: "u1",
  starts_on: "2026-01-01",
  ended_on: null,
  ...over,
});

// Week of Monday 2026-11-23; today is Wednesday 2026-11-25.
const week = buildTaskWeek({
  weekStart: "2026-11-23",
  today: "2026-11-25",
  rules: [
    rule({ id: "r1", weekday: 1 }),
    rule({ id: "r2", weekday: 5, assignee_user_id: null }),
  ],
  ticks: [],
  companyNames: new Map([["c1", "Alpha AB"]]),
  reach: new Map([["c1", new Set(["u1"])]]),
});

describe("byrå task week in the browser", () => {
  it("builds the week with the earlier weeks' undone tasks as late", () => {
    expect(week.weekLabel).toBe("2026-W48");
    expect(week.isCurrentWeek).toBe(true);
    expect(week.days.map((d) => d.tasks.map((t) => t.key))).toEqual([
      ["r1:2026-11-23"],
      [],
      [],
      [],
      ["r2:2026-11-27"],
      [],
      [],
    ]);
    expect(week.days[0].tasks[0].late).toBe(true);
    expect(week.late.length).toBeGreaterThan(0);
  });

  it("lays a tick over the week, and an untick makes a past task late again", () => {
    const ticked = withTicks(
      week,
      new Map([["r1:2026-11-23", { byId: "u1", at: "2026-11-25T08:00:00Z" }]]),
      "2026-11-25",
    );
    const task = ticked.days[0].tasks[0];
    expect(task.done).toEqual({ byId: "u1", at: "2026-11-25T08:00:00Z" });
    expect(task.late).toBe(false);
    const unticked = withTicks(
      ticked,
      new Map([["r1:2026-11-23", null]]),
      "2026-11-25",
    );
    expect(unticked.days[0].tasks[0].late).toBe(true);
    expect(withTicks(week, new Map(), "2026-11-25")).toBe(week);
  });

  it("filters by owner: everyone, the tasks without one, or one person's", () => {
    expect(filterWeekByOwner(week, { kind: "all" })).toBe(week);
    const none = filterWeekByOwner(week, { kind: "none" });
    expect(none.days.flatMap((d) => d.tasks).map((t) => t.ruleId)).toEqual([
      "r2",
    ]);
    const mine = filterWeekByOwner(week, { kind: "person", userId: "u1" });
    expect(mine.days.flatMap((d) => d.tasks).map((t) => t.ruleId)).toEqual([
      "r1",
    ]);
    expect(matchesOwner(null, { kind: "person", userId: "u1" })).toBe(false);
  });

  it("counts the week's tasks, the done ones and every late one", () => {
    const ticked = withTicks(
      week,
      new Map([["r1:2026-11-23", { byId: "u1", at: "2026-11-25T08:00:00Z" }]]),
      "2026-11-25",
    );
    expect(weekCounts(ticked)).toEqual({
      tasks: 2,
      done: 1,
      late: ticked.late.filter((t) => t.late).length,
    });
  });

  it("keeps only the cadence's own day in a schedule, and compares schedules by their days", () => {
    expect(scheduleFor("weekly", 3, 15)).toEqual({
      cadence: "weekly",
      weekday: 3,
      month_day: null,
    });
    expect(scheduleFor("monthly", 3, 15)).toEqual({
      cadence: "monthly",
      weekday: null,
      month_day: 15,
    });
    expect(
      sameSchedule(scheduleFor("weekly", 3, null), rule({ weekday: 3 })),
    ).toBe(true);
    expect(
      sameSchedule(scheduleFor("weekly", 4, null), rule({ weekday: 3 })),
    ).toBe(false);
  });
});
