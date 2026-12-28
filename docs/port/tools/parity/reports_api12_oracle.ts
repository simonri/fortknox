/** Oracle for the EU trade a declaration shows and the credit a kreditfaktura used (reports.api.12, record_reports_api12.py). */
import {
  creditNoteCreditUsed,
  outstandingWithCreditUsed,
} from "@/lib/reports/credit-note-settlement";
import {
  euTradeInRutor,
  formatEuTradeBoxes,
  hasEuTrade,
} from "@/lib/reports/eu-trade";

export function euTrade(rutor: Parameters<typeof euTradeInRutor>[0]) {
  const found = euTradeInRutor(rutor);
  return { found, has: hasEuTrade(rutor), text: formatEuTradeBoxes(found) };
}

/** The credit used by credit note, and what each row then has outstanding. */
export function creditUsed(
  rows: Parameters<typeof creditNoteCreditUsed>[0],
  asOfDate: string | undefined,
) {
  const used = creditNoteCreditUsed(rows, asOfDate);
  return {
    used: [...used],
    outstanding: rows.map((row) =>
      outstandingWithCreditUsed(Number(row.total), used.get(row.id)),
    ),
  };
}
