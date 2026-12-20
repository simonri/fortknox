/**
 * Stub of Accounted's src/lib/payments/payee-change.ts (banking.api.17) for the web copy of lib/inkorg/pay-in-bank.ts
 * (documents.api.07), whose test checks statedPayeeOfDocument against classifyPayeeChange. The shapes are the TS
 * ones; banking replaces this file with the port.
 */
import { PortStub } from "@/lib/port-stub";

export interface StatedPayeeSource {
  payee_bankgiro?: string | null;
  payee_plusgiro?: string | null;
  payee_clearing?: string | null;
  payee_account?: string | null;
  payee_iban?: string | null;
}

export interface CardPayeeSource {
  bankgiro?: string | null;
  plusgiro?: string | null;
  clearing_number?: string | null;
  account_number?: string | null;
  bank_account?: string | null;
  iban?: string | null;
}

export type PayeeChangeKind =
  | "same"
  | "new_supplier_account"
  | "changed"
  | "first_payment";

export interface PayeeChange {
  kind: PayeeChangeKind;
  statedKey: string | null;
  cardKey: string | null;
}

export function classifyPayeeChange(_input: {
  invoice: StatedPayeeSource;
  card: CardPayeeSource;
  paidPayeeKeys?: readonly string[];
}): PayeeChange {
  throw new PortStub("src/lib/payments/payee-change.ts:classifyPayeeChange");
}
