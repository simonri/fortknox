"use client";

import type { ReactNode, RefObject } from "react";
import type { SigningFlowStage } from "@/components/payments/BankIdSigningFlow";
import type {
  BankPaymentsUsage,
  PayableAccount,
  PaymentsAvailability,
} from "@/components/payments/payments-client";
import { markPortStub } from "@/lib/port-stub";

/**
 * Non-throwing stubs of src/components/payments/bank-payment-dialog.tsx (banking.web.11, row in
 * docs/port/manifest/stubs/salary.csv) with the parts PaySalaryViaBankDialog reads: useBankPaymentDialog answers no
 * availability and no account, so the dialog asks for no preview, and BankPaymentDialogFrame renders nothing. The
 * dialog opens only where GET /payments/availability says bank payments are on, which no company's is until banking
 * serves it.
 */

export interface BankPaymentDialogSetup {
  availability: PaymentsAvailability | null;
  /** This month's bank payments against the cap; null until read. */
  usage: BankPaymentsUsage | null;
  raiseIncluded: (included: number) => void;
  accountId: string;
  account: PayableAccount | null;
  fail: (title: string, error: unknown) => void;
}

const NO_SETUP: BankPaymentDialogSetup = {
  availability: null,
  usage: null,
  raiseIncluded: () => {},
  accountId: "",
  account: null,
  fail: () => {},
};

export function useBankPaymentDialog(
  _open: boolean,
  _options: {
    preferredAccountId?: string | null;
    preferPrimary?: boolean;
  } = {},
): BankPaymentDialogSetup {
  markPortStub(
    "src/components/payments/bank-payment-dialog.tsx:useBankPaymentDialog",
  );
  return NO_SETUP;
}

export function BankPaymentDialogFrame(_: {
  messages: "skattekonto_bank_payment" | "salary_bank_payment";
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onDone?: () => void;
  changed: RefObject<boolean>;
  phase: "preview" | "sign";
  signingStage: SigningFlowStage;
  setup: BankPaymentDialogSetup;
  /** The preview's primary button, beside the close button. */
  action: ReactNode;
  /** The signing step, given the close button for its last screen. */
  signing: (closeButton: ReactNode) => ReactNode;
  /** The preview, below the account picker. */
  children: ReactNode;
}) {
  markPortStub(
    "src/components/payments/bank-payment-dialog.tsx:BankPaymentDialogFrame",
  );
  return null;
}
