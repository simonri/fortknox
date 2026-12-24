/**
 * The browser's half of Accounted's src/lib/transactions/skattekonto-tax-double.ts (banking.api.19): the candidate the
 * booking guard's skattekonto half answers with, as DuplicateBookingDialog and SkattekontoTaxDoubleDialog read it.
 * Copied as the TS spells it. The detector runs server side.
 */
import type { BookedDuplicateCandidate } from "@/lib/transactions/booking-duplicate-detection";

/** What the skattekonto half found (kr, ledger sign of the tax line). */
export interface SkattekontoTaxDoubleFacts {
  /** The tax account the booking would clear a second time. */
  tax_account: string;
  /** The skattekonto account the verifikat found moves (1630 or 2012). */
  skattekonto_account: string;
}

export type SkattekontoTaxDoubleCandidate = BookedDuplicateCandidate & {
  skattekonto: SkattekontoTaxDoubleFacts;
};
