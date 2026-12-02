import { describe, expect, it } from "vitest";
import { normalizeVatNumber } from "@/lib/vat/vat-number";

/**
 * Pins the stub's normalizeVatNumber to Accounted's src/lib/vat/__tests__/vat-number.test.ts at the pin (RULINGS
 * ruling 1). The other functions of that file wait for vat's port.
 */
describe("normalizeVatNumber", () => {
  it("uppercases and strips spaces and hyphens", () => {
    expect(normalizeVatNumber("se 556123-4567 01")).toBe("SE556123456701");
  });

  it("leaves an already-canonical number unchanged", () => {
    expect(normalizeVatNumber("SE556123456701")).toBe("SE556123456701");
  });
});
