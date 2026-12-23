/**
 * Pins the owner-value copy of Accounted's src/lib/bokslut/enskild-firma/types.ts (closing.api.05) in ./types.ts:
 * EF_NE_BOOKED_ROWS, the NE-bilaga R12-R14 rows EfDeclarationSection lists, with Skatteverket's labels at f55bc8614.
 */
import { describe, expect, it } from "vitest";
import { EF_NE_BOOKED_ROWS } from "./types";

describe("EF_NE_BOOKED_ROWS", () => {
  it("is R12-R14 with the form's wording, R12 shown as a sum", () => {
    expect(EF_NE_BOOKED_ROWS).toEqual([
      { ruta: "R12", label: "Bokfört resultat", sum: true },
      { ruta: "R13", label: "Bokförda kostnader som inte ska dras av" },
      { ruta: "R14", label: "Bokförda intäkter som inte ska tas upp" },
    ]);
  });
});
