/**
 * What GET /attest/{token} answers: the page data of Accounted's src/lib/supplier-invoices/attest-link-route.ts; the
 * reading is services/api/src/api/supplier_invoices/attest_link_route.py.
 */
export interface AttestLinkPageData {
  company_name: string;
  attester_name: string | null;
  invoice: {
    supplier_name: string | null;
    supplier_invoice_number: string | null;
    arrival_number: number;
    invoice_date: string;
    due_date: string;
    total: number;
    currency: string;
    has_document: boolean;
  };
  registered_by: string | null;
  /** open: the decision is the attester's to make; attested: already done; closed: no longer waiting for attest. */
  state: "open" | "attested" | "closed";
  may_approve: boolean;
  may_reject: boolean;
  /** Why the attester may not decide, when they may not (attest-service reasons). */
  reason: string | null;
  approved_names: string[];
  remaining_names: string[];
  mode: "any" | "all";
  /** With förattest (#192): the step the invoice is at, 'pre' or 'final'; null without förattest or once attested. */
  stage: "pre" | "final" | null;
  /** The attester this one would approve for, as their substitute (#192); null in their own name. */
  acts_for_name: string | null;
  expires_at: string;
}
