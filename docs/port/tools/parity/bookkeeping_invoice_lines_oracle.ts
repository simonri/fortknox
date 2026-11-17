/**
 * Oracle for bookkeeping.api.06: the customer-invoice verifikat line builders (lib/bookkeeping/invoice-lines.ts), the
 * bank-matched payment clearing lines (lib/bookkeeping/invoice-payment-lines.ts), the ledger-line amount helpers
 * (lib/bookkeeping/ledger-line-amount.ts), and the owner values the chunk copied as stubs (RULINGS 2026-11-15 ruling 1):
 * invoicing's DEDUCTION_TYPE_LABELS (lib/invoices/rot-rut-rules.ts) and reports' ACCOUNT_RUTA
 * (lib/reports/vat-declaration.ts), entries in key order. A builder that throws is recorded as the throw.
 * Recorded by docs/port/tools/parity/record_bookkeeping_invoice_lines.py.
 */

import {
  buildCreditNoteLines,
  buildInvoiceCashLines,
  buildInvoiceRegistrationLines,
  type InvoiceCashLinesSource,
} from "@/lib/bookkeeping/invoice-lines";
import {
  buildInvoiceMatchClearingLines,
  buildInvoicePaymentClearingLines,
  type InvoiceMatchClearingInvoice,
  type PaymentClearingInvoice,
  type PaymentClearingTx,
} from "@/lib/bookkeeping/invoice-payment-lines";
import { DEDUCTION_TYPE_LABELS } from "@/lib/invoices/rot-rut-rules";
import { ACCOUNT_RUTA } from "@/lib/reports/vat-declaration";
import type { EntityType } from "@/types";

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
): unknown {
  return buildInvoiceRegistrationLines(invoice, entityType, numberOverride);
}

export function creditNote(
  invoice: InvoiceCashLinesSource,
  entityType: EntityType,
  ref: string | null,
): unknown {
  return buildCreditNoteLines(invoice, entityType, ref ?? undefined);
}

export function cash(
  invoice: InvoiceCashLinesSource,
  entityType: EntityType,
  customerName: string | null,
  account: string,
  knownBankSek: number | null,
): unknown {
  return buildInvoiceCashLines(
    invoice,
    entityType,
    customerName ?? undefined,
    account,
    knownBankSek ?? undefined,
  );
}

export function clearing(
  tx: PaymentClearingTx,
  invoice: PaymentClearingInvoice,
  description: string,
  paidInInvoiceCurrency: number | null,
  account: string,
): unknown {
  return buildInvoicePaymentClearingLines(
    tx,
    invoice,
    description,
    paidInInvoiceCurrency ?? undefined,
    account,
  );
}

export function matchClearing(
  tx: PaymentClearingTx,
  invoice: InvoiceMatchClearingInvoice,
  paidInInvoiceCurrency: number | null,
  account: string,
): unknown {
  return buildInvoiceMatchClearingLines(
    tx,
    invoice,
    paidInInvoiceCurrency ?? undefined,
    account,
  );
}
