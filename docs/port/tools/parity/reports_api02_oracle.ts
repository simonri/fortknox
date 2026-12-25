/** Oracle for the declaration files and documents of reports.api.02 (record_reports_api02.py). */
import { buildESkdFile } from "@/lib/reports/vat-eskd-file";
import {
  buildFiledAmounts,
  buildManualFilingRows,
} from "@/lib/reports/vat-manual-filing";
import type { VatDeclarationRutor } from "@/types";

/** The filed amounts, the rows of the PDF and the eSKD file of one declaration. */
export function vatFiling(
  rutor: VatDeclarationRutor,
  options: { orgNumber: string; periodEnd: string },
) {
  let xml: string | { refused: string };
  try {
    xml = buildESkdFile(rutor, options);
  } catch (error) {
    xml = { refused: (error as Error).message };
  }
  return {
    filed: buildFiledAmounts(rutor),
    rows: buildManualFilingRows(rutor),
    xml,
  };
}
