import { describe, expect, it } from "vitest";
import {
  RECURRING_PERIOD_PLACEHOLDER_KEYS,
  RECURRING_PLACEHOLDER_KEYS,
  mentionsPeriodPlaceholder,
} from "@/lib/invoices/recurring-placeholders";

// The web copy's share of Accounted's recurring-placeholders.test.ts; the substitution cases run against the API's port
// (services/api/src/api/tests/invoicing/test_recurring_libs.py).
describe("recurring placeholders", () => {
  it("detects period placeholders regardless of spacing and case", () => {
    expect(mentionsPeriodPlaceholder(["Period: {periodstart}"])).toBe(true);
    expect(mentionsPeriodPlaceholder(["{ Nästa   Periodstart }"])).toBe(true);
    expect(mentionsPeriodPlaceholder(["{månad} {år}", null, undefined])).toBe(
      false,
    );
  });

  it("detects exactly the period keys of the dialog legend", () => {
    expect(
      RECURRING_PLACEHOLDER_KEYS.filter((key) =>
        mentionsPeriodPlaceholder([`{${key}}`]),
      ),
    ).toEqual([...RECURRING_PERIOD_PLACEHOLDER_KEYS]);
  });
});
