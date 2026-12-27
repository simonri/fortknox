// Fortknox: the row predicate cases of Accounted's src/lib/invoices/__tests__/overdue.test.ts (invoicing.api.25); the query
// filter cases are services/api/src/api/tests/invoicing/test_overdue.py.
import { describe, expect, it } from "vitest";
import {
  effectiveInvoiceStatus,
  invoiceDaysOverdue,
  isInvoiceOverdue,
  isInvoiceOwed,
  type OverdueInvoiceInput,
} from "./overdue";

const TODAY = "2026-10-13";

function invoice(
  overrides: Partial<OverdueInvoiceInput> = {},
): OverdueInvoiceInput {
  return {
    status: "sent",
    due_date: "2026-10-01",
    remaining_amount: 1250,
    document_type: "invoice",
    credited_invoice_id: null,
    ...overrides,
  };
}

// The row predicate of filterOwedInvoices: 191 partly paid invoices with money
// left were missing from the list's Obetalda view, which read sent and overdue only.
describe("isInvoiceOwed", () => {
  it("is an issued faktura in an owed status with money left, whatever the due date", () => {
    for (const status of ["sent", "overdue", "partially_paid"]) {
      expect(isInvoiceOwed(invoice({ status }))).toBe(true);
      expect(isInvoiceOwed(invoice({ status, due_date: "2027-01-31" }))).toBe(
        true,
      );
      expect(isInvoiceOwed(invoice({ status, due_date: null }))).toBe(true);
    }
  });

  it("counts a missing remainder or document type as owed", () => {
    expect(isInvoiceOwed({ status: "partially_paid" })).toBe(true);
    expect(
      isInvoiceOwed(invoice({ document_type: null, remaining_amount: null })),
    ).toBe(true);
  });

  it("is never a settled remainder, a credit note, another document or another status", () => {
    expect(
      isInvoiceOwed(invoice({ status: "partially_paid", remaining_amount: 0 })),
    ).toBe(false);
    expect(isInvoiceOwed(invoice({ remaining_amount: -10 }))).toBe(false);
    expect(isInvoiceOwed(invoice({ credited_invoice_id: "orig" }))).toBe(false);
    expect(isInvoiceOwed(invoice({ total: -500 }))).toBe(false);
    for (const documentType of ["proforma", "delivery_note", "quote"]) {
      expect(isInvoiceOwed(invoice({ document_type: documentType }))).toBe(
        false,
      );
    }
    for (const status of [
      "draft",
      "paid",
      "cancelled",
      "credited",
      "written_off",
    ]) {
      expect(isInvoiceOwed(invoice({ status }))).toBe(false);
    }
  });

  it("is what isInvoiceOverdue reads before the due date", () => {
    const rows = [
      invoice(),
      invoice({ status: "partially_paid" }),
      invoice({ remaining_amount: 0 }),
      invoice({ credited_invoice_id: "orig" }),
      invoice({ document_type: "proforma" }),
      invoice({ status: "paid" }),
    ];
    for (const row of rows)
      expect(isInvoiceOverdue(row, TODAY)).toBe(isInvoiceOwed(row));
  });
});

