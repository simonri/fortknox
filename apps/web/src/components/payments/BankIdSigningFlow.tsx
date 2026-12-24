"use client";

import type { ReactNode } from "react";
import { markPortStub } from "@/lib/port-stub";

/**
 * Non-throwing stub of src/components/payments/BankIdSigningFlow.tsx (banking.web.09, row in
 * docs/port/manifest/stubs/salary.csv): the BankID signing of approved payments, with the props
 * PaySalaryViaBankDialog passes. Renders only the close button until banking ports the flow and its routes.
 */

export type SigningFlowStage = "method" | "signing" | "done";

export function BankIdSigningFlow({
  closeButton,
}: {
  orders: Array<{
    id: string;
    payee_name: string;
    amount: number;
    currency: string;
  }>;
  signerKnown: boolean;
  bankName?: string | null;
  closeButton: ReactNode;
  onStageChange?: (stage: SigningFlowStage) => void;
  autoStart?: boolean;
}) {
  markPortStub(
    "src/components/payments/BankIdSigningFlow.tsx:BankIdSigningFlow",
  );
  return closeButton;
}
