/**
 * Web copy, in part, of Accounted's src/lib/bookkeeping/vat-registration.ts (bookkeeping.api.09): the registration
 * predicates the Bokför direkt prefill (book-direct-prefill.ts) needs, copied by bookkeeping.api.02.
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
