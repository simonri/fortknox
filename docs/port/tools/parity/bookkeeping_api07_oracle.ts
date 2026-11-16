/**
 * Oracle for bookkeeping.api.07: the proposed-kontering lines (lib/bookkeeping/proposal-lines.ts: computeProposalLines,
 * proposalLinesToFormLines, staticTemplateToFormLines), the SLP pair (lib/bookkeeping/slp-lines.ts), the fiscal-period
 * suggestions (lib/bookkeeping/suggest-fiscal-period.ts), the supplier payment builders the bank match dispatches to
 * (lib/bookkeeping/supplier-payment-lines.ts buildSupplierPaymentClearingLines and
 * lib/bookkeeping/supplier-bank-match-entry.ts buildSupplierBankMatchLines), and reconciliation's RESIDUAL_KINDS
 * (lib/reconciliation/residual.ts, copied as an owner-value stub), entries in key order. Inputs are passed as they
 * are, with `null` option fields dropped (the TS's destructuring defaults apply to undefined only). A builder that
 * throws is recorded as the throw. Recorded by docs/port/tools/parity/record_bookkeeping_api07.py.
 */

import { getTemplateById } from "@/lib/bookkeeping/booking-templates";
import {
  computeProposalLines,
  type ProposalLine,
  type ProposalLinesInput,
  proposalLinesToFormLines,
  staticTemplateToFormLines,
} from "@/lib/bookkeeping/proposal-lines";
import { generateSlpLines } from "@/lib/bookkeeping/slp-lines";
import {
  computeSuggestedPeriod,
  resolveCurrentPeriodId,
  suggestSeedDate,
} from "@/lib/bookkeeping/suggest-fiscal-period";
import { buildSupplierBankMatchLines } from "@/lib/bookkeeping/supplier-bank-match-entry";
import { buildSupplierPaymentClearingLines } from "@/lib/bookkeeping/supplier-payment-lines";
import type { SupplierBankMatchBooking } from "@/lib/invoices/apply-supplier-payment";
import { RESIDUAL_KINDS } from "@/lib/reconciliation/residual";
import type { EntityType, FiscalPeriod, SupplierInvoice } from "@/types";

function dropNulls<T extends object>(input: T): T {
  return Object.fromEntries(
    Object.entries(input).filter(([, v]) => v !== null),
  ) as T;
}

export function proposalLines(input: ProposalLinesInput): unknown {
  return computeProposalLines(dropNulls(input));
}

export function formLines(
  input: ProposalLinesInput,
  opts: Parameters<typeof proposalLinesToFormLines>[1],
): unknown {
  const lines: ProposalLine[] = computeProposalLines(dropNulls(input));
  return proposalLinesToFormLines(lines, dropNulls(opts ?? {}));
}

export function staticTemplate(
  templateId: string,
  total: number,
  entityType: EntityType | null,
): unknown {
  return staticTemplateToFormLines(
    getTemplateById(templateId)!,
    total,
    entityType ?? undefined,
  );
}

export function slp(base: number): unknown {
  return generateSlpLines(base);
}

type Range = Pick<FiscalPeriod, "id" | "period_start" | "period_end">;

export function suggest(entryDate: string, periods: Range[]): unknown {
  return computeSuggestedPeriod(entryDate, periods);
}

export function seed(periods: Range[], today: string): unknown {
  return suggestSeedDate(periods, today);
}

export function current(periods: Range[], today: string): unknown {
  return resolveCurrentPeriodId(periods, today);
}

export function clearing(
  args: Parameters<typeof buildSupplierPaymentClearingLines>[0],
): unknown {
  return buildSupplierPaymentClearingLines(dropNulls(args));
}

export function bankMatch(
  invoice: SupplierInvoice,
  booking: SupplierBankMatchBooking,
  paymentAccount: string,
): unknown {
  return buildSupplierBankMatchLines(
    invoice,
    dropNulls(booking),
    paymentAccount,
  );
}

export function residualKinds(): unknown {
  return Object.entries(RESIDUAL_KINDS);
}
