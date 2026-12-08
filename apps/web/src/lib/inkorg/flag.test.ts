import { describe, expect, it } from "vitest";
import { ADD_COMPANY_HREF } from "@/components/settings/company-deletion";
import { INBOX_SEARCH_KEYWORDS, INKORG_HREF, LEGACY_INBOX_HREF } from "./flag";

// The typed stub values of Accounted's src/lib/inkorg/flag.ts and src/components/settings/company-deletion.ts
// (RULINGS 1) that the command palette reads, pinned verbatim to the f55bc8614 pin.
describe("the inbox's addresses and words", () => {
  it("are Accounted's", () => {
    expect(LEGACY_INBOX_HREF).toBe("/e/general/invoice-inbox");
    expect(INKORG_HREF).toBe("/inkorg");
    expect(INBOX_SEARCH_KEYWORDS).toBe(
      "inkorg inkorgen dokumentinkorg dokumentinkorgen underlag kvitto kvitton utlägg eget utlägg privat betalat fakturor saknar underlag inbox receipt expense",
    );
  });

  it("the add-company door is Accounted's", () => {
    expect(ADD_COMPANY_HREF).toBe("/select-company?choose=1");
  });
});
