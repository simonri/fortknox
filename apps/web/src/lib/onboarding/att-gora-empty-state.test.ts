// The attGoraEmptyState cases of Accounted's src/lib/onboarding/__tests__/checklist.test.ts (reports.web.01).
import { describe, expect, it } from "vitest";
import { attGoraEmptyState } from "./checklist";

describe("attGoraEmptyState", () => {
  it("points at the getting-started steps while they are open and nothing is booked", () => {
    expect(attGoraEmptyState({ emptyLedger: true, noBankFeed: false })).toBe(
      "new_ledger",
    );
    // The open steps carry the bank step themselves, so they win.
    expect(attGoraEmptyState({ emptyLedger: true, noBankFeed: true })).toBe(
      "new_ledger",
    );
  });

  it("never says all done to a company that has nothing booked and no bank row on its way", () => {
    expect(attGoraEmptyState({ emptyLedger: false, noBankFeed: true })).toBe(
      "no_bank_feed",
    );
  });

  it("says all done once the list is empty and rows can arrive", () => {
    expect(attGoraEmptyState({ emptyLedger: false, noBankFeed: false })).toBe(
      "all_done",
    );
  });
});
