import { describe, expect, it } from "vitest";
import { type ClientOverviewRow, filterClientRows } from "./aggregate";

// The web copy of filterClientRows runs Accounted's filterClientRows cases (src/lib/clients/__tests__/aggregate.test.ts;
// the Python port runs them too, tests/tenancy/test_byra_aggregates.py).

function makeRow(
  overrides: Partial<ClientOverviewRow> = {},
): ClientOverviewRow {
  return {
    companyId: "c-1",
    name: "Alpha AB",
    orgNumber: null,
    clientNumber: null,
    unbookedCount: 0,
    inboxCount: 0,
    nextDeadline: null,
    lastBookedDate: null,
    ...overrides,
  };
}

describe("filterClientRows", () => {
  const rows = [
    makeRow({
      companyId: "a",
      name: "Alfa Bygg AB",
      orgNumber: "556012-5790",
      clientNumber: "K-1042",
    }),
    makeRow({
      companyId: "b",
      name: "Beta Konsult AB",
      orgNumber: "5591234567",
    }),
  ];

  it("returns everything for an empty query", () => {
    expect(filterClientRows(rows, "  ")).toHaveLength(2);
  });

  it("matches case-insensitively on name", () => {
    expect(filterClientRows(rows, "alfa").map((r) => r.companyId)).toEqual([
      "a",
    ]);
  });

  it("matches org numbers ignoring separators", () => {
    expect(
      filterClientRows(rows, "5560125790").map((r) => r.companyId),
    ).toEqual(["a"]);
    expect(filterClientRows(rows, "559123").map((r) => r.companyId)).toEqual([
      "b",
    ]);
  });

  it("matches the byrå's own customer number case-insensitively", () => {
    expect(filterClientRows(rows, "k-1042").map((r) => r.companyId)).toEqual([
      "a",
    ]);
    expect(filterClientRows(rows, "1042").map((r) => r.companyId)).toEqual([
      "a",
    ]);
  });

  it("returns nothing on a miss", () => {
    expect(filterClientRows(rows, "gamma")).toHaveLength(0);
  });
});
