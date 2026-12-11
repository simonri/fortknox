/**
 * Web copy of the part of Accounted's src/lib/payments/nordea.ts (banking.api.14) the Settings row reads, copied by
 * tenancy.web.08 for NordeaSignerIdSettings: whether the company's bank resolves to Nordea. The file ids themselves
 * (Signer ID, CCM agreement id) are normalised and validated by the settings PUT; banking owns the file service.
 */

import { settingsBankBic } from "@/lib/salary/payment/bank-account";

export const NORDEA_BIC = "NDEASESS";

/**
 * Whether a BIC names Nordea, read as its bank part: whitespace removed,
 * upper case, first 8 characters, so 'ndeasess' and 'NDEASESSXXX' match.
 */
export function isNordeaBic(bic: string | null | undefined): boolean {
  return (
    (bic ?? "").replace(/\s/g, "").toUpperCase().slice(0, 8) === NORDEA_BIC
  );
}

/** Whether the company's bank resolves to Nordea by the chain the payment files use (settingsBankBic). */
export function isNordeaCompany(
  settings: Parameters<typeof settingsBankBic>[0],
): boolean {
  return isNordeaBic(settingsBankBic(settings));
}
