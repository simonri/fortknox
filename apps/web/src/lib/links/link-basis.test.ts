import { describe, expect, it } from "vitest";
import { RULE_LINK_BASES } from "./link-basis";

describe("RULE_LINK_BASES (owner-value stub of src/lib/links/link-basis.ts)", () => {
  it("is the TS list, in its order", () => {
    expect(RULE_LINK_BASES).toEqual([
      "rule_ocr_reference",
      "rule_amount_date",
      "rule_counterparty",
    ]);
  });
});
