import { describe, expect, it } from "vitest";
import { feedSyncOutcome } from "./sync-outcome";

// Accounted has no test of its own for this file; its connector panels' tests cover it there.
const options = {
  importedField: "inserted",
  extraCounts: ["skipped"],
} as const;

describe("feedSyncOutcome", () => {
  it("says unknown when the body or its counts could not be read", () => {
    expect(feedSyncOutcome(null, options)).toEqual({ reason: "unknown" });
    expect(feedSyncOutcome({ success: true }, options)).toEqual({
      reason: "unknown",
    });
    expect(feedSyncOutcome({ transactions: { inserted: 2 } }, options)).toEqual(
      {
        reason: "unknown",
      },
    );
  });

  it("puts a revoked connection before everything else", () => {
    expect(
      feedSyncOutcome({ transactions: { revoked: true, fetched: 3 } }, options),
    ).toEqual({
      reason: "revoked",
    });
  });

  it("reports a truncated run as partial, also when it fetched nothing", () => {
    expect(
      feedSyncOutcome(
        { transactions: { fetched: 0, deadlineReached: true } },
        options,
      ),
    ).toEqual({
      reason: "partial",
      values: { fetched: 0, imported: 0, skipped: 0, errors: 0 },
    });
  });

  it("tells an empty window, rows with errors and a clean run apart", () => {
    expect(feedSyncOutcome({ transactions: { fetched: 0 } }, options)).toEqual({
      reason: "empty",
    });
    expect(
      feedSyncOutcome(
        { transactions: { fetched: 5, inserted: 3, errors: 1 } },
        options,
      ),
    ).toEqual({
      reason: "errors",
      values: { fetched: 5, imported: 3, skipped: 0, errors: 1 },
    });
    expect(
      feedSyncOutcome(
        { transactions: { fetched: 5, imported: 4, skipped: 1 } },
        { ...options, importedField: "imported" },
      ),
    ).toEqual({
      reason: "feed",
      values: { fetched: 5, imported: 4, skipped: 1 },
    });
  });
});
