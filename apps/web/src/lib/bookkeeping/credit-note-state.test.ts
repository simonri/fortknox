import { describe, expect, it } from "vitest";
import { isCreditNoteDocument, isSettledCreditNote } from "./credit-note-state";

describe("isCreditNoteDocument", () => {
  it("is a link to the original", () => {
    expect(
      isCreditNoteDocument({ credited_invoice_id: "inv-1", total: -100 }),
    ).toBe(true);
    expect(isCreditNoteDocument({ credited_invoice_id: "inv-1" })).toBe(true);
  });

  it("is a total below zero, for one imported without a link", () => {
    expect(
      isCreditNoteDocument({ credited_invoice_id: null, total: -0.01 }),
    ).toBe(true);
    expect(isCreditNoteDocument({ total: "-500.00" })).toBe(true);
  });

  it("is neither on an ordinary invoice, a zero total or a row that did not read the columns", () => {
    expect(
      isCreditNoteDocument({ credited_invoice_id: null, total: 100 }),
    ).toBe(false);
    expect(isCreditNoteDocument({ credited_invoice_id: null, total: 0 })).toBe(
      false,
    );
    expect(isCreditNoteDocument({ total: null })).toBe(false);
    expect(isCreditNoteDocument({})).toBe(false);
  });
});

describe("isSettledCreditNote", () => {
  it("is a credit note the migration left at credited", () => {
    expect(isSettledCreditNote({ status: "credited", total: -500 })).toBe(true);
    expect(
      isSettledCreditNote({
        status: "credited",
        credited_invoice_id: "inv-1",
        total: -500,
      }),
    ).toBe(true);
  });

  it("is not the original a credit note reverses, nor one issued here", () => {
    expect(isSettledCreditNote({ status: "credited", total: 500 })).toBe(false);
    expect(
      isSettledCreditNote({
        status: "sent",
        credited_invoice_id: "inv-1",
        total: -500,
      }),
    ).toBe(false);
  });
});
