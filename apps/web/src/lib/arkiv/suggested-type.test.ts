import { describe, expect, it } from "vitest";
import { typeFromSuggestion } from "@/lib/arkiv/suggested-type";

/** Port of Accounted's src/lib/arkiv/__tests__/suggested-type.test.ts. */
describe("typeFromSuggestion", () => {
  it("reads the type out of the model free-text guess", () => {
    expect(
      typeFromSuggestion("payment receipt for Vercel cloud services"),
    ).toBe("receipt");
    expect(typeFromSuggestion("supplier_invoice (but personal account)")).toBe(
      "supplier_invoice",
    );
    expect(typeFromSuggestion("Kreditnota från Cursor")).toBe("credit_note");
    expect(typeFromSuggestion("receipt")).toBe("receipt");
  });

  it("answers null when the guess names nothing known", () => {
    expect(typeFromSuggestion("bank_reservation")).toBeNull();
    expect(typeFromSuggestion(null)).toBeNull();
    expect(typeFromSuggestion("")).toBeNull();
  });
});
