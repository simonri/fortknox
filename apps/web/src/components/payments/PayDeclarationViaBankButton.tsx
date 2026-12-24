// Port stub of Accounted's src/components/payments/PayDeclarationViaBankButton.tsx (banking.web.10): it opens banking's
// PaySkattekontoViaBankDialog. The original renders nothing where GET /payments/availability says bank payments are
// off, which they are for every company until banking serves them, so the stub renders nothing.

import type { ReactNode } from "react";
import { markPortStub } from "@/lib/port-stub";

/** Accounted's SkattekontoPaymentSourceInput (payments-client.ts); banking moves it there with the port. */
export type SkattekontoPaymentSourceInput =
  | {
      source: "vat_declaration";
      period_type: "monthly" | "quarterly" | "yearly";
      year: number;
      period: number;
      fiscal_period_id?: string;
    }
  | { source: "agi"; year: number; month: number }
  | { source: "due_date"; due_date: string };

interface PayDeclarationViaBankButtonProps {
  source: SkattekontoPaymentSourceInput | null;
  sourceLabel?: string;
  label?: string;
  prompt?: ReactNode;
  variant?: "default" | "outline";
  size?: "default" | "toolbar";
  onDone?: () => void;
}

export function PayDeclarationViaBankButton(
  _props: PayDeclarationViaBankButtonProps,
) {
  markPortStub(
    "src/components/payments/PayDeclarationViaBankButton.tsx:PayDeclarationViaBankButton",
  );
  return null;
}