describe("isInvoiceOverdue (crm#1084)", () => {
  it("is a sent invoice past its due date with money left, no reminder needed", () => {
    expect(isInvoiceOverdue(invoice(), TODAY)).toBe(true);
  });

  it("covers a partly paid invoice whose remainder is past due", () => {
    expect(
      isInvoiceOverdue(
        invoice({ status: "partially_paid", remaining_amount: 300 }),
        TODAY,
      ),
    ).toBe(true);
  });

  it("reads the legacy stored overdue by the date too", () => {
    expect(isInvoiceOverdue(invoice({ status: "overdue" }), TODAY)).toBe(true);
    expect(
      isInvoiceOverdue(
        invoice({ status: "overdue", due_date: "2026-11-01" }),
        TODAY,
      ),
    ).toBe(false);
  });

  it("is not overdue on the due date itself, only from the day after", () => {
    expect(isInvoiceOverdue(invoice({ due_date: TODAY }), TODAY)).toBe(false);
    expect(isInvoiceOverdue(invoice({ due_date: "2026-10-12" }), TODAY)).toBe(
      true,
    );
  });

  it("never reads paid, cancelled, credited or draft invoices as overdue", () => {
    for (const status of ["paid", "cancelled", "credited", "draft"]) {
      expect(isInvoiceOverdue(invoice({ status }), TODAY)).toBe(false);
    }
  });

  it("never reads a settled remainder, a credit note or a non-faktura as overdue", () => {
    expect(isInvoiceOverdue(invoice({ remaining_amount: 0 }), TODAY)).toBe(
      false,
    );
    expect(isInvoiceOverdue(invoice({ remaining_amount: -10 }), TODAY)).toBe(
      false,
    );
    expect(
      isInvoiceOverdue(invoice({ credited_invoice_id: "orig" }), TODAY),
    ).toBe(false);
    for (const documentType of ["proforma", "delivery_note", "quote"]) {
      expect(
        isInvoiceOverdue(invoice({ document_type: documentType }), TODAY),
      ).toBe(false);
    }
  });

  it("treats a missing remainder or document type as an owed faktura", () => {
    expect(
      isInvoiceOverdue({ status: "sent", due_date: "2026-10-01" }, TODAY),
    ).toBe(true);
    expect(
      isInvoiceOverdue(
        invoice({ document_type: null, remaining_amount: null }),
        TODAY,
      ),
    ).toBe(true);
  });

  it("is false without a due date", () => {
    expect(isInvoiceOverdue(invoice({ due_date: null }), TODAY)).toBe(false);
  });
});

describe("invoiceDaysOverdue", () => {
  it("counts calendar days after the due date, at least 1", () => {
    expect(invoiceDaysOverdue("2026-10-12", TODAY)).toBe(1);
    expect(invoiceDaysOverdue("2026-09-13", TODAY)).toBe(30);
    expect(invoiceDaysOverdue(TODAY, TODAY)).toBe(1);
  });

  it("is not shifted by the DST change inside the span", () => {
    expect(invoiceDaysOverdue("2026-10-20", "2026-10-27")).toBe(7);
  });
});

describe("effectiveInvoiceStatus", () => {
  it("reports a sent invoice past due as overdue and a stored overdue no longer past due as sent", () => {
    expect(effectiveInvoiceStatus(invoice(), TODAY)).toBe("overdue");
    expect(
      effectiveInvoiceStatus(invoice({ due_date: "2026-11-01" }), TODAY),
    ).toBe("sent");
    expect(
      effectiveInvoiceStatus(
        invoice({ status: "overdue", due_date: "2026-11-01" }),
        TODAY,
      ),
    ).toBe("sent");
    expect(
      effectiveInvoiceStatus(
        invoice({ status: "overdue", remaining_amount: 0 }),
        TODAY,
      ),
    ).toBe("sent");
  });

  it("keeps every other status as stored, partly paid included", () => {
    for (const status of [
      "draft",
      "paid",
      "partially_paid",
      "cancelled",
      "credited",
    ]) {
      expect(effectiveInvoiceStatus(invoice({ status }), TODAY)).toBe(status);
    }
  });

  it("never reports a sent proforma or credit note as overdue", () => {
    expect(
      effectiveInvoiceStatus(invoice({ document_type: "proforma" }), TODAY),
    ).toBe("sent");
    expect(
      effectiveInvoiceStatus(invoice({ credited_invoice_id: "orig" }), TODAY),
    ).toBe("sent");
  });
});

describe("a credit note imported without a link", () => {
  const imported = invoice({
    status: "sent",
    due_date: "2026-01-01",
    remaining_amount: null,
    total: -500,
  });

  it("is never overdue, whether or not the row carries a remainder", () => {
    expect(isInvoiceOverdue(imported, TODAY)).toBe(false);
    expect(effectiveInvoiceStatus(imported, TODAY)).toBe("sent");
  });
});
