import { PortStub } from "@/lib/port-stub";
import type { BookingTemplateLibraryLine } from "@/types";

/**
 * Stub of Accounted's src/lib/bookkeeping/template-library.ts deriveTemplateLinesFromBooking (bookkeeping.api.08),
 * the "Spara som mall" derivation of BookDirectlyDialog (integrations_core.web.03).
 */

/** A single concrete booking row, as produced by the manual-booking forms
 *  (BookDirectlyDialog / JournalEntryForm). Amounts are strings straight from
 *  the inputs; either debit or credit is set, not both. */
export interface BookingRowInput {
  account_number: string;
  debit_amount: string;
  credit_amount: string;
}

export function deriveTemplateLinesFromBooking(
  _rows: BookingRowInput[],
  _accountNames: Record<string, string> = {},
): BookingTemplateLibraryLine[] {
  throw new PortStub(
    "src/lib/bookkeeping/template-library.ts:deriveTemplateLinesFromBooking",
  );
}
