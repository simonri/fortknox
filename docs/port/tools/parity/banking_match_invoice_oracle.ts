/**
 * Oracle for banking.api.02: the money math of GET /api/transactions/[id]/match-invoice/preview and of
 * POST /api/transactions/[id]/match-invoice past their reads. The routes keep this math inline (no export), so the
 * statements below are the route bodies' own, copied verbatim from
 * src/app/api/transactions/[id]/match-invoice/preview/route.ts (from the MATCH_INVOICE_TX_FX_RATE_MISSING guard to the
 * NextResponse.json) and src/app/api/transactions/[id]/match-invoice/route.ts (the custom-lines balance check and the
 * FX conversion), with the helpers they call imported from Accounted. The DB reads become arguments, the
 * fetchExchangeRate answer included, and errorResponseFromCode becomes {error: {code, details}}. A response is
 * returned as its wire JSON (JSON.parse(JSON.stringify(body))), so -0 and undefined read as the client reads them.
 * Recorded by docs/port/tools/parity/record_banking_match_invoice.py.
 */

import { cashPartialBlockReason } from "@/lib/bookkeeping/booking-mode";
import { resolveSekAmount } from "@/lib/bookkeeping/currency-utils";
import { coerceDimensionsBag } from "@/lib/bookkeeping/dimension-resolver";
import { buildInvoiceCashLines } from "@/lib/bookkeeping/invoice-entries";
import { invoiceCashBankSek } from "@/lib/bookkeeping/invoice-lines";
import { buildInvoiceMatchClearingLines } from "@/lib/bookkeeping/invoice-payment-lines";
import { ORE_ROUNDING_SETTLEMENT_MAX } from "@/lib/money";
import type { CreateJournalEntryLineInput, EntityType, Invoice } from "@/types";

type PreviewLine = {
  account_number: string;
  debit_amount: number;
  credit_amount: number;
  description: string;
  dimensions?: Record<string, string>;
};

type Tx = {
  date: string;
  amount: number;
  amount_sek: number | null;
  currency: string;
  exchange_rate: number | null;
  cash_account_id?: string | null;
};

const wire = (body: unknown): unknown => JSON.parse(JSON.stringify(body));

function txAbsSekOf(transaction: Tx): number {
  return (
    Math.round(
      resolveSekAmount(
        Math.abs(transaction.amount),
        transaction.amount_sek != null
          ? Math.abs(transaction.amount_sek)
          : null,
        transaction.currency,
        transaction.exchange_rate,
      ) * 100,
    ) / 100
  );
}

