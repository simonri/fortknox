import { describe, expect, it } from "vitest";
import { NEEDS_DOC_SOURCE_TYPES } from "@/lib/worklist/types";

/** The list as Accounted's src/lib/worklist/types.ts spells it. */
describe("worklist types", () => {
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
