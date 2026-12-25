// The answer shapes of Accounted's src/lib/supplier-invoices/duplicate-lookup.ts (purchasing.api.09): the lookup itself is
// api.supplier_invoices.duplicate_lookup, and the supplier-invoice editor reads its answer.

export type RegisteredInvoicePayment =
  | { state: "paid"; paid_at: string | null }
  | { state: "in_payment" }
  | { state: "partially_paid"; paid_amount: number }
  | { state: "unpaid" };

/** The invoice that already carries the number or the reference, as a warning names it. */
export interface RegisteredSupplierInvoice {
  id: string;
  /** Null when the document carried none: arrival_number then names it. */
  supplier_invoice_number: string | null;
  arrival_number: number;
  invoice_date: string;
  /** Total incl. VAT; shown through supplierInvoiceDisplayFigures with ore_rounding. */
  total: number;
  currency: string;
  /** Per-invoice öresavrundning flag: decides the amount the invoice list shows. */
  ore_rounding: boolean | null;
  status: string;
  /**
   * The verifikat it is booked on: the registration, else the payment (under
   * kontantmetoden the payment is the booking). Null while it is not booked.
   */
  voucher: { journal_entry_id: string; label: string } | null;
  /** Where its payment stands (registeredInvoicePayment). */
  payment: RegisteredInvoicePayment;
}

export interface SupplierInvoiceReferenceReuse {
  /** The newest other live invoice of the supplier that carries the reference. */
  invoice: RegisteredSupplierInvoice;
  /** How many other live invoices of the supplier carry it. */
  count: number;
  /**
   * The one among them that is the same document again (isSameDocumentAgain),
   * the newest when several are. Null when none is, or when the date and the
   * amount were not asked about.
   */
  twin: RegisteredSupplierInvoice | null;
  /**
   * True on one other invoice (referenceReuseNeedsAcknowledgement), and on a
   * twin whatever the count.
   */
  needs_acknowledgement: boolean;
}

export interface SupplierInvoiceDuplicateLookup {
  /** The live invoice of the supplier with this number, which the create route refuses. */
  number: RegisteredSupplierInvoice | null;
  /** The reference on other live invoices of the supplier, under another number. */
  reference: SupplierInvoiceReferenceReuse | null;
}