/** The preview route past its reads; `rateInfo` is fetchExchangeRate's answer (null when it found nothing). */
export function preview(
  transaction: Tx,
  invoice: any,
  accountingMethod: string,
  entityType: EntityType,
  paymentAccount: string,
  rateInfo: { rate: number; date: string } | null,
): unknown {
  type FxConversion =
    | {
        required: true;
        tx_currency: string;
        invoice_currency: string;
        rate: number;
        rate_date: string;
        paid_in_invoice_currency: number;
      }
    | {
        required: true;
        error: "rate_unavailable";
        tx_currency: string;
        invoice_currency: string;
      }
    | { required: false };

  const txIsForeign = !!transaction.currency && transaction.currency !== "SEK";
  if (
    txIsForeign &&
    transaction.amount_sek == null &&
    !(transaction.exchange_rate != null && transaction.exchange_rate > 0)
  ) {
    return wire({
      error: {
        code: "MATCH_INVOICE_TX_FX_RATE_MISSING",
        details: {
          transactionCurrency: transaction.currency,
          transactionDate: transaction.date,
        },
      },
    });
  }
  const txAbsSek = txAbsSekOf(transaction);

  let fxConversion: FxConversion = { required: false };
  if (transaction.currency !== invoice.currency) {
    if (rateInfo && rateInfo.rate > 0) {
      const paidInInvoiceCurrency =
        Math.round((txAbsSek / rateInfo.rate) * 10000) / 10000;
      fxConversion = {
        required: true,
        tx_currency: transaction.currency,
        invoice_currency: invoice.currency,
        rate: rateInfo.rate,
        rate_date: rateInfo.date,
        paid_in_invoice_currency: paidInInvoiceCurrency,
      };
    } else {
      fxConversion = {
        required: true,
        error: "rate_unavailable",
        tx_currency: transaction.currency,
        invoice_currency: invoice.currency,
      };
    }
  }

  const paidAmount =
    fxConversion.required && !("error" in fxConversion)
      ? fxConversion.paid_in_invoice_currency
      : transaction.amount;
  const currentRemaining =
    invoice.remaining_amount ?? invoice.total - (invoice.paid_amount || 0);
  const newRemaining = Math.max(
    0,
    Math.round((currentRemaining - paidAmount) * 100) / 100,
  );
  const fxRateUnavailable = fxConversion.required && "error" in fxConversion;
  const pureSek = transaction.currency === "SEK" && invoice.currency === "SEK";
  const isFullyPaid =
    !fxRateUnavailable &&
    (newRemaining <= 0 ||
      (pureSek && newRemaining < ORE_ROUNDING_SETTLEMENT_MAX));

  const invoiceAlreadyBooked = !!(
    invoice as { journal_entry_id?: string | null }
  ).journal_entry_id;
  const useCashEntry =
    !invoiceAlreadyBooked && accountingMethod === "cash" && isFullyPaid;

  if (!fxRateUnavailable) {
    const cashBlock = cashPartialBlockReason({
      invoiceAlreadyBooked,
      accountingMethod,
      priorPaidAmount: (invoice as { paid_amount?: number | null }).paid_amount,
      paysRemainingInFull: isFullyPaid,
    });
    if (cashBlock) {
      return wire({
        error: {
          code: "INVOICE_PAID_CASH_PARTIAL_UNSUPPORTED",
          details: { reason: cashBlock },
        },
      });
    }
  }

  const inv = invoice as Invoice & {
    customer?: { name?: string | null } | null;
  };
  let entryType: "clearing" | "cash" = "clearing";
  let booked: CreateJournalEntryLineInput[];

  if (useCashEntry) {
    entryType = "cash";
    booked = buildInvoiceCashLines(
      inv,
      entityType,
      inv.customer?.name ?? undefined,
      paymentAccount,
      invoiceCashBankSek(transaction),
    ).lines;
  } else {
    booked = buildInvoiceMatchClearingLines(
      {
        amount: transaction.amount,
        amount_sek: transaction.amount_sek ?? null,
        currency: transaction.currency,
        exchange_rate: transaction.exchange_rate ?? null,
      },
      {
        currency: inv.currency,
        exchange_rate: inv.exchange_rate ?? null,
        remaining_amount: inv.remaining_amount ?? null,
        total: inv.total,
        paid_amount: inv.paid_amount ?? null,
        invoice_number: inv.invoice_number,
        customer: inv.customer,
        default_dimensions: inv.default_dimensions,
      },
      fxConversion.required && !("error" in fxConversion)
        ? fxConversion.paid_in_invoice_currency
        : undefined,
      paymentAccount,
    ).lines;
  }

  const lines: PreviewLine[] = booked.map((line) => ({
    account_number: line.account_number,
    debit_amount: line.debit_amount,
    credit_amount: line.credit_amount,
    description: line.line_description ?? "",
    ...(line.dimensions && Object.keys(line.dimensions).length > 0
      ? { dimensions: line.dimensions }
      : {}),
  }));

  return wire({
    body: {
      entry_type: entryType,
      lines,
      invoice_already_booked: invoiceAlreadyBooked,
      accounting_method: accountingMethod,
      is_fully_paid: isFullyPaid,
      fx_conversion: fxConversion,
      document_dimensions: coerceDimensionsBag(inv.default_dimensions),
    },
  });
}

/** POST: the actual SEK that hit the bank and its conversion into the invoice's currency at `rate`. */
export function postFx(transaction: Tx, rate: number): unknown {
  const txAbsSek = txAbsSekOf(transaction);
  return wire({
    txAbsSek,
    paidInInvoiceCurrency: Math.round((txAbsSek / rate) * 10000) / 10000,
  });
}

/** POST: the user-edited rows' balance check; the refusal's details, or null when the rows book. */
export function customLinesCheck(
  customLines: Array<{ debit_amount: number; credit_amount: number }>,
): unknown {
  const totalDebit = customLines.reduce((s, l) => s + l.debit_amount, 0);
  const totalCredit = customLines.reduce((s, l) => s + l.credit_amount, 0);
  if (Math.round((totalDebit - totalCredit) * 100) !== 0 || totalDebit <= 0) {
    return wire({ totalDebit, totalCredit });
  }
  return null;
}
