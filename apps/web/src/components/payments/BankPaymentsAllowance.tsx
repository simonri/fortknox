"use client";

import type {
  BankPaymentsUsage,
  PaymentPacksSet,
} from "@/components/payments/payments-client";
import { markPortStub } from "@/lib/port-stub";

/**
 * Non-throwing stubs of src/components/payments/BankPaymentsAllowance.tsx (banking.web.10, row in
 * docs/port/manifest/stubs/tenancy.csv) for the billing page's bank payments add-on row: usePaymentPacks answers no
 * packs view (the row then renders nothing, as before an operator sets the pack price) and the buy dialog renders
 * nothing. banking replaces the file with the module.
 */

/** components/payments/payments-client.ts PaymentPacksView: the fields the billing row reads. */
export interface PaymentPacksView {
  offered: boolean;
  packs: number;
  pack_size: number;
  base_payments: number;
  /** The cap: base_payments + packs x pack_size. */
  included_payments: number;
  can_buy: boolean;
  pack_price_ex_vat: number | null;
  scheduled: { packs: number; at: string } | null;
}

export function usePaymentPacks(_enabled: boolean): {
  view: PaymentPacksView | "failed" | null;
  reload: () => void;
} {
  markPortStub(
    "src/components/payments/BankPaymentsAllowance.tsx:usePaymentPacks",
  );
  return { view: null, reload: () => {} };
}

/**
 * Begär fler betalningar (UsagePanel's bank payments row, tenancy.web.08): renders nothing until banking ports the
 * dialog and its request (requestMoreBankPayments), so the row's Begär fler opens nothing.
 */
export function RequestMorePaymentsDialog(_: {
  included?: number | null;
  onOpenChange: (open: boolean) => void;
}) {
  markPortStub(
    "src/components/payments/BankPaymentsAllowance.tsx:RequestMorePaymentsDialog",
  );
  return null;
}

export function BuyPaymentPacksDialog(_: {
  view: PaymentPacksView;
  onOpenChange: (open: boolean) => void;
  onChanged?: (result: PaymentPacksSet) => void;
}) {
  markPortStub(
    "src/components/payments/BankPaymentsAllowance.tsx:BuyPaymentPacksDialog",
  );
  return null;
}

/** The monthly cap's line under a payment preview (PaySalaryViaBankDialog, salary.web.05): renders nothing. */
export function BankPaymentsAllowanceLine(_: {
  usage: BankPaymentsUsage | null;
  count: number;
  canRequest: boolean;
  onIncluded?: (included: number) => void;
}) {
  markPortStub(
    "src/components/payments/BankPaymentsAllowance.tsx:BankPaymentsAllowanceLine",
  );
  return null;
}
