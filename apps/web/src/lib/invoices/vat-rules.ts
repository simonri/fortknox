import type { VatTreatment } from "@/types";

/**
 * Web copy, in part, of Accounted's src/lib/invoices/vat-rules.ts (invoicing): getVatTreatmentForRate, which the
 * browser copy of lib/transactions/underlag-read.ts needs (copied by banking.web.02 under the web-copy rule).
 */

/**
 * Map a numeric VAT rate to a VatTreatment.
 */
export function getVatTreatmentForRate(rate: number): VatTreatment {
  switch (rate) {
    case 25:
      return "standard_25";
    case 12:
      return "reduced_12";
    case 6:
      return "reduced_6";
    case 0:
      return "exempt";
    default:
      return "standard_25";
  }
}
