import type { FormLine } from "@/components/bookkeeping/JournalEntryForm";
import type { BookingTemplate } from "@/lib/bookkeeping/booking-templates";
import { buildCurrencyMetadata } from "@/lib/bookkeeping/currency-utils";
import {
  costAccountReportsRcBasis,
  generateReverseChargePurchaseLines,
  isGeneratedVatAccount,
  isReverseChargeBasisLeg,
  type ReverseChargePurchase,
  reverseChargeKindForSupplierType,
} from "@/lib/bookkeeping/vat-entries";
import { templateAccountForForm } from "@/lib/company/entity-type";
import { roundOre } from "@/lib/money";
import type { EntityType, VatTreatment } from "@/types";

/**
 * Copy of Accounted's src/lib/bookkeeping/proposal-lines.ts, in part (bookkeeping.web.01; the server-side port is
 * services/api/src/api/bookkeeping/proposal_lines.py): staticTemplateToFormLines and what it runs, for
 * TemplateBookDialog's live kontering. staticTemplateToFormLines hands computeProposalLines the template's own
 * accounts, rate and treatment and nothing else, so computeRateLines always takes its static-template branch
 * (buildMappingResultFromTemplate); that branch is copied as computeStaticTemplateLines. The line-pattern, legacy
 * counterparty and category branches, and the underlag-moms override, serve the transactions review and stay the
 * API's until a browser caller needs them.
 */

/**
 * The engine's ore rounding, byte-identical to the Math.round(x*100)/100 the
 * booking paths above use. Deliberately NOT roundOre(): roundOre rounds
 * exact-half floats (8.62 * 0.25 = 2.155) up where this plain form rounds them
 * down, and a prefill that differs from the engine by 1 ore is a refuted bug,
 * not an improvement. Do not "fix" this to roundOre.
 */
function engineRound(n: number): number {
  return Math.round(n * 100) / 100;
}

export interface ProposalLine {
  side: "debet" | "kredit";
  account: string;
  amount: number;
  /**
   * True for the bank/settlement leg (the money side). The prefill stamps
   * currency metadata on this leg, and swaps in the transaction's resolved
   * cash account ONLY when the leg is the literal default '1930': the same
   * contract as the engine's applySettlementAccount (mapping-engine.ts),
   * which never rewrites a learned non-1930 money account.
   */
  settlement?: boolean;
}

/**
 * Resolve a static template's accounts for the company's entity type: the
 * same substitution buildMappingResultFromTemplate performs before booking.
 * Exposed so the proposal dialog resolves the accounts it shows and hands
 * over, instead of previewing EF accounts to an aktiebolag.
 */
export function resolveTemplateAccountsForEntity(
  template: {
    debit_account?: string;
    credit_account?: string;
    debit_account_ab?: string;
    credit_account_ab?: string;
  },
  entityType: EntityType | undefined,
): { debitAccount?: string; creditAccount?: string } {
  if (!entityType)
    return {
      debitAccount: template.debit_account,
      creditAccount: template.credit_account,
    };
  return {
    debitAccount: templateAccountForForm(
      entityType,
      template.debit_account,
      template.debit_account_ab,
    ),
    creditAccount: templateAccountForForm(
      entityType,
      template.credit_account,
      template.credit_account_ab,
    ),
  };
}

/**
 * The engine's complete reverse-charge set (generateReverseChargePurchaseLines)
 * as proposal lines, so the preview can never show the fiktiv pair without
 * the basis pair the booking carries. `mirror` flips every side, as the
 * engine does for a refund matched against an expense-learned pair.
 */
function reverseChargeProposalLines(
  purchase: ReverseChargePurchase,
  mirror = false,
): ProposalLine[] {
  return generateReverseChargePurchaseLines(purchase).map((line) => {
    const isDebit = line.debit_amount > 0;
    return {
      side: isDebit !== mirror ? "debet" : "kredit",
      account: line.account_number,
      amount: isDebit ? line.debit_amount : line.credit_amount,
    };
  });
}

