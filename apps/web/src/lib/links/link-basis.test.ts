import { describe, expect, it } from "vitest";
import { isLinkBasis, LINK_BASES, RULE_LINK_BASES } from "./link-basis";

describe("link basis vocabulary", () => {
  it("is Accounted's", () => {
    expect(RULE_LINK_BASES).toEqual([
      "rule_ocr_reference",
      "rule_amount_date",
      "rule_counterparty",
    ]);
    expect(LINK_BASES).toHaveLength(10);
    expect(LINK_BASES).toEqual(expect.arrayContaining([...RULE_LINK_BASES]));
  });

  it("is closed and reserves the grant basis", () => {
    expect(LINK_BASES).toContain("agent_autonomous_within_grant");
    expect(isLinkBasis("user_confirmed")).toBe(true);
    expect(isLinkBasis("proven")).toBe(false);
    expect(isLinkBasis(null)).toBe(false);
  });
});
