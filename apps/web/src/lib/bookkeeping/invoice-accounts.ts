import { templateAccountForForm } from "@/lib/company/entity-type";
import type { EntityType, VatTreatment } from "@/types";
import { PINNED_JURISDICTION, resolveAccountRole } from "./account-roles";

// Web copy, in part, of Accounted's src/lib/bookkeeping/invoice-accounts.ts: getRevenueAccount and getOutputVatAccount,
// which category-mapping.ts and vat-entries.ts need (server port services/api/src/api/bookkeeping/service.py), copied by
// bookkeeping.delta.18. The treatment is read as a string while 'reverse_charge_domestic' and 'outside_scope' are held
// out of the web VatTreatment (invoicing.delta.18).

/**
 * Get the appropriate revenue account based on VAT treatment
 *
 * For 'exempt': AB uses 3004 (Försäljning inom Sverige, momsfri),
 * EF uses 3100 (Momsfria intäkter, mapped to R2 in NE engine).
 *
 * `goods` says the sale is of goods: an invoice that stated a goods delivery
 * abroad (delivery_country, #2906), a bank row on the income_products
 * category. The zero-rated treatments then book the goods accounts, which is
 * what puts the sale in the right momsdeklaration box: 3108 (ruta 35,
 * periodisk sammanställning goods) instead of 3308 (ruta 39), 3105 (ruta 36)
 * instead of 3305 (ruta 40). Every other sale books the services accounts.
 */
export function getRevenueAccount(
  vatTreatment: VatTreatment,
  entityType: EntityType = "enskild_firma",
  { goods = false }: { goods?: boolean } = {},
): string {
  switch (vatTreatment as string) {
    case "standard_25":
      return "3001"; // Försäljning 25%
    case "reduced_12":
      return "3002"; // Försäljning 12%
    case "reduced_6":
      return "3003"; // Försäljning 6%
    case "reverse_charge":
      // Varor till annat EU-land, momsfri / Försäljning tjänst EU
      return goods ? "3108" : "3308";
    case "reverse_charge_domestic":
      // Försäljning inom byggsektorn, omvänd betalningsskyldighet (ruta 41)
      return "3231";
    case "export":
      // Försäljning varor till land utanför EU / Försäljning tjänst Export
      return goods ? "3105" : "3305";
    case "exempt":
      // Momsfri försäljning: 3004 for a form that books like an aktiebolag
      // (templateColumn 'ab'), 3100 for the others.
      return templateAccountForForm(entityType, "3100", "3004") ?? "3100";
    case "outside_scope":
      // Not a supply made in Sweden, so no ruta: today dröjsmålsränta on a
      // räntefaktura. Its lines carry their own account (the builder
      // requires one); this is the fallback for a line read without it.
      return resolveAccountRole(
        PINNED_JURISDICTION,
        "late_payment_interest_income",
      );
    default:
      return "3001";
  }
}

/**
 * Get the output VAT account based on VAT treatment
 */
export function getOutputVatAccount(vatTreatment: VatTreatment): string {
  switch (vatTreatment) {
    case "standard_25":
      return "2611";
    case "reduced_12":
      return "2621";
    case "reduced_6":
      return "2631";
    default:
      return "2611";
  }
}
