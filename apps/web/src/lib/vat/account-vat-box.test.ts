import { describe, expect, it } from "vitest";
import { ACCOUNT_VAT_BOX_CODES } from "@/lib/vat/account-vat-box";

/**
 * Pins the owner-value stub ACCOUNT_VAT_BOX_CODES to the value Accounted's src/lib/vat/account-vat-box.ts spells
 * (RULINGS ruling 1). Vat replaces the stub file with the port and keeps the value.
 */
describe("owner-value stub: account-vat-box", () => {
  it("ACCOUNT_VAT_BOX_CODES lists the output boxes, then ruta 48", () => {
    expect(ACCOUNT_VAT_BOX_CODES).toEqual([
      "10",
      "11",
      "12",
      "30",
      "31",
      "32",
      "60",
      "61",
      "62",
      "48",
    ]);
  });
});
