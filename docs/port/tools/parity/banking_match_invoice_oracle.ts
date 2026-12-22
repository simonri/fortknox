/**
 * Oracle for banking.api.02: the money math of GET /api/transactions/[id]/match-invoice/preview and of
 * POST /api/transactions/[id]/match-invoice past their reads. The routes keep this math inline (no export), so the
 * statements below are the route bodies' own, copied verbatim from
 * src/app/api/transactions/[id]/match-invoice/preview/route.ts (from the MATCH_INVOICE_TX_FX_RATE_MISSING guard to the
 * NextResponse.json) and src/app/api/transactions/[id]/match-invoice/route.ts (the custom-lines balance check and the
 * FX conversion; that route's at b0b481b9d until banking.delta.02 brings it to the pin), with the helpers they call imported from Accounted. The DB reads become arguments, the
 * fetchExchangeRate, planSaleBeforeSettlement and carriedSekOf answers included, and errorResponseFromCode becomes {error: {code, details}}. A response is
 * returned as its wire JSON (JSON.parse(JSON.stringify(body))), so -0 and undefined read as the client reads them.
 * Recorded by docs/port/tools/parity/record_banking_match_invoice.py.
 */

import { cashPartialBlockReason } from "@/lib/bookkeeping/booking-mode";
import { resolveSekAmount } from "@/lib/bookkeeping/currency-utils";
import { coerceDimensionsBag } from "@/lib/bookkeeping/dimension-resolver";
import { buildInvoiceCashLines } from "@/lib/bookkeeping/invoice-entries";
import { invoiceCashBankSek } from "@/lib/bookkeeping/invoice-lines";
import { buildInvoiceMatchClearingLines } from "@/lib/bookkeeping/invoice-payment-lines";
import { OVERPAYMENT_ACCOUNTS, overpaymentAllowed } from "@/lib/bookkeeping/overpayment";
import { PAYMENT_FEE_ACCOUNT, paymentFeeAllowed, paymentFeeShortfall } from "@/lib/bookkeeping/payment-fee";
import { fxPaidInInvoiceCurrency, planMatchPayment } from "@/lib/invoices/match-payment-plan";
import { roundOre } from "@/lib/money";
import type { AccountingMethod, CreateJournalEntryLineInput, EntityType, Invoice } from "@/types";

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
  return roundOre(
    resolveSekAmount(
      Math.abs(transaction.amount),
      transaction.amount_sek != null ? Math.abs(transaction.amount_sek) : null,
      transaction.currency,
      transaction.exchange_rate,
    ),
  );
}

type SalePlan = { required: false } | { required: true; entry: unknown; receivableSek: number };

/**
 * The preview route past its reads; `rateInfo` is fetchExchangeRate's answer (null when it found nothing), `salePlan`
 * planSaleBeforeSettlement's, `carriedSek` carriedSekOf's.
 */
