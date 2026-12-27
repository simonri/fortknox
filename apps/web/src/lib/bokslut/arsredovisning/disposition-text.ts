/**
 * The sentence above the table under "Förslag till resultatdisposition" when
 * the board has written none of its own (Accounted's
 * src/lib/bokslut/arsredovisning/disposition-text.ts, the part the editor
 * uses; the report's own is api.annual_report.disposition_text). The editor
 * saves no text of its own while its text is this sentence, so the sentence
 * keeps following the amounts when the dividend changes.
 */
import {
  dividendDispositionSentence,
  isGeneratedDispositionText,
  NO_DIVIDEND_DISPOSITION_TEXT,
  statedDividend,
} from "@/lib/bolaget/meetings/disposition-sentence";
import { formatPdfKronor } from "./pdf-format";

export { isGeneratedDispositionText };

export interface DispositionTextAmounts {
  proposed_dividend: number;
  /** The sum at the meeting's disposal: fritt eget kapital. */
  total: number;
}

export function defaultDispositionText(
  amounts: DispositionTextAmounts,
): string {
  const dividend = statedDividend(amounts.proposed_dividend);
  if (!(dividend > 0)) return NO_DIVIDEND_DISPOSITION_TEXT;
  return dividendDispositionSentence(
    formatPdfKronor(dividend),
    formatPdfKronor(amounts.total - dividend),
  );
}
