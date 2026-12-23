/**
 * Oracle for bookkeeping.api.06 and bookkeeping.delta.21: the customer-invoice verifikat line builders (lib/bookkeeping/invoice-lines.ts), the
 * bank-matched payment clearing lines (lib/bookkeeping/invoice-payment-lines.ts), buildInvoicePaymentLines (lib/bookkeeping/invoice-entries.ts), the ledger-line amount helpers
 * (lib/bookkeeping/ledger-line-amount.ts), and the owner values the chunk copied as stubs (RULINGS 2026-11-15 ruling 1):
 * invoicing's DEDUCTION_TYPE_LABELS (lib/bookkeeping/rot-rut-rules.ts) and reports' ACCOUNT_RUTA
 * (lib/reports/vat-declaration.ts), entries in key order. A builder that throws is recorded as the throw.
 * Recorded by docs/port/tools/parity/record_bookkeeping_invoice_lines.py.
 */

import { buildInvoicePaymentLines } from "@/lib/bookkeeping/invoice-entries";
import {
  buildCreditNoteLines,
  buildDeductionCarryLines,
  buildDeductionRecognitionLines,
  buildInvoiceCashLines,
  buildInvoiceCashPartialLines,
  buildInvoiceRegistrationLines,
  type InvoiceCashLinesSource,
  installmentOutputVat,
} from "@/lib/bookkeeping/invoice-lines";
import {
  buildInvoiceMatchClearingLines,
  buildInvoicePaymentClearingLines,
  type InvoiceMatchClearingInvoice,
  type PaymentClearingInvoice,
  type PaymentClearingTx,
} from "@/lib/bookkeeping/invoice-payment-lines";
import { DEDUCTION_TYPE_LABELS } from "@/lib/bookkeeping/rot-rut-rules";
import { ACCOUNT_RUTA } from "@/lib/reports/vat-declaration";
import type { EntityType, Invoice } from "@/types";

export function ownerValues(): Record<string, unknown> {
  return {
    DEDUCTION_TYPE_LABELS: Object.entries(DEDUCTION_TYPE_LABELS),
    ACCOUNT_RUTA: Object.entries(ACCOUNT_RUTA),
  };
}

export function registration(
  invoice: InvoiceCashLinesSource,
  entityType: EntityType,
  numberOverride: string | null,
  options: { deferAccruals?: boolean } | null,
): unknown {
  return buildInvoiceRegistrationLines(
    invoice,
    entityType,
    numberOverride,
    options ?? undefined,
  );
}

export function creditNote(
  invoice: InvoiceCashLinesSource,
  entityType: EntityType,
  ref: string | null,
  options: { deductionBookedSek?: number | null } | null,
): unknown {
  return buildCreditNoteLines(
    invoice,
    entityType,
    ref ?? undefined,
    options ?? undefined,
  );
}

export function cash(
  invoice: InvoiceCashLinesSource,
  entityType: EntityType,
  customerName: string | null,
  account: string,
  knownBankSek: number | null,
  overpaymentAccount: string | null,
  options: { deferDeductionShare?: boolean; feeAccount?: string } | null,
): unknown {
  return buildInvoiceCashLines(
    invoice,
    entityType,
    customerName ?? undefined,
    account,
    knownBankSek ?? undefined,
    overpaymentAccount ?? undefined,
    options ?? undefined,
  );
}

export function cashPartial(
  invoice: InvoiceCashLinesSource,
  entityType: EntityType,
  installment: { priorPaid: number; amount: number },
  customerName: string | null,
  account: string,
): unknown {
  const built = buildInvoiceCashPartialLines(
    invoice,
    entityType,
    installment,
    customerName ?? undefined,
    account,
  );
  return built.ok
    ? { ...built, outputVat: installmentOutputVat(built.lines) }
    : built;
}

export function deductionShare(
  invoice: InvoiceCashLinesSource,
  entityType: EntityType,
  paidSek: number | null,
): unknown {
  return {
    recognition: buildDeductionRecognitionLines(
      invoice,
      entityType,
      paidSek ?? undefined,
    ),
    carry: buildDeductionCarryLines(invoice, entityType),
  };
}

export function payment(
  invoice: Invoice & { carried_sek?: number | null },
  customerName: string | null,
  account: string,
  exchangeRateDifference: number | null,
  paymentAmount: number | null,
): unknown {
  return buildInvoicePaymentLines(
    invoice,
    customerName ?? undefined,
    account,
    exchangeRateDifference ?? undefined,
    paymentAmount ?? undefined,
  );
}

export function clearing(
  tx: PaymentClearingTx,
  invoice: PaymentClearingInvoice,
  description: string,
  paidInInvoiceCurrency: number | null,
  account: string,
  overpaymentAccount: string | null,
  feeAccount: string | null,
): unknown {
  return buildInvoicePaymentClearingLines(
    tx,
    invoice,
    description,
    paidInInvoiceCurrency ?? undefined,
    account,
    overpaymentAccount ?? undefined,
    feeAccount ?? undefined,
  );
}

export function matchClearing(
  tx: PaymentClearingTx,
  invoice: InvoiceMatchClearingInvoice,
  paidInInvoiceCurrency: number | null,
  account: string,
  overpaymentAccount: string | null,
  feeAccount: string | null,
): unknown {
  return buildInvoiceMatchClearingLines(
    tx,
    invoice,
    paidInInvoiceCurrency ?? undefined,
    account,
    overpaymentAccount ?? undefined,
    feeAccount ?? undefined,
  );
}
