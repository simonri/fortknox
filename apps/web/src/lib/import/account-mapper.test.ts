import { describe, expect, it } from "vitest";

import {
  applyMappingOverride,
  getMappingStats,
  isLowConfidenceMapping,
  isValidBASRange,
  resolveAccountMatch,
} from "./account-mapper";
import type { AccountMapping } from "./types";

// The part of Accounted's account-mapper.test.ts whose functions run in the
// web app. The rest is services/api's tests/import_export/test_account_mapper.py.

function mapping(
  sourceAccount: string,
  over: Partial<AccountMapping> = {},
): AccountMapping {
  return {
    sourceAccount,
    sourceName: "",
    targetAccount: sourceAccount,
    targetName: "",
    confidence: 0.7,
    matchType: "bas_range",
    isOverride: false,
    ...over,
  };
}

const unmapped = (sourceAccount: string) =>
  mapping(sourceAccount, {
    targetAccount: "",
    confidence: 0,
    matchType: "manual",
  });

describe("applyMappingOverride", () => {
  const override = (mappings: AccountMapping[]) =>
    applyMappingOverride(mappings, "3400", "3001", "Försäljning varor 25%");

  it("sets target, confidence 1.0, matchType manual, and isOverride", () => {
    expect(
      override([mapping("3400", { sourceName: "Försäljning tjänster" })]),
    ).toEqual([
      {
        sourceAccount: "3400",
        sourceName: "Försäljning tjänster",
        targetAccount: "3001",
        targetName: "Försäljning varor 25%",
        confidence: 1,
        matchType: "manual",
        isOverride: true,
      },
    ]);
  });

  it("does not mutate the original array", () => {
    const mappings = [mapping("3400")];
    override(mappings);
    expect(mappings).toEqual([mapping("3400")]);
  });

  it("only affects the specified source account", () => {
    const updated = override([mapping("3400"), unmapped("9998")]);
    expect(updated[1]).toEqual(unmapped("9998"));
  });
});

describe("resolveAccountMatch", () => {
  const exact = { matchType: "exact", confidence: 1 } as const;

  it("names a recognised account rather than leaving the cell blank", () => {
    expect(resolveAccountMatch(mapping("4056", exact))).toBe("bas");
  });

  it("does not claim a number outside the BAS reference is the company own", () => {
    // 1241 Personbilar is a standard BAS account the reference lacks, 4599 a
    // source system's invention. The mapper cannot tell them apart.
    expect(resolveAccountMatch(mapping("1241"))).toBe("from_file");
    expect(resolveAccountMatch(mapping("4599"))).toBe("from_file");
  });

  it("flags a mapping that lands on a different number", () => {
    // The group-header redirect the mapper makes on its own.
    expect(
      resolveAccountMatch(mapping("2640", { ...exact, targetAccount: "2641" })),
    ).toBe("redirected");
  });

  it("keeps the suggestion the mapper itself marks for review as uncertain", () => {
    expect(
      resolveAccountMatch(
        mapping("9999", {
          targetAccount: "2999",
          matchType: "class",
          confidence: 0.5,
        }),
      ),
    ).toBe("uncertain");
  });

  it("reports a user choice as manual, even when it maps to itself", () => {
    const chosen = { isOverride: true };
    expect(resolveAccountMatch(mapping("4056", chosen))).toBe("manual");
    expect(resolveAccountMatch(mapping("3058", { ...exact, ...chosen }))).toBe(
      "manual",
    );
    expect(
      resolveAccountMatch(
        mapping("9999", {
          ...chosen,
          targetAccount: "2999",
          matchType: "class",
        }),
      ),
    ).toBe("manual");
  });

  it("says nothing at all about an unmapped row", () => {
    expect(resolveAccountMatch(unmapped("9999"))).toBeNull();
  });

  it("reads what the mapper did, not the confidence it attached", () => {
    expect(
      resolveAccountMatch(mapping("1930", { ...exact, confidence: 0.1 })),
    ).toBe("bas");
    expect(resolveAccountMatch(mapping("4599", { confidence: 1 }))).toBe(
      "from_file",
    );
  });
});

describe("getMappingStats", () => {
  it("counts what is left after an override as the server did", () => {
    const stats = getMappingStats([
      mapping("1510", { matchType: "exact", confidence: 1 }),
      mapping("1241"),
      mapping("9998", {
        targetAccount: "2999",
        matchType: "class",
        confidence: 0.5,
      }),
      unmapped("9999"),
    ]);
    expect(stats).toEqual({
      total: 4,
      mapped: 3,
      unmapped: 1,
      exact: 1,
      basRange: 1,
      name: 0,
      class: 1,
      manual: 1,
      lowConfidence: 1,
      averageConfidence: 2.2 / 3,
    });
  });

  it("averages nothing to zero", () => {
    expect(getMappingStats([unmapped("9999")]).averageConfidence).toBe(0);
  });
});

it("marks a mapped row below 0.7 for a look", () => {
  expect(isLowConfidenceMapping(mapping("4599"))).toBe(false);
  expect(isLowConfidenceMapping(mapping("4599", { confidence: 0.69 }))).toBe(
    true,
  );
  expect(isLowConfidenceMapping(unmapped("9999"))).toBe(false);
});

it("lets 1000 to 8999 be created under their own number", () => {
  const own = ["0999", "1000", "8999", "9000", "12345", "abcd"];
  expect(own.filter(isValidBASRange)).toEqual(["1000", "8999"]);
});
