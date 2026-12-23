import { describe, expect, it } from "vitest";
import { bulkSendable } from "./bulk-handover";

const TODAY = "2026-10-09";
const owed = {
  id: "inv-1",
  status: "sent",
  due_date: "2026-09-02",
  remaining_amount: 1250,
};

describe("bulkSendable", () => {
  const ctx = { today: TODAY, openCaseIds: new Set<string>() };

  it("lets the person tick an owed invoice past its due date", () => {
    expect(bulkSendable(owed, ctx)).toBe(true);
    expect(bulkSendable({ ...owed, status: "partially_paid" }, ctx)).toBe(true);
  });

  it("never ticks one not due yet, paid, a credit note, another document or one with an open case", () => {
    expect(bulkSendable({ ...owed, due_date: TODAY }, ctx)).toBe(false);
    expect(bulkSendable({ ...owed, status: "paid" }, ctx)).toBe(false);
    expect(bulkSendable({ ...owed, remaining_amount: 0 }, ctx)).toBe(false);
    expect(bulkSendable({ ...owed, credited_invoice_id: "orig" }, ctx)).toBe(
      false,
    );
    expect(bulkSendable({ ...owed, document_type: "proforma" }, ctx)).toBe(
      false,
    );
    expect(
      bulkSendable(owed, { today: TODAY, openCaseIds: new Set(["inv-1"]) }),
    ).toBe(false);
  });
});
