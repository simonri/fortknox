import type { VatTreatment } from "@/types";

/**
 * Web copy, in part, of Accounted's src/lib/bookkeeping/vat-registration.ts (bookkeeping.api.09): the registration
 * predicates the Bokför direkt prefill (book-direct-prefill.ts) needs, copied by bookkeeping.api.02; and
 * NO_VAT_TREATMENT and vatTreatmentForRegistration, which the booking-template catalogue and category-mapping.ts need
 * (copied by banking.web.02); and isRateBearing, which vat-entries.ts bankRowVatLines needs (bookkeeping.delta.18).
 *
 * Icke momsregistrerad verksamhet has no deduction right for input VAT (avdragsrätt, 13 kap. ML 2023:200) and
 * charges no output VAT. Callers pass company_settings.vat_registered as they loaded it; only an explicit false
 * changes anything, so a caller that does not load the flag (null or undefined) books exactly as before.
 */
export type VatRegistration = boolean | null | undefined;

export function isNotVatRegistered(vatRegistered: VatRegistration): boolean {
  return vatRegistered === false;
}

/**
 * The supplier-invoice half of the rule, for the paths that build lines from an underlag: the moms a seller charged
 * a non-registered company can never be reclaimed, so it is part of what the purchase cost, and the company still
 * owes the seller all of it. True when the company is not registered and the invoice is not reverse charge.
 */
export function sellerVatIsCost(
  vatRegistered: VatRegistration,
  reverseCharge: boolean,
): boolean {
  return isNotVatRegistered(vatRegistered) && !reverseCharge;
}

// Copied by banking.web.02.

/** The treatment a rate-bearing booking resolves to for a non-registered company. */
export const NO_VAT_TREATMENT = "exempt" as const satisfies VatTreatment;

const RATE_BEARING: ReadonlySet<string> = new Set<VatTreatment>([
  "standard_25",
  "reduced_12",
  "reduced_6",
]);

/** Whether a treatment carries Swedish moms at a rate of its own. */
export function isRateBearing(
  treatment: string | null | undefined,
): treatment is "standard_25" | "reduced_12" | "reduced_6" {
  return !!treatment && RATE_BEARING.has(treatment);
}

/**
 * The treatment a booking uses given the company's VAT registration: a
 * rate-bearing treatment becomes exempt for a non-registered company; every
 * other treatment (reverse charge, export, exempt, none) passes through, as
 * does everything for a registered company.
 */
export function vatTreatmentForRegistration<
  T extends string | null | undefined,
>(treatment: T, vatRegistered: VatRegistration): T | typeof NO_VAT_TREATMENT {
  if (!isNotVatRegistered(vatRegistered)) return treatment;
  return isRateBearing(treatment) ? NO_VAT_TREATMENT : treatment;
}
