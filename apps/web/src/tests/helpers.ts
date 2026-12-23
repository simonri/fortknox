/** The fixtures of Accounted's tests/helpers.ts the web tests use. */
import type { Invoice } from "@/types";

let idCounter = 0;
function nextId(): string {
  return `test-${++idCounter}`;
}

export function makeInvoice(overrides: Partial<Invoice> = {}): Invoice {
  return {
    id: nextId(),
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
