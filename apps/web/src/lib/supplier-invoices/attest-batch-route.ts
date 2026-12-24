/**
 * What GET /attest/lista/{token} and its decisions answer: the types of Accounted's
 * src/lib/supplier-invoices/attest-batch-route.ts; the reading and deciding are
 * services/api/src/api/supplier_invoices/attest_batch_route.py.
 */
export type AttestBatchKind = "request" | "reminder";

export type AttestBatchInvoiceState =
  | "open"
  | "approved"
  | "attested"
  | "rejected"
  | "closed";

export interface AttestBatchInvoiceView {
  id: string;
  supplier_name: string | null;
  supplier_invoice_number: string | null;
  arrival_number: number;
  invoice_date: string;
  due_date: string;
  total: number;
  currency: string;
  has_document: boolean;
  /** Past its due date and still owed. */
  overdue: boolean;
  registered_by: string | null;
  state: AttestBatchInvoiceState;
  may_approve: boolean;
  may_reject: boolean;
  /** Why the attester may not decide, when they may not (attest-service reasons). */
  reason: string | null;
  /** With förattest (#192): the step the invoice is at, 'pre' or 'final'; null without förattest or once attested. */
  stage: "pre" | "final" | null;
  /** The attester this one would approve for, as their substitute (#192); null in their own name. */
  acts_for_name: string | null;
}

export interface AttestBatchPageData {
  company_name: string;
  attester_name: string | null;
  kind: AttestBatchKind;
  expires_at: string;
  /** In the mail's order: soonest due first. */
  invoices: AttestBatchInvoiceView[];
}

export interface AttestBatchDecisionResult {
  invoice_id: string;
  ok: boolean;
  decision?: "approved" | "rejected";
  /** The approval completed the attest: the invoice can be paid. */
  attested?: boolean;
  /** Why not, when not ok: the attest service's code. */
  code?: string;
}
