import { describe, expect, it } from "vitest";
import {
  legacySIENextStep,
  type SIELegacyRecoveryAssessment,
} from "./sie-legacy-recovery";

/*
 * The browser cases of Accounted's src/lib/import/__tests__/sie-legacy-recovery.test.ts; the assessment's own are in
 * services/api/src/api/tests/import_export/test_sie_legacy_recovery.py.
 */
type Assessment = Pick<SIELegacyRecoveryAssessment, "period" | "companyLock">;

const period: NonNullable<Assessment["period"]> = {
  id: "period-1",
  period_start: "2026-01-01",
  period_end: "2026-12-31",
  is_closed: false,
  locked_at: null,
  import_hold: null,
};

describe("legacySIENextStep (#2566)", () => {
  const open: Assessment = {
    period,
    companyLock: { known: true, through: null },
  };

  it("points an open, unlocked, unheld year at the year reset", () => {
    expect(legacySIENextStep(open)).toBe("reset_year");
  });

  it("allows a company lock that ends before the year starts", () => {
    expect(
      legacySIENextStep({
        ...open,
        companyLock: { known: true, through: "2025-12-31" },
      }),
    ).toBe("reset_year");
  });

  it.each<[string, Assessment]>([
    ["no resolved year", { ...open, period: null }],
    ["a closed year", { ...open, period: { ...period, is_closed: true } }],
    [
      "a locked year",
      { ...open, period: { ...period, locked_at: "2026-09-01T00:00:00Z" } },
    ],
    [
      "a year held by an unfinished import",
      { ...open, period: { ...period, import_hold: "job-1" } },
    ],
    [
      "a company lock reaching into the year",
      { ...open, companyLock: { known: true, through: "2026-01-01" } },
    ],
    [
      "an unknown company lock",
      { ...open, companyLock: { known: false, through: null } },
    ],
  ])(
    "keeps %s with support: the reset would be refused there",
    (_label, assessment) => {
      expect(legacySIENextStep(assessment)).toBe("support");
    },
  );
});
