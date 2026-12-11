/**
 * Web copy of the part of Accounted's src/lib/payments/swedbank.ts (banking.api.17) the Settings row reads, copied by
 * tenancy.web.08 for SwedbankFileIdsSettings: whether the company's bank resolves to Swedbank. The SignerID and
 * Corporate Pay id are normalised and validated by the settings PUT; banking owns the file service.
 */

import { settingsBankBic } from "@/lib/salary/payment/bank-account";

/** The only DbtrAgt BIC MIG 2.0 allows besides NOTPROVIDED. */
export const SWEDBANK_BIC = "SWEDSESS";

/**
 * Whether a BIC names Swedbank, read as its bank part: whitespace removed,
 * upper case, first 8 characters, so 'swedsess' and 'SWEDSESSXXX' match.
 */
export function isSwedbankBic(bic: string | null | undefined): boolean {
  return (
    (bic ?? "").replace(/\s/g, "").toUpperCase().slice(0, 8) === SWEDBANK_BIC
  );
}

/**
 * Whether the company's bank resolves to Swedbank by the chain the payment
 * files use: the saved BIC, else the clearing number, else the bank name.
 * The savings banks (clearing 8xxx) resolve to SWEDSESS as well: they run on
 * Swedbank's file service.
 */
export function isSwedbankCompany(
  settings: Parameters<typeof settingsBankBic>[0],
): boolean {
  return isSwedbankBic(settingsBankBic(settings));
}
