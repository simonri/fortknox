import { describe, expect, it } from "vitest";
import enMessages from "@/messages/en.json";
import svMessages from "@/messages/sv.json";
import {
  formatLatestVouchers,
  LATEST_VOUCHERS_LABEL,
} from "./latest-vouchers-format";

describe("formatLatestVouchers", () => {
  it("joins series and number with a comma", () => {
    expect(
      formatLatestVouchers([
        { series: "A", last_number: 214 },
        { series: "B", last_number: 37 },
      ]),
    ).toBe("A 214, B 37");
  });

  it("returns null for an empty list so surfaces drop the line entirely", () => {
    expect(formatLatestVouchers([])).toBeNull();
  });

  it("returns null for undefined", () => {
    expect(formatLatestVouchers(undefined)).toBeNull();
  });

  it("names the number as posted, not allocated", () => {
    // The distinction is the whole point: an allocated number can sit ahead of
    // the books, and a reconciler told the wrong one chases a phantom gap.
    expect(LATEST_VOUCHERS_LABEL).toBe("Senaste bokförda verifikat");
  });

  it("keeps the web label explicit in both supported locales", () => {
    expect(svMessages.reports.latest_posted_vouchers).toBe(
      LATEST_VOUCHERS_LABEL,
    );
    expect(enMessages.reports.latest_posted_vouchers).toBe(
      "Latest posted vouchers",
    );
  });
});
