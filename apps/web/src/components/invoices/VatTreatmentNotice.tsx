"use client";

import { markPortStub } from "@/lib/port-stub";
import type { Customer } from "@/types";

/**
 * Stub of Accounted's src/components/invoices/VatTreatmentNotice.tsx (invoicing.web.06): the one sentence that says
 * why a draft gets its VAT treatment, with the VIES check inline. The invoice detail page (invoicing.web.01) renders
 * it on every editable draft, so the stub must not throw: it renders nothing (the component's own state when there is
 * nothing to explain) and marks itself. explainVatTreatment's browser copy comes with the owner. Props copied, with
 * `customer` typed as the Customer row (Accounted's VatTreatmentCustomer is a pick of it). Row:
 * docs/port/manifest/stubs/invoicing.csv.
 */
interface VatTreatmentNoticeProps {
  customer: Customer;
  /** Effective rates of the priced lines (text rows excluded). */
  lineVatRates: number[];
  /**
   * Fired after a successful one-click VIES check. /api/vat/validate has
   * already stamped vat_number_validated on the customer row; the caller
   * mirrors that in whatever local copy it renders from.
   */
  onValidated?: (result: { vat_number: string; name?: string }) => void;
  /** Where "edit the draft" goes when a Swedish rate sits on a foreign-business invoice. */
  editHref?: string;
  tone?: "attn" | "muted";
  className?: string;
}

export function VatTreatmentNotice(_props: VatTreatmentNoticeProps) {
  markPortStub(
    "src/components/invoices/VatTreatmentNotice.tsx:VatTreatmentNotice",
  );
  return null;
}
