/**
 * The report's types, of Accounted's src/lib/invoices/late-payment-interest-report.ts (invoicing.web.08). The report is
 * computed in the API (api.invoices.late_payment_interest_report).
 */
import type { LateInterestInvoiceRef } from "@/lib/invoices/late-interest-chargeable";

export interface LatePaidInvoice {
  invoice_id: string;
  invoice_number: string;
  customer_id: string | null;
  customer_name: string | null;
  currency: string;
  due_date: string;
  /** Sum of the payments that arrived after the due date. */
  paid_late_amount: number;
  /** Date of the last late payment. */
  last_payment_date: string;
  /** Days late of the latest late payment. */
  days_late: number;
  interest: number;
  /** Paid in full: the interest is final, so a räntefaktura can charge it. */
  fully_paid: boolean;
  /** The räntefaktura that charges this interest; null when none does. */
  interest_invoice: LateInterestInvoiceRef | null;
}

export interface OverdueOpenInvoice {
  invoice_id: string;
  invoice_number: string;
  customer_name: string | null;
  currency: string;
  due_date: string;
  remaining_amount: number;
  days_overdue: number;
  /** Interest accrued from the due date up to the as-of date. */
  interest: number;
}

export interface LatePaymentInterestTotal {
  currency: string;
  paid_late_interest: number;
  overdue_interest: number;
}

export interface LatePaymentInterestReport {
  as_of: string;
  /** The yearly rate in effect on as_of (decimal fraction). */
  rate: number;
  /** True when the company's own rate replaces the statutory one. */
  rate_is_override: boolean;
  /**
   * The ceiling for private persons on as_of (konsumentkreditlagen 4 kap.
   * 4 §), when the company's own rate is above it and their rows are
   * therefore computed at the lower rate; null otherwise.
   */
  consumer_rate_ceiling: number | null;
  paid_late: LatePaidInvoice[];
  overdue_open: OverdueOpenInvoice[];
  totals: LatePaymentInterestTotal[];
}
