/**
 * The catalog cases of Accounted's src/lib/reports/__tests__/dimension-statutory-guard.test.ts. The route and generator cases
 * are services/api/src/api/tests/reports/test_dimension_statutory_guard.py.
 */
import { describe, expect, it } from "vitest";
import { DIMENSION_FILTER_SLUGS, REPORT_CATALOG } from "@/lib/reports/catalog";

/** The only reports allowed to accept the dimension value filter: a filtered statutory output is a wrong output. */
const FILTERABLE_SLUGS = [
  "resultatrapport",
  "income-statement",
  "huvudbok",
  "kpi",
];

describe("dimension filter: statutory exclusion", () => {
  it("the catalog whitelist is exactly the four P&L-safe reports", () => {
    const flagged = REPORT_CATALOG.filter((r) => r.dimensions)
      .map((r) => r.slug)
      .sort();
    expect(flagged).toEqual([...FILTERABLE_SLUGS].sort());
    expect([...DIMENSION_FILTER_SLUGS].sort()).toEqual(
      [...FILTERABLE_SLUGS].sort(),
    );
  });

  it("the dimension-pnl report is gated on dimensions being enabled, never entity/employees", () => {
    const entry = REPORT_CATALOG.find((r) => r.slug === "dimension-pnl");
    expect(entry).toBeDefined();
    expect(entry?.needsDimensions).toBe(true);
    // Free tier for everyone (product decision 2026-07-02): no other gate.
    expect(entry?.entityType).toBeUndefined();
    expect(entry?.needsEmployees).toBeUndefined();
  });
});
