// The resultaträkning's layout from Accounted's src/lib/reports/financial-statement-pdf.ts, for its page; the server's
// port, with the PDF models, is services/api/src/api/reports/financial_statement_pdf.py.

import { roundOre } from "@/lib/money";
import type { IncomeStatementReport, IncomeStatementSection } from "@/types";
import { type Class8Group, splitClass8 } from "./class-8-groups";

/** One class-8 block of the resultaträkning (class-8-groups.ts) with its sections and sum. */
export interface IncomeStatementClass8Block {
  group: Class8Group;
  sections: IncomeStatementSection[];
  total: number;
}

/**
 * The resultaträkning's layout below the rörelsekostnader, read by its page,
 * PDF and Excel: Rörelseresultat, class 8 in its uppställningsform blocks, and
 * Resultat efter finansiella poster after the blocks above that line (null
 * when class 8 has none: the line would repeat Rörelseresultat).
 */
export interface IncomeStatementLayout {
  operatingResult: number;
  class8: IncomeStatementClass8Block[];
  resultAfterFinancial: number | null;
}

export function incomeStatementLayout(
  report: IncomeStatementReport,
): IncomeStatementLayout {
  const operatingResult = roundOre(
    report.total_revenue - report.total_expenses,
  );
  // A section is one kontogrupp (or the generator's catch-all for the groups
  // it has no name for), so its first row places all of it.
  const class8 = splitClass8(
    report.financial_sections,
    (s) => s.rows[0]?.account_number ?? "",
  ).map(({ group, items }) => ({
    group,
    sections: items,
    total: roundOre(items.reduce((sum, s) => sum + s.subtotal, 0)),
  }));
  const above = class8.filter((block) => block.group.aboveResultAfterFinancial);
  return {
    operatingResult,
    class8,
    resultAfterFinancial:
      above.length > 0
        ? roundOre(
            above.reduce((sum, block) => sum + block.total, operatingResult),
          )
        : null,
  };
}
