import { describe, expect, it } from "vitest";
import { NEEDS_DOC_SOURCE_TYPES } from "@/lib/worklist/types";

/**
 * Pins the owner-value stub NEEDS_DOC_SOURCE_TYPES to the list Accounted's src/lib/worklist/types.ts spells (RULINGS
 * ruling 1; the API's copy is pinned by services/api tests/parity/bookkeeping/test_parity_owner_values.py). The agent
 * module replaces the stub file with the port and keeps the value.
 */
describe("owner-value stub: worklist types", () => {
  it("NEEDS_DOC_SOURCE_TYPES lists the source types that need an underlag, in order", () => {
    expect(NEEDS_DOC_SOURCE_TYPES).toEqual([
      "manual",
      "bank_transaction",
      "supplier_invoice_registered",
      "supplier_invoice_paid",
      "supplier_invoice_cash_payment",
      "import",
      "webshop_order",
      "pos_daily_sales",
      "inbox_item",
    ]);
  });
});
