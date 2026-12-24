import { describe, expect, it } from "vitest";
import { earliestExecutionDateIso } from "./bank-days";

/** The earliestExecutionDateIso cases of Accounted's bank-days.test.ts; the rest come with banking's port. */
describe("earliestExecutionDateIso", () => {
  it("is the first banking day strictly after today: the provider never takes today", () => {
    expect(earliestExecutionDateIso("2026-10-12")).toBe("2026-10-13"); // Monday: Tuesday
    expect(earliestExecutionDateIso("2026-10-09")).toBe("2026-10-12"); // Friday: Monday
    expect(earliestExecutionDateIso("2026-10-11")).toBe("2026-10-12"); // Sunday: Monday
  });

  it("skips Swedish holidays", () => {
    // Thursday before Easter 2026: långfredagen, the weekend and annandag påsk.
    expect(earliestExecutionDateIso("2026-04-02")).toBe("2026-04-07");
    expect(earliestExecutionDateIso("2026-12-23")).toBe("2026-12-28"); // julafton through the weekend
  });
});
