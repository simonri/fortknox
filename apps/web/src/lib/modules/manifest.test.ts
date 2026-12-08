import { describe, expect, it } from "vitest";
import { MODULE_IDS } from "./manifest";

// The typed stub values of Accounted's src/lib/modules/manifest.ts (RULINGS 1), pinned verbatim to the f55bc8614 pin.
describe("module ids", () => {
  it("are Accounted's, in its order", () => {
    expect(MODULE_IDS).toEqual([
      "platform",
      "ledger",
      "transactions",
      "bank-feed",
      "invoicing",
      "supplier-invoices",
      "payments",
      "payroll",
      "expenses",
      "vat",
      "assets",
      "year-end",
      "inbox",
      "collections",
      "pos",
      "webshop",
      "skatteverket",
      "deadlines",
      "import",
      "parties",
      "corporate",
      "capital",
      "formation",
      "agent",
      "byra",
    ]);
  });
});
