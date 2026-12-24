"use client";

import { PortStub } from "@/lib/port-stub";

/** signing-links-client.ts's type (banking.web.11), its two status unions as strings until then: what GET /betala/{token} and the page read answer. */
export interface SigningLinkPageData {
  state: "ready" | "in_signing" | "second_signature" | "done" | "changed";
  company_name: string;
  requester: string;
  note: string | null;
  expires_at: string;
  bank_name: string | null;
  account: { name: string | null; iban: string | null };
  order_count: number;
  total_amount: number;
  currency: string;
  orders: Array<{
    payment_order_id: string;
    payee_name: string;
    payee_label: string;
    amount: number;
    currency: string;
    requested_execution_date: string;
    reference_type: "ocr" | "message";
    reference: string;
    status: string;
  }>;
  signing: { batch_id: string; status: string } | null;
  /** The bank waits for another signatory and takes that signature through the API, not in its online bank. */
  second_signature_here?: boolean;
}

/**
 * Stub of Accounted's src/components/payments/PaymentSigningLinkPage.tsx (banking.web.10), for the /betala/$token
 * route (banking.web.08). Row: docs/port/manifest/stubs/banking.csv.
 */
export function PaymentSigningLinkPage(_props: {
  token: string;
  initial: SigningLinkPageData;
}): React.ReactNode {
  throw new PortStub(
    "src/components/payments/PaymentSigningLinkPage.tsx:PaymentSigningLinkPage",
  );
}
