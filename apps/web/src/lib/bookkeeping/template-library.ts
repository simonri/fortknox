import { PortStub } from "@/lib/port-stub";
import type {
  BookingTemplateLibrary,
  BookingTemplateLibraryLine,
} from "@/types";

/**
 * Stub of Accounted's src/lib/bookkeeping/template-library.ts (bookkeeping.api.08) convertLibraryToBookingTemplate
 * and applyTemplate, which the settings booking templates panel and its TemplateForm (tenancy.web.01) call (whether a
 * template converts to a static booking template; the form's 1 000 kr split preview); bookkeeping replaces them with
 * the port. Row: docs/port/manifest/stubs/tenancy.csv.
 */

/** components/bookkeeping/JournalEntryForm.tsx FormLine, the shape applyTemplate returns. */
export interface FormLine {
  account_number: string;
  debit_amount: string;
  credit_amount: string;
  line_description: string;
  currency?: string;
  amount_in_currency?: number;
  exchange_rate?: number;
  tax_code?: string | null;
  dimensions?: Record<string, string>;
}

export function applyTemplate(
  _lines: BookingTemplateLibraryLine[],
  _totalAmount: number,
): FormLine[] {
  throw new PortStub("src/lib/bookkeeping/template-library.ts:applyTemplate");
}

/** booking-templates.ts BookingTemplate, as the callers read it (only its presence) until the owner lands. */
export type BookingTemplate = { id: string } & Record<string, unknown>;

export function convertLibraryToBookingTemplate(
  _lib: BookingTemplateLibrary,
): BookingTemplate | null {
  throw new PortStub(
    "src/lib/bookkeeping/template-library.ts:convertLibraryToBookingTemplate",
  );
}

/** A single concrete booking row, as produced by the manual-booking forms
 *  (BookDirectlyDialog / JournalEntryForm). Amounts are strings straight from
 *  the inputs; either debit or credit is set, not both. */
export interface BookingRowInput {
  account_number: string;
  debit_amount: string;
  credit_amount: string;
}

/** Stub of deriveTemplateLinesFromBooking, the "Spara som mall" derivation of BookDirectlyDialog
 *  (integrations_core.web.03). */
export function deriveTemplateLinesFromBooking(
  _rows: BookingRowInput[],
  _accountNames: Record<string, string> = {},
): BookingTemplateLibraryLine[] {
  throw new PortStub(
    "src/lib/bookkeeping/template-library.ts:deriveTemplateLinesFromBooking",
  );
}