/** computeRateLines' static-template branch (buildMappingResultFromTemplate), with the inputs it reads. */
function computeStaticTemplateLines(input: {
  amount: number;
  templateDebitAccount: string;
  templateCreditAccount: string;
  templateVatRate?: number;
  templateVatTreatment?: VatTreatment | null;
  templateSupplierType?: "eu_business" | "non_eu_business" | "swedish_business";
}): ProposalLine[] {
  const {
    amount,
    templateDebitAccount,
    templateCreditAccount,
    templateVatRate,
    templateVatTreatment,
    templateSupplierType,
  } = input;

  const result: ProposalLine[] = [];
  const absAmount = Math.abs(amount);
  const isIncome = amount > 0;

  // ---- Static template (buildMappingResultFromTemplate) ----
  const vatRate = templateVatRate ?? 0;
  // Single-rounded VAT, net by subtraction: the engine computes the VAT leg
  // once (generateInputVatLine / the output-VAT branch) and derives the net
  // as gross minus that VAT (transaction-entries.ts). Independently rounding
  // net and VAT (the old extractNet/extractVat pair) goes off by 1 ore at
  // 12% whenever gross = 14 mod 28 ore.
  const vatAmt =
    vatRate > 0 ? engineRound((absAmount * vatRate) / (1 + vatRate)) : 0;
  const netAmt = vatAmt > 0 ? engineRound(absAmount - vatAmt) : absAmount;
  const isReverseCharge =
    templateVatTreatment === "reverse_charge" && !isIncome;

  if (isIncome) {
    // Income: debit bank gross, credit revenue net, credit output VAT
    result.push({
      side: "debet",
      account: templateDebitAccount,
      amount: absAmount,
      settlement: true,
    });
    result.push({
      side: "kredit",
      account: templateCreditAccount,
      amount: netAmt,
    });
    if (vatAmt > 0) {
      // Map rate -> output VAT account (BAS 2611/2621/2631)
      const outputVatAccount =
        vatRate === 0.06 ? "2631" : vatRate === 0.12 ? "2621" : "2611";
      result.push({
        side: "kredit",
        account: outputVatAccount,
        amount: vatAmt,
      });
    }
  } else if (isReverseCharge) {
    // Expense with reverse charge: full reverse-charge verifikation
    // (must match engine output in buildMappingResultFromTemplate).
    // Expense gross + bank
    result.push({
      side: "debet",
      account: templateDebitAccount,
      amount: absAmount,
    });
    result.push({
      side: "kredit",
      account: templateCreditAccount,
      amount: absAmount,
      settlement: true,
    });

    // Fiktiv moms pair 2645 (or 2647 domestic) / 2614, and the basbelopp
    // pair 44xx|45xx / 4598 for rutor 20-24 unless the debit account is
    // already a basis account.
    result.push(
      ...reverseChargeProposalLines({
        base: absAmount,
        rate: 0.25,
        kind: reverseChargeKindForSupplierType(
          templateSupplierType ?? "eu_business",
        ),
        basisBase: costAccountReportsRcBasis(templateDebitAccount)
          ? 0
          : absAmount,
      }),
    );
  } else {
    // Expense: debit expense net + input VAT, credit bank gross
    result.push({
      side: "debet",
      account: templateDebitAccount,
      amount: netAmt,
    });
    if (vatAmt > 0) {
      result.push({ side: "debet", account: "2641", amount: vatAmt });
    }
    result.push({
      side: "kredit",
      account: templateCreditAccount,
      amount: absAmount,
      settlement: true,
    });
  }
  return result;
}

/**
 * Convert computed proposal lines into JournalEntryForm prefill lines: the
 * same hand-off shape buildInitialLinesFromTemplate produces for library
 * templates. Amounts arrive already ore-rounded from computeProposalLines;
 * toFixed(2) here only formats the input-field string (same pattern as
 * applyTemplate / buildInitialLines), it is not money math.
 */
export function proposalLinesToFormLines(
  lines: ProposalLine[],
  opts: {
    /**
     * Resolved cash account: replaces the settlement leg's account ONLY when
     * that leg is the literal default '1930', mirroring the engine's
     * applySettlementAccount. A learned non-1930 money leg (1510, 2440,
     * 2890, another 19xx) is authoritative and is never rewritten.
     */
    settlementAccount?: string;
    currency?: string | null;
    /** Foreign-currency amount of the transaction (absolute). */
    foreignAmount?: number | null;
    exchangeRate?: number | null;
    /**
     * Radtext for the business lines: what the money was for, in the words
     * the review used. The money leg keeps the bank text and the moms legs
     * are named by their accounts, so neither needs it.
     */
    businessLineDescription?: string;
  } = {},
): FormLine[] {
  const currencyMeta = buildCurrencyMetadata(
    opts.currency,
    opts.foreignAmount,
    opts.exchangeRate,
  );

  return lines.map((line) => {
    const amount = roundOre(line.amount);
    const amountStr = amount.toFixed(2);
    const isSettlement = line.settlement === true;
    const swapAccount =
      isSettlement && line.account === "1930" && !!opts.settlementAccount;
    // The line that says what the money was for: not the money leg, not a
    // moms or reverse-charge basis leg.
    const isBusinessLine =
      !isSettlement &&
      !isGeneratedVatAccount(line.account) &&
      !isReverseChargeBasisLeg(line.account);
    return {
      account_number:
        swapAccount && opts.settlementAccount
          ? opts.settlementAccount
          : line.account,
      debit_amount: line.side === "debet" ? amountStr : "",
      credit_amount: line.side === "kredit" ? amountStr : "",
      line_description: isBusinessLine
        ? (opts.businessLineDescription ?? "")
        : "",
      // Currency metadata belongs on the money leg only, mirroring
      // buildTransactionEntryLines' settlement handling.
      ...(isSettlement ? currencyMeta : {}),
    };
  });
}

/**
 * The verifikat a static catalog template books for a total (incl. VAT), as
 * form lines: the same computation the transactions review shows, so Ny
 * verifikation and Bokför från mall apply a template exactly the way a bank
 * row would be booked with it. Expense templates are booked as a payment
 * out (negative amount); income templates as money in; a transfer books the
 * template's own debit and credit legs as written.
 */
export function staticTemplateToFormLines(
  template: BookingTemplate,
  totalAmount: number,
  entityType?: EntityType,
): FormLine[] {
  const accounts = resolveTemplateAccountsForEntity(template, entityType);
  const abs = Math.abs(totalAmount);
  if (!(abs > 0) || !accounts.debitAccount || !accounts.creditAccount)
    return [];
  if (template.direction === "transfer") {
    const amount = roundOre(abs).toFixed(2);
    return [
      {
        account_number: accounts.debitAccount,
        debit_amount: amount,
        credit_amount: "",
        line_description: "",
      },
      {
        account_number: accounts.creditAccount,
        debit_amount: "",
        credit_amount: amount,
        line_description: "",
      },
    ];
  }
  const lines = computeStaticTemplateLines({
    amount: template.direction === "income" ? abs : -abs,
    templateDebitAccount: accounts.debitAccount,
    templateCreditAccount: accounts.creditAccount,
    templateVatRate: template.vat_rate,
    templateVatTreatment: template.vat_treatment,
    templateSupplierType: template.reverse_charge_supplier_type,
  });
  return proposalLinesToFormLines(lines);
}
