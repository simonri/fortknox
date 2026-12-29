/**
 * Oracle for corporate.api.04 (part 1): the KU20 file, the låneförbud, the owner loans against the ledger and the owner tax
 * documents. Recorded by docs/port/tools/parity/record_corporate_api04_owner_tax.py.
 */

import { computeK10 } from "@/lib/bolaget/owner-tax/k10-math";
import { k10Parameters } from "@/lib/bolaget/owner-tax/k10-parameters";
import * as ku20 from "@/lib/bolaget/owner-tax/ku20-xml";
import {
  assessLoanBan,
  LOAN_CIRCLE_LABELS_SV,
  SMALL_HOLDING_PCT,
} from "@/lib/bolaget/owner-tax/loan-ban";
import { K10UnderlagPDF, SpecialListPDF } from "@/lib/bolaget/owner-tax/pdf";
import { reconcileLoanAccounts } from "@/lib/bolaget/owner-tax/reconcile";
import { pages } from "./react_pdf_texts";

export function file(input: any) {
  const issues = ku20.validateKu20File(input);
  return { issues, xml: issues.length > 0 ? null : ku20.buildKu20Xml(input) };
}

export function loan_ban(input: any) {
  return assessLoanBan(input);
}

export function reconcile(
  loans: any[],
  balances: Record<string, number | null>,
  day: string,
) {
  return reconcileLoanAccounts(loans, new Map(Object.entries(balances)), day);
}

export function k10_pdf(data: any, figures: any) {
  const result = computeK10({ ...figures, params: k10Parameters(2026)! });
  const owner = { ...data.owner, result };
  return {
    lines: result.lines,
    pages: pages(K10UnderlagPDF({ data: { ...data, owner } })),
  };
}

export function special_list_pdf(data: any) {
  return pages(SpecialListPDF({ data }));
}

export function vocabulary() {
  return {
    circle: LOAN_CIRCLE_LABELS_SV,
    small_holding: SMALL_HOLDING_PCT,
    blankett: ku20.KU20_BLANKETT_NUMBER,
    income_year: ku20.KU20_INCOME_YEAR,
  };
}
