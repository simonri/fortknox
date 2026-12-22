import { describe, expect, it } from "vitest";
import { deriveTaxColumn, taxColumnOptions } from "./tax-column";

describe("tax column age limit", () => {
  it("is 66 at årets ingång for income year 2026", () => {
    expect(deriveTaxColumn("196006151234", 2026)).toBe(1);
    expect(deriveTaxColumn("195906151234", 2026)).toBeNull();
    expect(taxColumnOptions(2026)[0]?.label).toBe("Anställd under 66 år");
  });

  it("is 67 at årets ingång from income year 2027", () => {
    expect(deriveTaxColumn("196006151234", 2027)).toBe(1);
    expect(deriveTaxColumn("195906151234", 2027)).toBeNull();
    const text = taxColumnOptions(2027)
      .map((o) => o.label + o.description)
      .join(" ");
    expect(text).toContain("67");
    expect(text).not.toContain("66");
  });
});
