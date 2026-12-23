import type { ReactNode } from "react";
import type { CompanyVerification } from "@/components/payments/payments-client";
import { markPortStub } from "@/lib/port-stub";

interface PaymentsVerificationLineProps {
  verification: CompanyVerification;
  /** The supplier invoice list's bulk bar: one short sentence beside the payment buttons. */
  compact?: boolean;
  /** Every new state this line learns, for a host that outlives it. */
  onChange?: (verification: CompanyVerification) => void;
}

/**
 * Stub of Accounted's src/components/payments/PaymentsVerificationLine.tsx (banking.web.10), with its props. It renders
 * nothing; the list asks for it only when GET /payments/availability says bank payments are on, which banking does not
 * serve yet.
 */
export function PaymentsVerificationLine(
  _props: PaymentsVerificationLineProps,
): ReactNode {
  markPortStub(
    "src/components/payments/PaymentsVerificationLine.tsx:PaymentsVerificationLine",
  );
  return null;
}
