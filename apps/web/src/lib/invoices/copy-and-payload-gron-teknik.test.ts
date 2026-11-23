/** Port of Accounted's src/lib/invoices/__tests__/copy-and-payload-gron-teknik.test.ts. */
import { describe, expect, it } from "vitest";
import { buildInvoiceCopyInitial } from "@/lib/invoices/copy-invoice";
import {
  buildInvoiceWritePayload,
  sanitizeDeductionItems,
} from "@/lib/invoices/editor-payload";
import type { Invoice, InvoiceItem } from "@/types";

// Accounted's tests/helpers.ts makeInvoice (apps/web has no shared test helpers module).
let idCounter = 0;
function makeInvoice(overrides: Partial<Invoice> = {}): Invoice {
  return {
    id: `test-${++idCounter}`,
    user_id: "user-1",
    company_id: "company-1",
    customer_id: "customer-1",
    invoice_number: "F-2024001",
    invoice_date: "2024-06-15",
    due_date: "2024-07-15",
    delivery_date: null,
    status: "draft",
    currency: "SEK",
    exchange_rate: null,
    exchange_rate_date: null,
    subtotal: 10000,
    subtotal_sek: null,
    vat_amount: 2500,
    vat_amount_sek: null,
    total: 12500,
    total_sek: null,
    ore_rounding: null,
    vat_treatment: "standard_25",
    vat_rate: 25,
    moms_ruta: "10",
    your_reference: null,
    our_reference: null,
    notes: null,
    reverse_charge_text: null,
    credited_invoice_id: null,
    document_type: "invoice",
    converted_from_id: null,
    paid_at: null,
    paid_amount: null,
    remaining_amount: 12500,
    created_at: "2024-06-15T14:30:00Z",
    updated_at: "2024-06-15T14:30:00Z",
    ...overrides,
  };
}

/**
 * A copied grön teknik invoice keeps what defines each claim line (kind,
 * installation type, hours) and drops what belongs to the old recipient (the
 * property), like ROT/RUT; the editor payload sends grön teknik line fields
 * only on flagged lines.
 */

const gronLine: InvoiceItem = {
  id: "item-1",
  invoice_id: "invoice-1",
  sort_order: 0,
  line_type: "product",
  description: "Montage solceller",
  quantity: 1,
  unit: "st",
  unit_price: 20000,
  line_total: 20000,
  vat_rate: 25,
  vat_amount: 5000,
  deduction_type: "gron_teknik",
  deduction_amount: 3750,
  labor_hours: 24,
  work_type: "INSTALLATION_SOLCELLER",
  housing_designation: "Exempelby 1:1",
  apartment_number: "1201",
  brf_org_number: "799900-0040",
  created_at: "2026-09-01T00:00:00Z",
};

describe("grön teknik on copy and in the editor payload", () => {
  it("copy keeps the kind, installation type and hours, and clears the property", () => {
    const copy = buildInvoiceCopyInitial(
      makeInvoice({ status: "paid", items: [gronLine] }) as never,
    );
    expect(copy.items[0]).toMatchObject({
      deduction_type: "gron_teknik",
      work_type: "INSTALLATION_SOLCELLER",
      labor_hours: 24,
      housing_designation: null,
      apartment_number: null,
      brf_org_number: null,
    });
  });

  it("the payload keeps grön teknik fields on flagged lines and strips them elsewhere", () => {
    const plain = { ...gronLine, deduction_type: null };
    const [flagged, stripped] = sanitizeDeductionItems([gronLine, plain]);
    expect(flagged).toMatchObject({
      deduction_type: "gron_teknik",
      work_type: "INSTALLATION_SOLCELLER",
    });
    expect(stripped).not.toHaveProperty("work_type");
    expect(stripped).not.toHaveProperty("housing_designation");

    const body = buildInvoiceWritePayload(
      {
        items: [gronLine],
        deduction_personnummer: "199110306645",
        deduction_housing_designation: "Exempelby 1:1",
      },
      { oreRounding: true, defaultDims: {} },
    );
    expect(body).toMatchObject({
      deduction_personnummer: "199110306645",
      deduction_housing_designation: "Exempelby 1:1",
    });
  });
});
