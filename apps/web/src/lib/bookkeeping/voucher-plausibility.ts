/**
 * Stub of Accounted's src/lib/bookkeeping/voucher-plausibility.ts (bookkeeping.api.16): the warning codes and the
 * VoucherWarning shape the booking routes answer with (VOUCHER_NEEDS_CONFIRMATION, a bulk send's skipped rows),
 * copied as types for the dialogs that show them. checkVoucherPlausibility and the rules stay with bookkeeping,
 * which replaces this file with the port.
 */

/**
 * Every warning a typed verifikat can get: the plausibility and duplicate
 * checks, and the blocks' own (./voucher-block-warnings.ts).
 */
export const VOUCHER_WARNING_CODES = [
  "INPUT_VAT_ABOVE_RATE",
  "OUTPUT_VAT_ABOVE_RATE",
  "INPUT_VAT_ON_OUTPUT_ACCOUNT",
  "REVERSE_CHARGE_ONE_SIDED",
  "REVENUE_DEBITED_IN_PURCHASE",
  "POSSIBLE_DUPLICATE_VOUCHER",
  "BANK_MOVEMENT_ALREADY_BOOKED",
  "VAT_PERIOD_ALREADY_FILED",
  // A rättelse moved out of a locked period that changes VAT
  // (lib/vat/moved-correction-vat.ts).
  "VAT_OF_MOVED_CORRECTION",
  // The verifikat settles kundfordringar or leverantörsskulder by exactly
  // what an open invoice has left to pay
  // (lib/invoices/voucher-open-invoice-warning.ts).
  "OPEN_INVOICE_COVERS_POSTING",
  // A 45xx/4598 basis pair beside an account that reports ruta 20-24 itself:
  // the purchase counted twice (lib/vat/voucher-rc-basis-twice-warning.ts).
  "REVERSE_CHARGE_BASIS_TWICE",
] as const;

export type VoucherWarningCode = (typeof VOUCHER_WARNING_CODES)[number];

export interface VoucherWarning {
  code: VoucherWarningCode;
  message_sv: string;
  message_en: string;
  details: Record<string, unknown>;
}
