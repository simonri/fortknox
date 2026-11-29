// Web copy of part of Accounted's src/lib/invoices/invoice-register-coverage.ts (invoicing.api.06; its Python port is
// services/api/src/api/invoices/register_coverage.py), for the invoice list (invoicing.web.02): the result shape, the
// "unknown" constant and fetchInvoiceRegisterCoverage, which reads GET /invoices/register-coverage instead of running
// the two supabase-js queries in the browser. The detection itself stays with the API.
import { apiFetch } from "@/lib/extensions/api-fetch";

/**
 * Coverage of the invoice register (the `invoices` table) relative to the
 * company's bookkeeping. The register only holds invoices created in
 * Accounted: a company migrated mid-year (SIE import) or backfilled through
 * manual/API verifikat has real customer invoices that exist ONLY as journal
 * entries. Every surface that answers "which invoices do we have" from the
 * register alone looks complete while silently omitting that period; this
 * helper computes the disclosure those surfaces show.
 */
export interface InvoiceRegisterCoverage {
  /**
   * Earliest invoice_date of a real, non-draft invoice in the register, i.e.
   * where register-backed answers start being complete. Drafts, proformas
   * and delivery notes are excluded: a backdated one would move the boundary
   * and suppress the disclosure for exactly the period it exists to cover.
   * Null when the register is empty (the empty state already routes the
   * user to migration) OR when the lookup failed: null always means
   * "unknown", never "complete".
   */
  covers_from: string | null;
  /**
   * True when posted non-invoice-engine verifikat carry AR (1510/1513)
   * debit lines dated before covers_from: invoices likely exist outside the
   * register for that period. False only when the probe RAN and found
   * nothing; a failed probe returns NO_INVOICE_REGISTER_COVERAGE instead,
   * so a DB error can never assert completeness.
   */
  has_pre_register_invoices: boolean;
}

export const NO_INVOICE_REGISTER_COVERAGE: InvoiceRegisterCoverage = {
  covers_from: null,
  has_pre_register_invoices: false,
};

/** The active company's coverage; NO_INVOICE_REGISTER_COVERAGE when the lookup failed (never rejects). */
export async function fetchInvoiceRegisterCoverage(): Promise<InvoiceRegisterCoverage> {
  try {
    const res = await apiFetch("/invoices/register-coverage");
    if (!res.ok) return NO_INVOICE_REGISTER_COVERAGE;
    const body = (await res.json().catch(() => null)) as {
      data?: InvoiceRegisterCoverage;
    } | null;
    return body?.data ?? NO_INVOICE_REGISTER_COVERAGE;
  } catch {
    return NO_INVOICE_REGISTER_COVERAGE;
  }
}