export function preview(
  transaction: Tx,
  invoice: any,
  accountingMethod: AccountingMethod,
  entityType: EntityType,
  paymentAccount: string,
  rateInfo: { rate: number; date: string } | null,
  overpayment_account: "2420" | "3740" | undefined,
  fee_account: "6570" | undefined,
  salePlan: SalePlan,
  carriedSek: number | null,
): unknown {
  overpayment_account = overpayment_account ?? undefined;
  fee_account = fee_account ?? undefined;
  const refusal = (code: string, opts: { details: unknown }) => wire({ error: { code, details: opts.details } });
    type FxConversion =
      | {
          required: true
          tx_currency: string
          invoice_currency: string
          rate: number
          rate_date: string
          paid_in_invoice_currency: number
        }
      | { required: true; error: 'rate_unavailable'; tx_currency: string; invoice_currency: string }
      | { required: false }

    // Mirrors the POST handler's guard. transactions.amount is denominated in
    // transactions.currency; the SEK value lives in amount_sek (pre-computed at
    // ingest) or is derivable from exchange_rate. A foreign row carrying
    // neither (the shape a row gets when the Riksbanken lookup failed at
    // ingest, see lib/transactions/ingest.ts) has no establishable SEK value,
    // and the raw foreign number must never stand in for one: the dialog would
    // preview a 500 USD receipt as a 500 SEK verifikat. Refuse here too so the
    // preview never shows lines the POST would reject.
    const txIsForeign = !!transaction.currency && transaction.currency !== 'SEK'
    if (
      txIsForeign &&
      transaction.amount_sek == null &&
      !(transaction.exchange_rate != null && transaction.exchange_rate > 0)
    ) {
      return refusal('MATCH_INVOICE_TX_FX_RATE_MISSING', {
        details: {
          transactionCurrency: transaction.currency,
          transactionDate: transaction.date,
        },
      })
    }
    // Actual SEK that hit the bank, resolved through the same helper
    // buildInvoicePaymentClearingLines uses for the bank leg. SEK rows return
    // Math.abs(amount) unchanged.
    const txAbsSek = roundOre(
      resolveSekAmount(
        Math.abs(transaction.amount),
        transaction.amount_sek != null ? Math.abs(transaction.amount_sek) : null,
        transaction.currency,
        transaction.exchange_rate,
      ),
    )

    let fxConversion: FxConversion = { required: false }
    if (transaction.currency !== invoice.currency) {
      if (rateInfo && rateInfo.rate > 0) {
        // bankSek / rate = how many units of invoice.currency this payment
        // satisfies, or the whole remaining inside FX_FULL_SETTLEMENT_BAND:
        // the same conversion the commit route makes.
        const paidInInvoiceCurrency = fxPaidInInvoiceCurrency(txAbsSek, rateInfo.rate, invoice)
        fxConversion = {
          required: true,
          tx_currency: transaction.currency,
          invoice_currency: invoice.currency,
          rate: rateInfo.rate,
          rate_date: rateInfo.date,
          paid_in_invoice_currency: paidInInvoiceCurrency,
        }
      } else {
        fxConversion = {
          required: true,
          error: 'rate_unavailable',
          tx_currency: transaction.currency,
          invoice_currency: invoice.currency,
        }
      }
    }

    // paidAmount is denominated in INVOICE currency so the remaining /
    // fully-paid comparison is like-with-like. Same-currency → tx.amount.
    // Cross-currency with a resolved rate → the spot-rate conversion (mirrors
    // the POST handler's paidAmountInInvoiceCurrency).
    const paidAmount =
      fxConversion.required && !('error' in fxConversion)
        ? fxConversion.paid_in_invoice_currency
        : transaction.amount
    // A rate-unavailable cross-currency payment can't be resolved to invoice
    // currency yet, so never report fully-paid (or preview the cash shape) on
    // a guess: the dialog blocks confirm until a manual rate is entered and
    // the POST recomputes the real figure.
    const fxRateUnavailable = fxConversion.required && 'error' in fxConversion
    // The POST's own payment step on the same inputs: the overshoot guard,
    // the öresavrundning band (a sub-krona remainder settles in full on 3740)
    // and a named overpayment account. A private copy of that math here once
    // counted any overpayment as fully paid and previewed a booking the POST
    // refused (crm#1045).
    const pureSek = transaction.currency === 'SEK' && invoice.currency === 'SEK'
    const payment = fxRateUnavailable
      ? null
      : planMatchPayment(invoice, paidAmount, {
          pureSek,
          overpaymentAccount: overpayment_account,
          feeAccount: fee_account,
        })
    // The excess of a SEK customer who paid a krona or more too much and has
    // not named its account yet: nothing is bookable until they do.
    let unplacedExcess: number | null = null
    if (payment && !payment.ok) {
      if (payment.code !== 'MATCH_AMOUNT_EXCEEDS_REMAINING' || !payment.absorbsOre) {
        return refusal(payment.code, { details: payment.details })
      }
      unplacedExcess = payment.details.excess
    }
    // Any account the user may name settles the invoice in full.
    const isFullyPaid = unplacedExcess !== null || (payment?.ok === true && payment.plan.isFullyPaid)
    const overpayment =
      unplacedExcess !== null
        ? { excess: unplacedExcess, account: null }
        : payment?.ok && payment.overpayment
          ? { excess: payment.overpayment.amount, account: payment.overpayment.account }
          : null

    // A SEK payment short of the remaining amount by what could be the
    // payment provider's fee, before the user named it one (crm#1364): the
    // dialog offers the fee account.
    let unplacedFee: number | null = null
    if (payment?.ok && !payment.plan.isFullyPaid && pureSek && !fee_account) {
      const remaining = roundOre(invoice.remaining_amount ?? invoice.total - (invoice.paid_amount || 0))
      const shortfall = paymentFeeShortfall(remaining, paidAmount)
      if (shortfall > 0 && paymentFeeAllowed(PAYMENT_FEE_ACCOUNT, shortfall, remaining)) unplacedFee = shortfall
    }

    const invoiceAlreadyBooked = !!(invoice as { journal_entry_id?: string | null }).journal_entry_id

    // The POST handler rejects cash-method partials and part-paid completions
    // for never-booked invoices, so refuse to preview lines it will never
    // book. Skipped while the FX rate is unresolved: the dialog must still
    // render to collect a manual rate, and the POST recomputes the real check.
    // A partial short by what could be the provider's fee is not refused: the
    // fee account settles it in full, so the dialog asks for it first.
    const blockWhen = (paysRemainingInFull: boolean) =>
      cashPartialBlockReason({
        invoiceAlreadyBooked,
        accountingMethod,
        priorPaidAmount: (invoice as { paid_amount?: number | null }).paid_amount,
        paysRemainingInFull,
      })
    // The payment could not be booked as the partial it is without the fee.
    const partialRefused = !fxRateUnavailable && blockWhen(false) !== null && blockWhen(true) === null
    let feeRequired = false
    if (!fxRateUnavailable) {
      const cashBlock = blockWhen(isFullyPaid)
      if (cashBlock && unplacedFee !== null && partialRefused) {
        feeRequired = true
      } else if (cashBlock) {
        return refusal('INVOICE_PAID_CASH_PARTIAL_UNSUPPORTED', {
          details: { reason: cashBlock },
        })
      }
    }
    const useCashEntry = !invoiceAlreadyBooked && accountingMethod === 'cash' && (isFullyPaid || feeRequired)
    const feeAccount = payment?.ok ? payment.fee?.account : undefined
    const paymentFee =
      payment?.ok && payment.fee
        ? { fee: payment.fee.amount, account: payment.fee.account, required: partialRefused }
        : unplacedFee !== null
          ? { fee: unplacedFee, account: null, required: feeRequired }
          : null

    // The POST books a deferring company's unbooked invoice first, through
    // the Bokför step: its dry run is every check that booking runs, and the
    // verifikat the dialog shows above the payment.
    // The rows come from the builders the POST books with, fed the POST's
    // arguments, so what the dialog shows (and what an edited row starts
    // from) is what gets booked: texts, amounts and the invoice's dimensions.
    // A foreign invoice with no booking rate makes either builder refuse
    // (MATCH_INVOICE_BOOKING_RATE_MISSING / INVOICE_FX_RATE_MISSING), exactly
    // where the POST refuses.
    const inv = invoice as Invoice & { customer?: { name?: string | null } | null }
    let entryType: 'clearing' | 'cash' = 'clearing'
    let booked: CreateJournalEntryLineInput[]

    if (useCashEntry) entryType = 'cash'
    if (unplacedExcess !== null || feeRequired) {
      booked = []
    } else if (useCashEntry) {
      booked = buildInvoiceCashLines(
        inv, entityType, inv.customer?.name ?? undefined, paymentAccount,
        invoiceCashBankSek(transaction),
        overpayment?.account ?? undefined,
        { deferDeductionShare: accountingMethod === 'cash', feeAccount },
      ).lines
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
          carried_sek: salePlan.required
            ? salePlan.receivableSek
            : carriedSek,
          invoice_number: inv.invoice_number,
          customer: inv.customer,
          default_dimensions: inv.default_dimensions,
        },
        fxConversion.required && !('error' in fxConversion)
          ? fxConversion.paid_in_invoice_currency
          : undefined,
        paymentAccount,
        overpayment?.account ?? undefined,
        feeAccount,
      ).lines
    }

    const lines: PreviewLine[] = booked.map((line) => ({
      account_number: line.account_number,
      debit_amount: line.debit_amount,
      credit_amount: line.credit_amount,
      description: line.line_description ?? '',
      // A row the user edits keeps the bag it came with.
      ...(line.dimensions && Object.keys(line.dimensions).length > 0
        ? { dimensions: line.dimensions }
        : {}),
    }))

    return wire({ body: {
      entry_type: entryType,
      lines,
      invoice_already_booked: invoiceAlreadyBooked,
      accounting_method: accountingMethod,
      is_fully_paid: isFullyPaid,
      fx_conversion: fxConversion,
      // The settled invoice's bag, for a row the user adds while editing.
      document_dimensions: coerceDimensionsBag(inv.default_dimensions),
      // The sale verifikat the POST books first (defer_invoice_booking).
      books_sale_first: salePlan.required,
      sale_entry: salePlan.required ? salePlan.entry : null,
      // A SEK excess of a krona or more: the accounts that may take it and
      // the one the user named (null until then, with no rows above).
      overpayment: overpayment && {
        excess: overpayment.excess,
        accounts: OVERPAYMENT_ACCOUNTS.filter((account) => overpaymentAllowed(account, overpayment.excess)),
        account: overpayment.account,
      },
      // A SEK payment short by what could be the payment provider's fee: the
      // fee and the account named (null until then); `required` when the
      // match cannot be booked as a partial payment instead (kontantmetoden,
      // never booked): with no account named there are no rows above.
      payment_fee: paymentFee,
    } })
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
