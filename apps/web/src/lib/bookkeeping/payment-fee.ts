// Web copy of PAYMENT_FEE_ACCOUNT from Accounted's src/lib/bookkeeping/payment-fee.ts (bookkeeping.api.15); the rest of the file is api.bookkeeping.payment_fee.
import {
  PINNED_JURISDICTION,
  resolveAccountRole,
} from "@/lib/bookkeeping/account-roles";

/** The payment_fees role: BAS 6570 Bankkostnader in the SE pack. */
export const PAYMENT_FEE_ACCOUNT = resolveAccountRole(
  PINNED_JURISDICTION,
  "payment_fees",
);
