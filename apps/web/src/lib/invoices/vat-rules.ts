import type { VatTreatment } from "@/types";

/**
 * Web copy, in part, of Accounted's src/lib/invoices/vat-rules.ts (invoicing): getVatTreatmentForRate, which the
 * browser copy of lib/transactions/underlag-read.ts needs (copied by banking.web.02 under the web-copy rule), and
 * getVatTreatmentLabel, which the invoice detail page needs (invoicing.web.01).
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

/**
 * Get VAT treatment label in Swedish
 */
export function getVatTreatmentLabel(treatment: VatTreatment): string {
  const labels: Record<VatTreatment, string> = {
    standard_25: "25% moms",
    reduced_12: "12% moms",
    reduced_6: "6% moms",
    reverse_charge: "Omvänd skattskyldighet (0%)",
    export: "Export (0%)",
    exempt: "Momsfritt",
  };
  return labels[treatment];
}
